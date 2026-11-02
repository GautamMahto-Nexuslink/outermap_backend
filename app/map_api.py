import os
import asyncio
import calendar
import html
import json
import math
import re
import time
import urllib.parse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI
from pydantic import AliasChoices, BaseModel, Field

load_dotenv()
#Openwhether API Key add yours to get the Data
OPENWEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY", "")

# Overpass mirrors are tried in order; the public servers are frequently at capacity.
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
OSM_API = "https://api.openstreetmap.org/api/0.6"
NOMINATIM_URL = "https://nominatim.openstreetmap.org"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
BING_IMAGES = "https://www.bing.com/images/async"
WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_SUMMARY = "https://{lang}.wikipedia.org/api/rest_v1/page/summary"
ELEVATION_API = "https://api.open-meteo.com/v1/elevation"

DAYS_FULL = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_OSM_DAY = {
    "Mo": "Monday", "Tu": "Tuesday", "We": "Wednesday", "Th": "Thursday",
    "Fr": "Friday", "Sa": "Saturday", "Su": "Sunday",
}
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_AMENITY_LABEL: dict[str, str] = {
    "parking": "Parking",
    "toilets": "Restrooms",
    "restaurant": "Restaurant",
    "cafe": "Café",
    "fast_food": "Fast Food",
    "drinking_water": "Drinking Water",
    "water_point": "Drinking Water",
    "shelter": "Shelter",
    "bicycle_rental": "Bike Rental",
    "boat_rental": "Boat Rental",
    "picnic_site": "Picnic Area",
    "picnic_table": "Picnic Area",
    "bbq": "Grill",
    "firepit": "Fire Pit",
    "playground": "Playground",
    "swimming_area": "Swimming Area",
    "slipway": "Boat Launch",
    "marina": "Marina",
    "fishing": "Fishing",
    "dog_park": "Dog Park",
    "camp_site": "Campsite",
    "caravan_site": "RV Campground",
    "sanitary_dump_station": "RV Dump Station",
    "shower": "Showers",
    "information": "Info / Visitor Center",
    "ranger_station": "Ranger Station",
    "first_aid": "First Aid",
    "atm": "ATM",
    "fuel": "Gas Station",
    "charging_station": "EV Charging",
    "telephone": "Telephone",
    "viewpoint": "Viewpoint",
    "fire_station": "Fire Station Nearby",
}
_AMENITY_FILTERS = [
    '["amenity"]',
    '["leisure"~"^(playground|swimming_area|picnic_table|picnic_site|slipway|fishing|firepit|marina|dog_park)$"]',
    '["tourism"~"^(camp_site|caravan_site|information|viewpoint|picnic_site)$"]',
]
_SAC_DIFFICULTY: dict[str, str] = {
    "hiking": "Easy",
    "mountain_hiking": "Moderate",
    "demanding_mountain_hiking": "Hard",
    "alpine_hiking": "Hard",
    "demanding_alpine_hiking": "Hard",
    "difficult_alpine_hiking": "Hard",
}
_DIFFICULTY_WORDS: dict[str, str] = {
    "novice": "Easy", "easy": "Easy", "beginner": "Easy",
    "intermediate": "Moderate", "moderate": "Moderate", "medium": "Moderate",
    "advanced": "Hard", "expert": "Hard", "hard": "Hard", "difficult": "Hard", "freeride": "Hard",
}
_TRAIL_ACTIVITY: dict[str, str] = {
    "hiking": "Hiking", "foot": "Hiking",
    "running": "Trail Running", "cycling": "Cycling", "bicycle": "Cycling",
    "mtb": "Mountain Biking", "horse": "Horseback Riding",
    "equestrian": "Horseback Riding", "ski": "Skiing", "piste": "Skiing",
    "snowshoe": "Snowshoeing", "climbing": "Rock Climbing",
}
# Moving speed (km/h) and minutes added per 100 m climbed, Naismith-style.
_ACTIVITY_PACE: dict[str, tuple[float, float]] = {
    "Hiking": (4.0, 10.0),
    "Trail Running": (8.0, 5.0),
    "Cycling": (14.0, 5.0),
    "Mountain Biking": (10.0, 6.0),
    "Horseback Riding": (6.0, 6.0),
    "Skiing": (6.0, 8.0),
    "Snowshoeing": (3.0, 12.0),
    "Rock Climbing": (2.0, 15.0),
}
_TRAIL_HIGHWAYS = {"path", "footway", "track", "cycleway", "bridleway", "steps", "pedestrian"}
_ROUGH_SURFACES = {"mud", "sand", "rock", "scree", "stones", "pebblestone", "roots", "gravel;rock"}
# Countries that sign distances in miles.
_MILES_COUNTRIES = {"us", "gb", "lr", "mm"}
_SKIP_IMAGE_WORDS = {
    "icon", "logo", "flag", "coat_of_arms", "seal_of", "shield",
    "emblem", "map", "plan", "diagram", "chart", "graph",
}
# Wikimedia and OSM block User-Agents without contact details (HTTP 403).
_HEADERS = {"User-Agent": os.getenv(
    "HTTP_USER_AGENT",
    "MapTrailsAPI/3.0 (https://github.com/GautamMahto-Nexuslink/outermap_backend)",
)}
# Bing serves its image results only to browser-like clients.
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
}
# Parks whose bounding box is at most this many square degrees are downloaded
# in one OSM API call (~1–4 MB, 2–4 s) instead of querying Overpass, which is
# often congested; trails inside the park then reuse that download.
_OSM_API_MAX_AREA = 0.03

# Overpass allows ~2 concurrent queries per IP and Commons rate-limits bursts;
# gate both so per-trail fan-out doesn't trigger 429s.
_OVERPASS_SLOTS = asyncio.Semaphore(2)
_COMMONS_SLOTS = asyncio.Semaphore(4)
# Bing image search is scraped, not a keyed API; keep its fan-out modest.
_WEB_IMAGE_SLOTS = asyncio.Semaphore(4)
# Bing's own cached copy (~474 px wide, on bing.net) of each result image,
# by original URL; saved instead when the original's site can't be reached.
_BING_CACHED_COPY: dict[str, str] = {}
_BING_CACHED_COPY_MAX = 5000
# Every /map call saves its images here, under their original file names, in
# <park>/images/ and <park>/<trail>/.
IMAGE_DOWNLOAD_DIR = Path(os.getenv("IMAGE_DOWNLOAD_DIR") or Path(__file__).parent / "Downloads")
_IMAGE_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
# Files with these extensions in an image folder are replaced on every call.
_SAVED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
# Commons thumbnails are named "1280px-<original name>".
_THUMB_PREFIX = re.compile(r"^\d+px-")
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_DOWNLOAD_SLOTS = asyncio.Semaphore(6)
_NOMINATIM_LOCK = asyncio.Lock()
_nominatim_last_call = [0.0]

app = FastAPI(title="Maps & Trails API", version="3.0.0")


# ── Input / Output models ─────────────────────────────────────────────────────

class TrailInput(BaseModel):
    name: str
    lat: Optional[float] = Field(None, validation_alias=AliasChoices("lat", "latitude"))
    lng: Optional[float] = Field(None, validation_alias=AliasChoices("lng", "lon", "longitude"))


class MapRequest(BaseModel):
    location_name: str
    latitude: float
    longitude: float
    is_indoors: bool = False
    trails: list[TrailInput] = []


class DayHours(BaseModel):
    day: str
    open: Optional[str] = None
    close: Optional[str] = None
    is_closed: bool = False


class SeasonalClosure(BaseModel):
    start_date: Optional[str] = None  # "YYYY-MM-DD"
    end_date: Optional[str] = None
    published: bool = False


class WeatherWarning(BaseModel):
    date: str               # "YYYY-MM-DDTHH:MM", local to the location
    alert_types: list[str]  # e.g. ["Extreme Heat"], ["Heavy Rain", "High Wind"], ["Other"]
    message: str
    severity: str           # "low" | "medium" | "high"
    published: bool = False


class TipBlock(BaseModel):
    text: str = ""
    published: bool = False


class Permit(BaseModel):
    name: str
    description: str
    required: bool
    source: str


class Media(BaseModel):
    images: list[str]


