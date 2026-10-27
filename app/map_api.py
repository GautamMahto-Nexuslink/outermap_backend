import os
import asyncio
import re
import urllib.parse
from difflib import SequenceMatcher
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI
from pydantic import BaseModel

load_dotenv()
#Openwhether API Key add yours to get the Data
OPENWEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY", "")

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKI_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary"

DAYS_FULL = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_OSM_DAY = {
    "Mo": "Monday", "Tu": "Tuesday", "We": "Wednesday", "Th": "Thursday",
    "Fr": "Friday", "Sa": "Saturday", "Su": "Sunday",
}
_AMENITY_LABEL: dict[str, str] = {
    "parking": "Parking",
    "toilets": "Restrooms",
    "restaurant": "Restaurant",
    "cafe": "Café",
    "fast_food": "Fast Food",
    "drinking_water": "Drinking Water",
    "shelter": "Shelter",
    "bicycle_rental": "Bike Rental",
    "boat_rental": "Boat Rental",
    "picnic_site": "Picnic Area",
    "picnic_table": "Picnic Area",
    "playground": "Playground",
    "swimming_area": "Swimming Area",
    "camp_site": "Campsite",
    "information": "Info / Visitor Center",
    "first_aid": "First Aid",
    "atm": "ATM",
    "fuel": "Gas Station",
    "telephone": "Telephone",
    "viewpoint": "Viewpoint",
    "fire_station": "Fire Station Nearby",
}
_SAC_SCALE: dict[str, str] = {
    "hiking": "Easy Hiking",
    "mountain_hiking": "Moderate Mountain Hiking",
    "demanding_mountain_hiking": "Demanding Mountain Hiking",
    "alpine_hiking": "Alpine Hiking",
    "demanding_alpine_hiking": "Demanding Alpine Hiking",
    "difficult_alpine_hiking": "Difficult Alpine Hiking",
}
_TRAIL_ACTIVITY: dict[str, str] = {
    "hiking": "Hiking", "foot": "Hiking",
    "running": "Trail Running", "cycling": "Cycling",
    "mtb": "Mountain Biking", "horse": "Horseback Riding",
    "equestrian": "Horseback Riding", "ski": "Skiing",
    "snowshoe": "Snowshoeing", "climbing": "Rock Climbing",
}
_SKIP_IMAGE_WORDS = {
    "icon", "logo", "flag", "coat_of_arms", "seal_of", "shield",
    "emblem", "map", "plan", "diagram", "chart", "graph",
}
_HEADERS = {"User-Agent": "MapTrailsAPI/2.0 (open-source mapping project)"}

app = FastAPI(title="Maps & Trails API", version="2.0.0")


# ── Input / Output models ─────────────────────────────────────────────────────

class TrailInput(BaseModel):
    name: str
    lat: Optional[float] = None
    lng: Optional[float] = None


class MapRequest(BaseModel):
    location_name: str
    latitude: float
    longitude: float
    is_indoors: bool
    trails: list[TrailInput]


class DayHours(BaseModel):
    day: str
    open: Optional[str] = None
    close: Optional[str] = None
    is_closed: bool = False


class SafetyAlert(BaseModel):
    type: str
    message: str
    severity: str  # "low" | "medium" | "high"


class TrailResponse(BaseModel):
    name: str
    status: str
    activity: str
    description: str
    images: list[str]
    safety_alerts: list[SafetyAlert]


class MapResponse(BaseModel):
    location_name: str
    latitude: float
    longitude: float
    is_indoors: bool
    hours: list[DayHours]
    contact_number: Optional[str] = None
    email: Optional[str] = None
    details: Optional[str] = None
    amenities: list[str]
    safety_alerts: list[SafetyAlert]
    images: list[str]
    trails: list[TrailResponse]


# ── Overpass (OpenStreetMap) ──────────────────────────────────────────────────

