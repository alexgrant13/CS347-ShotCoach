import io
import json
import shutil
import tempfile
from unittest import mock
from urllib.error import HTTPError, URLError

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from . import coach, pixabay
from .models import Critique, Profile, Reference, Shot, ShotMatch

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
        self.assertContains(response, "Nothing here", status_code=404)
        self.assertContains(response, "ShotCoach", status_code=404)


# ---------- Batch B: I20 shot filter, I40 pagination, I70 Pixabay search ----------

@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class ShotFilterAndPaginationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("erin", password="test-pass-123")
        self.client.force_login(self.user)

    def add(self, title, idea=""):
        return Shot.objects.create(owner=self.user, title=title, idea_text=idea, image=make_image())

    # I20: filter My Shots by title or idea text
    def test_filter_by_title_and_idea(self):
        self.add("Neon portrait")
        self.add("Beach", idea="golden hour at the coast")
        self.add("Forest")
        response = self.client.get(reverse("shot-list"), {"q": "neon"})
        self.assertContains(response, "Neon portrait")
        self.assertNotContains(response, "Forest")
        response = self.client.get(reverse("shot-list"), {"q": "golden"})
        self.assertContains(response, "Beach")
        self.assertNotContains(response, "Neon portrait")

    def test_filter_no_match_message(self):
        self.add("Forest")
        self.assertContains(self.client.get(reverse("shot-list"), {"q": "zzz"}), "No shots match")

    # I40: 10+ shots show page controls, and the filter is kept across pages
    def test_pagination_controls_keep_query(self):
        for i in range(12):
            self.add(f"Night {i}")
        response = self.client.get(reverse("shot-list"), {"q": "night"})
        self.assertTrue(response.context["is_paginated"])
        self.assertContains(response, "Page 1 of 2")
        self.assertContains(response, "?q=night&amp;page=2")


def fake_pixabay_response(photos=1, total=40):
    body = {
        "total": total,
        "totalHits": total,
        "hits": [
            {
                "id": 100 + i,
                "pageURL": f"https://pixabay.com/photos/neon-{100 + i}/",
                "webformatURL": f"https://pixabay.com/get/{100 + i}_640.jpg",
                "tags": "neon, portrait, neon, night, city, street" if i == 0 else "",
                "user": "AnaLens",
                "user_id": 42,
            }
            for i in range(photos)
        ],
    }
    response = mock.MagicMock()
    response.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
    return response


@override_settings(PIXABAY_API_KEY="test-key")
class PixabayClientTests(TestCase):
    def setUp(self):
        cache.clear()

    @mock.patch("catalog.pixabay.urlopen")
    def test_search_parses_photos(self, urlopen):
        urlopen.return_value = fake_pixabay_response(photos=2)
        with self.assertLogs("catalog.pixabay", "INFO") as logs:
            result = pixabay.search_photos("neon portrait")
        url = urlopen.call_args.args[0].full_url
        self.assertIn("q=neon+portrait", url)
        self.assertIn("image_type=photo", url)
        self.assertNotIn("test-key", " ".join(logs.output))  # key is never logged
        first, second = result["photos"]
        # Alt text keeps only the first 3 unique tags, so it stays short
        self.assertEqual(first["alt_text"], "Neon, portrait, night (photo by AnaLens)")
        self.assertEqual(second["alt_text"], "Photo by AnaLens")  # fallback alt text
        self.assertEqual(first["photographer_url"], "https://pixabay.com/users/AnaLens-42/")
        self.assertEqual(result["num_pages"], 3)
        self.assertTrue(result["has_next"])
        self.assertFalse(result["has_previous"])

    @mock.patch("catalog.pixabay.urlopen")
    def test_last_page_has_no_next(self, urlopen):
        urlopen.return_value = fake_pixabay_response(total=40)
        result = pixabay.search_photos("neon", page=3)
        self.assertFalse(result["has_next"])
        self.assertTrue(result["has_previous"])

    @mock.patch("catalog.pixabay.urlopen")
    def test_results_are_cached(self, urlopen):
        urlopen.return_value = fake_pixabay_response()
        pixabay.search_photos("neon")
        pixabay.search_photos("Neon")
        self.assertEqual(urlopen.call_count, 1)

    @mock.patch("catalog.pixabay.urlopen", side_effect=URLError("timed out"))
    def test_network_error_raises_friendly_error(self, urlopen):
        with self.assertLogs("catalog.pixabay", "ERROR"):
            with self.assertRaisesMessage(pixabay.PhotoSearchError, "unavailable"):
                pixabay.search_photos("neon")

    @mock.patch("catalog.pixabay.urlopen")
    def test_rate_limit_error(self, urlopen):
        urlopen.side_effect = HTTPError("url", 429, "Too Many Requests", {}, None)
        with self.assertLogs("catalog.pixabay", "ERROR"):
            with self.assertRaisesMessage(pixabay.PhotoSearchError, "Too many searches"):
                pixabay.search_photos("neon")

    @mock.patch("catalog.pixabay.urlopen")
    def test_page_out_of_range(self, urlopen):
        urlopen.side_effect = HTTPError("url", 400, "Bad Request", {}, None)
        with self.assertLogs("catalog.pixabay", "ERROR"):
            with self.assertRaisesMessage(pixabay.PhotoSearchError, "no more results"):
                pixabay.search_photos("neon", page=99)

    @override_settings(PIXABAY_API_KEY="")
    @mock.patch("catalog.pixabay.urlopen")
    def test_missing_key_does_not_call_api(self, urlopen):
        with self.assertLogs("catalog.pixabay", "ERROR"):
            with self.assertRaises(pixabay.PhotoSearchError):
                pixabay.search_photos("neon")
        urlopen.assert_not_called()