class MapBasicInfo(BaseModel):
    map_name: str
    current_map_status: str  # "Open" | "Closed"
    open_time: Optional[str] = None  # "HH:MM"
    close_time: Optional[str] = None
    select_days: str  # "All Days" | "Weekdays" | "Weekends" | "Monday, Tuesday, …"
    city_region: Optional[str] = None
    state_province: Optional[str] = None
    country: Optional[str] = None
    contact_mobile: Optional[str] = None
    contact_email: Optional[str] = None
    website: Optional[str] = None
    metric_distance: str  # "Miles" | "Kilometers"
    detailed_overview: Optional[str] = None
    hours: list[DayHours]


class MapSafetyAlerts(BaseModel):
    seasonal_closures: SeasonalClosure
    weather_warnings: list[WeatherWarning]
    safety_tips: TipBlock
    advisory_tips: TipBlock


class MapDetails(BaseModel):
    basic_info: MapBasicInfo
    map_amenities: list[str]
    permits: list[Permit]
    safety_and_alerts: MapSafetyAlerts
    media: Media


class TrailBasicInfo(BaseModel):
    trail_name: str
    trail_status: str  # "Open" | "Closed" | "Under Maintenance"
    associated_map: str
    activity_type: str
    detailed_overview: str
    synonyms: list[str]
    trail_visibility: bool = True


class TrailMetrics(BaseModel):
    distance: Optional[float] = None
    unit: str  # "miles" | "kilometers"
    estimated_duration_min: Optional[int] = None
    elevation_gain_m: Optional[int] = None
    difficulty_level: str  # "Easy" | "Moderate" | "Hard"


class TrailAlert(BaseModel):
    alert_type: str
    note: str
    published: bool = False


class TrailSafetyAlerts(BaseModel):
    seasonal_closures: SeasonalClosure
    weather_warnings: list[WeatherWarning]
    trail_alerts: list[TrailAlert]
    safety_tips: TipBlock


class TrailDetails(BaseModel):
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    osm_match: Optional[str] = None  # OSM name the trail was matched to; None = no match
    basic_info: TrailBasicInfo
    metrics: TrailMetrics
    safety_and_alerts: TrailSafetyAlerts
    media: Media


class MapResponse(BaseModel):
    location_name: str
    latitude: float
    longitude: float
    is_indoors: bool
    map_details: MapDetails
    trails: list[TrailDetails]


# ── Geometry helpers ──────────────────────────────────────────────────────────

def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))


def _line_length_m(line: list[tuple[float, float]]) -> float:
    return sum(_haversine_m(*a, *b) for a, b in zip(line, line[1:]))


def _dist_to_line_m(lat: float, lng: float, line: list[tuple[float, float]]) -> float:
    """Distance from a point to a polyline, using a local flat projection."""
    kx = 111320 * math.cos(math.radians(lat))
    ky = 110540
    pts = [((p[1] - lng) * kx, (p[0] - lat) * ky) for p in line]
    if len(pts) == 1:
        return math.hypot(*pts[0])
    best = math.inf
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dx, dy = bx - ax, by - ay
        seg = dx * dx + dy * dy
        t = 0.0 if seg == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg))
        best = min(best, math.hypot(ax + t * dx, ay + t * dy))
    return best


def _resample(line: list[tuple[float, float]], n: int) -> list[tuple[float, float]]:
    """Return n points spaced evenly along a polyline (endpoints included)."""
    cum = [0.0]
    for a, b in zip(line, line[1:]):
        cum.append(cum[-1] + _haversine_m(*a, *b))
    total = cum[-1]
    if n < 2 or total == 0:
        return [line[0], line[-1]]
    out: list[tuple[float, float]] = []
    j = 0
    for k in range(n):
        target = total * k / (n - 1)
        while j < len(cum) - 2 and cum[j + 1] < target:
            j += 1
        span = cum[j + 1] - cum[j] or 1.0
        t = (target - cum[j]) / span
        (la, lo), (lb, lob) = line[j], line[j + 1]
        out.append((la + (lb - la) * t, lo + (lob - lo) * t))
    return out


def _inside(lat: float, lng: float, lines: list[list[tuple[float, float]]]) -> bool:
    """Ray-casting point-in-polygon over a boundary's segments. Works on the raw
    outer/inner member ways of a multipolygon without assembling rings."""
    inside = False
    for line in lines:
        for (ay, ax), (by, bx) in zip(line, line[1:]):
            if (ay > lat) != (by > lat) and lng < ax + (lat - ay) * (bx - ax) / (by - ay):
                inside = not inside
    return inside


def _element_center(el: dict) -> Optional[tuple[float, float]]:
    if "lat" in el:
        return el["lat"], el["lon"]
    if "center" in el:
        return el["center"]["lat"], el["center"]["lon"]
    pts = [p for line in _element_lines(el) for p in line]
    if not pts:
        return None
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def _pad_bbox(bbox: tuple[float, float, float, float], metres: float) -> tuple[float, float, float, float]:
    s, w, n, e = bbox
    dlat = metres / 111320
    dlng = dlat / max(math.cos(math.radians((s + n) / 2)), 0.01)
    return s - dlat, w - dlng, n + dlat, e + dlng


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    s, w, n, e = bbox
    return (n - s) * (e - w)


def _in_bbox(lat: float, lng: float, bbox: tuple[float, float, float, float]) -> bool:
    s, w, n, e = bbox
    return s <= lat <= n and w <= lng <= e


def _element_lines(el: dict) -> list[list[tuple[float, float]]]:
    """Polylines of a way, or of a relation's way members. Overpass marks points
    clipped by the output bbox as null, so lines are split at those gaps."""
    if el.get("type") == "way":
        geoms = [el.get("geometry")]
    else:
        geoms = [m.get("geometry") for m in el.get("members", []) if m.get("type") == "way"]
    lines: list[list[tuple[float, float]]] = []
    for geom in geoms:
        line: list[tuple[float, float]] = []
        for p in geom or []:
            if p:
                line.append((p["lat"], p["lon"]))
            else:
                if len(line) > 1:
                    lines.append(line)
                line = []
        if len(line) > 1:
            lines.append(line)
    return lines


# ── Overpass / OSM API / Nominatim (OpenStreetMap) ────────────────────────────

async def _overpass(client: httpx.AsyncClient, query: str) -> dict:
    # Overpass queries can take up to 45 s; override the default client timeout here.
    last_exc: Exception = RuntimeError("Overpass unavailable")
    for attempt in range(3):
        url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        if attempt == 2:
            await asyncio.sleep(3)
        try:
            async with _OVERPASS_SLOTS:
                resp = await client.post(url, data={"data": query}, headers=_HEADERS, timeout=60.0)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            last_exc = exc
    raise last_exc


async def _osm_api_map(
    client: httpx.AsyncClient, south: float, west: float, north: float, east: float
) -> list[dict]:
    """Raw OSM API bbox download, reshaped like Overpass `out body geom` output.

    Used only when every Overpass mirror fails. Way members of relations carry
    geometry when the way itself lies inside the bbox.
    """
    resp = await client.get(
        f"{OSM_API}/map.json",
        params={"bbox": f"{west:.6f},{south:.6f},{east:.6f},{north:.6f}"},
        headers=_HEADERS,
        timeout=60.0,
    )
    resp.raise_for_status()
    raw = resp.json().get("elements", [])
    nodes = {el["id"]: {"lat": el["lat"], "lon": el["lon"]} for el in raw if el["type"] == "node"}
    out: list[dict] = []
    ways: dict[int, dict] = {}
    for el in raw:
        if el["type"] == "node":
            out.append(el)
        elif el["type"] == "way":
            way = {**el, "geometry": [nodes.get(n) for n in el.get("nodes", [])]}
            ways[el["id"]] = way
            out.append(way)
    for el in raw:
        if el["type"] == "relation":
            members = [
                {**m, "geometry": ways[m["ref"]]["geometry"]}
                if m.get("type") == "way" and m.get("ref") in ways else m
                for m in el.get("members", [])
            ]
            out.append({**el, "members": members})
    return out


async def _nominatim(client: httpx.AsyncClient, path: str, params: dict):
    # Nominatim's usage policy allows at most 1 request per second.
    async with _NOMINATIM_LOCK:
        delay = _nominatim_last_call[0] + 1.0 - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            resp = await client.get(
                f"{NOMINATIM_URL}/{path}",
                params={**params, "format": "jsonv2", "accept-language": "en"},
                headers=_HEADERS,
            )
        finally:
            _nominatim_last_call[0] = time.monotonic()
    resp.raise_for_status()
    return resp.json()


