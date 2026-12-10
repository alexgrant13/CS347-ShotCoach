from django.db.models import Q
from django.shortcuts import render

from django.contrib.auth.mixins import LoginRequiredMixin
from django.views import generic
from django.urls import reverse_lazy

from .forms import SearchForm, ShotForm
from .models import Board, Reference, Shot
from .pixabay import PhotoSearchError, search_photos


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
        return super().form_valid(form)


class ShotDetailView(LoginRequiredMixin, generic.DetailView):
    """Show one of the user's shots."""

    model = Shot

    def get_queryset(self):
        return Shot.objects.filter(owner=self.request.user)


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


class ShotDeleteView(LoginRequiredMixin, generic.DeleteView):
    """Delete one of the user's shots after confirming."""

    model = Shot
    success_url = reverse_lazy("shot-list")

    def get_queryset(self):
        return Shot.objects.filter(owner=self.request.user)
