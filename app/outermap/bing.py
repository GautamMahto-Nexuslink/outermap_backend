"""bing."""

import asyncio
import html
import json
import re
import urllib.parse
from typing import Any, Optional
import httpx
from .config import BING_IMAGES, _BING_CACHED_COPY, _BING_CACHED_COPY_MAX, _BROWSER_HEADERS, _SKIP_IMAGE_WORDS
from .runtime import _cache_upstream, _slot, _unwrap
from .osm import _TRAIL_SUFFIXES
from .commons import _COMMONS_RATED_SEARCH, _PARK_SUFFIX, _commons_text_titles, _fetch_commons_titles, _fetch_trail_image_titles, _rank_images, _resolve_commons_ranked
from .wiki import _tokens


# ── Bing images ───────────────────────────────────────────────────────────────

# Each result's metadata (`m`) is followed in the same tag by its link, which
# carries the full image's height and width.
_BING_RESULT = re.compile(r'\bm="([^"]+)"[^>]*?exph=(\d+)&amp;expw=(\d+)')
# Map renders hide "map" inside longer words: static-map, trailstaticmap, sitemap.
_MAP_IN_URL = re.compile(r"map(?!le)")
# Stock sites serve watermarked previews.
_STOCK_IMAGE_HOST = re.compile(
    r"(^|\.)(alamy|shutterstock|istockphoto|gettyimages|dreamstime|depositphotos|123rf)\.|stock\.adobe\.com")
# Size query parameters: the same photo is often listed once per size.
_SIZE_PARAMS = {"w", "h", "width", "height", "s", "size", "resize", "fit", "crop", "quality", "q"}
# Words too common in park names to tie a photo to one park.
# Trail-name words too common to identify a trail on their own. A page naming
# only the state is accepted (see _web_image_keep) solely for trails whose name
# has at least two words outside this set — "Meander" alone matched Rochester
# cycling pages 400 miles from Lake Bronson.
_GENERIC_TRAIL_WORDS = {
    "trail", "trails", "loop", "loops", "path", "paths", "route", "way", "walk",
    "track", "hike", "hiking", "club", "nature", "interpretive", "scenic", "self",
    "guided", "north", "south", "east", "west", "upper", "lower", "old", "new",
    "main", "big", "little", "long", "short", "grand", "ridge", "hill", "woods",
    "lake", "river", "creek", "falls", "point", "view", "overlook", "connector",
}
_GENERIC_PLACE_WORDS = {
    "state", "national", "provincial", "regional", "county", "city", "park", "parks",
    "forest", "recreation", "area", "reserve", "preserve", "wilderness", "lake", "river",
    "the", "of", "and",
}


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or ""


def _image_key(url: str) -> str:
    """`url` without size parameters, to spot one photo listed at several sizes."""
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if k.lower() not in _SIZE_PARAMS]
    return f"{parts.hostname}{parts.path}?{urllib.parse.urlencode(query)}"


def _web_image_keep(
    result: dict, must_mention: Optional[str], place: Optional[str], region: Optional[str] = None
) -> bool:
    url = result.get("image") or ""
    width, height = result.get("width") or 0, result.get("height") or 0
    # Whole-URL words, so map renders like ".../static-map/..." and ".../maps/123/share_image" are caught.
    url_words = {w.rstrip("s") for w in re.findall(r"[a-z]+", url.lower())}
    if not url.startswith("https://") or url_words & _SKIP_IMAGE_WORDS or _MAP_IN_URL.search(url.lower()):
        return False
    if any(_STOCK_IMAGE_HOST.search(_host(u)) for u in (url, result.get("page", ""))):
        return False
    # Thumbnails and page banners make poor gallery photos.
    if width < 400 or height < 250 or width > 3 * height:
        return False
    words = _tokens(f"{result.get('title', '')} {result.get('page', '')}")
    # Results for one trail otherwise fill up with park-wide photos.
    if must_mention and not _tokens(must_mention) <= words:
        return False
    # …and with same-named trails in other parks. Trail sites often name only
    # the state ("Day Hill Loop, Minnesota"), so the park's region counts too.
    # Two words, since one alone is often common ("rock" in "Roaring Rock Park").
    if place and (distinctive := _tokens(place) - _GENERIC_PLACE_WORDS) \
            and len(distinctive & words) < min(2, len(distinctive)):
        # A state is far too big a net for a generically-named trail: matching
        # on "Meander" + "Minnesota" returned Rochester bike-trail photos for a
        # Lake Bronson horse trail. Only let the region stand in for the park
        # when the trail's own name is distinctive enough to be unambiguous.
        trail_words = _tokens(must_mention or "") - _GENERIC_TRAIL_WORDS - _GENERIC_PLACE_WORDS
        if not (region and _tokens(region) <= words and len(trail_words) >= 2):
            return False
    return True