async def _nominatim_search(
    client: httpx.AsyncClient, name: str, lat: float, lng: float
) -> Optional[dict]:
    """Best Nominatim hit for `name` within ~50 km of lat/lng (includes address + extratags)."""
    pad = 0.5
    hits = await _nominatim(client, "search", {
        "q": name,
        "limit": 5,
        "extratags": 1,
        "addressdetails": 1,
        "viewbox": f"{lng - pad},{lat + pad},{lng + pad},{lat - pad}",
        "bounded": 1,
    })
    if not hits:
        return None
    return max(hits, key=lambda h: (
        _title_score(name, h.get("name", "")),
        h.get("osm_type") != "node",
        -_haversine_m(lat, lng, float(h["lat"]), float(h["lon"])),
    ))


def _place_query(osm_type: Optional[str], osm_id: Optional[int], lat: float, lng: float) -> str:
    """One Overpass query: the place's own tags, amenities inside its boundary
    (or within 800 m when it has none), and settlements nearby for City / Region."""
    head = ""
    scope = f"(around:800,{lat},{lng})"
    if osm_type in ("node", "way", "relation") and osm_id:
        head = f"{osm_type}({osm_id})->.p;\n.p out tags;\n"
        if osm_type != "node":
            head += ".p map_to_area->.a;\n"
            scope = "(area.a)"
    body = "\n".join(f"  nwr{f}{scope};" for f in _AMENITY_FILTERS)
    return f"""
[out:json][timeout:45];
{head}(
{body}
  node["place"~"^(city|town|village|hamlet)$"](around:25000,{lat},{lng});
);
out center 500;
"""


async def _fetch_place_bundle(
    client: httpx.AsyncClient, name: str, lat: float, lng: float
) -> dict:
    """Identify the place (Nominatim) and collect its tags, address and amenities.

    Parks small enough for one OSM API download also return the raw elements
    ("area"), which trails inside the park reuse instead of querying again.
    Larger parks, or an OSM API failure, go through the Overpass area query.
    """
    hit = await _nominatim_search(client, name, lat, lng)
    address: dict = (hit or {}).get("address", {})
    if not address:
        try:
            address = (await _nominatim(client, "reverse", {
                "lat": lat, "lon": lng, "zoom": 10, "addressdetails": 1,
            })).get("address", {})
        except Exception:
            address = {}

    osm_type = (hit or {}).get("osm_type")
    osm_id = (hit or {}).get("osm_id")
    tags: dict = dict((hit or {}).get("extratags") or {})
    amenity_tags: list[dict] = []
    settlement: Optional[str] = None
    bbox = None
    if hit and hit.get("boundingbox"):
        s, n, w, e = (float(v) for v in hit["boundingbox"])
        bbox = (s, w, n, e)

    if bbox and _bbox_area(bbox) <= _OSM_API_MAX_AREA:
        area_bbox = _pad_bbox(bbox, 300)
        try:
            elements = await _osm_api_map(client, *area_bbox)
        except Exception:
            elements = None
        if elements is not None:
            place_el = next(
                (el for el in elements if el["type"] == osm_type and el["id"] == osm_id), None)
            if place_el:
                tags.update(place_el.get("tags", {}))
            boundary = _element_lines(place_el) if place_el and osm_type != "node" else []
            for el in elements:
                el_tags = el.get("tags", {})
                if el is place_el or not ({"amenity", "leisure", "tourism"} & el_tags.keys()):
                    continue
                center = _element_center(el)
                if center and (_inside(*center, boundary) if boundary
                               else _haversine_m(lat, lng, *center) <= 800):
                    amenity_tags.append(el_tags)
            return {
                "tags": tags,
                "address": address,
                "amenity_tags": amenity_tags,
                "settlement": None,
                "area": (area_bbox, [el for el in elements if el["type"] != "node"]),
            }

    try:
        data = await _overpass(client, _place_query(osm_type, osm_id, lat, lng))
        nearest = math.inf
        for el in data.get("elements", []):
            el_tags = el.get("tags", {})
            if el.get("type") == osm_type and el.get("id") == osm_id:
                tags.update(el_tags)
            elif "place" in el_tags and "lat" in el:
                d = _haversine_m(lat, lng, el["lat"], el["lon"])
                if d < nearest and el_tags.get("name"):
                    nearest, settlement = d, el_tags["name"]
            else:
                amenity_tags.append(el_tags)
    except Exception:
        pass
    return {
        "tags": tags,
        "address": address,
        "amenity_tags": amenity_tags,
        "settlement": settlement,
        "area": None,
    }


def _trail_candidate(el: dict) -> bool:
    tags = el.get("tags", {})
    name = tags.get("name", "")
    if el.get("type") == "relation":
        return bool(name) and tags.get("route") in (
            "hiking", "foot", "walking", "running", "bicycle", "mtb", "horse", "ski", "piste", "snowshoe"
        )
    if "highway" not in tags:
        return False
    return tags["highway"] in _TRAIL_HIGHWAYS or bool(_TRAIL_SUFFIXES.search(name))


async def _fetch_trail_elements(
    client: httpx.AsyncClient, lat: float, lng: float, radius: int, prefer_api: bool
) -> list[dict]:
    """Return ways/routes around lat/lng with geometry.

    prefer_api=True (trail coordinates known): one small OSM API bbox download,
    Overpass as fallback. Otherwise Overpass over `radius` (too big for the OSM
    API), with an OSM API box as fallback.
    """
    async def _api() -> list[dict]:
        box = _pad_bbox((lat, lng, lat, lng), min(radius, 1200))
        return [el for el in await _osm_api_map(client, *box) if el["type"] != "node"]

    async def _ovp() -> list[dict]:
        s, w, n, e = _pad_bbox((lat, lng, lat, lng), radius * 2)
        query = f"""
[out:json][timeout:45];
(
  way["highway"]["name"](around:{radius},{lat},{lng});
  relation["route"]["name"](around:{radius},{lat},{lng});
  way["highway"~"^({'|'.join(sorted(_TRAIL_HIGHWAYS))})$"](around:300,{lat},{lng});
);
out body geom({s:.6f},{w:.6f},{n:.6f},{e:.6f});
"""
        return (await _overpass(client, query)).get("elements", [])

    first, second = (_api, _ovp) if prefer_api else (_ovp, _api)
    try:
        return await first()
    except Exception:
        return await second()


_TRAIL_SUFFIXES = re.compile(
    r"\s+(Trail|Loop|Path|Route|Way|Walk|Track|Hike)s?$", re.IGNORECASE
)


def _name_score(name: str, el_name: str) -> float:
    target = name.lower().strip()
    cand = el_name.lower().strip()
    # "Trail 14" must never match "Trail 1" or "Trail 41": numbers have to agree exactly.
    if re.findall(r"\d+", target) != re.findall(r"\d+", cand):
        return 0.0
    target_base = _TRAIL_SUFFIXES.sub("", target).strip()
    cand_base = _TRAIL_SUFFIXES.sub("", cand).strip()
    return max(
        SequenceMatcher(None, target, cand).ratio(),
        SequenceMatcher(None, target_base, cand_base).ratio(),
        1.0 if len(target_base) >= 4 and target_base in cand else 0.0,
        1.0 if len(cand_base) >= 4 and cand_base in target else 0.0,
    )


def _match_trail(
    name: str, elements: list[dict], lat: float, lng: float, near_point: bool,
    threshold: float = 0.6,
) -> list[dict]:
    """Return the OSM elements that make up the trail.

    1. Fuzzy name match (ties broken by relation-over-way, then proximity); a
       way match pulls in every same-named piece, since OSM splits trails.
    2. Otherwise, when the caller supplied trail coordinates, the footpath
       passing closest to that point (within 60 m) — this covers internal
       names like "Trail 14" that never appear in OSM. An unnamed path is
       extended along its unambiguous continuations (see _follow_path).
    """
    elements = [el for el in elements if el.get("type") in ("way", "relation")]
    candidates = [el for el in elements if _trail_candidate(el)]
    dist: dict[int, float] = {}
    for el in elements:
        lines = _element_lines(el)
        dist[id(el)] = min((_dist_to_line_m(lat, lng, ln) for ln in lines), default=math.inf)

    best, best_key = None, (0.0, False, -math.inf)
    for el in candidates:
        if not el.get("tags", {}).get("name"):
            continue
        key = (
            _name_score(name, el["tags"]["name"]),
            el["type"] == "relation",
            -dist[id(el)],
        )
        if key > best_key:
            best, best_key = el, key

    def same_named(el: dict) -> list[dict]:
        if el["type"] == "relation" or not el.get("tags", {}).get("name"):
            return [el]
        nm = el["tags"]["name"].lower()
        return [
            c for c in elements
            if c["type"] == "way" and c.get("tags", {}).get("name", "").lower() == nm
            and (_trail_candidate(c) or c is el)
        ]

    if best is not None and best_key[0] >= threshold:
        return same_named(best)

    if near_point:
        paths = [
            el for el in elements
            if el["type"] == "way" and el.get("tags", {}).get("highway") in _TRAIL_HIGHWAYS
            and dist[id(el)] <= 60
        ]
        if paths:
            nearest = min(paths, key=lambda el: dist[id(el)])
            if nearest.get("tags", {}).get("name"):
                return same_named(nearest)
            return _follow_path(nearest, elements)
    return []


