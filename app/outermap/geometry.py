"""geometry."""

import math
from typing import Any, Optional


# ── Geometry helpers ──────────────────────────────────────────────────────────

def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))


def _line_length_m(line: list[tuple[float, float]]) -> float:
    return sum(_haversine_m(*a, *b) for a, b in zip(line, line[1:]))


def _dist_to_line_m(lat: float, lng: float, line: list[tuple[float, float]]) -> float:
    """Distance from a point to a polyline, using a local flat projection."""
    kx = 111320 * math.cos(math.radians(lat))
    ky = 110540
    pts = [((p[1] - lng) * kx, (p[0] - lat) * ky) for p in line]
    if len(pts) == 1:
        return math.hypot(*pts[0])
    best = math.inf
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dx, dy = bx - ax, by - ay
        seg = dx * dx + dy * dy
        t = 0.0 if seg == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg))
        best = min(best, math.hypot(ax + t * dx, ay + t * dy))
    return best


def _resample(line: list[tuple[float, float]], n: int) -> list[tuple[float, float]]:
    """Return n points spaced evenly along a polyline (endpoints included)."""
    cum = [0.0]
    for a, b in zip(line, line[1:]):
        cum.append(cum[-1] + _haversine_m(*a, *b))
    total = cum[-1]
    if n < 2 or total == 0:
        return [line[0], line[-1]]
    out: list[tuple[float, float]] = []
    j = 0
    for k in range(n):
        target = total * k / (n - 1)
        while j < len(cum) - 2 and cum[j + 1] < target:
            j += 1
        span = cum[j + 1] - cum[j] or 1.0
        t = (target - cum[j]) / span
        (la, lo), (lb, lob) = line[j], line[j + 1]
        out.append((la + (lb - la) * t, lo + (lob - lo) * t))
    return out


def _inside(lat: float, lng: float, lines: list[list[tuple[float, float]]]) -> bool:
    """Ray-casting point-in-polygon over a boundary's segments. Works on the raw
    outer/inner member ways of a multipolygon without assembling rings."""
    inside = False
    for line in lines:
        for (ay, ax), (by, bx) in zip(line, line[1:]):
            if (ay > lat) != (by > lat) and lng < ax + (lat - ay) * (bx - ax) / (by - ay):
                inside = not inside
    return inside


def _element_center(el: dict) -> Optional[tuple[float, float]]:
    if "lat" in el:
        return el["lat"], el["lon"]
    if "center" in el:
        return el["center"]["lat"], el["center"]["lon"]
    pts = [p for line in _element_lines(el) for p in line]
    if not pts:
        return None
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def _pad_bbox(bbox: tuple[float, float, float, float], metres: float) -> tuple[float, float, float, float]:
    s, w, n, e = bbox
    dlat = metres / 111320
    dlng = dlat / max(math.cos(math.radians((s + n) / 2)), 0.01)
    return s - dlat, w - dlng, n + dlat, e + dlng


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    s, w, n, e = bbox
    return (n - s) * (e - w)


def _in_bbox(lat: float, lng: float, bbox: tuple[float, float, float, float]) -> bool:
    s, w, n, e = bbox
    return s <= lat <= n and w <= lng <= e


def _element_lines(el: dict) -> list[list[tuple[float, float]]]:
    """Polylines of a way, or of a relation's way members. Overpass marks points
    clipped by the output bbox as null, so lines are split at those gaps."""
    if el.get("type") == "way":
        geoms = [el.get("geometry")]
    else:
        geoms = [m.get("geometry") for m in el.get("members", []) if m.get("type") == "way"]
    lines: list[list[tuple[float, float]]] = []
    for geom in geoms:
        line: list[tuple[float, float]] = []
        for p in geom or []:
            if p:
                line.append((p["lat"], p["lon"]))
            else:
                if len(line) > 1:
                    lines.append(line)
                line = []
        if len(line) > 1:
            lines.append(line)
    return lines
