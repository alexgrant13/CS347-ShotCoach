import io
from pathlib import Path

from django import forms
from django.core.files.uploadedfile import InMemoryUploadedFile
from PIL import Image, ImageOps

from .models import Shot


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
        if Path(image.name).suffix.lower() in (".heic", ".heif"):
            image = convert_heic_to_jpeg(image)
        return image
