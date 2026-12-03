# OuterMap Backend

A FastAPI service that takes a park and a list of trails and enriches them with
data pulled live from free public sources — hours, contact details, amenities,
permits, trail metrics, photos, weather and safety alerts.

The response is shaped to pre-fill the trail admin form: `basic_info`,
`metrics`, `safety_and_alerts` and `media`.

No database, no auth. Only OpenWeatherMap needs an API key; everything else is
free and keyless.

---

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r app/requirements.txt
cp app/.env.example app/.env        # then add your OpenWeatherMap key
cd app && ../.venv/bin/uvicorn map_api:app --reload
```

Interactive docs at <http://127.0.0.1:8000/docs>.

A cold request takes a few seconds to a couple of minutes depending on how
busy the upstreams are, so use a generous client timeout:

```bash
curl -m 300 -X POST http://127.0.0.1:8000/map \
  -H 'content-type: application/json' \
  -d '{"location_name":"Lake Bronson State Park","latitude":48.7259,
       "longitude":-96.5994,"is_indoors":false,
       "trails":[{"name":"Hiking Club Trail"},{"name":"Meander Trail"}]}'
```

---

## Endpoints

| Method | Path | Returns |
|---|---|---|
| `GET` | `/health` | `{"status": "ok"}` |
| `POST` | `/map` | `MapResponse` — the park plus one entry per trail |

### Request

| Field | Required | Notes |
|---|---|---|
| `location_name`, `latitude`, `longitude`, `is_indoors` | yes | |
| `trails` | yes | may be `[]` |
| `trails[].name` | yes | |
| `trails[].lat`, `trails[].lng` | no | lets an unnamed OSM path be matched by position — this is how internal names like "Trail 13" are resolved |

A missing required field returns **422**. Unknown fields are ignored.
Coordinates are not range-checked: `latitude: 999` is accepted.

### Response

```
location_name, latitude, longitude, is_indoors
map_details
  basic_info        map_name, current_map_status, open_time, close_time,
                    select_days, city_region, state_province, country,
                    contact_mobile, contact_email, website, metric_distance,
                    detailed_overview, hours[]
  map_amenities[]   "Restrooms", "Parking", "Boat Launch", …
  permits[]
  safety_and_alerts seasonal_closures, weather_warnings[], safety_tips,
                    advisory_tips
  media             images[]
trails[]
  latitude, longitude, osm_match
  basic_info        trail_name, trail_status, associated_map, activity_type,
                    detailed_overview, synonyms[], trail_visibility
  metrics           distance, unit, estimated_duration_min,
                    elevation_gain_m, difficulty_level
  safety_and_alerts seasonal_closures, weather_warnings[], trail_alerts[],
                    safety_tips
  media             images[]
