import io
from pathlib import Path

from django import forms
from django.core.files.uploadedfile import InMemoryUploadedFile, UploadedFile
from PIL import Image, ImageOps

from .models import Profile, Shot

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".heif"}
# Pillow format names. iPhone JPEGs are sometimes detected as "MPO" (multi-picture JPEG).
ALLOWED_FORMATS = {"JPEG", "MPO", "PNG", "HEIF"}


def convert_heic_to_jpeg(upload):
    """Return a JPEG copy of an uploaded HEIC/HEIF photo so every browser can show it."""
    image = Image.open(upload)
    image = ImageOps.exif_transpose(image).convert("RGB")  # keep it upright, drop alpha
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    buffer.seek(0)
    return InMemoryUploadedFile(
        buffer,
        field_name="image",
        name=Path(upload.name).stem + ".jpg",
        content_type="image/jpeg",
        size=buffer.getbuffer().nbytes,
        charset=None,
    )


class ShotForm(forms.ModelForm):
    class Meta:
        model = Shot
        fields = ["image", "title", "idea_text"]
        labels = {"idea_text": "What were you going for? (optional)"}
        widgets = {
            "image": forms.ClearableFileInput(
                attrs={"accept": "image/jpeg,image/png,image/heic,image/heif,.heic,.heif"}
            ),
            "idea_text": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Moody, cinematic portrait under neon signs"}
            ),
        }

    def clean_image(self):
        image = self.cleaned_data["image"]
        if not isinstance(image, UploadedFile):
            return image  # editing without a new photo: keep the existing one

        if image.size > MAX_UPLOAD_BYTES:
            raise forms.ValidationError("Photos must be 10 MB or smaller.")

        # Check both the extension and what Pillow actually detected in the file,
        # so a renamed GIF/WebP/etc. is rejected too.
        detected = getattr(getattr(image, "image", None), "format", None)
        if (
            Path(image.name).suffix.lower() not in ALLOWED_EXTENSIONS
            or detected not in ALLOWED_FORMATS
        ):
            raise forms.ValidationError("Please upload a JPG, PNG, or HEIC photo.")

        if Path(image.name).suffix.lower() in (".heic", ".heif"):
            image = convert_heic_to_jpeg(image)
        return image


class SearchForm(forms.Form):
    """Idea search box. Used on the home page and the /search/ page."""

    q = forms.CharField(
        label="Describe a shot idea",
        max_length=100,
        widget=forms.TextInput(
            attrs={"type": "search", "placeholder": "Moody portrait at night, neon lights"}
        ),
    )


class ProfileForm(forms.ModelForm):
    """Edit your gear and skill level."""

    class Meta:
        model = Profile
        fields = ["skill_level", "camera", "lenses", "favorite_styles"]


class AddReferenceForm(forms.Form):
    """Pick one of your own shots to save a Pixabay reference photo to."""

    shot = forms.ModelChoiceField(queryset=Shot.objects.none(), empty_label=None, label="Add to shot")

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        # Only the user's own shots are valid choices, so nobody can add to someone else's shot.
        self.fields["shot"].queryset = Shot.objects.filter(owner=user)
