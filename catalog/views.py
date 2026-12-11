import json
import logging

from django.contrib import messages
from django.db.models import Max, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from django.contrib.auth.mixins import LoginRequiredMixin
from django.views import generic
from django.urls import reverse, reverse_lazy

from .forms import AddReferenceForm, ProfileForm, SearchForm, ShotForm
from .models import Board, Critique, Profile, Reference, Shot, ShotMatch
from .coach import CoachError, analyze_shot
from .pixabay import PhotoSearchError, find_references, get_photo, matching_tags, search_photos

logger = logging.getLogger(__name__)


def index(request):
    """Home page for ShotCoach."""
    context = {
        "num_shots": Shot.objects.count(),
        "num_boards": Board.objects.count(),
        "num_references": Reference.objects.count(),
        "search_form": SearchForm(),
    }
    return render(request, "catalog/index.html", context=context)


def search(request):
    """Find professional reference photos on Pixabay for a shot idea (/search/?q=...)."""
    form = SearchForm(request.GET or None)
    context = {"form": form}

    if form.is_valid():
        query = form.cleaned_data["q"]
        try:
            page = max(1, int(request.GET.get("page", 1)))
        except ValueError:
            page = 1
        context["query"] = query
        try:
            context["results"] = search_photos(query, page=page)
        except PhotoSearchError as error:
            context["error"] = str(error)

    return render(request, "catalog/search.html", context=context)


class ShotCreateView(LoginRequiredMixin, generic.CreateView):
    """Upload a new photo."""

    model = Shot
    form_class = ShotForm

    def form_valid(self, form):
        form.instance.owner = self.request.user
        response = super().form_valid(form)
        logger.info("Shot %s %r created by %s", self.object.pk, self.object.title, self.request.user.username)
        return response