def _follow_path(start: dict, elements: list[dict], max_ways: int = 60) -> list[dict]:
    """Extend an unnamed path through its endpoints for as long as exactly one
    other unnamed path continues from there (stops at forks and dead ends)."""
    pool = [
        el for el in elements
        if el["type"] == "way" and len(el.get("nodes", [])) > 1
        and not el.get("tags", {}).get("name")
        and el.get("tags", {}).get("highway") in _TRAIL_HIGHWAYS
    ]
    by_node: dict[int, list[dict]] = {}
    for el in pool:
        for node in {el["nodes"][0], el["nodes"][-1]}:
            by_node.setdefault(node, []).append(el)

    chain, used = [start], {start["id"]}
    for node in (start["nodes"][0], start["nodes"][-1]):
        while len(chain) < max_ways:
            nxt = [el for el in by_node.get(node, []) if el["id"] not in used]
            if len(nxt) != 1:
                break
            el = nxt[0]
            used.add(el["id"])
            chain.append(el)
            node = el["nodes"][-1] if el["nodes"][0] == node else el["nodes"][0]
    return chain


# ── OSM parsing helpers ───────────────────────────────────────────────────────

_MONTH_RANGE = re.compile(
    rf"^({'|'.join(_MONTHS)})(?:\s*(\d{{1,2}})(?![:\d]))?"
    rf"(?:\s*-\s*({'|'.join(_MONTHS)})(?:\s*(\d{{1,2}})(?![:\d]))?)?\s*:?\s*"
)


def _parse_osm_hours(oh: str) -> list[DayHours]:
    oh = oh.strip()
    if oh == "24/7":
        return [DayHours(day=d, open="00:00", close="23:59") for d in DAYS_FULL]

    result: dict[str, DayHours] = {d: DayHours(day=d, is_closed=True) for d in DAYS_FULL}
    found = False
    for rule in oh.split(";"):
        # Season prefixes ("May-Oct 08:00-20:00") feed _seasonal_closure; strip them here.
        rule = _MONTH_RANGE.sub("", rule.strip()).strip()
        if not rule or rule.lower() in ("off", "closed"):
            continue
        if rule[0].isdigit():
            days, time_spec = list(DAYS_FULL), rule
        else:
            m = re.match(r'^([A-Za-z,\- ]+)\s+(.+)$', rule)
            if not m:
                continue
            days, time_spec = _resolve_osm_days(m.group(1).strip()), m.group(2).strip()
        if not days:
            continue
        if time_spec.lower() in ("off", "closed"):
            for d in days:
                result[d] = DayHours(day=d, is_closed=True)
            found = True
        else:
            tm = re.match(r'(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})', time_spec)
            if tm:
                close = "23:59" if tm.group(2) == "24:00" else tm.group(2)
                for d in days:
                    result[d] = DayHours(day=d, open=tm.group(1).zfill(5), close=close)
                found = True
    return [result[d] for d in DAYS_FULL] if found else []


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


def _summarise_hours(hours: list[DayHours]) -> tuple[Optional[str], Optional[str], str]:
    """Collapse per-day hours into the form's open time, close time and day selector."""
    open_days = [h for h in hours if not h.is_closed and h.open]
    if not open_days:
        return None, None, "All Days"
    open_t, close_t = Counter((h.open, h.close) for h in open_days).most_common(1)[0][0]
    names = [h.day for h in open_days]
    if len(names) == 7:
        label = "All Days"
    elif names == DAYS_FULL[:5]:
        label = "Weekdays"
    elif names == DAYS_FULL[5:]:
        label = "Weekends"
    else:
        label = ", ".join(names)
    return open_t, close_t, label


def _shift_md(md: tuple[int, int], days: int) -> tuple[int, int]:
    d = date(2001, *md) + timedelta(days=days)
    return d.month, d.day


def _seasonal_closure(tags: dict) -> Optional[tuple[date, date]]:
    """Next (or current) closure period from opening_hours month ranges.

    "Nov-Mar off" is a closure directly; "May 15-Oct 15 ..." is an open season,
    so the closure is the rest of the year.
    """
    open_ranges: list[tuple[tuple[int, int], tuple[int, int]]] = []
    closed_ranges: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for rule in tags.get("opening_hours", "").split(";"):
        rule = rule.strip()
        m = _MONTH_RANGE.match(rule)
        if not m:
            continue
        sm = _MONTHS.index(m.group(1)) + 1
        em = _MONTHS.index(m.group(3)) + 1 if m.group(3) else sm
        sd = int(m.group(2)) if m.group(2) else 1
        ed = int(m.group(4)) if m.group(4) else calendar.monthrange(2001, em)[1]
        rest = rule[m.end():].strip().lower()
        (closed_ranges if rest in ("off", "closed") else open_ranges).append(((sm, sd), (em, ed)))

    if closed_ranges:
        start, end = closed_ranges[0]
    elif open_ranges:
        season_start, season_end = open_ranges[0]
        if season_start == (1, 1) and season_end == (12, 31):
            return None
        start, end = _shift_md(season_end, 1), _shift_md(season_start, -1)
    else:
        return None

    today = date.today()
    for year in (today.year - 1, today.year, today.year + 1):
        end_year = year if end >= start else year + 1
        s = date(year, start[0], min(start[1], calendar.monthrange(year, start[0])[1]))
        e = date(end_year, end[0], min(end[1], calendar.monthrange(end_year, end[0])[1]))
        if e >= today:
            return s, e
    return None


def _closure_model(closure: Optional[tuple[date, date]]) -> SeasonalClosure:
    if not closure:
        return SeasonalClosure()
    return SeasonalClosure(start_date=closure[0].isoformat(), end_date=closure[1].isoformat())


def _is_closed(tags: dict, closure: Optional[tuple[date, date]]) -> bool:
    if tags.get("access") in ("no", "private") or tags.get("disused") == "yes":
        return True
    return bool(closure and closure[0] <= date.today() <= closure[1])


def _extract_phone(tags: dict) -> Optional[str]:
    return tags.get("phone") or tags.get("contact:phone")


def _extract_email(tags: dict) -> Optional[str]:
    return tags.get("email") or tags.get("contact:email")


def _extract_website(tags: dict) -> Optional[str]:
    return tags.get("website") or tags.get("contact:website") or tags.get("url")


def _city_region(
    address: dict, settlement: Optional[str], nearby_wiki_titles: list[str]
) -> Optional[str]:
    """Town for the City / Region field. Parks rarely sit inside a town boundary,
    so after the address and OSM place nodes, fall back to the closest nearby
    Wikipedia article titled "<Town>, <State>" (geosearch is distance-sorted)."""
    for key in ("city", "town", "village", "hamlet", "municipality"):
        if address.get(key):
            return address[key]
    if settlement:
        return settlement
    if state := address.get("state"):
        for title in nearby_wiki_titles:
            if m := re.fullmatch(rf"([^,()]+), {re.escape(state)}", title):
                return m.group(1)
    return address.get("county")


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


