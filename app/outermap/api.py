"""api."""

import asyncio
from typing import Any, Optional
import httpx
from fastapi import FastAPI
from . import config
from .config import _MILES_COUNTRIES
from .runtime import _slot, _spawn_background, _unwrap, logger
from .models import MapBasicInfo, MapDetails, MapRequest, MapResponse, MapSafetyAlerts, Media, TipBlock
from .osm import _fetch_place_bundle
from .tags import _build_amenities, _build_permits, _city_region, _closure_model, _extract_email, _extract_phone, _extract_website, _is_closed, _parse_osm_hours, _seasonal_closure, _summarise_hours
from .commons import _resolve_commons_ranked
from .bing import _fetch_map_images
from .wiki import _fetch_map_overview, _wiki_nearby_titles
from .weather import _fetch_weather, _weather_warnings
from .tips import _map_advisory_tips, _map_safety_tips
from .trails import _assemble_trail, _fetch_trail_data
from .downloads import _save_all_images


app = FastAPI(title="Maps & Trails API", version="3.0.0")

# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/map", response_model=MapResponse)
async def get_map_info(request: MapRequest) -> MapResponse:
    async with _slot("request"):
        return await _build_map_response(request)


async def _build_map_response(request: MapRequest) -> MapResponse:
    lat, lng = request.latitude, request.longitude
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:

        # Phase 1 — map-level fetches in parallel.
        #
        # Map images and weather are started but NOT awaited here: nothing in
        # Phase 2 reads them, so awaiting them would make the slowest map-level
        # call gate the trail work. Map image search alone is ~14 s of a 53 s
        # cold request; overlapping it with Phase 2 takes it off the critical
        # path entirely. They are collected after Phase 3, by which point they
        # have usually finished.
        images_task = asyncio.ensure_future(
            _fetch_map_images(client, request.location_name, lat, lng, max_count=20))
        weather_task = asyncio.ensure_future(_fetch_weather(client, lat, lng))

        place_res, wiki_titles_res = await asyncio.gather(
            _fetch_place_bundle(client, request.location_name, lat, lng),
            _wiki_nearby_titles(client, lat, lng),
            return_exceptions=True,
        )
        place: dict = _unwrap(place_res, {}, "place lookup (hours/contact/address)")
        wiki_titles: list[str] = _unwrap(wiki_titles_res, [], "nearby Wikipedia titles")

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
        trail_data: list[dict] = [
            _unwrap(r, {}, f"trail lookup for {t.name!r}")
            for t, r in zip(request.trails, trail_results)
        ]

        # Phase 3 — resolve every trail's Commons titles in batched calls.
        unique_titles = list(dict.fromkeys(t for d in trail_data for t in d.get("image_titles", [])))
        title_rank_map: dict[str, tuple[str, int]] = {}
        # The API takes at most 50 titles per call.
        for batch in await asyncio.gather(*[
            _resolve_commons_ranked(client, unique_titles[i:i + 50]) for i in range(0, len(unique_titles), 50)
        ]):
            title_rank_map.update(batch)

        # Collect the two map-level fetches started before Phase 2. Both must be
        # awaited inside this block: the httpx client closes when it exits.
        images_res, weather_res = await asyncio.gather(
            images_task, weather_task, return_exceptions=True)
        map_images: list[str] = _unwrap(images_res, [], "map image search")
        weather: dict = _unwrap(weather_res, {}, "weather lookup")

    # ── Assemble map details ───────────────────────────────────────────────────
    overview: Optional[str] = _unwrap(overview_res, None, "map overview (Wikipedia)")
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

    if config.TRAIL_IMAGE_PARK_FALLBACK and map_images:
        # Logged, because these are the park's photos standing in for the
        # trail's — not something to mistake for a real match.
        borrowed = [t.basic_info.trail_name for t in trails if not t.media.images]
        for trail in trails:
            if not trail.media.images:
                trail.media.images = list(map_images[:config.TRAIL_IMAGE_PARK_FALLBACK_COUNT])
        if borrowed:
            # Warning, not info: these photos are not of the trail, and the
            # response gives the caller no way to tell them from a real match.
            # (Root logging defaults to WARNING, so info here would be unseen.)
            logger.warning(
                "no trail-specific images found for %s; showing %d park photos instead",
                ", ".join(repr(n) for n in borrowed), min(len(map_images), config.TRAIL_IMAGE_PARK_FALLBACK_COUNT),
            )

    if config.DOWNLOAD_IMAGES:
        # Detached: the response carries the image URLs already, so waiting for
        # the bytes to land on disk only delays the caller. Failures (including
        # a full or read-only disk) are logged, never raised into the request.
        _spawn_background(
            _save_all_images(
                request.location_name, map_images,
                [(t.name, td.media.images) for t, td in zip(request.trails, trails)]),
            "image download",
        )

    return MapResponse(
        location_name=request.location_name,
        latitude=lat,
        longitude=lng,
        is_indoors=request.is_indoors,
        map_details=map_details,
        trails=trails,
    )
