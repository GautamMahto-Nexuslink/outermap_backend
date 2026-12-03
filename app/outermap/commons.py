"""commons."""

import asyncio
import re
from typing import Any, Optional
import httpx
from .config import COMMONS_API, _HEADERS, _SKIP_IMAGE_WORDS
from .runtime import _cache_upstream, _slot
from .osm import _TRAIL_SUFFIXES


# ── Wikimedia Commons images ──────────────────────────────────────────────────

def _is_photo_title(title: str) -> bool:
    lower = title.lower()
    return (
        any(lower.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp"))
        and not any(w in lower for w in _SKIP_IMAGE_WORDS)
    )


# Commons reports overload as HTTP 200 with one of these error codes.
_COMMONS_BUSY_ERRORS = {"cirrussearch-too-busy-error", "ratelimited", "maxlag"}


async def _commons_get(client: httpx.AsyncClient, params: dict) -> httpx.Response:
    """GET the Commons API, retrying with backoff while it is overloaded.

    Without the retry a busy search looks like "no photos found".
    """
    for attempt in range(4):
        if attempt:
            await asyncio.sleep(1.5 * attempt)
        async with _slot("commons"):
            resp = await client.get(COMMONS_API, params={**params, "format": "json"}, headers=_HEADERS)
        if resp.status_code in (429, 503):
            continue
        try:
            busy = resp.json().get("error", {}).get("code") in _COMMONS_BUSY_ERRORS
        except ValueError:
            busy = False
        if not busy:
            return resp
    return resp


def _image_url(ii: dict) -> Optional[str]:
    # Commons appends ?utm_source=… tracking parameters to thumb URLs; drop them.
    url = ii.get("thumburl") or ii.get("url")
    return url.split("?utm_", 1)[0] if url else None


# Community ratings on Commons, best first; files in none of these are ranked
# by whether Wikipedia articles use them, then left in search order.
_COMMONS_RATED = {
    "Category:Featured pictures on Wikimedia Commons": 0,
    "Category:Quality images": 1,
    "Category:Valued images sorted by promotion date": 1,
}
_COMMONS_USED_ON_WIKIPEDIA = 2
_COMMONS_UNRATED = 3
# "Split Rock Lighthouse State Park" → "Split Rock Lighthouse": rated photos
# are often described by the landmark, not the park's full name.
_PARK_SUFFIX = re.compile(
    r"\s+(state|national|provincial|regional|county|city|municipal)?\s*"
    r"(park|forest|recreation area|reserve|preserve|wilderness)s?$", re.IGNORECASE)
# Search syntax for "in any rated category".
_COMMONS_RATED_SEARCH = "incategory:" + "|".join(
    c.removeprefix("Category:").replace(" ", "_") for c in _COMMONS_RATED)


def _commons_tier(page: dict) -> int:
    tiers = [_COMMONS_RATED[c["title"]] for c in page.get("categories", []) if c["title"] in _COMMONS_RATED]
    if tiers:
        return min(tiers)
    if any(u.get("wiki", "").endswith("wikipedia.org") for u in page.get("globalusage", [])):
        return _COMMONS_USED_ON_WIKIPEDIA
    return _COMMONS_UNRATED


@_cache_upstream
async def _resolve_commons_ranked(
    client: httpx.AsyncClient, titles: list[str]
) -> dict[str, tuple[str, int]]:
    """Batch-resolve up to 50 Commons titles to {title: (thumb URL, rating tier)}.

    Retries up to 3 times with backoff on rate-limit or transient errors — the
    preceding per-trail search burst can temporarily exhaust the Commons rate
    limit and cause the first attempt to return an empty body.
    """
    params = {
        "action": "query",
        "titles": "|".join(titles[:50]),
        "prop": "imageinfo|categories|globalusage",
        "iiprop": "url",
        "iiurlwidth": 1200,
        "clcategories": "|".join(_COMMONS_RATED),
        "cllimit": "max",
        "gunamespace": 0,
        "gulimit": "max",
    }
    for attempt in range(3):
        try:
            if attempt:
                await asyncio.sleep(1.5 * attempt)
            resp = await _commons_get(client, params)
            if resp.status_code == 429:
                continue
            resp.raise_for_status()
            data = resp.json().get("query", {})
            norm: dict[str, str] = {n["from"]: n["to"] for n in data.get("normalized", [])}
            pages = data.get("pages", {})
            result: dict[str, tuple[str, int]] = {}
            for page in pages.values():
                page_title = page.get("title", "")
                for ii in page.get("imageinfo", []):
                    url = _image_url(ii)
                    if url and page_title:
                        result[page_title] = (url, _commons_tier(page))
            for orig, canonical in norm.items():
                if canonical in result and orig not in result:
                    result[orig] = result[canonical]
            return result
        except Exception:
            continue
    return {}


def _rank_images(web_urls: list[str], commons: list[tuple[str, int]], total: int) -> list[str]:
    """Featured/Quality/Valued Commons photos, then Bing in its own order, then
    the other Commons photos (used on Wikipedia first) to fill up to `total`.

    Being used on Wikipedia marks a photo as documentary, not as attractive,
    so only community-rated photos go ahead of Bing. `commons` is in search
    order; sorting is stable, so it breaks ties.
    """
    commons = sorted(commons, key=lambda c: c[1])
    rated = [url for url, tier in commons if tier < _COMMONS_USED_ON_WIKIPEDIA]
    rest = [url for url, tier in commons if tier >= _COMMONS_USED_ON_WIKIPEDIA]
    return list(dict.fromkeys(rated + web_urls + rest))[:total]


@_cache_upstream
async def _commons_text_titles(client: httpx.AsyncClient, query: str, limit: int) -> list[str]:
    try:
        resp = await _commons_get(client, {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srnamespace": 6,
            "srlimit": limit,
        })
        resp.raise_for_status()
        return [
            r["title"]
            for r in resp.json().get("query", {}).get("search", [])
            if _is_photo_title(r["title"])
        ]
    except Exception:
        return []


async def _commons_geo_titles(
    client: httpx.AsyncClient, lat: float, lng: float, radius: int, limit: int
) -> list[str]:
    try:
        resp = await _commons_get(client, {
            "action": "query",
            "list": "geosearch",
            "gscoord": f"{lat}|{lng}",
            "gsradius": radius,
            "gslimit": limit,
            "gsnamespace": 6,
        })
        resp.raise_for_status()
        return [
            r["title"]
            for r in resp.json().get("query", {}).get("geosearch", [])
            if _is_photo_title(r["title"])
        ]
    except Exception:
        return []


async def _fetch_commons_titles(
    client: httpx.AsyncClient,
    query: str,
    limit: int,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    text_first: bool = False,
) -> list[str]:
    """Commons file titles for a place, in search order.

    text_first=True  → topic-specific text search first, geosearch as fallback
    text_first=False → geosearch near lat/lng first, text search as fallback
    """
    async def _text_search() -> list[str]:
        # Quoted: an unquoted search matches the words anywhere and returns
        # scanned documents that merely mention the place.
        return await _commons_text_titles(client, f'"{query}" filetype:bitmap', limit)

    async def _geo_search() -> list[str]:
        if lat is None or lng is None:
            return []
        return await _commons_geo_titles(client, lat, lng, 3000, limit)

    first, second = (_text_search, _geo_search) if text_first else (_geo_search, _text_search)
    return await first() or await second()


@_cache_upstream
async def _fetch_trail_image_titles(
    client: httpx.AsyncClient,
    trail_names: list[str],
    location_name: str,
    max_count: int = 5,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> list[str]:
    """Return Commons file titles specific to a named trail.

    For each name (input name, then the matched OSM name):
      1. intitle: search — file title contains the trail name → most specific
      2. Quoted phrase search — trail name appears anywhere in metadata → broader
    Only when the caller supplied the trail's own coordinates does it fall back
    to a tight (300 m) geosearch; park-centre geosearch would return the same
    park-wide photos for every trail.
    """
    for trail_name in trail_names:
        stripped = _TRAIL_SUFFIXES.sub("", trail_name).strip() or trail_name
        titles = await _commons_text_titles(
            client, f'intitle:"{stripped}" {location_name} filetype:bitmap', max_count * 2)
        if not titles:
            titles = await _commons_text_titles(
                client, f'"{stripped}" "{location_name}" filetype:bitmap', max_count * 2)
        if titles:
            return titles[:max_count]
    if lat is not None and lng is not None:
        return (await _commons_geo_titles(client, lat, lng, 300, max_count * 2))[:max_count]
    return []
