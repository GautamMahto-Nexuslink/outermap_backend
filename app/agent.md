# AGENT.md — Maps & Trails API

This file orients a coding agent (or human) working in this repo. It explains
what the service does, how a request flows through the code, which external
APIs it depends on, and where to look when something breaks.

## What this service does

A single FastAPI service (`POST /map`) that takes a location + a list of
trail names, and enriches them with data pulled live from free/public APIs:

- **OpenStreetMap (via Overpass)** — hours, contact info, amenities, trail
  metadata (surface, difficulty, access restrictions)
- **Wikimedia Commons** — photos of the location and of each individual trail
- **Wikipedia** — a text summary/description fallback
- **OpenWeatherMap** — current weather-based safety alerts

No database. No auth. Every call is fetched fresh, in parallel, per request.

## Request → Response example

**Input** (`POST /map`):
```json
{
  "location_name": "Itasca State Park",
  "latitude": 47.197192229282486,
  "longitude": -95.1655853455409,
  "is_indoors": false,
  "trails": [
    { "name": "Aiton Heights Trail" },
    { "name": "Bohall Wilderness Trail" },
    { "name": "Brower Trail" },
    { "name": "Deer Park Trail" },
    { "name": "Eagle Scout Trail" }
  ]
}
```

**Output** shape (`MapResponse`): location metadata (hours, contact, amenities,
images, safety alerts) plus a `trails[]` array, one `TrailResponse` per input
trail, each with `status`, `activity`, `description`, `images`, and its own
`safety_alerts`. See `TrailInput`/`MapRequest`/`MapResponse`/`TrailResponse`
Pydantic models near the top of `main.py` for exact fields — `lat`/`lng` on a
trail are optional and fall back to the park's own coordinates when omitted
(as in the example above).

## Request lifecycle (the important part)

`get_map_info()` runs in **three phases** inside one `httpx.AsyncClient`:

### Phase 1 — location-level fetches, all in parallel (`asyncio.gather`)
- `_fetch_place_tags` — Overpass query for the named place itself (hours,
  phone, email, description, wheelchair access)
- `_fetch_amenity_tags` — Overpass query for nearby amenity/leisure/tourism
  nodes (parking, restrooms, viewpoints, etc.) within 800 m
- `_fetch_weather_alerts` — OpenWeatherMap One Call 3.0, falls back to the
  free 2.5 `weather` endpoint on failure; alerts also get synthesized from
  current conditions (severe weather codes, wind > 15 m/s) if the API
  returns no formal alerts
- `_fetch_commons_images` — location photos (geosearch-first, since this is
  a place, not a topic)
- `_fetch_wikipedia_summary` — best-matching Wikipedia article summary,
  used both as `details` and as a fallback trail description

All five use `return_exceptions=True`, so one failing call doesn't kill the
whole request — it just degrades gracefully to an empty/`None` value.

### Phase 2 — per-trail fetches, all in parallel
For **each** trail, two calls run together:
- `_fetch_all_trails_near` — one Overpass query pulling *every* named
  highway/route within 10 km (no per-name filter — filtering happens in
  Phase 3, in Python, via fuzzy matching)
- `_fetch_trail_image_titles` — Commons search scoped to that trail name
  (`intitle:` search first, quoted-phrase search second; deliberately does
  **not** fall back to geosearch, or every trail would get generic
  park-wide photos instead of trail-specific ones)

Note: geosearch for the *location's own* images was intentionally moved to
Phase 1 so Phase 2 doesn't fire 10 simultaneous Commons geosearch calls
(this used to cause HTTP 429s — see `_resolve_commons_urls_mapped`'s retry
logic, which exists specifically to absorb the aftermath of that burst).

### Phase 3 — pure CPU, no I/O
- `_fuzzy_match_trail` — matches each trail's name against the big list of
  OSM elements fetched in Phase 2 using `SequenceMatcher` similarity plus
  substring checks on a suffix-stripped version of the name (so "Brower
  Trail" can match an OSM way just named "Brower"). Threshold: `0.55`.
- Collect and dedupe all trail image titles across all trails, then resolve
  them to real URLs in **one batched** Commons API call
  (`_resolve_commons_urls_mapped`) instead of one call per trail.

### Assembly
- If a trail fuzzy-matched OSM data: derive `status`
  (`_infer_trail_status`), `activity` (`_infer_trail_activity`), and
  `description` (`_build_trail_description` from OSM tags: distance,
  surface, difficulty, elevation).
- If the OSM description is missing or too thin (< 60 chars) and a
  Wikipedia summary exists, it's blended in as:
  `"{trail name} is a trail in {location}. {wiki_summary}"` — this same
  sentence format is used when a trail has **no** OSM match at all, so the
  literal string `"No description available in OpenStreetMap."` should
  never actually reach a client.
- Weather alerts are copied onto every trail; an extra `"Access
  Restriction"` alert is appended if OSM tags say `access=no|private`.
- For the location itself, if `is_indoors` is true, weather alerts are
  filtered down to `severity == "high"` only (rain/wind alerts are
  irrelevant if you're inside a visitor center).

## Key design decisions / gotchas an agent should know

- **Overpass timeout is 60s**, overriding httpx's default 20s client
  timeout — Overpass queries genuinely take that long under load. Don't
  "fix" this by lowering it.
- **Commons rate limiting**: `_resolve_commons_urls_mapped` retries 3x with
  backoff specifically because Phase 2's parallel burst can trigger 429s.
  If you add more parallel Commons calls elsewhere, expect to need similar
  retry handling.
- **Trail image search never falls back to geosearch** — this is
  deliberate (see Phase 2 notes above), not an oversight. Don't "fix" it by
  adding a geo fallback; that would make every trail show identical
  park-wide photos.
- **`_fetch_all_trails_near` has no name filter in the query itself** — all
  filtering is fuzzy-matched client-side in Phase 3. This is intentional
  because Overpass regex name matching is unreliable for trail name
  variants; don't push the filtering back into the Overpass query.
- **`_AMENITY_LABEL`, `_SAC_SCALE`, `_TRAIL_ACTIVITY`, `_OSM_DAY`** are all
  lookup tables translating raw OSM tag values into human-readable labels.
  If a new amenity/activity type needs support, it goes in one of these
  dicts, not scattered through the logic.
- **No API key required for Overpass, Commons, or Wikipedia.** Only
  `OPENWEATHER_API_KEY` (from `.env`) is needed, and even weather has a
  fallback path if the key/tier doesn't support One Call 3.0.

## Where to look for common tasks

| Task | Look at |
|---|---|
| Add a new amenity type | `_AMENITY_LABEL` dict |
| Change how trail difficulty is labeled | `_SAC_SCALE` dict |
| Change opening-hours parsing | `_parse_osm_hours`, `_resolve_osm_days` |
| Trail images missing/wrong | `_fetch_trail_image_titles`, `_fuzzy_match_trail` (bad match) |
| Location images missing/wrong | `_fetch_commons_images` (geosearch vs text-first logic) |
| Weather alerts wrong/missing | `_fetch_weather_alerts`, `_alerts_from_current`, `_WEATHER_SEVERITY` |
| Description text is generic/wrong | `_build_trail_description`, the OSM-thin fallback logic in `get_map_info` |
| 429s from Commons | `_resolve_commons_urls_mapped` retry/backoff logic |
| Slow requests | Check Overpass timeouts (30/40/60s per query) — this is usually the bottleneck, not Commons |

## Endpoints

- `GET /health` → `{"status": "ok"}`
- `POST /map` → `MapResponse` (the main endpoint, described above)