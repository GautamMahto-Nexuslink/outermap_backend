# AGENT.md — Maps & Trails API

This file orients a coding agent (or human) working in this repo. It explains
what the service does, how a request flows through the code, which external
APIs it depends on, and where to look when something breaks.

## What this service does

A single FastAPI service (`POST /map`) that takes a location + a list of
trails (name, optionally lat/lng) and returns JSON shaped like the admin UI's
tabs, filled with data pulled live from free/public APIs:

- **Nominatim** — identifies the park (OSM id, bounding box) and its address
- **OpenStreetMap** (OSM API for small parks, Overpass for large ones) —
  hours, contact info, amenities, trail geometry and tags (surface,
  difficulty, access restrictions)
- **Open-Meteo Elevation** — elevation gain along each trail's geometry
- **Bing image search** + **Wikimedia Commons** — photos of the location and
  of each trail, both always fetched and ranked together by `_rank_images`:
  community-rated Commons photos (Featured → Quality/Valued), then Bing in
  Bing's own order (one URL per photo, `_image_key`), then the remaining
  Commons photos (used in a Wikipedia article first) — 20 for the park, 10
  per trail. Bing is a scraped results page, no key
- **Wikipedia** — overview text for the park (and for well-known trails)
- **OpenWeatherMap** — current conditions + forecast → weather warnings/tips

No database. No auth. Every call is fetched fresh, in parallel, per request.

## Request → Response example

**Input** (`POST /map`):
```json
{
  "location_name": "Lake Bronson State Park",
  "latitude": 48.7259,
  "longitude": -96.5994,
  "is_indoors": false,
  "trails": [
    { "name": "Hiking Club Trail", "lat": 48.725989, "lng": -96.618533 },
    { "name": "Meander Trail" },
    { "name": "Trail 14", "latitude": 48.730505, "longitude": -96.619579 }
  ]
}
```
`lat`/`lng` (or `latitude`/`longitude`) on a trail are optional but strongly
recommended — they enable the nearest-path fallback for names that don't exist
in OSM ("Trail 14") and a trail-specific photo geosearch. `trails` may be empty
to fetch map details only. See `Results/response_lake_bronson.json` for a full
response.

**Output** (`MapResponse`):
- `map_details` — mirrors the Map Details tabs:
  `basic_info` (map name, status, open/close time, days, city/state/country,
  contact, metric distance, overview), `map_amenities`, `permits`,
  `safety_and_alerts` (seasonal closure, weather warnings, safety tips,
  advisory tips), `media.images`
