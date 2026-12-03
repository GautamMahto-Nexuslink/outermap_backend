"""wiki."""

import re
import urllib.parse
from difflib import SequenceMatcher
from typing import Any, Optional
import httpx
from .config import WIKI_API, WIKI_SUMMARY, _HEADERS
from .runtime import _cache_upstream


# ── Wikipedia descriptions ────────────────────────────────────────────────────

def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _title_score(name: str, title: str) -> float:
    """How well a Wikipedia/Nominatim title names the same thing as `name`.

    Word containment beats raw string similarity so "Lake Bronson Site" does not
    pass for "Lake Bronson State Park".
    """
    n, t = _tokens(name), _tokens(re.sub(r"\(.*?\)", "", title))
    if not n or not t:
        return 0.0
    if n <= t:
        return 1.0 - 0.05 * len(t - n)
    if t <= n and len(t) >= 2:
        return 0.9 - 0.05 * len(n - t)
    return SequenceMatcher(None, name.lower(), title.lower()).ratio() * 0.9


def _best_title(name: str, titles: list[str], threshold: float) -> Optional[str]:
    scored = [(_title_score(name, t), t) for t in titles]
    best = max(scored, default=(0.0, None))
    return best[1] if best[0] >= threshold else None


def _clip_sentences(text: str, limit: int = 1200) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    idx = cut.rfind(". ")
    return cut[: idx + 1] if idx > 0 else cut


@_cache_upstream
async def _wiki_nearby_titles(client: httpx.AsyncClient, lat: float, lng: float) -> list[str]:
    resp = await client.get(WIKI_API, params={
        "action": "query", "list": "geosearch", "gscoord": f"{lat}|{lng}",
        "gsradius": 10000, "gslimit": 50, "format": "json",
    }, headers=_HEADERS)
    resp.raise_for_status()
    return [r["title"] for r in resp.json().get("query", {}).get("geosearch", [])]


async def _wiki_search_titles(client: httpx.AsyncClient, query: str) -> list[str]:
    resp = await client.get(WIKI_API, params={
        "action": "query", "list": "search", "srsearch": query, "srlimit": 5, "format": "json",
    }, headers=_HEADERS)
    resp.raise_for_status()
    return [r["title"] for r in resp.json().get("query", {}).get("search", [])]


@_cache_upstream
async def _wiki_summary(client: httpx.AsyncClient, title: str, lang: str = "en") -> Optional[str]:
    try:
        encoded = urllib.parse.quote(title.replace(" ", "_"))
        resp = await client.get(f"{WIKI_SUMMARY.format(lang=lang)}/{encoded}", headers=_HEADERS)
        if resp.status_code == 200:
            extract = resp.json().get("extract", "")
            return _clip_sentences(extract) if extract else None
    except Exception:
        pass
    return None


@_cache_upstream
async def _fetch_map_overview(
    client: httpx.AsyncClient, name: str, tags: dict, nearby_titles: list[str]
) -> Optional[str]:
    """Wikipedia summary for the place: the OSM wikipedia tag, else a nearby
    article whose title names the place, else a text search with the same check."""
    wp = tags.get("wikipedia", "")
    if ":" in wp:
        lang, title = wp.split(":", 1)
        if summary := await _wiki_summary(client, title, lang):
            return summary
    title = _best_title(name, nearby_titles, 0.8)
    if not title or title.casefold() != name.casefold():
        # A nearby article can merely resemble the place: geosearch around
        # Yosemite Valley offers "Yosemite Valley, California" — the census
        # area, not the valley — and that scores well enough to win. The
        # article actually about the place matches the name exactly, so when
        # the nearby pick is only approximate, check the search results too.
        try:
            searched = _best_title(name, await _wiki_search_titles(client, name), 0.8)
        except Exception:
            searched = None
        if searched and searched.casefold() == name.casefold():
            title = searched
        title = title or searched
    return await _wiki_summary(client, title) if title else None