def _build_permits(
    tags: dict, amenity_list: list[dict], overview: Optional[str]
) -> list[Permit]:
    permits: list[Permit] = []
    if tags.get("fee") == "yes" or tags.get("charge"):
        permits.append(Permit(
            name="Entrance Fee / Vehicle Permit",
            description=(f"Charge: {tags['charge']}." if tags.get("charge")
                         else "An entrance fee or vehicle permit is charged to enter."),
            required=True,
            source="OpenStreetMap",
        ))
    if tags.get("access") == "permit" or tags.get("permit"):
        permits.append(Permit(
            name="Access Permit",
            description=tags.get("permit") if tags.get("permit") not in (None, "yes")
            else "A permit is required for access.",
            required=True,
            source="OpenStreetMap",
        ))
    reservations = {
        t.get("reservation") for t in amenity_list
        if t.get("tourism") in ("camp_site", "caravan_site")
    }
    if reservations & {"required", "yes", "recommended"}:
        required = "required" in reservations
        permits.append(Permit(
            name="Camping Reservation",
            description=("Campsites require a reservation." if required
                         else "Reservations are recommended for campsites."),
            required=required,
            source="OpenStreetMap",
        ))
    if overview:
        for sentence in re.split(r"(?<=[.!?])\s+", overview):
            if re.search(r"\bpermits?\b|\bpass(es)?\b", sentence, re.IGNORECASE):
                permits.append(Permit(
                    name="Permit (from Wikipedia)",
                    description=sentence.strip(),
                    required=False,
                    source="Wikipedia",
                ))
    return permits


def _infer_trail_activity(tags: dict, name: str) -> str:
    for key in ("route", "sport", "piste:type"):
        act = _TRAIL_ACTIVITY.get(tags.get(key, ""))
        if act:
            return act
    if "mtb:scale" in tags or tags.get("mtb") == "designated":
        return "Mountain Biking"
    highway = tags.get("highway", "")
    if highway == "cycleway" or (tags.get("bicycle") == "designated" and tags.get("foot") != "designated"):
        return "Cycling"
    if highway == "bridleway" or tags.get("horse") == "designated":
        return "Horseback Riding"
    lower = f"{name} {tags.get('name', '')}".lower()
    for kw, act in [("bike", "Mountain Biking"), ("cycle", "Cycling"),
                     ("run", "Trail Running"), ("horse", "Horseback Riding"),
                     ("ski", "Skiing"), ("climb", "Rock Climbing")]:
        if kw in lower:
            return act
    return "Hiking"


def _difficulty(tags: dict, km: Optional[float], gain: Optional[int]) -> str:
    if sac := tags.get("sac_scale"):
        return _SAC_DIFFICULTY.get(sac, "Hard")
    if mtb := tags.get("mtb:scale"):
        level = int(mtb[0]) if mtb[:1].isdigit() else 0
        return "Easy" if level <= 1 else "Moderate" if level == 2 else "Hard"
    for key in ("difficulty", "piste:difficulty"):
        if label := _DIFFICULTY_WORDS.get(tags.get(key, "").lower()):
            return label
    if km is None:
        return "Easy"
    gain = gain or 0
    per_km = gain / km if km else 0
    if gain >= 500 or km >= 16 or per_km >= 60:
        return "Hard"
    if gain >= 150 or km >= 8 or per_km >= 25:
        return "Moderate"
    return "Easy"


def _estimate_duration_min(km: Optional[float], gain: Optional[int], activity: str) -> Optional[int]:
    if km is None:
        return None
    speed, per_100m = _ACTIVITY_PACE.get(activity, _ACTIVITY_PACE["Hiking"])
    return max(1, round(km / speed * 60 + (gain or 0) / 100 * per_100m))


def _trail_status(tags: dict, closure: Optional[tuple[date, date]]) -> str:
    if _is_closed(tags, closure):
        return "Closed"
    if tags.get("highway") == "construction" or "construction" in tags:
        return "Under Maintenance"
    return "Open"


def _trail_synonyms(name: str, tags: dict) -> list[str]:
    cands = [tags.get(k) for k in ("name", "alt_name", "old_name", "short_name",
                                   "official_name", "loc_name", "ref")]
    cands.append(_TRAIL_SUFFIXES.sub("", name).strip())
    out: list[str] = []
    seen = {name.lower()}
    for c in cands:
        for piece in (c or "").split(";"):
            piece = piece.strip()
            if piece and piece.lower() not in seen:
                seen.add(piece.lower())
                out.append(piece)
    return out


def _trail_overview(
    name: str, location: str, activity: str, distance: Optional[float], unit: str,
    gain: Optional[int], difficulty: str, tags: dict,
) -> str:
    size = ""
    if distance:
        size = f"{distance:g}-{'mile' if unit == 'miles' else 'km'} "
    lead = f"{size}{difficulty.lower()} {activity.lower()} trail"
    article = "an" if lead[0] in "aeiou8" else "a"
    text = f"{name} is {article} {lead} in {location}."
    if tags.get("from") and tags.get("to"):
        text += f" It runs from {tags['from']} to {tags['to']}."
    if surface := tags.get("surface"):
        text += f" The surface is mostly {surface.replace('_', ' ')}."
    if gain is not None:
        text += " It is mostly flat." if gain < 5 else f" It has about {gain} m of elevation gain."
    return text


def _trail_alerts(tags: dict, closure: Optional[tuple[date, date]]) -> list[TrailAlert]:
    alerts: list[TrailAlert] = []
    access = tags.get("access", "")
    if access in ("no", "private"):
        alerts.append(TrailAlert(alert_type="Access Restriction",
                                 note=f"Closed to public access (OpenStreetMap access={access})."))
    elif access in ("permit", "permissive", "destination"):
        alerts.append(TrailAlert(alert_type="Access Restriction",
                                 note=f"Access is limited (OpenStreetMap access={access})."))
    if tags.get("highway") == "construction" or "construction" in tags:
        alerts.append(TrailAlert(alert_type="Construction",
                                 note="Parts of this trail are under construction."))
    if closure:
        alerts.append(TrailAlert(
            alert_type="Seasonal Closure",
            note=f"Closed {closure[0]:%b %d, %Y} – {closure[1]:%b %d, %Y}.",
        ))
    if tags.get("trail_visibility") in ("bad", "horrible", "no"):
        alerts.append(TrailAlert(alert_type="Poor Trail Marking",
                                 note="The trail is faint or poorly marked in places."))
    if tags.get("surface") in _ROUGH_SURFACES:
        alerts.append(TrailAlert(alert_type="Rough Surface",
                                 note=f"Surface is {tags['surface']}; expect uneven footing."))
    if tags.get("dog") == "no":
        alerts.append(TrailAlert(alert_type="Pets", note="Dogs are not allowed on this trail."))
    elif tags.get("dog") == "leashed":
        alerts.append(TrailAlert(alert_type="Pets", note="Dogs must be kept on a leash."))
    if tags.get("fee") == "yes":
        alerts.append(TrailAlert(alert_type="Fee Required", note="A fee is charged to use this trail."))
    banned = [label for key, label in (("bicycle", "bicycles"), ("horse", "horses"),
                                       ("foot", "pedestrians")) if tags.get(key) == "no"]
    if banned:
        alerts.append(TrailAlert(alert_type="Use Restriction",
                                 note=f"No {', '.join(banned)} allowed."))
    return alerts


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
        async with _COMMONS_SLOTS:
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
        if not (region and _tokens(region) <= words):
            return False
    return True


async def _web_image_results(client: httpx.AsyncClient, query: str) -> list[dict]:
    """Bing image search results as {image, page, title, width, height}.

    Uses the HTML fragment Bing's own image grid loads; it needs no API key.
    """
    async with _WEB_IMAGE_SLOTS:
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
        (rated if isinstance(rated, list) else []) + (titles if isinstance(titles, list) else [])))
    ranked = await _resolve_commons_ranked(client, candidates) if candidates else {}
    commons = [ranked[t] for t in candidates if t in ranked]
    return _rank_images(web if isinstance(web, list) else [], commons, max_count)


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
    return (urls if isinstance(urls, list) else []), (titles if isinstance(titles, list) else [])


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
    if not title:
        try:
            title = _best_title(name, await _wiki_search_titles(client, name), 0.8)
        except Exception:
            title = None
    return await _wiki_summary(client, title) if title else None


# ── Elevation (Open-Meteo, Copernicus 90 m DEM) ───────────────────────────────