- `trails[]` — mirrors the Trail Setup tabs, one per input trail:
  `basic_info` (status, activity type, overview, synonyms), `metrics`
  (distance in the map's unit, duration, elevation gain, difficulty),
  `safety_and_alerts` (closure, weather warnings, trail alerts, safety tips),
  `media.images`, plus `osm_match` (the OSM name it matched, `null` = none)

Every `published` flag defaults to `false`: fetched data is a draft for an
admin to review in the UI, not something to publish automatically.

## Request lifecycle (the important part)

`get_map_info()` runs in **three phases** inside one `httpx.AsyncClient`:

### Phase 1 — map-level fetches, all in parallel (`asyncio.gather`)
- `_fetch_place_bundle` — Nominatim search (best name match within ~50 km)
  gives the OSM element, bounding box and address. Then:
  - **small park** (bbox ≤ `_OSM_API_MAX_AREA` deg²): one OSM API `map`
    download of the bbox. Place tags come from the park element; amenities
    are elements whose centre lies inside the park boundary (`_inside`). The
    raw elements are returned as `area` for Phase 2 to reuse.
  - **large park** or OSM API failure: one Overpass query (`_place_query`)
    returning the park's tags, amenities inside its area, and nearby
    settlements.
- `_fetch_weather` — One Call 3.0 (current + 8-day daily + official alerts),
  falling back to free 2.5 `weather` + `forecast`, normalised to
  `{current, days, alerts}`
- `_fetch_map_images` — in parallel: Bing search for the location name
  (result must mention it), a Commons search restricted to rated categories
  (`_COMMONS_RATED_SEARCH`; retried without a "State Park"-style suffix,
  `_PARK_SUFFIX`) and `_fetch_commons_titles` (quoted-phrase text search,
  geosearch as fallback). Commons titles are resolved with their rating tier
  by `_resolve_commons_ranked`, then merged by `_rank_images`
- `_wiki_nearby_titles` — Wikipedia geosearch (10 km). Reused for the park
  overview, trail overviews and the City / Region fallback.

All use `return_exceptions=True`, so one failing call degrades to empty data
instead of failing the request.

### Phase 2 — overview + every trail, in parallel
- `_fetch_map_overview` — OSM `wikipedia` tag → nearby article whose title
  names the place → text search, each gated by `_title_score`
- `_fetch_trail_data` per trail:
  1. Elements: the park's `area` download if the trail point lies inside it;
     otherwise `_fetch_trail_elements` (OSM API ±1.2 km box when the trail has
     coordinates, else Overpass within 5 km; each falls back to the other).
  2. `_match_trail` — fuzzy name match (`_name_score`) → all same-named
     pieces; else (coordinates only) the footpath nearest the point within
     60 m, extended by `_follow_path` until a fork.
  3. In parallel: `_fetch_elevations` (≤100 points resampled along the
     geometry), `_fetch_trail_images` (Bing URLs whose page mentions the
     trail and either two distinctive words of the park name or the park's
     state — searched with the park name, then the state — plus Commons
     titles from `_fetch_trail_image_titles`), and a Wikipedia summary if a
     nearby article title matches the trail name.

### Phase 3 — one batched Commons call
All trails' Commons titles are deduped and resolved, with their rating tier,
in one `_resolve_commons_ranked` call; `_assemble_trail` merges them with the
trail's Bing URLs via `_rank_images`.

### After assembly — save images to disk
`_save_all_images` downloads every image in the response (own client, 6 at a
time) into `IMAGE_DOWNLOAD_DIR` (default `app/Downloads`):
`<park>/images/` for the park and `<park>/<trail>/` per trail, each file
under its original name from the URL (Commons `1280px-` prefixes dropped,
extension from the served type, clashes get " (2)"). Each call first removes
the image files already in those folders. When a Bing image's site can't be
reached (e.g. blocked by a firewall), Bing's own ~474 px cached copy
(`_BING_CACHED_COPY`, filled from each result's `turl`) is saved under the
original name instead; other failed or non-image downloads are skipped. The
response itself is unchanged.

### Assembly (pure CPU)
- Map: hours → `_summarise_hours`; season → `_seasonal_closure`; status,
  amenities, permits (`_build_permits`), tips (`_map_safety_tips`,
  `_map_advisory_tips`), warnings (`_weather_warnings`; indoors keeps only
  `high` severity).
- Trail (`_assemble_trail`): distance from geometry length, gain from
  `_elevation_gain`, activity (`_infer_trail_activity`), difficulty
  (`_difficulty`: OSM `sac_scale`/`mtb:scale`/`difficulty`, else
  distance+gain heuristic), duration (`_ACTIVITY_PACE`, Naismith-style),
  overview (OSM description → Wikipedia → `_trail_overview` template),
  alerts (`_trail_alerts`), tips (`_trail_safety_tips`). A trail without its
  own seasonal closure inherits the park's.

## Key design decisions / gotchas an agent should know

- **Overpass is often congested** (30–60 s per query, mirrors timing out).
  That's why small parks use one OSM API download instead, and why calls are
  gated by `_OVERPASS_SLOTS` (2 concurrent) and rotated across
  `OVERPASS_URLS`. Don't remove the OSM API path to "simplify".
- **OSM API limits**: bbox ≤ 0.25 deg² and 50k nodes; `_OSM_API_MAX_AREA`
  keeps us far below that. It is meant for light use — don't loop it.
- **Nominatim allows 1 request/second**; `_nominatim` enforces it with a lock.
- **User-Agent must include contact info** (`_HEADERS`, `HTTP_USER_AGENT`
  env var) — Wikimedia returns 403 otherwise, and Commons errors are
  swallowed, so the symptom is silently empty images/overviews.
- **Overpass bbox-clipped geometry contains `null` points**;
  `_element_lines` splits lines there.
- **Name matching requires numbers to agree** ("Trail 14" ≠ "Trail 1") and
  only considers trail-like ways (`_trail_candidate`), so "Lake Trail" can't
  match a road named "Lake Court".
- **`_title_score` is word-containment based** so "Lake Bronson Site" is not
  accepted as the article for "Lake Bronson State Park".
- **Trail image geosearch only runs with trail coordinates** (300 m radius);
  park-centre geosearch would give every trail the same park-wide photos.
- **Commons reports overload as HTTP 200** with `cirrussearch-too-busy-error`;
  `_commons_get` retries it, otherwise busy searches look like "no photos".
- **Commons text search is quoted** — unquoted, it returns scanned
  documents that merely mention the place name.
- **Lookup tables** (`_AMENITY_LABEL`, `_SAC_DIFFICULTY`, `_TRAIL_ACTIVITY`,
  `_ACTIVITY_PACE`, `_ALERT_KEYWORDS`, `_MILES_COUNTRIES`) translate raw
  values into UI labels. New categories go there, not into the logic.
- **Only `OPENWEATHER_API_KEY` is needed** (from `.env`); without it weather
  sections are simply empty.

## Where to look for common tasks

| Task | Look at |
|---|---|
| Add a new amenity type | `_AMENITY_LABEL` (+ `_AMENITY_FILTERS` for Overpass) |
| Change difficulty rules | `_SAC_DIFFICULTY`, `_DIFFICULTY_WORDS`, `_difficulty` |
| Change duration estimate | `_ACTIVITY_PACE`, `_estimate_duration_min` |
| Opening hours / seasonal closure | `_parse_osm_hours`, `_seasonal_closure`, `_MONTH_RANGE` |
| Trail matched wrong / not at all | `_name_score`, `_match_trail`, `_follow_path`, `osm_match` in the response |
| Trail distance looks wrong | `_element_lines`, `_fetch_trail_elements` radius, same-named pieces in `_match_trail` |
| Elevation gain looks wrong | `_fetch_elevations`, `_elevation_gain` threshold |
| Weather warnings wrong/missing | `_fetch_weather`, `_day_warning_types`, `_weather_warnings` |
| Overview text wrong | `_fetch_map_overview`, `_title_score`, `_trail_overview` |
| City / Region wrong | `_city_region` |
| Images missing/wrong | `_fetch_commons_titles`, `_fetch_trail_image_titles`, `_web_image_keep`, User-Agent |
| Image order wrong | `_rank_images`, `_COMMONS_RATED`, `_image_key` (duplicates) |
| Slow requests | Usually Overpass (large parks / trails without coordinates) |

## Endpoints

- `GET /health` → `{"status": "ok"}`
- `POST /map` → `MapResponse` (the main endpoint, described above)
