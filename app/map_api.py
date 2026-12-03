"""Entry point for the Maps & Trails API.

The implementation lives in the `outermap` package, split by concern:

    config     environment settings and lookup tables
    runtime    logging, failure handling, caching, concurrency gates
    models     request/response schemas
    geometry   distance, resampling, bounding boxes
    osm        Overpass, the OSM API, Nominatim, trail matching
    tags       turning OSM tags into fields (hours, amenities, difficulty, …)
    commons    Wikimedia Commons image search
    bing       web image search
    wiki       Wikipedia descriptions
    elevation  Open-Meteo profiles, climb, grade-adjusted pace
    weather    OpenWeatherMap
    tips       safety-tip text
    trails     per-trail assembly
    downloads  saving images to disk
    api        the FastAPI app and the /map endpoint

This module re-exports that namespace so `uvicorn map_api:app` and anything
importing `map_api.<name>` keep working unchanged.
"""

from outermap import (
    api, bing, commons, config, downloads, elevation, geometry,
    models, osm, runtime, tags, tips, trails, weather, wiki,
)
from outermap.api import app, get_map_info, health  # noqa: F401

# Flat re-export for backwards compatibility. Note that rebinding a value here
# (e.g. map_api.DOWNLOAD_IMAGES = False) does NOT reach the package; set it on
# the owning module instead — outermap.config.DOWNLOAD_IMAGES = False.
for _module in (config, runtime, models, geometry, osm, tags, commons, bing,
                wiki, elevation, weather, tips, trails, downloads, api):
    globals().update(
        {_k: _v for _k, _v in vars(_module).items() if not _k.startswith("__")}
    )
del _module

__all__ = ["app", "get_map_info", "health"]
