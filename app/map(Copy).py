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
        return "Open – Use at Own Risk"
    vis = tags.get("trail_visibility", "")
    if vis in ("bad", "horrible", "no"):
        return "Caution – Poor Trail Visibility"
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

async def _fetch_wikipedia_thumbnail(
    client: httpx.AsyncClient, name: str
) -> Optional[str]:
    """Return the main thumbnail URL from the Wikipedia article that best matches `name`."""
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

    resp = await client.get(
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "query",
            "prop": "pageimages",
            "titles": title,
            "pithumbsize": 1200,
            "piprop": "thumbnail",
            "format": "json",
        },
        headers=_HEADERS,
    )
    resp.raise_for_status()
    pages = resp.json().get("query", {}).get("pages", {})
    for page in pages.values():
        src = page.get("thumbnail", {}).get("source")
        if src:
            return src
    return None


async def _fetch_trail_images(
    client: httpx.AsyncClient,
    trail_name: str,
    location_name: str,
    lat: float,
    lng: float,
    max_count: int = 5,
) -> list[str]:
    """Fetch images for a named trail, prioritising topic relevance over proximity.

    Strategy:
    1. Wikipedia article thumbnail — single most-representative image for the feature.
    2. Commons intitle: search — files whose filename contains the key feature name.
    3. Geosearch near coordinates as last resort.
    """
    stripped = _TRAIL_SUFFIXES.sub("", trail_name).strip() or trail_name
    urls: list[str] = []

    # 1. Wikipedia article thumbnail — most representative image for the feature
    try:
        thumb = await _fetch_wikipedia_thumbnail(client, f"{stripped} {location_name}")
        if thumb:
            urls.append(thumb)
    except Exception:
        pass

    if len(urls) < max_count:
        # 2. Commons intitle: search — filename contains the feature name AND
        #    full-text mentions the location, filtering out same-named places elsewhere
        try:
            resp = await client.get(
                COMMONS_API,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": f'intitle:"{stripped}" {location_name} filetype:bitmap',
                    "srnamespace": 6,
                    "srlimit": (max_count - len(urls)) * 3,
                    "format": "json",
                },
                headers=_HEADERS,
            )
            resp.raise_for_status()
            hits = resp.json().get("query", {}).get("search", [])
            titles = [r["title"] for r in hits if _is_photo_title(r["title"])][:max_count - len(urls)]
            if titles:
                more = await _resolve_commons_urls(client, titles, max_count - len(urls))
                urls.extend(u for u in more if u not in urls)
        except Exception:
            pass

    if len(urls) < max_count:
        # 3. Geosearch fallback — photos taken near the trail coordinates
        try:
            geo = await _fetch_commons_images(
                client, stripped, max_count=max_count - len(urls), lat=lat, lng=lng
            )
            urls.extend(u for u in geo if u not in urls)
        except Exception:
            pass

    return urls[:max_count]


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

        # Phase 1 — all map-level fetches in parallel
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

        # Phase 2 — per trail: fetch all nearby OSM trails (for fuzzy matching)
        # and images concurrently.
        trail_results = await asyncio.gather(
            *[
                asyncio.gather(
                    _fetch_all_trails_near(
                        client,
                        t.lat or request.latitude,
                        t.lng or request.longitude,
                    ),
                    _fetch_trail_images(
                        client,
                        trail_name=t.name,
                        location_name=request.location_name,
                        lat=t.lat or request.latitude,
                        lng=t.lng or request.longitude,
                        max_count=5,
                    ),
                    return_exceptions=True,
                )
                for t in request.trails
            ],
            return_exceptions=True,
        )

        # Phase 3 — Wikipedia fallback for trails that fuzzy-match nothing in OSM.
        # Run the fuzzy match now (pure CPU) so we know which trails need Wikipedia.
        fuzzy_tags: list[Optional[dict]] = []
        for trail_input, result in zip(request.trails, trail_results):
            if isinstance(result, Exception):
                fuzzy_tags.append(None)
            else:
                elements_res, _ = result
                elements = elements_res if isinstance(elements_res, list) else []
                fuzzy_tags.append(_fuzzy_match_trail(trail_input.name, elements))

        def _osm_desc_is_trivial(tags: Optional[dict]) -> bool:
            if tags is None:
                return True
            desc = _build_trail_description(tags)
            return len(desc) < 60 or desc == "No description available in OpenStreetMap."

        wiki_trail_descs = await asyncio.gather(
            *[
                _fetch_wikipedia_summary(
                    client,
                    # Full trail name + location gives the most specific Wikipedia hit
                    f"{t.name} {request.location_name}",
                )
                if _osm_desc_is_trivial(fuzzy_tags[i])
                else _noop()
                for i, t in enumerate(request.trails)
            ],
            return_exceptions=True,
        )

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
    trail_responses: list[TrailResponse] = []
    for i, (trail_input, result) in enumerate(zip(request.trails, trail_results)):
        trail_imgs: list[str] = []
        if not isinstance(result, Exception):
            _, imgs_res = result
            trail_imgs = imgs_res if isinstance(imgs_res, list) else []

        trail_tags = fuzzy_tags[i]

        wiki_desc = wiki_trail_descs[i]
        wiki_text: Optional[str] = wiki_desc if isinstance(wiki_desc, str) and wiki_desc else None

        if trail_tags:
            status = _infer_trail_status(trail_tags)
            activity = _infer_trail_activity(trail_tags)
            osm_desc = _build_trail_description(trail_tags)
            # Prefer Wikipedia when OSM only has a surface tag or no real description
            description = (
                wiki_text if wiki_text and len(osm_desc) < 60 else osm_desc
            )
        else:
            description = (
                wiki_text
                or "Trail details not available in OpenStreetMap or Wikipedia."
            )
            status = "Open – Verify Current Conditions" if wiki_text else "Unknown"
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
