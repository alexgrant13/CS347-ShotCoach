"""AI photo analysis with Google's Gemini API (S110).

Sends the user's photo and shot details to a vision-capable Gemini model and
gets back structured JSON: a description of the photo plus a search plan
(several Pixabay queries, descriptive tags, and a category) that ShotCoach uses
to find professional reference photos that look like it. Uses the Interactions
API over plain urllib, so no extra dependency is needed.
Docs: https://aistudio.google.com/docs/structured-output
"""

import base64
import io
import json
import logging
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

API_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
API_REVISION = "2026-05-20"
TIMEOUT_SECONDS = 60
MAX_IMAGE_SIDE = 1024  # smaller uploads are faster and cheaper; plenty for analysis

# Pixabay's category filter values (https://pixabay.com/api/docs/).
PIXABAY_CATEGORIES = [
    "backgrounds", "fashion", "nature", "science", "education", "feelings", "health",
    "people", "religion", "places", "animals", "industry", "computer", "food",
    "sports", "transportation", "travel", "buildings", "business", "music",
]

SYSTEM_INSTRUCTION = (
    "You are a photo researcher for ShotCoach, an app that shows photographers professional "
    "reference photos similar to their own. Study the photo carefully: the main subject, "
    "setting, time of day, light source and quality, weather, mood, color palette, "
    "composition, and camera viewpoint. Then plan searches on Pixabay, a stock photo site "
    "whose search matches photos whose tags contain ALL the query words, so every query "
    "must be short (2 to 4 words) and use common stock-photo vocabulary."
)

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "description": {
            "type": "string",
            "description": "One or two sentences on the photo's subject, setting, light, and style.",
        },
        "queries": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Exactly 3 Pixabay queries of 2 to 4 words each, ordered from most specific "
                           "(subject + setting + light, e.g. 'neon street rain night') to broadest "
                           "(e.g. 'city night'). Each must still describe this photo.",
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "8 to 12 single lowercase words a stock site would tag this photo with: "
                           "subject, setting, time of day, light, weather, mood, colors, style.",
        },
        "category": {
            "type": "string",
            "enum": PIXABAY_CATEGORIES,
            "description": "The one Pixabay category that best fits the photo.",
        },
    },
    "required": ["description", "queries", "tags", "category"],
}


class CoachError(Exception):
    """Raised when the AI analysis fails. The message is safe to show users."""


def build_prompt(shot):
    """The text that goes alongside the photo."""
    lines = [
        "Analyze this photo and plan searches for professional photos that look like it.",
        f"Title: {shot.title}",
        f"What the photographer was going for: {shot.idea_text or 'not stated'}",
        f"Camera settings: {shot.settings_summary()}",
    ]
    return "\n".join(lines)


def orientation_of(width, height):
    """Pixabay's orientation filter for a photo of this size."""
    if width > height * 1.1:
        return "horizontal"
    if height > width * 1.1:
        return "vertical"
    return ""  # roughly square: don't filter


def prepare_photo(image_field):
    """Shrink the photo and re-save it as JPEG (which also drops EXIF data such as GPS).

    Returns (base64 JPEG, Pixabay orientation).
    """
    with image_field.open("rb") as file:
        image = Image.open(file)
        image = ImageOps.exif_transpose(image).convert("RGB")
    orientation = orientation_of(*image.size)
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return base64.b64encode(buffer.getvalue()).decode("ascii"), orientation


def extract_text(data):
    """Pull the model's text out of an Interactions API response."""
    if data.get("output_text"):
        return data["output_text"]
    parts = []
    for step in data.get("steps", []):
        if step.get("type") == "model_output":
            parts += [item.get("text", "") for item in step.get("content", []) if item.get("type") == "text"]
    return "".join(parts)


def clean_words(values, limit, max_words=None):
    """Lowercase, trim, de-duplicate, and cap a list of strings from the model."""
    cleaned = []
    for value in values:
        text = " ".join(str(value).lower().split())
        if max_words:
            text = " ".join(text.split()[:max_words])
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned[:limit]