class ShotDetailView(LoginRequiredMixin, generic.DetailView):
    """Show one of the user's shots, the AI's analysis, and matching professional references."""

    model = Shot

    def get_queryset(self):
        return Shot.objects.filter(owner=self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["saved"] = saved_references(self.object)
        latest = self.object.critiques.first()  # newest first (Critique.Meta.ordering)
        if latest:
            analysis = latest.parsed()
            if not analysis["queries"] and self.object.keywords:
                analysis["queries"] = [" ".join(self.object.keywords[:3])]
            context["analysis"] = analysis
            context["analyzed_at"] = latest.created_at
            context["analysis_model"] = latest.model_name
            # Re-run the (24-hour cached) Pixabay searches from the AI's plan. Pixabay doesn't
            # allow storing its image links, so matches are fetched rather than saved.
            try:
                context["references"] = find_references(analysis)
            except PhotoSearchError:
                context["references"] = []
        return context


class AnalyzeShotView(LoginRequiredMixin, generic.View):
    """POST /shots/<pk>/analyze/: AI analyzes one of your shots and plans reference searches (S110)."""

    def post(self, request, pk):
        shot = get_object_or_404(Shot, pk=pk, owner=request.user)
        try:
            result = analyze_shot(shot)
        except CoachError as error:
            messages.error(request, str(error))
        else:
            shot.keywords = result["queries"]
            shot.save(update_fields=["keywords"])
            # The analysis is stored as JSON in Critique.tips (no migration needed).
            Critique.objects.create(
                shot=shot,
                tips=json.dumps({key: result[key] for key in ("description", "queries", "tags", "category", "orientation")}),
                model_name=result["model"],
            )
            logger.info("Analysis saved for shot %s (%s)", shot.pk, request.user.username)
            messages.success(request, "Your references are ready.")
        return redirect(shot.get_absolute_url() + "#references")


def saved_references(shot):
    """The shot's saved references, each with a fresh Pixabay photo (None if unavailable).

    Pixabay doesn't allow storing its image links, so each saved photo is looked up by
    ID (cached 24 hours).
    """
    saved = []
    for match in shot.matches.select_related("reference"):
        try:
            photo = get_photo(match.reference.pixabay_id)
        except PhotoSearchError:
            photo = None
        saved.append({"match": match, "reference": match.reference, "photo": photo})
    return saved


class ReferenceDetailView(generic.TemplateView):
    """One Pixabay photo, large, with a form to save it to one of your shots.

    Opened from a shot's references with ?shot=<pk>, that shot is preselected and the
    page shows which of its AI tags the photo matches.
    """

    template_name = "catalog/reference_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        try:
            photo = get_photo(self.kwargs["pixabay_id"])
        except PhotoSearchError as error:
            context["error"] = str(error)
            return context
        if photo is None:
            raise Http404("Pixabay has no photo with that ID.")
        context["photo"] = photo

        user = self.request.user
        if user.is_authenticated:
            shots = Shot.objects.filter(owner=user)
            from_shot = None
            if self.request.GET.get("shot", "").isdigit():
                from_shot = shots.filter(pk=self.request.GET["shot"]).first()
            context["has_shots"] = shots.exists()
            context["form"] = AddReferenceForm(user=user, initial={"shot": from_shot})
            if from_shot:
                context["from_shot"] = from_shot
                analysis = from_shot.latest_analysis()
                context["matched_tags"] = matching_tags(analysis["tags"], photo) if analysis else []
                context["already_saved"] = from_shot.matches.filter(reference__pixabay_id=photo["source_id"]).exists()
        return context


class AddReferenceView(LoginRequiredMixin, generic.View):
    """POST /references/<pixabay_id>/add/: save a Pixabay photo to one of your shots."""

    def post(self, request, pixabay_id):
        detail_url = reverse("reference-detail", args=[pixabay_id])
        form = AddReferenceForm(request.POST, user=request.user)
        if not form.is_valid():
            messages.error(request, "Choose one of your shots.")
            return redirect(detail_url)
        shot = form.cleaned_data["shot"]
        try:
            photo = get_photo(pixabay_id)
        except PhotoSearchError as error:
            messages.error(request, str(error))
            return redirect(detail_url)
        if photo is None:
            raise Http404("Pixabay has no photo with that ID.")

        # Save the photo's details but not its image link (Pixabay links are temporary).
        reference, _ = Reference.objects.update_or_create(
            pixabay_id=pixabay_id,
            defaults={
                "page_url": photo["page_url"],
                "photographer": photo["photographer"],
                "photographer_url": photo["photographer_url"],
                "alt_text": photo["alt_text"],
            },
        )
        if ShotMatch.objects.filter(shot=shot, reference=reference).exists():
            messages.info(request, f"Already saved to “{shot.title}”.")
        else:
            # similarity = share of the shot's AI tags this photo matches
            analysis = shot.latest_analysis()
            tags = analysis["tags"] if analysis else []
            similarity = len(matching_tags(tags, photo)) / len(tags) if tags else 0
            rank = (shot.matches.aggregate(Max("rank"))["rank__max"] or 0) + 1
            ShotMatch.objects.create(shot=shot, reference=reference, similarity=similarity, rank=rank)
            logger.info("Reference %s saved to shot %s (%s)", pixabay_id, shot.pk, request.user.username)
            messages.success(request, f"Saved to “{shot.title}”.")
        return redirect(shot.get_absolute_url() + "#saved")


class RemoveReferenceView(LoginRequiredMixin, generic.View):
    """POST /shots/<pk>/references/<reference_pk>/remove/: unsave a reference from your shot."""

    def post(self, request, pk, reference_pk):
        match = get_object_or_404(ShotMatch, shot__pk=pk, shot__owner=request.user, reference__pk=reference_pk)
        shot = match.shot
        match.delete()
        logger.info("Reference %s removed from shot %s (%s)", reference_pk, pk, request.user.username)
        messages.success(request, "Reference removed.")
        return redirect(shot.get_absolute_url() + "#saved")


class ShotListView(LoginRequiredMixin, generic.ListView):
    """The logged-in user's shots, optionally filtered by ?q= (title or idea text)."""

    model = Shot
    paginate_by = 9

    def get_queryset(self):
        shots = Shot.objects.filter(owner=self.request.user)
        query = self.request.GET.get("q", "").strip()
        if query:
            shots = shots.filter(Q(title__icontains=query) | Q(idea_text__icontains=query))
        return shots

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["query"] = self.request.GET.get("q", "").strip()
        return context


class ShotUpdateView(LoginRequiredMixin, generic.UpdateView):
    """Edit one of the user's shots."""

    model = Shot
    form_class = ShotForm

    def get_queryset(self):
        return Shot.objects.filter(owner=self.request.user)

    def form_valid(self, form):
        logger.info("Shot %s updated by %s (fields: %s)", self.object.pk, self.request.user.username, ", ".join(form.changed_data) or "none")
        return super().form_valid(form)


class ShotDeleteView(LoginRequiredMixin, generic.DeleteView):
    """Delete one of the user's shots after confirming."""

    model = Shot
    success_url = reverse_lazy("shot-list")

    def get_queryset(self):
        return Shot.objects.filter(owner=self.request.user)

    def form_valid(self, form):
        logger.info("Shot %s %r deleted by %s", self.object.pk, self.object.title, self.request.user.username)
        return super().form_valid(form)


class ProfileMixin(LoginRequiredMixin):
    """Always works on the logged-in user's own profile, creating it on first visit."""

    model = Profile

    def get_object(self, queryset=None):
        profile, created = Profile.objects.get_or_create(user=self.request.user)
        if created:
            logger.info("Profile created for %s", self.request.user.username)
        return profile


class ProfileDetailView(ProfileMixin, generic.DetailView):
    """Your profile: skill level, gear, and a few stats."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["num_shots"] = self.request.user.shots.count()
        context["num_boards"] = self.request.user.boards.count()
        return context


class ProfileUpdateView(ProfileMixin, generic.UpdateView):
    """Edit your skill level and gear."""

    form_class = ProfileForm
    success_url = reverse_lazy("profile")

    def form_valid(self, form):
        logger.info("Profile updated by %s (fields: %s)", self.request.user.username, ", ".join(form.changed_data) or "none")
        return super().form_valid(form)
