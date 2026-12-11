"""Small client for the Pixabay photo search API (https://pixabay.com/api/docs/).

Uses only the standard library (urllib), so no extra dependency is needed.
Pixabay's rules: show users the images come from Pixabay, cache requests for
24 hours, and use the returned image URLs only to display search results.
"""

import hashlib
import json
import logging
import math
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

SEARCH_URL = "https://pixabay.com/api/"
PER_PAGE = 15
TIMEOUT_SECONDS = 8
CACHE_SECONDS = 24 * 60 * 60  # Pixabay requires caching results for 24 hours


class PhotoSearchError(Exception):
    """Raised when Pixabay can't be reached or returns an error. The message is safe to show users."""


def fetch(params, label):
    """Call the Pixabay API with `params` (the key is added here) and return the JSON.

    `label` describes the request in logs. Pixabay puts the key in the URL, so the URL
    itself is never logged or displayed.
    """
    api_key = settings.PIXABAY_API_KEY
    if not api_key:
        logger.error("Pixabay %s skipped: PIXABAY_API_KEY is not set", label)
        raise PhotoSearchError("Photo search isn't set up yet. Please try again later.")

    request = Request(f"{SEARCH_URL}?{urlencode({'key': api_key, **params})}", headers={"User-Agent": "ShotCoach/1.0"})
    start = time.monotonic()
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = json.load(response)
    except HTTPError as error:
        logger.error("Pixabay %s failed: HTTP %s", label, error.code)
        if error.code == 429:
            raise PhotoSearchError("Too many searches right now. Please wait a minute.") from error
        if error.code == 400 and "id" in params:
            return {"hits": [], "totalHits": 0}  # Pixabay's answer to an unknown or out-of-range photo ID
        if error.code == 400 and params.get("page", 1) > 1:
            raise PhotoSearchError("There are no more results for this search.") from error
        raise PhotoSearchError("Photo search is unavailable right now. Please try again.") from error
    except (URLError, TimeoutError, ValueError) as error:
        logger.error("Pixabay %s failed: %s", label, type(error).__name__)
        raise PhotoSearchError("Photo search is unavailable right now. Please try again.") from error

    elapsed_ms = (time.monotonic() - start) * 1000
    # totalHits is how many results the API will actually page through (at most 500).
    logger.info("Pixabay %s: %s results in %.0f ms", label, data.get("totalHits", 0), elapsed_ms)
    return data


def search_photos(query, page=1, per_page=PER_PAGE, category="", orientation=""):
    """Search Pixabay for photos and return a dict with simplified photos and paging info.

    Optional filters: `category` (e.g. "places") and `orientation` ("horizontal"/"vertical").
    """
    # Hash the query so spaces/symbols are safe in a cache key.
    query_hash = hashlib.sha256(query.lower().encode()).hexdigest()[:32]
    cache_key = f"pixabay:{query_hash}:{page}:{per_page}:{category}:{orientation}"
    cached = cache.get(cache_key)
    if cached is not None:
        logger.info("Pixabay search q=%r page=%s served from cache", query, page)
        return cached

    params = {"q": query, "image_type": "photo", "safesearch": "true", "page": page, "per_page": per_page}
    if category:
        params["category"] = category
    if orientation:
        params["orientation"] = orientation
    data = fetch(params, f"search q={query!r} page={page}")

    total = data.get("totalHits", 0)
    num_pages = max(1, math.ceil(total / per_page))
    result = {
        "photos": [simplify_photo(hit) for hit in data.get("hits", [])],
        "total_results": total,
        "page": page,
        "num_pages": num_pages,
        "has_previous": page > 1,
        "has_next": page < num_pages,
    }
    cache.set(cache_key, result, CACHE_SECONDS)
    return result


def get_photo(photo_id):
    """One Pixabay photo by its ID (cached 24 hours), or None if Pixabay doesn't have it.

    Raises PhotoSearchError if Pixabay can't be reached.

    Includes "large_url", a bigger (up to 1280px) image for the reference page.
    """
    cache_key = f"pixabay:photo:{photo_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    data = fetch({"id": photo_id}, f"photo id={photo_id}")
    hits = data.get("hits", [])
    if not hits:
        return None
    photo = {**simplify_photo(hits[0]), "large_url": hits[0].get("largeImageURL") or hits[0].get("webformatURL", "")}
    cache.set(cache_key, photo, CACHE_SECONDS)
    return photo


def simplify_photo(hit):
    """Keep only the fields ShotCoach uses (matches the Reference model's fields)."""
    user = hit.get("user", "")
    user_id = hit.get("user_id")
    # Pixabay tags are long and repetitive ("japan, japan, street, ..."). Keep the
    # first 3 unique ones so the alt text stays short (WAVE flags alt over ~100 chars).
    unique_tags = list(dict.fromkeys(t.strip() for t in hit.get("tags", "").split(",") if t.strip()))
    tags = ", ".join(unique_tags[:3])
    return {
        "tags": [t.lower() for t in unique_tags],
        "source_id": hit["id"],
        "image_url": hit.get("webformatURL", ""),
        "page_url": hit.get("pageURL", ""),
        "photographer": user,
        "photographer_url": f"https://pixabay.com/users/{user}-{user_id}/" if user and user_id else "",
        "alt_text": f"{tags.capitalize()} (photo by {user})" if tags else f"Photo by {user}",
    }


def matching_tags(tags, photo):
    """The AI tags (single words) that appear in a Pixabay photo's own tags, sorted."""
    photo_words = {word for tag in photo["tags"] for word in tag.split()}
    return sorted(set(tags) & photo_words)


def find_references(analysis, count=6, candidates_per_query=20):
    """Reference photos that look like the user's photo, from the AI's search plan.

    1. Run each AI query (most specific first) with the AI's category and the photo's
       orientation. If filters leave a query with no results, retry it unfiltered.
    2. Score every candidate:
         - 2 points per AI tag found in the photo's own Pixabay tags (visual similarity)
         - 3/2/1 points for being found by the 1st/2nd/3rd (most to least specific) query
         - 1 more point for each extra query that also found it
    3. Return the top `count`, at most one per photographer (photographers often upload
       near-identical series), each with "matched_tags" explaining why it was picked.
    """
    tags = set(analysis.get("tags", []))
    queries = analysis.get("queries", [])
    scored = {}  # source_id -> photo with a running score
    for position, query in enumerate(queries):
        photos = search_photos(query, per_page=candidates_per_query,
                               category=analysis.get("category", ""), orientation=analysis.get("orientation", ""))["photos"]
        if not photos and (analysis.get("category") or analysis.get("orientation")):
            photos = search_photos(query, per_page=candidates_per_query)["photos"]
        for photo in photos:
            if photo["source_id"] in scored:
                scored[photo["source_id"]]["score"] += 1
                continue
            matched = matching_tags(tags, photo)
            scored[photo["source_id"]] = {
                **photo,
                "matched_tags": matched,
                "score": 2 * len(matched) + (len(queries) - position),
            }
    ranked = sorted(scored.values(), key=lambda photo: photo["score"], reverse=True)  # stable: ties keep search order
    references, photographers = [], set()
    for photo in ranked:
        if photo["photographer"] and photo["photographer"] in photographers:
            continue
        photographers.add(photo["photographer"])
        references.append(photo)
        if len(references) == count:
            break
    return references