async def _fetch_elevations(
    client: httpx.AsyncClient, lines: list[list[tuple[float, float]]], max_points: int = 100
) -> list[list[float]]:
    """Sample up to 100 points along the trail and return one elevation profile per line."""
    if not lines:
        return []
    lines = sorted(lines, key=_line_length_m, reverse=True)[:30]
    lengths = [_line_length_m(ln) for ln in lines]
    total = sum(lengths) or 1.0
    budget = max_points - 2 * len(lines)
    samples = [_resample(ln, 2 + int(budget * length / total)) for ln, length in zip(lines, lengths)]
    flat = [p for s in samples for p in s]
    resp = await client.get(ELEVATION_API, params={
        "latitude": ",".join(f"{p[0]:.5f}" for p in flat),
        "longitude": ",".join(f"{p[1]:.5f}" for p in flat),
    })
    resp.raise_for_status()
    elev = resp.json().get("elevation", [])
    if len(elev) != len(flat):
        return []
    profiles, i = [], 0
    for s in samples:
        profiles.append(elev[i: i + len(s)])
        i += len(s)
    return profiles


def _elevation_gain(profile: list[float], threshold: float = 2.0) -> float:
    """Total climb, ignoring wiggles under `threshold` m (DEM noise)."""
    if not profile:
        return 0.0
    gain, ref = 0.0, profile[0]
    for e in profile[1:]:
        if e - ref >= threshold:
            gain += e - ref
            ref = e
        elif e < ref:
            ref = e
    return gain


# ── OpenWeatherMap ────────────────────────────────────────────────────────────

_HEAVY_RAIN_IDS = {502, 503, 504, 522, 531}
_HAZE_IDS = {711, 731, 751, 761, 762, 771, 781}
_ALERT_KEYWORDS = [
    ("Extreme Heat", ("heat",)),
    ("Extreme Cold", ("cold", "freeze", "frost", "chill")),
    ("Thunderstorm", ("thunder", "tornado", "lightning")),
    ("Snow", ("snow", "winter", "blizzard", "ice", "sleet")),
    ("Heavy Rain", ("rain", "flood")),
    ("High Wind", ("wind", "gale")),
    ("Fog", ("fog",)),
]


def _local_dt(ts: int, offset: int) -> datetime:
    return datetime.fromtimestamp(ts + offset, tz=timezone.utc).replace(tzinfo=None)


async def _fetch_weather(client: httpx.AsyncClient, lat: float, lng: float) -> dict:
    """Return {"current", "days", "alerts"} normalised across One Call 3.0 and the
    free 2.5 endpoints; {} when no API key is configured."""
    if not OPENWEATHER_API_KEY:
        return {}
    params = {"lat": lat, "lon": lng, "appid": OPENWEATHER_API_KEY, "units": "metric"}
    try:
        resp = await client.get(
            "https://api.openweathermap.org/data/3.0/onecall",
            params={**params, "exclude": "minutely,hourly"},
        )
        resp.raise_for_status()
        data = resp.json()
        offset = data.get("timezone_offset", 0)
        cur = data.get("current", {})
        return {
            "current": {
                "temp": cur.get("temp"),
                "wind": cur.get("wind_speed", 0) or 0,
                "ids": [w.get("id", 800) for w in cur.get("weather", [])],
                "description": (cur.get("weather") or [{}])[0].get("description", ""),
            },
            "days": [
                {
                    "date": _local_dt(d["dt"], offset).date(),
                    "tmax": d.get("temp", {}).get("max"),
                    "tmin": d.get("temp", {}).get("min"),
                    "wind": d.get("wind_speed", 0) or 0,
                    "rain": d.get("rain", 0) or 0,
                    "snow": d.get("snow", 0) or 0,
                    "ids": {w.get("id", 800) for w in d.get("weather", [])},
                    "summary": d.get("summary", ""),
                }
                for d in data.get("daily", [])
            ],
            "alerts": [
                {
                    "start": _local_dt(a.get("start", 0), offset),
                    "event": a.get("event", "Weather Alert"),
                    "description": a.get("description", ""),
                }
                for a in data.get("alerts", [])
            ],
        }
    except httpx.HTTPStatusError:
        cur_resp, fc_resp = await asyncio.gather(
            client.get("https://api.openweathermap.org/data/2.5/weather", params=params),
            client.get("https://api.openweathermap.org/data/2.5/forecast", params=params),
        )
        cur_resp.raise_for_status()
        cur = cur_resp.json()
        days: dict[date, dict] = {}
        if fc_resp.status_code == 200:
            fc = fc_resp.json()
            offset = fc.get("city", {}).get("timezone", 0)
            for item in fc.get("list", []):
                d = _local_dt(item["dt"], offset).date()
                main = item.get("main", {})
                day = days.setdefault(d, {"date": d, "tmax": -math.inf, "tmin": math.inf,
                                          "wind": 0.0, "rain": 0.0, "snow": 0.0, "ids": set()})
                day["tmax"] = max(day["tmax"], main.get("temp_max", main.get("temp", -math.inf)))
                day["tmin"] = min(day["tmin"], main.get("temp_min", main.get("temp", math.inf)))
                day["wind"] = max(day["wind"], (item.get("wind") or {}).get("speed", 0) or 0)
                day["rain"] += (item.get("rain") or {}).get("3h", 0) or 0
                day["snow"] += (item.get("snow") or {}).get("3h", 0) or 0
                day["ids"].update(w.get("id", 800) for w in item.get("weather", []))
        return {
            "current": {
                "temp": (cur.get("main") or {}).get("temp"),
                "wind": (cur.get("wind") or {}).get("speed", 0) or 0,
                "ids": [w.get("id", 800) for w in cur.get("weather", [])],
                "description": (cur.get("weather") or [{}])[0].get("description", ""),
            },
            "days": sorted(days.values(), key=lambda d: d["date"]),
            "alerts": [],
        }