def parse_analysis(text):
    """Validate the model's JSON so the search and templates can rely on its shape."""
    try:
        result = json.loads(text)
        queries = clean_words(result["queries"], limit=3, max_words=4)
        tags = clean_words(result.get("tags", []), limit=12, max_words=1)
        category = result.get("category") if result.get("category") in PIXABAY_CATEGORIES else ""
        description = " ".join(str(result.get("description", "")).split())
    except (ValueError, KeyError, TypeError) as error:
        raise CoachError("The AI gave an unreadable answer. Please try again.") from error
    if not queries:
        raise CoachError("The AI didn't suggest any searches. Please try again.")
    return {"description": description, "queries": queries, "tags": tags, "category": category}


def analyze_shot(shot):
    """Ask Gemini to analyze this shot.

    Returns {"description", "queries", "tags", "category", "orientation", "model"}.
    """
    api_key = settings.GEMINI_API_KEY
    if not api_key:
        logger.error("Analysis skipped: GEMINI_API_KEY is not set")
        raise CoachError("AI analysis isn't set up yet. Please try again later.")

    try:
        photo, orientation = prepare_photo(shot.image)
    except (OSError, ValueError) as error:
        logger.error("Analyzing shot %s: could not read photo: %s", shot.pk, error)
        raise CoachError("We couldn't read this photo. Try uploading it again.") from error

    body = {
        "system_instruction": SYSTEM_INSTRUCTION,
        "input": [
            {"type": "text", "text": build_prompt(shot)},
            {"type": "image", "data": photo, "mime_type": "image/jpeg"},
        ],
        "response_format": {"type": "text", "mime_type": "application/json", "schema": RESPONSE_SCHEMA},
    }
    models = [settings.GEMINI_MODEL]
    if settings.GEMINI_FALLBACK_MODEL and settings.GEMINI_FALLBACK_MODEL != settings.GEMINI_MODEL:
        models.append(settings.GEMINI_FALLBACK_MODEL)

    for attempt, model in enumerate(models, start=1):
        try:
            data = call_gemini(api_key, {**body, "model": model}, shot.pk, model)
            break
        except BusyError as error:
            if attempt == len(models):
                raise CoachError("The AI is busy right now. Please wait a minute and try again.") from error
            logger.warning("Analyzing shot %s: %s busy, retrying with %s", shot.pk, model, models[attempt])

    result = parse_analysis(extract_text(data))
    result["orientation"] = orientation
    result["model"] = data.get("model") or model
    return result


class BusyError(Exception):
    """The model is overloaded (503) or rate-limited (429); another model may work."""


def call_gemini(api_key, body, shot_pk, model):
    """POST one request to the Interactions API and return the parsed JSON response."""
    request = Request(
        API_URL,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "x-goog-api-key": api_key,  # in a header, so it never appears in URLs or logs
            "Content-Type": "application/json",
            "Api-Revision": API_REVISION,
            "User-Agent": "ShotCoach/1.0",
        },
    )

    start = time.monotonic()
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = json.load(response)
    except HTTPError as error:
        logger.error("Analyzing shot %s with %s failed: HTTP %s", shot_pk, model, error.code)
        if error.code in (429, 503):
            raise BusyError(model) from error
        raise CoachError("AI analysis is unavailable right now. Please try again later.") from error
    except (URLError, TimeoutError, ValueError) as error:
        logger.error("Analyzing shot %s with %s failed: %s", shot_pk, model, type(error).__name__)
        raise CoachError("AI analysis is unavailable right now. Please try again later.") from error

    elapsed_ms = (time.monotonic() - start) * 1000
    tokens = data.get("usage", {}).get("total_tokens", "?")
    logger.info("Analyzed shot %s with %s in %.0f ms (%s tokens)", shot_pk, model, elapsed_ms, tokens)
    return data