async def _web_image_results(client: httpx.AsyncClient, query: str) -> list[dict]:
    """Bing image search results as {image, page, title, width, height}.

    Uses the HTML fragment Bing's own image grid loads; it needs no API key.
    """
    async with _slot("web_image"):
        for attempt in range(2):
            try:
                if attempt:
                    await asyncio.sleep(1.5)
                resp = await client.get(BING_IMAGES, params={
                    "q": query, "first": 0, "count": 35, "mmasync": 1,
                }, headers=_BROWSER_HEADERS)
                if resp.status_code != 200:
                    continue
                results = []
                for meta, height, width in _BING_RESULT.findall(resp.text):
                    try:
                        d = json.loads(html.unescape(meta))
                    except ValueError:
                        continue
                    if d.get("murl"):
                        results.append({
                            "image": d["murl"], "page": d.get("purl", ""), "title": d.get("t", ""),
                            "width": int(width), "height": int(height),
                        })
                        if d.get("turl"):
                            _BING_CACHED_COPY[d["murl"]] = d["turl"]
                # Oldest entries first: dicts keep insertion order.
                for stale in list(_BING_CACHED_COPY)[:max(0, len(_BING_CACHED_COPY) - _BING_CACHED_COPY_MAX)]:
                    del _BING_CACHED_COPY[stale]
                return results
            except Exception:
                continue
    return []


@_cache_upstream
async def _fetch_web_images(
    client: httpx.AsyncClient,
    query: str,
    max_count: int = 5,
    must_mention: Optional[str] = None,
    place: Optional[str] = None,
    region: Optional[str] = None,
) -> list[str]:
    """Direct image URLs from Bing image search, in Bing's order, one per photo.

    must_mention → keep only results whose page title or URL contains every word of it.
    place        → …and two distinctive words of this park name (its only one if just one),
                   or every word of `region` (the park's state).
    """
    results = [r for r in await _web_image_results(client, query) if _web_image_keep(r, must_mention, place, region)]
    unique = {_image_key(r["image"]): r["image"] for r in reversed(results)}  # first listing wins
    return list(dict.fromkeys(u for r in results if (u := unique[_image_key(r["image"])])))[:max_count]


@_cache_upstream
async def _fetch_map_images(
    client: httpx.AsyncClient, location_name: str, lat: float, lng: float, max_count: int = 8
) -> list[str]:
    """Location photos from Bing and Wikimedia Commons, ranked by `_rank_images`.

    Rated Commons photos are searched for separately: a plain search rarely
    ranks them high enough to be among the candidates.
    """
    async def _rated() -> list[str]:
        names = [location_name]
        # One word left ("Central", "Superior") is too vague to search on.
        if len((short := _PARK_SUFFIX.sub("", location_name).strip()).split()) >= 2 and short != location_name:
            names.append(short)
        for name in names:
            if titles := await _commons_text_titles(
                    client, f'"{name}" filetype:bitmap {_COMMONS_RATED_SEARCH}', max_count):
                return titles
        return []

    web, rated, titles = await asyncio.gather(
        _fetch_web_images(client, location_name, max_count, must_mention=location_name),
        _rated(),
        _fetch_commons_titles(client, location_name, max_count * 3, lat=lat, lng=lng, text_first=True),
        return_exceptions=True,
    )
    candidates = list(dict.fromkeys(
        _unwrap(rated, [], f"rated Commons search for {location_name!r}")
        + _unwrap(titles, [], f"Commons search for {location_name!r}")))
    ranked = await _resolve_commons_ranked(client, candidates) if candidates else {}
    commons = [ranked[t] for t in candidates if t in ranked]
    return _rank_images(_unwrap(web, [], f"Bing image search for {location_name!r}"), commons, max_count)


@_cache_upstream
async def _fetch_trail_images(
    client: httpx.AsyncClient,
    trail_names: list[str],
    location_name: str,
    max_count: int = 5,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    region: Optional[str] = None,
) -> tuple[list[str], list[str]]:
    """Trail photos as (urls, commons_titles).

    Bing is searched for each name (input name, then the matched OSM name)
    with the park name, then with the state; results must mention the trail. Commons titles are looked up alongside it and
    resolved in the batched Phase 3 call.
    """
    async def _web() -> list[str]:
        # Park-name searches first; the state is a broader second try.
        for where in (location_name, region):
            for trail_name in trail_names if where else []:
                stripped = _TRAIL_SUFFIXES.sub("", trail_name).strip() or trail_name
                urls = await _fetch_web_images(
                    client, f"{trail_name} {where}", max_count, must_mention=stripped, place=location_name,
                    region=region)
                if urls:
                    return urls
        return []

    urls, titles = await asyncio.gather(
        _web(),
        _fetch_trail_image_titles(client, trail_names, location_name, max_count, lat, lng),
        return_exceptions=True,
    )
    return (
        _unwrap(urls, [], f"Bing image search for {trail_names[:1]}"),
        _unwrap(titles, [], f"Commons image search for {trail_names[:1]}"),
    )