async def _overpass(client: httpx.AsyncClient, query: str) -> dict:
    # Overpass queries can take up to 40 s; override the default client timeout here.
    resp = await client.post(
        OVERPASS_URL, data={"data": query}, headers=_HEADERS, timeout=60.0
    )
    resp.raise_for_status()
    return resp.json()


async def _fetch_place_tags(
    client: httpx.AsyncClient, name: str, lat: float, lng: float
) -> dict:
    """Return OSM tags for the best-matching named element near lat/lng."""
    safe_name = re.sub(r'["\n\\]', "", name)
    query = f"""
[out:json][timeout:30];
(
  node["name"~"{safe_name}",i](around:3000,{lat},{lng});
  way["name"~"{safe_name}",i](around:3000,{lat},{lng});
  relation["name"~"{safe_name}",i](around:3000,{lat},{lng});
);
out center tags 10;
"""
    data = await _overpass(client, query)
    elements = data.get("elements", [])
    if not elements:
        return {}
    target = name.lower().strip()
    for el in elements:
        if el.get("tags", {}).get("name", "").lower().strip() == target:
            return el.get("tags", {})
    return elements[0].get("tags", {})


async def _fetch_amenity_tags(
    client: httpx.AsyncClient, lat: float, lng: float, radius: int = 800
) -> list[dict]:
    """Return OSM tags for amenity/leisure/tourism nodes near lat/lng."""
    query = f"""
[out:json][timeout:25];
(
  node["amenity"](around:{radius},{lat},{lng});
  node["leisure"~"playground|swimming_area|picnic_table|picnic_site|viewpoint"](around:{radius},{lat},{lng});
  node["tourism"~"camp_site|information|viewpoint"](around:{radius},{lat},{lng});
);
out tags 60;
"""
    data = await _overpass(client, query)
    return [el.get("tags", {}) for el in data.get("elements", [])]


async def _noop() -> None:
    return None


_TRAIL_SUFFIXES = re.compile(
    r"\s+(Trail|Loop|Path|Route|Way|Walk|Track|Hike)s?$", re.IGNORECASE
)


async def _fetch_all_trails_near(
    client: httpx.AsyncClient, lat: float, lng: float, radius: int = 10000
) -> list[dict]:
    """Return all named OSM trail/path elements near lat/lng (no result cap)."""
    query = f"""
[out:json][timeout:40];
(
  way["highway"]["name"](around:{radius},{lat},{lng});
  relation["route"]["name"](around:{radius},{lat},{lng});
);
out center tags;
"""
    data = await _overpass(client, query)
    return data.get("elements", [])


def _fuzzy_match_trail(name: str, elements: list[dict], threshold: float = 0.55) -> Optional[dict]:
    """Return the best-matching element's tags using name similarity, or None."""
    target = name.lower().strip()
    target_base = _TRAIL_SUFFIXES.sub("", target).strip()

    best_score = 0.0
    best_tags: Optional[dict] = None

    for el in elements:
        el_name = el.get("tags", {}).get("name", "").lower().strip()
        el_base = _TRAIL_SUFFIXES.sub("", el_name).strip()

        score = max(
            SequenceMatcher(None, target, el_name).ratio(),
            SequenceMatcher(None, target_base, el_base).ratio(),
            1.0 if target_base and target_base in el_name else 0.0,
            1.0 if el_base and el_base in target else 0.0,
        )
        if score > best_score:
            best_score = score
            best_tags = el.get("tags", {})

    return best_tags if best_score >= threshold else None


# ── OSM parsing helpers ───────────────────────────────────────────────────────