```

---

## Where the data comes from

| Field | Source |
|---|---|
| Park identity, address, website | Nominatim |
| Hours, contact, amenities, permits, trail tags | OpenStreetMap (OSM API for small parks, Overpass for large ones) |
| Trail geometry → distance | OpenStreetMap |
| Elevation profile | Open-Meteo, falling back to OpenTopoData |
| Descriptions | Wikipedia |
| Photos | Bing image search + Wikimedia Commons |
| Weather, alerts | OpenWeatherMap |

`estimated_duration_min` and `difficulty_level` are **computed, not fetched** —
no public source carries them (there are zero `duration` tags across the OSM
data this service pulls).

- **Duration** uses Tobler's hiking function over the measured elevation
  profile, at the activity's configured pace (`_ACTIVITY_PACE` in
  `outermap/config.py`), slowed further where OSM gives a `sac_scale`.
- **Difficulty** uses the Shenandoah rating the US park services use —
  `√(2 × gain_ft × miles)` — with a gradient floor (short brutal climbs) and a
  stamina floor (long flat trails). An explicit OSM `sac_scale`, `mtb:scale`
  or `difficulty` tag overrides it.

---

## Configuration

All settings live in `app/.env` — see `app/.env.example` for the full list.

| Variable | Default | Purpose |
|---|---|---|
| `OPENWEATHER_API_KEY` | — | Required for any weather output |
| `OPENWEATHER_USE_ONECALL` | off | One Call 3.0 needs a paid plan and 401s without it. Leave off; 2.5 still supplies conditions and forecast |
| `CACHE_TTL_SECONDS` | `86400` | Memoises every upstream except weather. `0` disables |
| `MAX_CONCURRENT_REQUESTS` | `5` | How many `/map` calls run at once; the rest queue |
| `DOWNLOAD_IMAGES` | `true` | Save images to disk. Runs in the background, so files land *shortly after* the response |
| `IMAGE_DOWNLOAD_DIR` | `app/Downloads` | Where they go |
| `TRAIL_IMAGE_PARK_FALLBACK` | `false` | Lend a trail the park's photos when its own search finds none |
| `TRAIL_IMAGE_PARK_FALLBACK_COUNT` | `10` | How many to lend (ceiling 20) |
| `OVERPASS_URLS` | 3 public mirrors | Comma-separated, tried in order. Point at your own instance if you run one |
| `OVERPASS_/COMMONS_/WEB_IMAGE_/DOWNLOAD_CONCURRENCY` | 2/4/4/6 | Per-upstream limits |

`MAX_CONCURRENT_REQUESTS` is **per process** — `--workers 4` gives you 4×5.

### Changing a setting at runtime

`from .config import X` binds at import time, so set it on the owning module:

```python
from outermap import config
config.DOWNLOAD_IMAGES = False      # works
import map_api; map_api.DOWNLOAD_IMAGES = False   # does NOT reach the package
```

---

## Layout

```
app/
  map_api.py          entry point; re-exports the package for compatibility
  outermap/
    config.py         environment settings, lookup tables
    runtime.py        logging, failure handling, cache, concurrency gates
    models.py         request/response schemas
    geometry.py       distance, resampling, bounding boxes
    osm.py            Overpass, OSM API, Nominatim, trail matching
    tags.py           OSM tags → fields (hours, amenities, difficulty, …)
    commons.py        Wikimedia Commons image search
    bing.py           web image search
    wiki.py           Wikipedia descriptions
    elevation.py      profiles, climb, grade-adjusted pace
    weather.py        OpenWeatherMap
    tips.py           safety-tip text
    trails.py         per-trail assembly
    downloads.py      saving images to disk
    api.py            the FastAPI app and the /map endpoint
```

`uvicorn map_api:app` still works — `map_api.py` re-exports the whole package
namespace so older imports keep resolving. New code should import from the
package directly (`from outermap.osm import _match_trail`).

---

## Operational notes

**Upstreams are unreliable and this dominates behaviour.** Overpass regularly
returns 502 "at capacity", and sustained automated querying of the public
instance can get an IP cut off entirely. Commons and Bing rate-limit bursts.
Every upstream failure is logged — a `WARNING` naming the source and status —
so an empty field can be told apart from a broken one:

```
place lookup (hours/contact/address) failed: HTTP 502 from overpass-api.de
Commons search for 'Meander Trail' failed: HTTP 429 from commons.wikimedia.org
```

If fields come back empty, read the log before assuming a data gap.

**Caching matters.** A cold Lake Bronson request profiles at ~53 s and a warm
one at ~8 s. Weather is never cached.

---

## Known limitations

- **`hours`, `contact_mobile` and `contact_email` are usually empty for state
  parks.** OSM does not carry them — verified across five parks. The park's
  `website` is returned instead, which is where that information lives.
- **Seasonal closures and trail alerts** are only available for US *national*
  parks (NPS). No state park is an NPS unit.
- **OSM covers a minority of trails in smaller parks.** Lake Bronson has two
  named trails in OSM. Supply `lat`/`lng` per trail to match unnamed paths.
- **Trail photos are approximate.** They come from a web image search filtered
  by trail and park name; roughly two-thirds are relevant. Treat them as
  suggestions for an editor, not as verified imagery.
- **`distance` is derived from OSM geometry** and can over- or under-count when
  a trail is split across many ways or shares a name with spurs.
- **There is no automated test suite.** Changes are currently verified by hand.
