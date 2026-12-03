"""config."""

import os
import re
from pathlib import Path
from dotenv import load_dotenv


load_dotenv()
#Openwhether API Key add yours to get the Data
OPENWEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY", "")
# One Call 3.0 needs its own paid "One Call by Call" subscription and returns 401
# on the free tier, so every request spent a guaranteed-failing round trip before
# falling back to 2.5. Opt in only if the key actually carries that plan.
OPENWEATHER_USE_ONECALL = os.getenv("OPENWEATHER_USE_ONECALL", "").strip().lower() in (
    "1", "true", "yes", "on",
)

# Everything fetched here except weather is effectively static — a trail's
# surface, a park's amenities and its phone number change on a scale of months —
# so memoise it. Fetching all of it live on every request is what makes a cold
# call take ~85 s. 0 disables the cache.
CACHE_TTL_SECONDS = float(os.getenv("CACHE_TTL_SECONDS", "86400"))
_CACHE_MAX_ENTRIES = 1024

# Saving images to disk is the single most expensive part of a request — 35 s of
# a 53 s cold call, and 92% of a warm one — and it is pure side effect: the URLs
# are already in the response. Set DOWNLOAD_IMAGES=false to skip it entirely.
# When on, it runs in the background so it never delays the response.
DOWNLOAD_IMAGES = os.getenv("DOWNLOAD_IMAGES", "true").strip().lower() not in (
    "0", "false", "no", "off",
)

# When a trail's own image search finds nothing, optionally show the park's
# photos instead. Off by default: the trails then all show the same park-wide
# pictures, which is misleading on a public page. It is useful when the output
# pre-fills an admin form that an editor reviews before publishing.
TRAIL_IMAGE_PARK_FALLBACK = os.getenv("TRAIL_IMAGE_PARK_FALLBACK", "").strip().lower() in (
    "1", "true", "yes", "on",
)
# How many park photos to lend a trail that has none. Matches the cap on a real
# trail match, so an editor gets the same number of options either way.
TRAIL_IMAGE_PARK_FALLBACK_COUNT = int(os.getenv("TRAIL_IMAGE_PARK_FALLBACK_COUNT", "10"))

# Overpass mirrors are tried in order; the public servers are frequently at capacity.
# Tried in turn (_overpass makes three attempts, so three mirrors each get one
# go). The public servers are frequently at capacity, and overpass-api.de has
# been seen refusing connections outright for hours; a third mirror is the
# difference between a large park working and failing. Override with a
# comma-separated OVERPASS_URLS to point at your own instance.
OVERPASS_URLS = [
    u.strip() for u in os.getenv("OVERPASS_URLS", ",".join([
        "https://overpass-api.de/api/interpreter",
        "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
    ])).split(",") if u.strip()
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
# Created lazily per event loop: an asyncio primitive constructed at import time
# binds to whichever loop first awaits it, so a second loop (tests, scripts, a
# worker restart) fails with "bound to a different event loop".
# Concurrency gates, all tunable from the environment. The request gate bounds
# total load: /map fans out per trail, and nothing caps how many trails a caller
# sends, so without it a handful of large requests can saturate every upstream
# at once (and get the scraped Bing endpoint blocked).

_BING_CACHED_COPY: dict[str, str] = {}
_BING_CACHED_COPY_MAX = 5000
# Every /map call saves its images here, under their original file names, in
# <park>/images/ and <park>/<trail>/.
# parents[1] is app/, not the package directory: after the split, __file__
# moved into outermap/ and images started landing in app/outermap/Downloads,
# escaping the app/Downloads/ gitignore rule.
IMAGE_DOWNLOAD_DIR = Path(os.getenv("IMAGE_DOWNLOAD_DIR") or Path(__file__).resolve().parents[1] / "Downloads")
_IMAGE_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
# Files with these extensions in an image folder are replaced on every call.
_SAVED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
# Commons thumbnails are named "1280px-<original name>".
_THUMB_PREFIX = re.compile(r"^\d+px-")
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_nominatim_last_call = [0.0]