def _parse_osm_hours(oh: str) -> list[DayHours]:
    oh = oh.strip()
    if oh == "24/7":
        return [DayHours(day=d, open="00:00", close="24:00") for d in DAYS_FULL]

    result: dict[str, DayHours] = {d: DayHours(day=d, is_closed=True) for d in DAYS_FULL}
    for rule in oh.split(";"):
        rule = rule.strip()
        if not rule or re.match(r'^[A-Z][a-z]{2}', rule):
            continue
        m = re.match(r'^([A-Za-z,\- ]+)\s+(.+)$', rule)
        if not m:
            continue
        day_spec, time_spec = m.group(1).strip(), m.group(2).strip()
        days = _resolve_osm_days(day_spec)
        if not days:
            continue
        if time_spec.lower() in ("off", "closed"):
            for d in days:
                result[d] = DayHours(day=d, is_closed=True)
        else:
            tm = re.match(r'(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})', time_spec)
            if tm:
                for d in days:
                    result[d] = DayHours(day=d, open=tm.group(1), close=tm.group(2))
    return [result[d] for d in DAYS_FULL]


def _resolve_osm_days(spec: str) -> list[str]:
    osm_order = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
    days: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            start, end = [p.strip() for p in part.split("-", 1)]
            if start in osm_order and end in osm_order:
                for code in osm_order[osm_order.index(start): osm_order.index(end) + 1]:
                    if code in _OSM_DAY:
                        days.append(_OSM_DAY[code])
        elif part in _OSM_DAY:
            days.append(_OSM_DAY[part])
    return days


def _extract_phone(tags: dict) -> Optional[str]:
    return tags.get("phone") or tags.get("contact:phone")


def _extract_email(tags: dict) -> Optional[str]:
    return tags.get("email") or tags.get("contact:email")


def _build_amenities(amenity_list: list[dict], place_tags: dict) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for tags in amenity_list:
        for key in ("amenity", "leisure", "tourism"):
            label = _AMENITY_LABEL.get(tags.get(key, ""))
            if label and label not in seen:
                seen.add(label)
                result.append(label)
    if place_tags.get("wheelchair") in ("yes", "designated"):
        result.append("Wheelchair Accessible")
    return result


def _build_trail_description(tags: dict) -> str:
    if desc := tags.get("description"):
        return desc
    parts: list[str] = []
    if dist := tags.get("distance") or tags.get("length"):
        parts.append(f"Distance: {dist}")
    if surface := tags.get("surface"):
        parts.append(f"Surface: {surface.replace('_', ' ').title()}")
    if sac := tags.get("sac_scale"):
        parts.append(f"Difficulty: {_SAC_SCALE.get(sac, sac.replace('_', ' ').title())}")
    if elev := tags.get("ele") or tags.get("elevation"):
        parts.append(f"Elevation: {elev} m")
    return ". ".join(parts) + "." if parts else "No description available in OpenStreetMap."


def _infer_trail_activity(tags: dict) -> str:
    for key in ("route", "sport"):
        act = _TRAIL_ACTIVITY.get(tags.get(key, ""))
        if act:
            return act
    name = tags.get("name", "").lower()
    for kw, act in [("bike", "Mountain Biking"), ("cycle", "Cycling"),
                     ("run", "Trail Running"), ("horse", "Horseback Riding"),
                     ("ski", "Skiing"), ("climb", "Rock Climbing")]:
        if kw in name:
            return act
    return "Hiking"


def _infer_trail_status(tags: dict) -> str:
    access = tags.get("access", "yes")
    if access in ("no", "private", "closed"):
        return "Closed"
    if access == "permissive":
        return "Open (Permissive)"
    vis = tags.get("trail_visibility", "")
    if vis in ("bad", "horrible", "no"):
        return "Open (Poor Visibility)"
    return "Open"


# ── Wikimedia Commons images ──────────────────────────────────────────────────

