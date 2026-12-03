"""osm."""

import asyncio
import math
import re
import time
from difflib import SequenceMatcher
from typing import Any, Optional
import httpx
from .config import NOMINATIM_URL, OSM_API, OVERPASS_URLS, _AMENITY_FILTERS, _HEADERS, _OSM_API_MAX_AREA, _TRAIL_HIGHWAYS, _nominatim_last_call
from .runtime import _cache_upstream, _slot
from .geometry import _bbox_area, _dist_to_line_m, _element_center, _element_lines, _haversine_m, _inside, _pad_bbox
from .wiki import _title_score


# ── Overpass / OSM API / Nominatim (OpenStreetMap) ────────────────────────────

async def _overpass(client: httpx.AsyncClient, query: str) -> dict:
    # Overpass queries can take up to 45 s; override the default client timeout here.
    last_exc: Exception = RuntimeError("Overpass unavailable")
    for attempt in range(3):
        url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        if attempt == 2:
            await asyncio.sleep(3)
        try:
            async with _slot("overpass"):
                resp = await client.post(url, data={"data": query}, headers=_HEADERS, timeout=60.0)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            last_exc = exc
    raise last_exc


@_cache_upstream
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
    async with _slot("nominatim"):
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


@_cache_upstream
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


@_cache_upstream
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
