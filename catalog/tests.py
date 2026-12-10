import io
import shutil
import tempfile

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import Shot

# Uploaded test photos go to a throwaway folder, never the real media/.
TEMP_MEDIA = tempfile.mkdtemp()


def make_image(fmt="JPEG", name="photo.jpg"):
    """A tiny in-memory image file for upload tests."""
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), "teal").save(buffer, fmt)
    return SimpleUploadedFile(name, buffer.getvalue())


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class ShotViewTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.alice = User.objects.create_user("alice", password="test-pass-123")
        self.bob = User.objects.create_user("bob", password="test-pass-123")
        self.client.force_login(self.alice)

    def make_shot(self, owner=None, title="Neon portrait"):
        return Shot.objects.create(owner=owner or self.alice, title=title, image=make_image())

    # B180: pages that need login redirect anonymous users
    def test_anonymous_redirected_to_login(self):
        self.client.logout()
        for url in [reverse("shot-list"), reverse("shot-create")]:
            response = self.client.get(url)
            self.assertRedirects(response, f"{reverse('login')}?next={url}")

    # B130: create
    def test_create_jpeg(self):
        response = self.client.post(reverse("shot-create"), {"title": "Sunset", "image": make_image()})
        shot = Shot.objects.get()
        self.assertRedirects(response, shot.get_absolute_url())
        self.assertEqual(shot.owner, self.alice)
        self.assertTrue(shot.image.name.startswith("shots/"))

    def test_heic_converted_to_jpeg(self):
        self.client.post(reverse("shot-create"), {"title": "iPhone", "image": make_image("HEIF", "IMG_1.HEIC")})
        shot = Shot.objects.get()
        self.assertTrue(shot.image.name.endswith(".jpg"))
        with Image.open(shot.image.path) as saved:
            self.assertEqual(saved.format, "JPEG")

    # B140: read (list and detail)
    def test_list_and_detail_show_own_shots(self):
        shot = self.make_shot()
        self.assertContains(self.client.get(reverse("shot-list")), "Neon portrait")
        self.assertContains(self.client.get(shot.get_absolute_url()), "Neon portrait")

    # B150: update without a new photo keeps the old one
    def test_edit_keeps_existing_image(self):
        shot = self.make_shot()
        old_image = shot.image.name
        response = self.client.post(reverse("shot-update", args=[shot.pk]), {"title": "Renamed"})
        self.assertRedirects(response, shot.get_absolute_url())
        shot.refresh_from_db()
        self.assertEqual(shot.title, "Renamed")
        self.assertEqual(shot.image.name, old_image)

    # B160: delete
    def test_delete(self):
        shot = self.make_shot()
        response = self.client.post(reverse("shot-delete", args=[shot.pk]))
        self.assertRedirects(response, reverse("shot-list"))
        self.assertFalse(Shot.objects.exists())

    # Other users' shots are hidden (404), not just unlinked
    def test_other_users_shots_return_404(self):
        shot = self.make_shot(owner=self.bob)
        for name in ["shot-detail", "shot-update", "shot-delete"]:
            self.assertEqual(self.client.get(reverse(name, args=[shot.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("shot-list")), "Neon portrait")

    # I50: validation errors re-render the form and save nothing
    def assert_rejected(self, data, message):
        response = self.client.post(reverse("shot-create"), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, message)
        self.assertFalse(Shot.objects.exists())

    def test_missing_title_rejected(self):
        self.assert_rejected({"title": "", "image": make_image()}, "This field is required")

    def test_non_image_rejected(self):
        self.assert_rejected(
            {"title": "Notes", "image": SimpleUploadedFile("notes.txt", b"hello")}, "Upload a valid image"
        )

    def test_gif_rejected(self):
        self.assert_rejected({"title": "Gif", "image": make_image("GIF", "anim.gif")}, "JPG, PNG, or HEIC")

    def test_renamed_gif_rejected(self):
        self.assert_rejected({"title": "Gif", "image": make_image("GIF", "sneaky.jpg")}, "JPG, PNG, or HEIC")

    def test_png_accepted(self):
        self.client.post(reverse("shot-create"), {"title": "Png", "image": make_image("PNG", "a.png")})
        self.assertTrue(Shot.objects.exists())

    def test_over_10mb_rejected(self):
        big = SimpleUploadedFile("big.jpg", make_image().read() + b"\0" * (10 * 1024 * 1024))
        self.assert_rejected({"title": "Big", "image": big}, "10 MB or smaller")


class SiteTests(TestCase):
    # B10 / B20: front page and nav for each kind of user
    def test_nav_logged_out(self):
        response = self.client.get(reverse("index"))
        self.assertContains(response, "Log in")
        self.assertNotContains(response, "My Shots")

    def test_nav_logged_in(self):
        self.client.force_login(User.objects.create_user("carol", password="test-pass-123"))
        response = self.client.get(reverse("index"))
        for text in ["My Shots", "New Shot", "Log out"]:
            self.assertContains(response, text)
        self.assertNotContains(response, "Admin")

    def test_nav_staff_sees_admin(self):
        self.client.force_login(User.objects.create_user("dana", password="test-pass-123", is_staff=True))
        self.assertContains(self.client.get(reverse("index")), "Admin")

    # B60: custom 404 page (Django only uses 404.html when DEBUG is False)
    @override_settings(DEBUG=False)
    def test_custom_404(self):
        response = self.client.get("/no-such-page/")
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "Out of frame.", status_code=404)
        self.assertContains(response, "ShotCoach", status_code=404)