def _is_photo_title(title: str) -> bool:
    lower = title.lower()
    return (
        any(lower.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp"))
        and not any(w in lower for w in _SKIP_IMAGE_WORDS)
    )


async def _resolve_commons_urls(
    client: httpx.AsyncClient, titles: list[str], max_count: int
) -> list[str]:
    """Batch-resolve Wikimedia Commons file titles to thumb URLs."""
    resp = await client.get(
        COMMONS_API,
        params={
            "action": "query",
            "titles": "|".join(titles),
            "prop": "imageinfo",
            "iiprop": "url",
            "iiurlwidth": 1200,
            "format": "json",
        },
        headers=_HEADERS,
    )
    resp.raise_for_status()
    pages = resp.json().get("query", {}).get("pages", {})
    return [
        ii.get("thumburl") or ii.get("url")
        for page in pages.values()
        for ii in page.get("imageinfo", [])
        if ii.get("thumburl") or ii.get("url")
    ][:max_count]


async def _resolve_commons_urls_mapped(
    client: httpx.AsyncClient, titles: list[str]
) -> dict[str, str]:
    """Batch-resolve up to 50 Commons titles to thumb URLs, returned as {title: url}.

    Retries up to 3 times with backoff on rate-limit or transient errors — the
    preceding Phase 2 burst (10 parallel search calls) can temporarily exhaust
    the Commons rate limit and cause the first attempt to return an empty body.
    """
    params = {
        "action": "query",
        "titles": "|".join(titles[:50]),
        "prop": "imageinfo",
        "iiprop": "url",
        "iiurlwidth": 1200,
        "format": "json",
    }
    for attempt in range(3):
        try:
            if attempt:
                await asyncio.sleep(1.5 * attempt)
            resp = await client.get(COMMONS_API, params=params, headers=_HEADERS)
            if resp.status_code == 429:
                continue
            resp.raise_for_status()
            data = resp.json().get("query", {})
            norm: dict[str, str] = {n["from"]: n["to"] for n in data.get("normalized", [])}
            pages = data.get("pages", {})
            result: dict[str, str] = {}
            for page in pages.values():
                page_title = page.get("title", "")
                for ii in page.get("imageinfo", []):
                    url = ii.get("thumburl") or ii.get("url")
                    if url and page_title:
                        result[page_title] = url
            for orig, canonical in norm.items():
                if canonical in result and orig not in result:
                    result[orig] = result[canonical]
            return result
        except Exception:
            continue
    return {}


async def _fetch_location_image_titles(
    client: httpx.AsyncClient, location_name: str, max_count: int = 5
) -> list[str]:
    """Return Commons file titles for a location via plain text search.

    Used as a single shared fallback when trail-specific searches return nothing,
    so all empty-image trails get location images without redundant API calls.
    """
    try:
        resp = await client.get(
            COMMONS_API,
            params={
                "action": "query",
                "list": "search",
                "srsearch": f"{location_name} filetype:bitmap",
                "srnamespace": 6,
                "srlimit": max_count,
                "format": "json",
            },
            headers=_HEADERS,
        )
        resp.raise_for_status()
        return [
            r["title"]
            for r in resp.json().get("query", {}).get("search", [])
            if _is_photo_title(r["title"])
        ]
    except Exception:
        return []


async def _fetch_commons_images(
    client: httpx.AsyncClient,
    query: str,
    max_count: int = 5,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    text_first: bool = False,
) -> list[str]:
    """Fetch images from Wikimedia Commons.

    text_first=True  → topic-specific text search first, geosearch as fallback
                       (best for trails: returns images of the named feature)
    text_first=False → geosearch near lat/lng first, text search as fallback
                       (best for map location: returns nearby landmark photos)
    """
    async def _text_search() -> list[str]:
        resp = await client.get(
            COMMONS_API,
            params={
                "action": "query",
                "list": "search",
                "srsearch": f"{query} filetype:bitmap",
                "srnamespace": 6,
                "srlimit": max_count * 3,
                "format": "json",
            },
            headers=_HEADERS,
        )
        resp.raise_for_status()
        hits = resp.json().get("query", {}).get("search", [])
        titles = [r["title"] for r in hits if _is_photo_title(r["title"])][:max_count]
        if not titles:
            return []
        return await _resolve_commons_urls(client, titles, max_count)

    async def _geo_search() -> list[str]:
        if lat is None or lng is None:
            return []
        resp = await client.get(
            COMMONS_API,
            params={
                "action": "query",
                "list": "geosearch",
                "gscoord": f"{lat}|{lng}",
                "gsradius": 3000,
                "gslimit": max_count * 3,
                "gsnamespace": 6,
                "format": "json",
            },
            headers=_HEADERS,
        )
        resp.raise_for_status()
        geo_hits = resp.json().get("query", {}).get("geosearch", [])
        geo_titles = [r["title"] for r in geo_hits if _is_photo_title(r["title"])][:max_count]
        if not geo_titles:
            return []
        return await _resolve_commons_urls(client, geo_titles, max_count)

    if text_first:
        urls = await _text_search()
        if urls:
            return urls
        return await _geo_search()
    else:
        urls = await _geo_search()
        if urls:
            return urls
        return await _text_search()


# ── Wikipedia images & description ───────────────────────────────────────────

async def _fetch_geo_image_titles(
    client: httpx.AsyncClient,
    lat: float,
    lng: float,
    max_count: int = 10,
) -> list[str]:
    """Return geotagged Commons file titles near lat/lng (run ONCE per request)."""
    try:
        resp = await client.get(
            COMMONS_API,
            params={
                "action": "query",
                "list": "geosearch",
                "gscoord": f"{lat}|{lng}",
                "gsradius": 10000,
                "gslimit": max_count * 2,
                "gsnamespace": 6,
                "format": "json",
            },
            headers=_HEADERS,
        )
        resp.raise_for_status()
        return [
            r["title"]
            for r in resp.json().get("query", {}).get("geosearch", [])
            if _is_photo_title(r["title"])
        ][:max_count]
    except Exception:
        return []


async def _fetch_trail_image_titles(
    client: httpx.AsyncClient,
    trail_name: str,
    location_name: str,
    max_count: int = 5,
) -> list[str]:
    """Return Commons file titles specific to a named trail.

    Two-pass strategy, both without geosearch (geo returns location-wide photos
    that are irrelevant to individual trails):
      1. intitle: search — file title contains the trail name → most specific
      2. Quoted phrase search — trail name appears anywhere in metadata → broader
    Returns [] if neither pass finds anything rather than falling back to
    unrelated location images.
    """
    stripped = _TRAIL_SUFFIXES.sub("", trail_name).strip() or trail_name

    async def _search(query: str) -> list[str]:
        try:
            resp = await client.get(
                COMMONS_API,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srnamespace": 6,
                    "srlimit": max_count * 2,
                    "format": "json",
                },
                headers=_HEADERS,
            )
            resp.raise_for_status()
            return [
                r["title"]
                for r in resp.json().get("query", {}).get("search", [])
                if _is_photo_title(r["title"])
            ][:max_count]
        except Exception:
            return []

    titles = await _search(f'intitle:"{stripped}" {location_name} filetype:bitmap')
    if not titles:
        titles = await _search(f'"{stripped}" "{location_name}" filetype:bitmap')
    return titles