@override_settings(PIXABAY_API_KEY="test-key")
class SearchViewTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_home_has_search_box(self):
        response = self.client.get(reverse("index"))
        self.assertContains(response, 'action="/search/"')
        self.assertContains(response, "Find references")

    def test_search_page_without_query_does_not_call_api(self):
        with mock.patch("catalog.views.search_photos") as search:
            response = self.client.get(reverse("search"))
        self.assertEqual(response.status_code, 200)
        search.assert_not_called()

    def test_blank_query_shows_error(self):
        with mock.patch("catalog.views.search_photos") as search:
            response = self.client.get(reverse("search"), {"q": "   "})
        self.assertContains(response, "This field is required")
        search.assert_not_called()

    @mock.patch("catalog.pixabay.urlopen")
    def test_results_show_attribution_and_paging(self, urlopen):
        urlopen.return_value = fake_pixabay_response(photos=1)
        response = self.client.get(reverse("search"), {"q": "neon portrait", "page": "1"})
        self.assertContains(response, "https://pixabay.com/get/100_640.jpg")
        # The photo links to its reference page; the credit lives there, not on the card
        self.assertContains(response, f'href="{reverse("reference-detail", args=[100])}"')
        self.assertNotContains(response, "Photo by")  # (the name stays in the alt text)
        self.assertContains(response, ">Pixabay</a>")
        self.assertContains(response, "Page 1 of 3")
        self.assertContains(response, "?q=neon%20portrait&amp;page=2")
        self.assertNotContains(response, "test-key")  # the API key never reaches the page

    def test_bad_page_number_falls_back_to_page_1(self):
        with mock.patch("catalog.views.search_photos", return_value=None) as search:
            self.client.get(reverse("search"), {"q": "neon", "page": "abc"})
        search.assert_called_once_with("neon", page=1)

    def test_api_error_shown_politely(self):
        error = pixabay.PhotoSearchError("Photo search is unavailable")
        with mock.patch("catalog.views.search_photos", side_effect=error):
            response = self.client.get(reverse("search"), {"q": "neon"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Photo search is unavailable")


# ---------- I30 profiles, I180 logging, I120 middleware ----------

class ProfileTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("frank", password="test-pass-123")
        self.client.force_login(self.user)

    def test_profile_requires_login(self):
        self.client.logout()
        for url in [reverse("profile"), reverse("profile-update")]:
            self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")

    def test_profile_created_on_first_visit(self):
        self.assertFalse(Profile.objects.filter(user=self.user).exists())
        response = self.client.get(reverse("profile"))
        self.assertContains(response, "frank")
        self.assertContains(response, "Beginner")
        self.assertContains(response, "Not set yet")
        self.assertTrue(Profile.objects.filter(user=self.user).exists())

    def test_edit_profile(self):
        response = self.client.post(reverse("profile-update"), {
            "skill_level": "intermediate", "camera": "Sony a6400", "lenses": "35mm f/1.8", "favorite_styles": "Street",
        })
        self.assertRedirects(response, reverse("profile"))
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.camera, "Sony a6400")
        response = self.client.get(reverse("profile"))
        self.assertContains(response, "Intermediate")
        self.assertContains(response, "Sony a6400")

    def test_invalid_skill_level_rejected(self):
        response = self.client.post(reverse("profile-update"), {"skill_level": "wizard"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice")

    def test_users_only_see_their_own_profile(self):
        other = User.objects.create_user("gina", password="test-pass-123")
        Profile.objects.create(user=other, camera="Secret Cam")
        self.assertNotContains(self.client.get(reverse("profile")), "Secret Cam")

    def test_nav_has_profile_link(self):
        self.assertContains(self.client.get(reverse("index")), 'href="/profile/"')


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class LoggingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("hana", password="test-pass-123")

    def test_shot_create_edit_delete_logged(self):
        self.client.force_login(self.user)
        with self.assertLogs("catalog.views", "INFO") as logs:
            self.client.post(reverse("shot-create"), {"title": "Pier", "image": make_image()})
            shot = Shot.objects.get()
            self.client.post(reverse("shot-update", args=[shot.pk]), {"title": "Pier at dusk"})
            self.client.post(reverse("shot-delete", args=[shot.pk]))
        output = "\n".join(logs.output)
        self.assertIn(f"Shot {shot.pk} 'Pier' created by hana", output)
        self.assertIn(f"Shot {shot.pk} updated by hana (fields: title)", output)
        self.assertIn(f"Shot {shot.pk} 'Pier at dusk' deleted by hana", output)

    def test_profile_update_logged(self):
        self.client.force_login(self.user)
        with self.assertLogs("catalog.views", "INFO") as logs:
            self.client.post(reverse("profile-update"), {"skill_level": "advanced"})
        self.assertIn("Profile updated by hana (fields: skill_level)", "\n".join(logs.output))

    def test_login_logout_and_failed_login_logged(self):
        with self.assertLogs("catalog.auth", "INFO") as logs:
            self.client.post(reverse("login"), {"username": "hana", "password": "wrong-password"})
            self.client.post(reverse("login"), {"username": "hana", "password": "test-pass-123"})
            self.client.post(reverse("logout"))
        output = "\n".join(logs.output)
        self.assertIn("Failed login for username 'hana'", output)
        self.assertIn("Login: hana", output)
        self.assertIn("Logout: hana", output)
        self.assertNotIn("wrong-password", output)  # passwords are never logged

    def test_request_timing_middleware(self):
        self.client.force_login(self.user)
        with self.assertLogs("catalog.requests", "INFO") as logs:
            self.client.get(reverse("shot-list"), {"q": "pier"})
        self.assertRegex(logs.output[0], r"GET /shots/\?q=pier 200 \d+ms user=hana")

    def test_middleware_skips_static_and_media(self):
        with self.assertNoLogs("catalog.requests", "INFO"):
            self.client.get("/media/does-not-exist.jpg")


# ---------- S110 AI photo analysis (Gemini) + reference search ----------

ANALYSIS_JSON = {
    "description": "A rainy night street lit by neon signs.",
    "queries": ["Neon Street Rain Night extra words", "neon street night", "city night", "a fourth query"],
    "tags": ["neon", "Rain", "night", "street", "neon", "reflections", "two words"],
    "category": "places",
}


def fake_gemini_response(payload=None, text=None):
    body = {
        "object": "interaction",
        "status": "completed",
        "model": "gemini-4-hydrogen",
        "steps": [{"type": "model_output", "content": [{"type": "text", "text": text if text is not None else json.dumps(payload or ANALYSIS_JSON)}]}],
        "usage": {"total_tokens": 1234},
    }
    response = mock.MagicMock()
    response.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
    return response


@override_settings(MEDIA_ROOT=TEMP_MEDIA, GEMINI_API_KEY="gemini-test-key", GEMINI_MODEL="gemini-4-hydrogen",
                   GEMINI_FALLBACK_MODEL="gemini-3.8-flash", PIXABAY_API_KEY="")
class AnalyzeShotTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("ivy", password="test-pass-123")
        # make_image() is 40x30, so the photo is horizontal
        self.shot = Shot.objects.create(owner=self.user, title="Neon alley", idea_text="moody night", image=make_image())
        self.client.force_login(self.user)
        self.url = reverse("shot-analyze", args=[self.shot.pk])

    @mock.patch("catalog.coach.urlopen")
    def test_request_sends_photo_details_and_schema(self, urlopen):
        urlopen.return_value = fake_gemini_response()
        self.client.post(self.url)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("X-goog-api-key"), "gemini-test-key")
        self.assertNotIn("gemini-test-key", request.full_url)
        body = json.loads(request.data)
        self.assertEqual(body["model"], "gemini-4-hydrogen")
        schema = body["response_format"]["schema"]
        self.assertEqual(set(schema["required"]), {"description", "queries", "tags", "category"})
        self.assertIn("places", schema["properties"]["category"]["enum"])
        text_part, image_part = body["input"]
        self.assertIn("Neon alley", text_part["text"])
        self.assertIn("moody night", text_part["text"])
        self.assertEqual(image_part["mime_type"], "image/jpeg")

    @mock.patch("catalog.coach.urlopen")
    def test_analysis_is_cleaned_and_saved(self, urlopen):
        urlopen.return_value = fake_gemini_response()
        response = self.client.post(self.url, follow=True)
        self.assertRedirects(response, self.shot.get_absolute_url() + "#references")
        critique = self.shot.critiques.get()
        self.assertEqual(critique.model_name, "gemini-4-hydrogen")
        self.assertEqual(critique.parsed(), {
            "description": "A rainy night street lit by neon signs.",
            "queries": ["neon street rain night", "neon street night", "city night"],  # lowercased, 4 words max, 3 max
            "tags": ["neon", "rain", "night", "street", "reflections", "two"],  # one word each, no duplicates
            "category": "places",
            "orientation": "horizontal",  # from the photo's size, not the AI
        })
        self.shot.refresh_from_db()
        self.assertEqual(self.shot.keywords, ["neon street rain night", "neon street night", "city night"])
        self.assertContains(response, "Your references are ready.")
        self.assertContains(response, "What the AI sees:")
        self.assertContains(response, "neon street rain night · neon street night · city night")
        self.assertContains(response, "Find references again")
        self.assertNotContains(response, "tip")  # coaching tips are gone

    @mock.patch("catalog.coach.urlopen")
    def test_unknown_category_dropped(self, urlopen):
        urlopen.return_value = fake_gemini_response({**ANALYSIS_JSON, "category": "spaceships"})
        self.client.post(self.url)
        self.assertEqual(self.shot.critiques.get().parsed()["category"], "")

    @mock.patch("catalog.coach.urlopen")
    def test_references_use_the_analysis(self, urlopen):
        urlopen.return_value = fake_gemini_response()
        self.client.post(self.url)
        fake = [{"source_id": 1, "image_url": "https://pixabay.com/get/1_640.jpg", "page_url": "https://pixabay.com/photos/1/",
                 "photographer": "AnaLens", "photographer_url": "", "alt_text": "Neon (photo by AnaLens)",
                 "tags": ["neon", "rain"], "matched_tags": ["neon", "rain"], "score": 7}]
        with mock.patch("catalog.views.find_references", return_value=fake) as find:
            response = self.client.get(self.shot.get_absolute_url())
        self.assertEqual(find.call_args.args[0]["queries"][0], "neon street rain night")
        self.assertContains(response, "https://pixabay.com/get/1_640.jpg")
        self.assertContains(response, f'href="{reverse("reference-detail", args=[1])}?shot={self.shot.pk}"')
        self.assertNotContains(response, "Photo by")  # no credit text on the cards

    @mock.patch("catalog.coach.urlopen")
    def test_both_models_busy_shows_friendly_error(self, urlopen):
        urlopen.side_effect = HTTPError("url", 429, "Too Many Requests", {}, None)
        with self.assertLogs("catalog.coach", "ERROR"):
            response = self.client.post(self.url, follow=True)
        self.assertEqual(urlopen.call_count, 2)  # primary, then fallback
        self.assertContains(response, "The AI is busy right now")
        self.assertFalse(self.shot.critiques.exists())

    @mock.patch("catalog.coach.urlopen")
    def test_falls_back_when_primary_overloaded(self, urlopen):
        urlopen.side_effect = [HTTPError("url", 503, "Service Unavailable", {}, None), fake_gemini_response()]
        with self.assertLogs("catalog.coach", "INFO") as logs:
            self.client.post(self.url)
        models = [json.loads(call.args[0].data)["model"] for call in urlopen.call_args_list]
        self.assertEqual(models, ["gemini-4-hydrogen", "gemini-3.8-flash"])
        self.assertTrue(self.shot.critiques.exists())
        self.assertIn("busy, retrying with gemini-3.8-flash", "\n".join(logs.output))

    @mock.patch("catalog.coach.urlopen")
    def test_bad_request_does_not_retry(self, urlopen):
        urlopen.side_effect = HTTPError("url", 400, "Bad Request", {}, None)
        with self.assertLogs("catalog.coach", "ERROR"):
            response = self.client.post(self.url, follow=True)
        self.assertEqual(urlopen.call_count, 1)
        self.assertContains(response, "unavailable right now")

    @mock.patch("catalog.coach.urlopen")
    def test_unreadable_answer_saves_nothing(self, urlopen):
        urlopen.return_value = fake_gemini_response(text="not json")
        response = self.client.post(self.url, follow=True)
        self.assertContains(response, "unreadable answer")
        self.assertFalse(self.shot.critiques.exists())

    @override_settings(GEMINI_API_KEY="")
    @mock.patch("catalog.coach.urlopen")
    def test_missing_key_does_not_call_api(self, urlopen):
        with self.assertLogs("catalog.coach", "ERROR"):
            response = self.client.post(self.url, follow=True)
        self.assertContains(response, "isn&#x27;t set up yet")
        urlopen.assert_not_called()

    def test_get_not_allowed_and_login_required(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.logout()
        self.assertRedirects(self.client.post(self.url), f"{reverse('login')}?next={self.url}")

    @mock.patch("catalog.coach.urlopen")
    def test_cannot_analyze_someone_elses_shot(self, urlopen):
        other = User.objects.create_user("jay", password="test-pass-123")
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        urlopen.assert_not_called()

    @mock.patch("catalog.coach.urlopen")
    def test_success_is_logged_with_latency(self, urlopen):
        urlopen.return_value = fake_gemini_response()
        with self.assertLogs("catalog.coach", "INFO") as logs:
            self.client.post(self.url)
        self.assertRegex(logs.output[0], r"Analyzed shot \d+ with gemini-4-hydrogen in \d+ ms \(1234 tokens\)")

    def test_orientation(self):
        self.assertEqual(coach.orientation_of(400, 300), "horizontal")
        self.assertEqual(coach.orientation_of(300, 400), "vertical")
        self.assertEqual(coach.orientation_of(300, 310), "")

    def test_old_or_plain_critique_still_renders(self):
        Critique.objects.create(shot=self.shot, tips="Try a tripod.")
        self.shot.keywords = ["neon street"]
        self.shot.save()
        with mock.patch("catalog.views.find_references", return_value=[]) as find:
            response = self.client.get(self.shot.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(find.call_args.args[0]["queries"], ["neon street"])  # falls back to saved keywords


class FindReferencesTests(TestCase):
    """pixabay.find_references() runs the AI's queries and ranks candidates by tag overlap."""

    def photo(self, n, tags, photographer=""):
        return {"source_id": n, "image_url": f"u{n}", "page_url": "", "photographer": photographer, "photographer_url": "",
                "alt_text": "", "tags": tags}

    def test_one_photo_per_photographer(self):
        analysis = {"queries": ["sky"], "tags": ["sky"], "category": "", "orientation": ""}
        photos = [self.photo(1, ["sky"], "Ann"), self.photo(2, ["sky"], "Ann"), self.photo(3, ["sky"], "Ben")]
        with mock.patch("catalog.pixabay.search_photos", return_value={"photos": photos}):
            refs = pixabay.find_references(analysis)
        self.assertEqual([r["source_id"] for r in refs], [1, 3])

    def test_ranking_by_tags_and_query_specificity(self):
        analysis = {"queries": ["neon street rain", "neon street", "city night"], "tags": ["neon", "rain", "night", "street"],
                    "category": "places", "orientation": "horizontal"}
        results = {
            "neon street rain": [self.photo(1, ["neon", "street"]), self.photo(2, ["dog"])],
            "neon street": [self.photo(1, ["neon", "street"]), self.photo(3, ["neon sign", "rain", "night street"])],
            "city night": [self.photo(4, ["city"])],
        }
        with mock.patch("catalog.pixabay.search_photos", side_effect=lambda q, **kw: {"photos": results[q]}) as search:
            refs = pixabay.find_references(analysis, count=3)
        # 3: 4 tags matched (8) + 2nd query (2) = 10
        # 1: 2 tags (4) + 1st query (3) + also found by 2nd (1) = 8
        # 2: no tags (0) + 1st query (3) = 3; 4: no tags + 3rd query (1) = 1 -> cut
        self.assertEqual([r["source_id"] for r in refs], [3, 1, 2])
        self.assertEqual(refs[0]["matched_tags"], ["neon", "night", "rain", "street"])
        search.assert_any_call("neon street rain", per_page=20, category="places", orientation="horizontal")

    def test_retries_without_filters_when_empty(self):
        analysis = {"queries": ["rare thing"], "tags": [], "category": "music", "orientation": "vertical"}
        calls = []

        def fake(q, **kw):
            calls.append(kw)
            return {"photos": [] if kw.get("category") else [self.photo(9, [])]}

        with mock.patch("catalog.pixabay.search_photos", side_effect=fake):
            refs = pixabay.find_references(analysis)
        self.assertEqual([r["source_id"] for r in refs], [9])
        self.assertEqual(calls[1], {"per_page": 20})

    @override_settings(PIXABAY_API_KEY="test-key")
    @mock.patch("catalog.pixabay.urlopen")
    def test_filters_sent_to_pixabay_and_cached_separately(self, urlopen):
        cache.clear()
        urlopen.side_effect = [fake_pixabay_response(), fake_pixabay_response()]
        pixabay.search_photos("neon", category="places", orientation="vertical")
        pixabay.search_photos("neon")
        filtered, plain = [call.args[0].full_url for call in urlopen.call_args_list]
        self.assertIn("category=places", filtered)
        self.assertIn("orientation=vertical", filtered)
        self.assertNotIn("category=", plain)


# ---------- Reference page: view a Pixabay photo and save it to a shot ----------

PHOTO = {
    "source_id": 100, "image_url": "https://pixabay.com/get/100_640.jpg", "large_url": "https://pixabay.com/get/100_1280.jpg",
    "page_url": "https://pixabay.com/photos/neon-100/", "photographer": "AnaLens",
    "photographer_url": "https://pixabay.com/users/AnaLens-42/", "alt_text": "Neon, portrait (photo by AnaLens)",
    "tags": ["neon", "portrait", "night city"],
}


@override_settings(PIXABAY_API_KEY="test-key")
class GetPhotoTests(TestCase):
    def setUp(self):
        cache.clear()

    @mock.patch("catalog.pixabay.urlopen")
    def test_fetches_by_id_and_caches(self, urlopen):
        urlopen.return_value = fake_pixabay_response(photos=1)
        photo = pixabay.get_photo(100)
        self.assertEqual(photo["source_id"], 100)
        self.assertEqual(photo["photographer"], "AnaLens")
        self.assertIn("id=100", urlopen.call_args.args[0].full_url)
        pixabay.get_photo(100)
        self.assertEqual(urlopen.call_count, 1)  # second call served from cache

    @mock.patch("catalog.pixabay.urlopen")
    def test_unknown_id_is_none(self, urlopen):
        urlopen.side_effect = HTTPError("url", 400, "Bad Request", {}, None)
        with self.assertLogs("catalog.pixabay", "ERROR"):
            self.assertIsNone(pixabay.get_photo(999))

    @mock.patch("catalog.pixabay.urlopen")
    def test_outage_raises(self, urlopen):
        urlopen.side_effect = URLError("down")
        with self.assertLogs("catalog.pixabay", "ERROR"), self.assertRaises(pixabay.PhotoSearchError):
            pixabay.get_photo(100)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
@mock.patch("catalog.views.get_photo", return_value=PHOTO)
class ReferencePageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ivy", password="test-pass-123")
        self.shot = Shot.objects.create(owner=self.user, title="Neon alley", image=make_image())
        Critique.objects.create(shot=self.shot, tips=json.dumps({"tags": ["neon", "night", "rain", "street"]}))
        self.other_shot = Shot.objects.create(owner=self.user, title="Beach", image=make_image())
        self.url = reverse("reference-detail", args=[100])
        self.add_url = reverse("reference-add", args=[100])
        self.client.force_login(self.user)

    def test_page_shows_photo_credit_and_tag_matches(self, get_photo):
        response = self.client.get(self.url, {"shot": self.shot.pk})
        self.assertContains(response, "https://pixabay.com/get/100_1280.jpg")
        self.assertContains(response, "AnaLens")
        self.assertContains(response, 'href="https://pixabay.com/photos/neon-100/"')
        self.assertContains(response, "Matches “Neon alley”: neon, night")
        self.assertContains(response, "‹ Back to Neon alley")
        self.assertEqual(response.context["form"]["shot"].value(), self.shot.pk)  # preselected

    def test_dropdown_lists_only_your_shots(self, get_photo):
        stranger = User.objects.create_user("jay", password="test-pass-123")
        Shot.objects.create(owner=stranger, title="Not yours", image=make_image())
        response = self.client.get(self.url)
        self.assertContains(response, "Beach")
        self.assertNotContains(response, "Not yours")

    def test_logged_out_can_view_but_is_asked_to_log_in(self, get_photo):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertContains(response, "to add this photo to one of your shots")
        self.assertNotContains(response, "Add to shot")

    def test_unknown_photo_is_404(self, get_photo):
        get_photo.return_value = None
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_add_saves_reference_without_image_link(self, get_photo):
        response = self.client.post(self.add_url, {"shot": self.shot.pk}, follow=True)
        self.assertRedirects(response, self.shot.get_absolute_url() + "#saved")
        reference = Reference.objects.get(pixabay_id=100)
        self.assertEqual(reference.image_url, "")  # Pixabay links are temporary, so not stored
        self.assertEqual(reference.photographer, "AnaLens")
        match = ShotMatch.objects.get(shot=self.shot, reference=reference)
        self.assertEqual(match.similarity, 0.5)  # neon + night of 4 tags
        self.assertEqual(match.rank, 1)
        self.assertContains(response, "Saved to “Neon alley”.")
        self.assertContains(response, "Saved references")
        self.assertContains(response, "50% tag match")
        self.assertContains(response, "https://pixabay.com/get/100_640.jpg")  # fetched fresh by ID

    def test_adding_twice_does_not_duplicate(self, get_photo):
        self.client.post(self.add_url, {"shot": self.shot.pk})
        response = self.client.post(self.add_url, {"shot": self.shot.pk}, follow=True)
        self.assertEqual(ShotMatch.objects.count(), 1)
        self.assertContains(response, "Already saved to “Neon alley”.")

    def test_rank_counts_up_and_reference_is_shared(self, get_photo):
        self.client.post(self.add_url, {"shot": self.other_shot.pk})
        self.client.post(self.add_url, {"shot": self.shot.pk})
        self.assertEqual(Reference.objects.count(), 1)  # one row reused by both shots
        get_photo.return_value = {**PHOTO, "source_id": 200}
        self.client.post(reverse("reference-add", args=[200]), {"shot": self.shot.pk})
        self.assertEqual([m.rank for m in self.shot.matches.all()], [1, 2])

    def test_cannot_add_to_someone_elses_shot(self, get_photo):
        stranger = User.objects.create_user("jay", password="test-pass-123")
        theirs = Shot.objects.create(owner=stranger, title="Not yours", image=make_image())
        response = self.client.post(self.add_url, {"shot": theirs.pk}, follow=True)
        self.assertFalse(ShotMatch.objects.exists())
        self.assertContains(response, "Choose one of your shots.")

    def test_add_requires_login(self, get_photo):
        self.client.logout()
        self.assertRedirects(self.client.post(self.add_url, {"shot": self.shot.pk}), f"{reverse('login')}?next={self.add_url}")

    def test_remove(self, get_photo):
        self.client.post(self.add_url, {"shot": self.shot.pk})
        reference = Reference.objects.get()
        remove_url = reverse("reference-remove", args=[self.shot.pk, reference.pk])
        stranger = User.objects.create_user("jay", password="test-pass-123")
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(remove_url).status_code, 404)  # not their shot
        self.client.force_login(self.user)
        response = self.client.post(remove_url, follow=True)
        self.assertContains(response, "Reference removed.")
        self.assertFalse(ShotMatch.objects.exists())
        self.assertTrue(Reference.objects.exists())  # the photo record stays for other shots

    def test_saved_reference_survives_pixabay_outage(self, get_photo):
        self.client.post(self.add_url, {"shot": self.shot.pk})
        get_photo.side_effect = pixabay.PhotoSearchError("down")
        response = self.client.get(self.shot.get_absolute_url())
        self.assertContains(response, 'href="https://pixabay.com/photos/neon-100/"')  # falls back to a link
