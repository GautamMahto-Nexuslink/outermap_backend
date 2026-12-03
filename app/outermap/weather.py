"""weather."""

import asyncio
import math
from datetime import date, datetime, timedelta, timezone
import httpx
from . import config
from .config import OPENWEATHER_API_KEY
from .runtime import _describe, logger
from .models import WeatherWarning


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


class _OneCallSkipped(Exception):
    """Raised to take the 2.5 path without attempting the paid 3.0 endpoint."""


async def _fetch_weather(client: httpx.AsyncClient, lat: float, lng: float) -> dict:
    """Return {"current", "days", "alerts"} normalised across One Call 3.0 and the
    free 2.5 endpoints; {} when no API key is configured."""
    if not OPENWEATHER_API_KEY:
        return {}
    params = {"lat": lat, "lon": lng, "appid": OPENWEATHER_API_KEY, "units": "metric"}
    try:
        if not config.OPENWEATHER_USE_ONECALL:
            # Measured: 3.0 returns 401 on the free tier every time. Skipping
            # straight to 2.5 saves a guaranteed-failing round trip per request.
            raise _OneCallSkipped()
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
    except (httpx.HTTPStatusError, _OneCallSkipped) as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            logger.warning(
                "One Call 3.0 unavailable (%s); using 2.5. Unset OPENWEATHER_USE_ONECALL "
                "to skip this call entirely.", _describe(exc),
            )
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