async def _fetch_wikipedia_summary(client: httpx.AsyncClient, name: str) -> Optional[str]:
    """Search for the closest Wikipedia article to `name`, return its summary extract."""
    try:
        resp = await client.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": name,
                "srlimit": 1,
                "format": "json",
            },
            headers=_HEADERS,
        )
        resp.raise_for_status()
        results = resp.json().get("query", {}).get("search", [])
        if not results:
            return None
        title = results[0]["title"]
        encoded = urllib.parse.quote(title.replace(" ", "_"))
        resp = await client.get(f"{WIKI_SUMMARY}/{encoded}", headers=_HEADERS)
        if resp.status_code == 200:
            extract = resp.json().get("extract", "")
            return extract[:500] if extract else None
    except Exception:
        pass
    return None


# ── OpenWeatherMap ────────────────────────────────────────────────────────────

_WEATHER_SEVERITY = {2: "high", 3: "low", 5: "medium", 6: "high", 7: "low"}


def _alerts_from_current(block: dict) -> list[SafetyAlert]:
    alerts: list[SafetyAlert] = []
    for w in block.get("weather", []):
        sev = _WEATHER_SEVERITY.get(w.get("id", 800) // 100)
        if sev:
            alerts.append(SafetyAlert(
                type=w.get("main", "Weather Alert"),
                message=f"Current conditions: {w.get('description', '').capitalize()}. Exercise caution.",
                severity=sev,
            ))
    wind = block.get("wind_speed") or (block.get("wind") or {}).get("speed", 0) or 0
    if wind > 15:
        alerts.append(SafetyAlert(
            type="High Wind",
            message=f"Wind speed {wind:.1f} m/s — take precautions outdoors.",
            severity="high" if wind > 20 else "medium",
        ))
    return alerts


async def _fetch_weather_alerts(
    client: httpx.AsyncClient, lat: float, lng: float
) -> list[SafetyAlert]:
    params = {"lat": lat, "lon": lng, "appid": OPENWEATHER_API_KEY, "units": "metric"}
    try:
        resp = await client.get(
            "https://api.openweathermap.org/data/3.0/onecall",
            params={**params, "exclude": "minutely,hourly,daily"},
        )
        resp.raise_for_status()
        data = resp.json()
        alerts = [
            SafetyAlert(
                type=a.get("event", "Weather Alert"),
                message=a.get("description", "")[:300],
                severity="high" if any(
                    w in a.get("event", "").lower()
                    for w in ("warning", "watch", "emergency")
                ) else "medium",
            )
            for a in data.get("alerts", [])
        ]
        return alerts or _alerts_from_current(data.get("current", {}))
    except httpx.HTTPStatusError:
        resp = await client.get(
            "https://api.openweathermap.org/data/2.5/weather", params=params
        )
        resp.raise_for_status()
        return _alerts_from_current(resp.json())


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/map", response_model=MapResponse)
async def get_map_info(request: MapRequest) -> MapResponse:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:

        # Phase 1 — all map-level fetches in parallel.
        # Geosearch runs here (once) so Phase 2 only needs intitle searches per
        # trail, halving the Commons call burst and avoiding HTTP 429.
        (
            place_tags_res,
            amenity_tags_res,
            weather_res,
            map_images_res,
            wiki_summary_res,
        ) = await asyncio.gather(
            _fetch_place_tags(client, request.location_name, request.latitude, request.longitude),
            _fetch_amenity_tags(client, request.latitude, request.longitude),
            _fetch_weather_alerts(client, request.latitude, request.longitude),
            _fetch_commons_images(client, request.location_name, max_count=5),
            _fetch_wikipedia_summary(client, request.location_name),
            return_exceptions=True,
        )

        place_tags: dict = place_tags_res if isinstance(place_tags_res, dict) else {}
        amenity_list: list[dict] = amenity_tags_res if isinstance(amenity_tags_res, list) else []
        weather_alerts: list[SafetyAlert] = weather_res if isinstance(weather_res, list) else []
        map_images: list[str] = map_images_res if isinstance(map_images_res, list) else []
        wiki_summary: Optional[str] = wiki_summary_res if isinstance(wiki_summary_res, str) else None

        # Phase 2 — per trail: OSM elements + trail-specific intitle image search.
        # (Geosearch was promoted to Phase 1 to avoid 10 simultaneous Commons calls.)
        trail_results = await asyncio.gather(
            *[
                asyncio.gather(
                    _fetch_all_trails_near(
                        client,
                        t.lat or request.latitude,
                        t.lng or request.longitude,
                    ),
                    _fetch_trail_image_titles(
                        client,
                        trail_name=t.name,
                        location_name=request.location_name,
                        max_count=5,
                    ),
                    return_exceptions=True,
                )
                for t in request.trails
            ],
            return_exceptions=True,
        )

        # Phase 3 — fuzzy-match OSM results (pure CPU, no I/O)
        fuzzy_tags: list[Optional[dict]] = []
        for trail_input, result in zip(request.trails, trail_results):
            if isinstance(result, Exception):
                fuzzy_tags.append(None)
            else:
                elements_res, _ = result
                elements = elements_res if isinstance(elements_res, list) else []
                fuzzy_tags.append(_fuzzy_match_trail(trail_input.name, elements))

        # Collect per-trail image titles (trail-specific only; no geo/location fallback).
        all_title_lists: list[list[str]] = []
        for result in trail_results:
            if isinstance(result, Exception):
                all_title_lists.append([])
            else:
                _, titles_res = result
                all_title_lists.append(titles_res if isinstance(titles_res, list) else [])

        unique_titles: list[str] = []
        seen_titles: set[str] = set()
        for titles in all_title_lists:
            for t in titles:
                if t not in seen_titles:
                    seen_titles.add(t)
                    unique_titles.append(t)

        title_url_map: dict[str, str] = {}
        if unique_titles:
            title_url_map = await _resolve_commons_urls_mapped(client, unique_titles[:50])

    # ── Assemble map-level response ────────────────────────────────────────────
    oh_raw = place_tags.get("opening_hours", "")
    hours = _parse_osm_hours(oh_raw) if oh_raw else []
    amenities = _build_amenities(amenity_list, place_tags)
    details = place_tags.get("description") or place_tags.get("note") or wiki_summary
    map_alerts = (
        weather_alerts if not request.is_indoors
        else [a for a in weather_alerts if a.severity == "high"]
    )

    # ── Assemble trail responses ───────────────────────────────────────────────
    _NO_OSM_DESC = "No description available in OpenStreetMap."

    trail_responses: list[TrailResponse] = []
    for i, (trail_input, result) in enumerate(zip(request.trails, trail_results)):
        trail_imgs: list[str] = [
            url
            for t in all_title_lists[i]
            if (url := title_url_map.get(t))
        ][:5]

        trail_tags = fuzzy_tags[i]

        if trail_tags:
            status = _infer_trail_status(trail_tags)
            activity = _infer_trail_activity(trail_tags)
            osm_desc = _build_trail_description(trail_tags)
            if osm_desc == _NO_OSM_DESC or (len(osm_desc) < 60 and wiki_summary):
                # OSM matched but returned no useful facts — fall back to the
                # same lead-sentence format used for unmatched trails so the
                # placeholder string never appears in the output.
                if wiki_summary:
                    description = (
                        f"{trail_input.name} is a trail in {request.location_name}. "
                        f"{wiki_summary}"
                    )
                else:
                    description = f"{trail_input.name} is a trail in {request.location_name}."
            else:
                description = osm_desc
        else:
            if wiki_summary:
                description = (
                    f"{trail_input.name} is a trail in {request.location_name}. "
                    f"{wiki_summary}"
                )
            else:
                description = "Trail details not available."
            status = "Open"
            activity = "Hiking"

        trail_alerts = list(weather_alerts)
        if trail_tags and trail_tags.get("access") in ("no", "private"):
            trail_alerts.append(SafetyAlert(
                type="Access Restriction",
                message="This trail has access restrictions per OpenStreetMap data.",
                severity="high",
            ))

        trail_responses.append(TrailResponse(
            name=trail_input.name,
            status=status,
            activity=activity,
            description=description,
            images=trail_imgs,
            safety_alerts=trail_alerts,
        ))

    return MapResponse(
        location_name=request.location_name,
        latitude=request.latitude,
        longitude=request.longitude,
        is_indoors=request.is_indoors,
        hours=hours,
        contact_number=_extract_phone(place_tags),
        email=_extract_email(place_tags),
        details=details,
        amenities=amenities,
        safety_alerts=map_alerts,
        images=map_images,
        trails=trail_responses,
    )
