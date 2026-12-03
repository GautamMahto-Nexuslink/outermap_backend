import asyncio
import time
"""elevation."""

import math
from typing import Any, Optional
import httpx
from .config import _HEADERS
from .runtime import _cache_upstream, _describe, _slot, logger
from .geometry import _line_length_m, _resample


# ── Elevation (Open-Meteo, Copernicus 90 m DEM) ───────────────────────────────

# Open-Meteo is the primary source but enforces a daily quota ("Daily API
# request limit exceeded"), which no amount of retrying gets past. Without a
# second source, exhausting it leaves elevation gain, duration and difficulty
# all null for the rest of the day.
_ELEVATION_SOURCES = (
    ("open-meteo", "https://api.open-meteo.com/v1/elevation"),
    ("opentopodata", "https://api.opentopodata.org/v1/srtm30m"),
)


# OpenTopoData's public endpoint allows one call per second. Trails are looked
# up in parallel, so without pacing most of the fallback calls are rejected too.
_ELEVATION_MIN_INTERVAL = 1.1
_elevation_last_call = [0.0]


async def _lookup_elevations(
    client: httpx.AsyncClient, points: list[tuple[float, float]]
) -> list[float]:
    """Elevations for `points`, trying each provider in turn."""
    for name, url in _ELEVATION_SOURCES:
        try:
            if name != "open-meteo":
                # Serialised and spaced, so parallel trails queue rather than
                # all bounce off the per-second limit.
                async with _slot("elevation"):
                    wait = _ELEVATION_MIN_INTERVAL - (time.monotonic() - _elevation_last_call[0])
                    if wait > 0:
                        await asyncio.sleep(wait)
                    _elevation_last_call[0] = time.monotonic()
            if name == "open-meteo":
                params = {
                    "latitude": ",".join(f"{p[0]:.5f}" for p in points),
                    "longitude": ",".join(f"{p[1]:.5f}" for p in points),
                }
            else:
                params = {"locations": "|".join(f"{p[0]:.5f},{p[1]:.5f}" for p in points)}
            resp = await client.get(url, params=params, headers=_HEADERS)
            resp.raise_for_status()
            data = resp.json()
            values = (
                data.get("elevation", [])
                if name == "open-meteo"
                else [r.get("elevation") for r in data.get("results", [])]
            )
            if len(values) == len(points) and all(v is not None for v in values):
                return [float(v) for v in values]
            logger.info("elevation source %s returned %d values for %d points",
                        name, len(values), len(points))
        except Exception as exc:
            # Only informational: the next source still has a chance. One
            # warning per recovered failure would drown the real ones.
            logger.info("elevation source %s failed: %s", name, _describe(exc))
    logger.warning("every elevation source failed for %d points", len(points))
    return []


@_cache_upstream
async def _fetch_elevations(
    client: httpx.AsyncClient, lines: list[list[tuple[float, float]]], max_points: int = 100
) -> list[tuple[float, list[float]]]:
    """Sample up to 100 points along the trail; return (line length m, profile) pairs.

    The length travels with each profile because the samples are evenly spaced
    along it, so length / (samples - 1) is the horizontal step between readings
    — which is what turns a profile into a gradient.
    """
    if not lines:
        return []
    lines = sorted(lines, key=_line_length_m, reverse=True)[:30]
    lengths = [_line_length_m(ln) for ln in lines]
    total = sum(lengths) or 1.0
    budget = max_points - 2 * len(lines)
    samples = [_resample(ln, 2 + int(budget * length / total)) for ln, length in zip(lines, lengths)]
    flat = [p for s in samples for p in s]
    elev = await _lookup_elevations(client, flat)
    if len(elev) != len(flat):
        return []
    profiles, i = [], 0
    for length, s in zip(lengths, samples):
        profiles.append((length, elev[i: i + len(s)]))
        i += len(s)
    return profiles


def _smooth(profile: list[float], window: int = 3) -> list[float]:
    """Moving average over `window` samples, to damp DEM noise before use."""
    if window < 2 or len(profile) < 3:
        return profile
    half = window // 2
    return [
        sum(chunk) / len(chunk)
        for i in range(len(profile))
        if (chunk := profile[max(0, i - half): i + half + 1])
    ]


def _elevation_gain(profile: list[float], threshold: float = 8.0) -> float:
    """Total climb, ignoring wiggles under `threshold` m (DEM noise).

    The threshold is applied symmetrically: a descent must also exceed it
    before it moves the reference. Resetting on any descent, however small,
    let noise through — each 1 m dip re-armed the climb counter, so a flat
    valley loop measured 346 m of gain against a real ~60 m.
    """
    if not profile:
        return 0.0
    gain, ref = 0.0, profile[0]
    for e in profile[1:]:
        if e - ref >= threshold:
            gain += e - ref
            ref = e
        elif ref - e >= threshold:
            ref = e
    return gain


# Tobler's hiking function: walking speed falls off exponentially with slope,
# peaking slightly downhill (-5% grade). Normalised so flat ground scores 1.0,
# which keeps each activity's configured speed as its flat-ground speed.
_TOBLER_FLAT = math.exp(-3.5 * 0.05)
# Technical terrain slows you down beyond what gradient alone explains.
_SAC_SPEED_FACTOR = {
    "hiking": 1.0,
    "mountain_hiking": 0.85,
    "demanding_mountain_hiking": 0.70,
    "alpine_hiking": 0.60,
    "demanding_alpine_hiking": 0.50,
    "difficult_alpine_hiking": 0.40,
}


def _grade_adjusted_minutes(
    profiles: list[tuple[float, list[float]]], speed_kmh: float
) -> Optional[float]:
    """Walking time over the real elevation profile, segment by segment.

    Replaces a flat "+N minutes per 100 m climbed" penalty, which charges the
    same for 100 m spread over 10 km as for 100 m up a staircase, and credits
    nothing for descending.
    """
    minutes, used = 0.0, False
    for length_m, profile in profiles:
        if length_m <= 0 or len(profile) < 2:
            continue
        profile = _smooth(profile)
        step_m = length_m / (len(profile) - 1)
        if step_m <= 0:
            continue
        for a, b in zip(profile, profile[1:]):
            slope = (b - a) / step_m
            factor = math.exp(-3.5 * abs(slope + 0.05)) / _TOBLER_FLAT
            minutes += (step_m / 1000) / max(speed_kmh * factor, 0.3) * 60
            used = True
    return minutes if used else None
