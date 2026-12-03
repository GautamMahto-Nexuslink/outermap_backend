"""trails."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
import httpx
from .runtime import _unwrap
from .models import Media, TipBlock, TrailBasicInfo, TrailDetails, TrailInput, TrailMetrics, TrailSafetyAlerts, WeatherWarning
from .geometry import _element_lines, _in_bbox, _line_length_m
from .osm import _fetch_trail_elements, _match_trail
from .tags import _closure_model, _difficulty, _estimate_duration_min, _infer_trail_activity, _seasonal_closure, _trail_alerts, _trail_overview, _trail_status, _trail_synonyms
from .commons import _rank_images
from .bing import _fetch_trail_images
from .wiki import _best_title, _wiki_summary
from .elevation import _elevation_gain, _fetch_elevations
from .tips import _trail_safety_tips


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
        "elevations": _unwrap(elevations, [], "elevation lookup"),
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
    gain = round(sum(_elevation_gain(p) for _, p in profiles)) if profiles else None

    activity = _infer_trail_activity(tags, trail.name)
    minutes = _estimate_duration_min(km, gain, activity, profiles, tags)
    difficulty = _difficulty(tags, km, gain, minutes)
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