def _day_warning_types(day: dict) -> list[str]:
    ids: set[int] = day["ids"]
    types: list[str] = []
    if any(i // 100 == 2 for i in ids):
        types.append("Thunderstorm")
    if day["rain"] >= 10 or ids & _HEAVY_RAIN_IDS:
        types.append("Heavy Rain")
    if day["snow"] > 0 or any(i // 100 == 6 for i in ids):
        types.append("Snow")
    if day["tmax"] is not None and day["tmax"] >= 32:
        types.append("Extreme Heat")
    if day["tmin"] is not None and day["tmin"] <= -15:
        types.append("Extreme Cold")
    if day["wind"] >= 14:
        types.append("High Wind")
    if 741 in ids:
        types.append("Fog")
    if ids & _HAZE_IDS:
        types.append("Other")
    return types


def _weather_warnings(weather: dict) -> list[WeatherWarning]:
    """Official alerts first, then one warning per forecast day with hazardous weather."""
    warnings: list[WeatherWarning] = []
    covered: set[tuple[date, str]] = set()
    for a in weather.get("alerts", []):
        event = a["event"].lower()
        types = [label for label, words in _ALERT_KEYWORDS if any(w in event for w in words)] or ["Other"]
        covered.update((a["start"].date(), t) for t in types)
        warnings.append(WeatherWarning(
            date=a["start"].strftime("%Y-%m-%dT%H:%M"),
            alert_types=types,
            message=f"{a['event']}: {a['description'][:300]}".strip(": "),
            severity="high" if any(w in event for w in ("warning", "emergency")) else "medium",
        ))
    for day in weather.get("days", []):
        types = [t for t in _day_warning_types(day) if (day["date"], t) not in covered]
        if not types:
            continue
        parts = [f"High {round(day['tmax'])}°C / low {round(day['tmin'])}°C",
                 f"wind up to {round(day['wind'])} m/s"]
        if day["rain"] >= 0.5:
            parts.append(f"{day['rain']:.1f} mm rain")
        if day["snow"] >= 0.5:
            parts.append(f"{day['snow']:.1f} mm snow")
        if day.get("summary"):
            parts.insert(0, day["summary"].rstrip("."))
        severe = {"Thunderstorm", "Extreme Heat", "Extreme Cold"} & set(types) or day["wind"] >= 20
        warnings.append(WeatherWarning(
            date=f"{day['date'].isoformat()}T00:00",
            alert_types=types,
            message=f"Forecast: {', '.join(parts)}.",
            severity="high" if severe else "medium",
        ))
    return warnings


def _current_weather_tips(weather: dict) -> list[str]:
    cur = weather.get("current") or {}
    ids = cur.get("ids", [])
    tips: list[str] = []
    temp = cur.get("temp")
    if temp is not None and temp >= 30:
        tips.append(f"It is currently {round(temp)}°C — carry extra water, wear sun protection "
                    "and avoid strenuous activity at midday.")
    elif temp is not None and temp <= 0:
        tips.append(f"It is currently {round(temp)}°C — dress in layers and watch for ice on "
                    "trails, bridges and boardwalks.")
    if any(i // 100 == 2 for i in ids):
        tips.append("Thunderstorms in the area — avoid exposed ridges and open water.")
    elif any(i // 100 in (3, 5) for i in ids):
        tips.append("Wet conditions — trails may be slippery or muddy.")
    if any(i // 100 == 6 for i in ids):
        tips.append("Snowy conditions — consider traction devices and allow extra time.")
    if (cur.get("wind") or 0) >= 14:
        tips.append("Strong winds — watch for falling branches and avoid wooded areas in gusts.")
    return tips


# ── Tip builders ──────────────────────────────────────────────────────────────

def _map_safety_tips(weather: dict, amenities: list[str]) -> list[str]:
    tips = _current_weather_tips(weather)
    if "Drinking Water" not in amenities:
        tips.append("No drinking water is mapped here — bring enough water with you.")
    if "Restrooms" not in amenities:
        tips.append("No restrooms are mapped here — plan accordingly.")
    if "Swimming Area" in amenities:
        tips.append("Swim only in designated areas; lifeguards may not be on duty.")
    if {"Boat Launch", "Marina", "Boat Rental"} & set(amenities):
        tips.append("Wear a life jacket on the water.")
    if "Campsite" in amenities or "Fire Pit" in amenities:
        tips.append("Use fires only in designated fire rings and fully extinguish them.")
    tips.append("Stay on marked trails, carry a map and tell someone your plans; "
                "mobile coverage may be limited.")
    return tips


def _map_advisory_tips(
    tags: dict, closure: Optional[tuple[date, date]], website: Optional[str]
) -> list[str]:
    tips: list[str] = []
    if oh := tags.get("opening_hours"):
        tips.append(f"Posted opening hours: {oh}.")
    if closure:
        tips.append(f"Seasonal closure: {closure[0]:%b %d, %Y} – {closure[1]:%b %d, %Y}.")
    if tags.get("fee") == "yes" or tags.get("charge"):
        tips.append(f"An entry fee applies{': ' + tags['charge'] if tags.get('charge') else ''}.")
    if tags.get("dog") == "no":
        tips.append("Pets are not allowed.")
    elif tags.get("dog") == "leashed":
        tips.append("Pets must be kept on a leash.")
    if tags.get("access") in ("permit", "private", "no"):
        tips.append(f"Access is restricted (access={tags['access']}).")
    if tags.get("smoking") == "no":
        tips.append("Smoking is not permitted.")
    if website:
        tips.append(f"Check {website} for current conditions and closures before visiting.")
    return tips


def _trail_safety_tips(
    tags: dict, minutes: Optional[int], difficulty: str, activity: str, weather: dict
) -> list[str]:
    tips: list[str] = []
    if minutes:
        litres = max(0.5, math.ceil(minutes / 60 * 0.5 * 2) / 2)
        hours, mins = divmod(minutes, 60)
        duration = f"{hours} h {mins} min" if hours else f"{mins} min"
        tips.append(f"Allow about {duration} and carry at least {litres:g} L of water per person.")
    if surface := tags.get("surface"):
        gear = "tyres" if activity in ("Cycling", "Mountain Biking") else "footwear"
        tips.append(f"The surface is {surface.replace('_', ' ')} — use suitable {gear}.")
    if difficulty == "Hard":
        tips.append("This is a demanding trail — make sure your fitness and gear match the route.")
    if tags.get("lit") == "no":
        tips.append("The trail is not lit — plan to finish before dark.")
    if tags.get("trail_visibility") in ("bad", "horrible", "no"):
        tips.append("Markings are faint in places — carry a map or GPS.")
    if activity == "Hiking" and tags.get("bicycle") in ("yes", "designated"):
        tips.append("Shared with cyclists — keep right and listen for bikes.")
    if tags.get("horse") in ("yes", "designated"):
        tips.append("Horses may use this trail — yield to riders.")
    tips.extend(_current_weather_tips(weather))
    return tips


# ── Trails ────────────────────────────────────────────────────────────────────

async def _fetch_trail_data(
    client: httpx.AsyncClient,
    trail: TrailInput,
    map_lat: float,
    map_lng: float,
    location_name: str,
    nearby_wiki_titles: list[str],
    area: Optional[tuple[tuple[float, float, float, float], list[dict]]],
    region: Optional[str] = None,
) -> dict:
    """All network work for one trail: OSM match + geometry, elevation, images, wiki.

    `area` is the park's own OSM download (small parks only); trails inside it
    are matched against that instead of fetching their own data.
    """
    has_coords = trail.lat is not None and trail.lng is not None
    lat, lng = (trail.lat, trail.lng) if has_coords else (map_lat, map_lng)
    if area and _in_bbox(lat, lng, area[0]):
        elements = area[1]
    else:
        elements = await _fetch_trail_elements(
            client, lat, lng, 1200 if has_coords else 5000, prefer_api=has_coords)
    parts = _match_trail(trail.name, elements, lat, lng, near_point=has_coords)

    # Tags come from the relation, or from the longest same-named way.
    tags: dict = {}
    if parts:
        main = max(parts, key=lambda el: sum(_line_length_m(ln) for ln in _element_lines(el)))
        tags = main.get("tags", {})
    lines: list[list[tuple[float, float]]] = []
    seen_ids: set[int] = set()
    for el in parts:
        if el["type"] == "way":
            if el["id"] in seen_ids:
                continue
            seen_ids.add(el["id"])
        lines.extend(_element_lines(el))

    osm_name = tags.get("name")
    names = [trail.name]
    if osm_name and osm_name.lower() != trail.name.lower():
        names.append(osm_name)
    wiki_title = next((t for n in names if (t := _best_title(n, nearby_wiki_titles, 0.9))), None)

    elevations, images, wiki = await asyncio.gather(
        _fetch_elevations(client, lines),
        _fetch_trail_images(
            client, names, location_name, max_count=10,
            lat=lat if has_coords else None, lng=lng if has_coords else None, region=region,
        ),
        _wiki_summary(client, wiki_title) if wiki_title else asyncio.sleep(0, result=None),
        return_exceptions=True,
    )
    return {
        "lat": lat if has_coords else None,
        "lng": lng if has_coords else None,
        "tags": tags,
        "lines": lines,
        "elevations": elevations if isinstance(elevations, list) else [],
        "image_urls": images[0] if isinstance(images, tuple) else [],
        "image_titles": images[1] if isinstance(images, tuple) else [],
        "wiki": wiki if isinstance(wiki, str) else None,
    }


def _assemble_trail(
    trail: TrailInput,
    data: dict,
    location_name: str,
    unit: str,
    weather: dict,
    warnings: list[WeatherWarning],
    map_closure: Optional[tuple[date, date]],
    title_rank_map: dict[str, tuple[str, int]],
) -> TrailDetails:
    tags: dict = data.get("tags", {})
    lines = data.get("lines", [])
    km = sum(_line_length_m(ln) for ln in lines) / 1000 if lines else None
    profiles = data.get("elevations", [])
    gain = round(sum(_elevation_gain(p) for p in profiles)) if profiles else None

    activity = _infer_trail_activity(tags, trail.name)
    difficulty = _difficulty(tags, km, gain)
    minutes = _estimate_duration_min(km, gain, activity)
    distance = None
    if km is not None:
        distance = round(km * 0.621371, 2) if unit == "miles" else round(km, 2)
    closure = _seasonal_closure(tags) or map_closure

    overview = (
        tags.get("description")
        or data.get("wiki")
        or _trail_overview(trail.name, location_name, activity, distance, unit, gain, difficulty, tags)
    )
    commons = [r for t in data.get("image_titles", []) if (r := title_rank_map.get(t))]
    images = _rank_images(data.get("image_urls", []), commons, 10)

    return TrailDetails(
        latitude=data.get("lat"),
        longitude=data.get("lng"),
        osm_match=tags.get("name") or (tags.get("highway") and f"unnamed {tags['highway']}") or None,
        basic_info=TrailBasicInfo(
            trail_name=trail.name,
            trail_status=_trail_status(tags, closure),
            associated_map=location_name,
            activity_type=activity,
            detailed_overview=overview,
            synonyms=_trail_synonyms(trail.name, tags),
        ),
        metrics=TrailMetrics(
            distance=distance,
            unit=unit,
            estimated_duration_min=minutes,
            elevation_gain_m=gain,
            difficulty_level=difficulty,
        ),
        safety_and_alerts=TrailSafetyAlerts(
            seasonal_closures=_closure_model(closure),
            weather_warnings=warnings,
            trail_alerts=_trail_alerts(tags, closure),
            safety_tips=TipBlock(text="\n".join(
                _trail_safety_tips(tags, minutes, difficulty, activity, weather))),
        ),
        media=Media(images=images),
    )


# ── Image downloads ───────────────────────────────────────────────────────────

def _folder_name(name: str) -> str:
    """`name` with characters that are invalid in file names removed."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip(" .") or "unnamed"


async def _download_image(client: httpx.AsyncClient, url: str) -> Optional[tuple[bytes, str]]:
    """(content, extension) of an image URL, or None if it isn't a usable image.

    Falls back to Bing's cached copy when the original can't be downloaded
    (e.g. its site is blocked by a firewall).
    """
    if downloaded := await _download_one(client, url):
        return downloaded
    if cached := _BING_CACHED_COPY.get(url):
        return await _download_one(client, cached)
    return None


async def _download_one(client: httpx.AsyncClient, url: str) -> Optional[tuple[bytes, str]]:
    # Wikimedia wants the contact User-Agent; other sites expect a browser.
    headers = _HEADERS if _host(url).endswith(("wikimedia.org", "wikipedia.org")) else _BROWSER_HEADERS
    async with _DOWNLOAD_SLOTS:
        try:
            resp = await client.get(url, headers=headers)
        except Exception:
            return None
    ext = _IMAGE_EXTENSIONS.get(resp.headers.get("content-type", "").split(";")[0].strip().lower())
    if resp.status_code != 200 or not ext or len(resp.content) > _MAX_IMAGE_BYTES:
        return None
    return resp.content, ext


def _image_file_name(url: str, ext: str) -> str:
    """The image's own file name from its URL, ending in `ext` (the served type)."""
    name = _THUMB_PREFIX.sub("", urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]))
    stem = _folder_name(Path(name).stem if Path(name).suffix.lower() in _SAVED_IMAGE_SUFFIXES else name)
    return stem[:150] + ext


async def _save_images(client: httpx.AsyncClient, folder: Path, urls: list[str]) -> None:
    """Save `urls` into `folder` under their original file names.

    Images saved by an earlier call are removed first, so the folder always
    matches the latest response. Clashing names get " (2)", " (3)", ….
    """
    downloads = await asyncio.gather(*[_download_image(client, u) for u in urls])
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        if old.is_file() and old.suffix.lower() in _SAVED_IMAGE_SUFFIXES:
            old.unlink()
    for url, download in zip(urls, downloads):
        if not download:
            continue
        content, ext = download
        path = folder / _image_file_name(url, ext)
        n = 2
        while path.exists():
            path = path.with_stem(f"{Path(_image_file_name(url, ext)).stem} ({n})")
            n += 1
        path.write_bytes(content)


async def _save_all_images(location_name: str, park_urls: list[str], trails: list[tuple[str, list[str]]]) -> None:
    """Park images into <park>/images, each trail's into <park>/<trail>."""
    park_dir = IMAGE_DOWNLOAD_DIR / _folder_name(location_name)
    jobs = [(park_dir / "images", park_urls)] + [(park_dir / _folder_name(name), urls) for name, urls in trails]
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        await asyncio.gather(*[_save_images(client, folder, urls) for folder, urls in jobs])


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/map", response_model=MapResponse)
async def get_map_info(request: MapRequest) -> MapResponse:
    lat, lng = request.latitude, request.longitude
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:

        # Phase 1 — map-level fetches in parallel.
        place_res, weather_res, images_res, wiki_titles_res = await asyncio.gather(
            _fetch_place_bundle(client, request.location_name, lat, lng),
            _fetch_weather(client, lat, lng),
            _fetch_map_images(client, request.location_name, lat, lng, max_count=20),
            _wiki_nearby_titles(client, lat, lng),
            return_exceptions=True,
        )
        place: dict = place_res if isinstance(place_res, dict) else {}
        weather: dict = weather_res if isinstance(weather_res, dict) else {}
        map_images: list[str] = images_res if isinstance(images_res, list) else []
        wiki_titles: list[str] = wiki_titles_res if isinstance(wiki_titles_res, list) else []

        place_tags: dict = place.get("tags", {})
        address: dict = place.get("address", {})
        miles = address.get("country_code", "").lower() in _MILES_COUNTRIES
        unit = "miles" if miles else "kilometers"

        # Phase 2 — map overview and every trail in parallel (trails need the
        # park's OSM download and the nearby-Wikipedia titles from Phase 1).
        overview_res, *trail_results = await asyncio.gather(
            _fetch_map_overview(client, request.location_name, place_tags, wiki_titles),
            *[
                _fetch_trail_data(client, t, lat, lng, request.location_name, wiki_titles,
                                  place.get("area"), address.get("state"))
                for t in request.trails
            ],
            return_exceptions=True,
        )
        trail_data: list[dict] = [r if isinstance(r, dict) else {} for r in trail_results]

        # Phase 3 — resolve every trail's Commons titles in batched calls.
        unique_titles = list(dict.fromkeys(t for d in trail_data for t in d.get("image_titles", [])))
        title_rank_map: dict[str, tuple[str, int]] = {}
        # The API takes at most 50 titles per call.
        for batch in await asyncio.gather(*[
            _resolve_commons_ranked(client, unique_titles[i:i + 50]) for i in range(0, len(unique_titles), 50)
        ]):
            title_rank_map.update(batch)

    # ── Assemble map details ───────────────────────────────────────────────────
    overview: Optional[str] = overview_res if isinstance(overview_res, str) else None
    city = _city_region(address, place.get("settlement"), wiki_titles)
    if not overview:
        overview = place_tags.get("description") or place_tags.get("note")
    if not overview and (where := ", ".join(p for p in (city, address.get("state"), address.get("country")) if p)):
        overview = f"{request.location_name} is located in {where}."

    hours = _parse_osm_hours(place_tags.get("opening_hours", ""))
    open_time, close_time, select_days = _summarise_hours(hours)
    map_closure = _seasonal_closure(place_tags)
    amenities = _build_amenities(place.get("amenity_tags", []), place_tags)
    website = _extract_website(place_tags)
    warnings = _weather_warnings(weather)
    map_warnings = warnings if not request.is_indoors else [w for w in warnings if w.severity == "high"]

    map_details = MapDetails(
        basic_info=MapBasicInfo(
            map_name=request.location_name,
            current_map_status="Closed" if _is_closed(place_tags, map_closure) else "Open",
            open_time=open_time,
            close_time=close_time,
            select_days=select_days,
            city_region=city,
            state_province=address.get("state") or address.get("province") or address.get("region"),
            country=address.get("country"),
            contact_mobile=_extract_phone(place_tags),
            contact_email=_extract_email(place_tags),
            website=website,
            metric_distance="Miles" if miles else "Kilometers",
            detailed_overview=overview,
            hours=hours,
        ),
        map_amenities=amenities,
        permits=_build_permits(place_tags, place.get("amenity_tags", []), overview),
        safety_and_alerts=MapSafetyAlerts(
            seasonal_closures=_closure_model(map_closure),
            weather_warnings=map_warnings,
            safety_tips=TipBlock(text="\n".join(_map_safety_tips(weather, amenities))),
            advisory_tips=TipBlock(text="\n".join(_map_advisory_tips(place_tags, map_closure, website))),
        ),
        media=Media(images=map_images),
    )

    # ── Assemble trails ────────────────────────────────────────────────────────
    trails = [
        _assemble_trail(t, d, request.location_name, unit, weather, warnings, map_closure, title_rank_map)
        for t, d in zip(request.trails, trail_data)
    ]

    try:
        await _save_all_images(
            request.location_name, map_images,
            [(t.name, td.media.images) for t, td in zip(request.trails, trails)])
    except OSError:
        pass  # A full or read-only disk must not fail the request.

    return MapResponse(
        location_name=request.location_name,
        latitude=lat,
        longitude=lng,
        is_indoors=request.is_indoors,
        map_details=map_details,
        trails=trails,
    )
