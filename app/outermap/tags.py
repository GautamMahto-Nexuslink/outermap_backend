"""tags."""

import math
import calendar
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from .config import DAYS_FULL, _ACTIVITY_PACE, _AMENITY_LABEL, _DIFFICULTY_WORDS, _MONTHS, _OSM_DAY, _ROUGH_SURFACES, _SAC_DIFFICULTY, _TRAIL_ACTIVITY
from .models import DayHours, Permit, SeasonalClosure, TrailAlert
from .osm import _TRAIL_SUFFIXES
from .elevation import _SAC_SPEED_FACTOR, _grade_adjusted_minutes


# ── OSM parsing helpers ───────────────────────────────────────────────────────

_MONTH_RANGE = re.compile(
    rf"^({'|'.join(_MONTHS)})(?:\s*(\d{{1,2}})(?![:\d]))?"
    rf"(?:\s*-\s*({'|'.join(_MONTHS)})(?:\s*(\d{{1,2}})(?![:\d]))?)?\s*:?\s*"
)


def _parse_osm_hours(oh: str) -> list[DayHours]:
    oh = oh.strip()
    if oh == "24/7":
        return [DayHours(day=d, open="00:00", close="23:59") for d in DAYS_FULL]

    result: dict[str, DayHours] = {d: DayHours(day=d, is_closed=True) for d in DAYS_FULL}
    found = False
    for rule in oh.split(";"):
        # Season prefixes ("May-Oct 08:00-20:00") feed _seasonal_closure; strip them here.
        rule = _MONTH_RANGE.sub("", rule.strip()).strip()
        if not rule or rule.lower() in ("off", "closed"):
            continue
        if rule[0].isdigit():
            days, time_spec = list(DAYS_FULL), rule
        else:
            m = re.match(r'^([A-Za-z,\- ]+)\s+(.+)$', rule)
            if not m:
                continue
            days, time_spec = _resolve_osm_days(m.group(1).strip()), m.group(2).strip()
        if not days:
            continue
        if time_spec.lower() in ("off", "closed"):
            for d in days:
                result[d] = DayHours(day=d, is_closed=True)
            found = True
        else:
            tm = re.match(r'(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})', time_spec)
            if tm:
                close = "23:59" if tm.group(2) == "24:00" else tm.group(2)
                for d in days:
                    result[d] = DayHours(day=d, open=tm.group(1).zfill(5), close=close)
                found = True
    return [result[d] for d in DAYS_FULL] if found else []


def _resolve_osm_days(spec: str) -> list[str]:
    osm_order = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
    days: list[str] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            start, end = [p.strip() for p in part.split("-", 1)]
            if start in osm_order and end in osm_order:
                for code in osm_order[osm_order.index(start): osm_order.index(end) + 1]:
                    if code in _OSM_DAY:
                        days.append(_OSM_DAY[code])
        elif part in _OSM_DAY:
            days.append(_OSM_DAY[part])
    return days


def _summarise_hours(hours: list[DayHours]) -> tuple[Optional[str], Optional[str], str]:
    """Collapse per-day hours into the form's open time, close time and day selector."""
    open_days = [h for h in hours if not h.is_closed and h.open]
    if not open_days:
        return None, None, "All Days"
    open_t, close_t = Counter((h.open, h.close) for h in open_days).most_common(1)[0][0]
    names = [h.day for h in open_days]
    if len(names) == 7:
        label = "All Days"
    elif names == DAYS_FULL[:5]:
        label = "Weekdays"
    elif names == DAYS_FULL[5:]:
        label = "Weekends"
    else:
        label = ", ".join(names)
    return open_t, close_t, label


def _shift_md(md: tuple[int, int], days: int) -> tuple[int, int]:
    d = date(2001, *md) + timedelta(days=days)
    return d.month, d.day


def _seasonal_closure(tags: dict) -> Optional[tuple[date, date]]:
    """Next (or current) closure period from opening_hours month ranges.

    "Nov-Mar off" is a closure directly; "May 15-Oct 15 ..." is an open season,
    so the closure is the rest of the year.
    """
    open_ranges: list[tuple[tuple[int, int], tuple[int, int]]] = []
    closed_ranges: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for rule in tags.get("opening_hours", "").split(";"):
        rule = rule.strip()
        m = _MONTH_RANGE.match(rule)
        if not m:
            continue
        sm = _MONTHS.index(m.group(1)) + 1
        em = _MONTHS.index(m.group(3)) + 1 if m.group(3) else sm
        sd = int(m.group(2)) if m.group(2) else 1
        ed = int(m.group(4)) if m.group(4) else calendar.monthrange(2001, em)[1]
        rest = rule[m.end():].strip().lower()
        (closed_ranges if rest in ("off", "closed") else open_ranges).append(((sm, sd), (em, ed)))

    if closed_ranges:
        start, end = closed_ranges[0]
    elif open_ranges:
        season_start, season_end = open_ranges[0]
        if season_start == (1, 1) and season_end == (12, 31):
            return None
        start, end = _shift_md(season_end, 1), _shift_md(season_start, -1)
    else:
        return None

    today = date.today()
    for year in (today.year - 1, today.year, today.year + 1):
        end_year = year if end >= start else year + 1
        s = date(year, start[0], min(start[1], calendar.monthrange(year, start[0])[1]))
        e = date(end_year, end[0], min(end[1], calendar.monthrange(end_year, end[0])[1]))
        if e >= today:
            return s, e
    return None


def _closure_model(closure: Optional[tuple[date, date]]) -> SeasonalClosure:
    if not closure:
        return SeasonalClosure()
    return SeasonalClosure(start_date=closure[0].isoformat(), end_date=closure[1].isoformat())


def _is_closed(tags: dict, closure: Optional[tuple[date, date]]) -> bool:
    if tags.get("access") in ("no", "private") or tags.get("disused") == "yes":
        return True
    return bool(closure and closure[0] <= date.today() <= closure[1])


def _extract_phone(tags: dict) -> Optional[str]:
    return tags.get("phone") or tags.get("contact:phone")


def _extract_email(tags: dict) -> Optional[str]:
    return tags.get("email") or tags.get("contact:email")


def _extract_website(tags: dict) -> Optional[str]:
    return tags.get("website") or tags.get("contact:website") or tags.get("url")


def _city_region(
    address: dict, settlement: Optional[str], nearby_wiki_titles: list[str]
) -> Optional[str]:
    """Town for the City / Region field. Parks rarely sit inside a town boundary,
    so after the address and OSM place nodes, fall back to the closest nearby
    Wikipedia article titled "<Town>, <State>" (geosearch is distance-sorted)."""
    for key in ("city", "town", "village", "hamlet", "municipality"):
        if address.get(key):
            return address[key]
    if settlement:
        return settlement
    if state := address.get("state"):
        for title in nearby_wiki_titles:
            if m := re.fullmatch(rf"([^,()]+), {re.escape(state)}", title):
                return m.group(1)
    return address.get("county")


def _build_amenities(amenity_list: list[dict], place_tags: dict) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for tags in amenity_list:
        for key in ("amenity", "leisure", "tourism"):
            label = _AMENITY_LABEL.get(tags.get(key, ""))
            if label and label not in seen:
                seen.add(label)
                result.append(label)
    if place_tags.get("wheelchair") in ("yes", "designated"):
        result.append("Wheelchair Accessible")
    return result


def _build_permits(
    tags: dict, amenity_list: list[dict], overview: Optional[str]
) -> list[Permit]:
    permits: list[Permit] = []
    if tags.get("fee") == "yes" or tags.get("charge"):
        permits.append(Permit(
            name="Entrance Fee / Vehicle Permit",
            description=(f"Charge: {tags['charge']}." if tags.get("charge")
                         else "An entrance fee or vehicle permit is charged to enter."),
            required=True,
            source="OpenStreetMap",
        ))
    if tags.get("access") == "permit" or tags.get("permit"):
        permits.append(Permit(
            name="Access Permit",
            description=tags.get("permit") if tags.get("permit") not in (None, "yes")
            else "A permit is required for access.",
            required=True,
            source="OpenStreetMap",
        ))
    reservations = {
        t.get("reservation") for t in amenity_list
        if t.get("tourism") in ("camp_site", "caravan_site")
    }
    if reservations & {"required", "yes", "recommended"}:
        required = "required" in reservations
        permits.append(Permit(
            name="Camping Reservation",
            description=("Campsites require a reservation." if required
                         else "Reservations are recommended for campsites."),
            required=required,
            source="OpenStreetMap",
        ))
    if overview:
        for sentence in re.split(r"(?<=[.!?])\s+", overview):
            if re.search(r"\bpermits?\b|\bpass(es)?\b", sentence, re.IGNORECASE):
                permits.append(Permit(
                    name="Permit (from Wikipedia)",
                    description=sentence.strip(),
                    required=False,
                    source="Wikipedia",
                ))
    return permits


def _infer_trail_activity(tags: dict, name: str) -> str:
    for key in ("route", "sport", "piste:type"):
        act = _TRAIL_ACTIVITY.get(tags.get(key, ""))
        if act:
            return act
    if "mtb:scale" in tags or tags.get("mtb") == "designated":
        return "Mountain Biking"
    highway = tags.get("highway", "")
    if highway == "cycleway" or (tags.get("bicycle") == "designated" and tags.get("foot") != "designated"):
        return "Cycling"
    if highway == "bridleway" or tags.get("horse") == "designated":
        return "Horseback Riding"
    lower = f"{name} {tags.get('name', '')}".lower()
    for kw, act in [("bike", "Mountain Biking"), ("cycle", "Cycling"),
                     ("run", "Trail Running"), ("horse", "Horseback Riding"),
                     ("ski", "Skiing"), ("climb", "Rock Climbing")]:
        if kw in lower:
            return act
    return "Hiking"


_DIFFICULTY_ORDER = {"Easy": 0, "Moderate": 1, "Hard": 2}


def _difficulty(
    tags: dict, km: Optional[float], gain: Optional[int], minutes: Optional[int] = None
) -> Optional[str]:
    """Easy / Moderate / Hard, preferring whatever OSM states outright."""
    if sac := tags.get("sac_scale"):
        return _SAC_DIFFICULTY.get(sac, "Hard")
    if mtb := tags.get("mtb:scale"):
        level = int(mtb[0]) if mtb[:1].isdigit() else 0
        return "Easy" if level <= 1 else "Moderate" if level == 2 else "Hard"
    for key in ("difficulty", "piste:difficulty"):
        if label := _DIFFICULTY_WORDS.get(tags.get(key, "").lower()):
            return label
    if km is None or gain is None:
        # No distance means nothing matched in OSM; no gain means the elevation
        # lookup failed. Either way there is no basis for a rating, and the
        # rating is driven by climb: treating unknown climb as flat graded Four
        # Mile Trail — 1600 m of ascent — as "Easy". A missing value is safe,
        # a wrong one is not. Note gain == 0 is a measurement, not a gap.
        return None

    # Shenandoah rating, the scale the US park services use:
    #     sqrt(2 x elevation gain in feet x distance in miles)
    # Climb and length multiply rather than being tested separately, so a flat
    # path never becomes strenuous on length alone. The old rule OR-ed three
    # independent thresholds, which graded a dead-flat 10-mile stroll as Hard.
    miles = km * 0.621371
    gain_ft = (gain or 0) * 3.28084
    rating = math.sqrt(2 * gain_ft * miles)
    effort = "Hard" if rating > 100 else "Moderate" if rating > 50 else "Easy"

    # The rating assumes a sane gradient and under-rates short brutal climbs:
    # 600 m of ascent packed into 2 km scores only 70, yet it is a 30% grade.
    per_km = (gain or 0) / km if km else 0
    steepness = "Hard" if per_km >= 200 else "Moderate" if per_km >= 100 else "Easy"

    # …and length tires you out even when flat, which the rating also ignores.
    # Time on foot covers that, and already reflects the activity's own pace.
    stamina = "Easy"
    if minutes is not None:
        stamina = "Hard" if minutes > 300 else "Moderate" if minutes > 120 else "Easy"

    return max(effort, steepness, stamina, key=_DIFFICULTY_ORDER.__getitem__)


def _estimate_duration_min(
    km: Optional[float],
    gain: Optional[int],
    activity: str,
    profiles: Optional[list[tuple[float, list[float]]]] = None,
    tags: Optional[dict] = None,
) -> Optional[int]:
    """Minutes to travel the trail at `activity` pace.

    Prefers the measured elevation profile (Tobler, per segment); falls back to
    the flat climb penalty when no profile was fetched.
    """
    if km is None:
        return None
    if gain is None and not profiles:
        # No elevation data at all (the lookup failed, or nothing matched).
        # Climb dominates walking time, so a flat-ground figure would be a
        # severe underestimate on a steep trail — Mist Trail came out at
        # 35 min against a real ~3 h. Better to report nothing.
        return None
    speed, per_100m = _ACTIVITY_PACE.get(activity, _ACTIVITY_PACE["Hiking"])
    speed *= _SAC_SPEED_FACTOR.get((tags or {}).get("sac_scale", ""), 1.0)

    if profiles and (minutes := _grade_adjusted_minutes(profiles, speed)) is not None:
        return max(1, round(minutes))
    return max(1, round(km / speed * 60 + (gain or 0) / 100 * per_100m))


def _trail_status(tags: dict, closure: Optional[tuple[date, date]]) -> str:
    if _is_closed(tags, closure):
        return "Closed"
    if tags.get("highway") == "construction" or "construction" in tags:
        return "Under Maintenance"
    return "Open"


def _trail_synonyms(name: str, tags: dict) -> list[str]:
    cands = [tags.get(k) for k in ("name", "alt_name", "old_name", "short_name",
                                   "official_name", "loc_name", "ref")]
    cands.append(_TRAIL_SUFFIXES.sub("", name).strip())
    out: list[str] = []
    seen = {name.lower()}
    for c in cands:
        for piece in (c or "").split(";"):
            piece = piece.strip()
            if piece and piece.lower() not in seen:
                seen.add(piece.lower())
                out.append(piece)
    return out


def _trail_overview(
    name: str, location: str, activity: str, distance: Optional[float], unit: str,
    gain: Optional[int], difficulty: Optional[str], tags: dict,
) -> str:
    size = ""
    if distance:
        size = f"{distance:g}-{'mile' if unit == 'miles' else 'km'} "
    # difficulty is None when nothing matched in OSM; the sentence just drops
    # the adjective rather than inventing one.
    grade = f"{difficulty.lower()} " if difficulty else ""
    lead = f"{size}{grade}{activity.lower()} trail"
    article = "an" if lead[0] in "aeiou8" else "a"
    text = f"{name} is {article} {lead} in {location}."
    if tags.get("from") and tags.get("to"):
        text += f" It runs from {tags['from']} to {tags['to']}."
    if surface := tags.get("surface"):
        text += f" The surface is mostly {surface.replace('_', ' ')}."
    if gain is not None:
        text += " It is mostly flat." if gain < 5 else f" It has about {gain} m of elevation gain."
    return text


def _trail_alerts(tags: dict, closure: Optional[tuple[date, date]]) -> list[TrailAlert]:
    alerts: list[TrailAlert] = []
    access = tags.get("access", "")
    if access in ("no", "private"):
        alerts.append(TrailAlert(alert_type="Access Restriction",
                                 note=f"Closed to public access (OpenStreetMap access={access})."))
    elif access in ("permit", "permissive", "destination"):
        alerts.append(TrailAlert(alert_type="Access Restriction",
                                 note=f"Access is limited (OpenStreetMap access={access})."))
    if tags.get("highway") == "construction" or "construction" in tags:
        alerts.append(TrailAlert(alert_type="Construction",
                                 note="Parts of this trail are under construction."))
    if closure:
        alerts.append(TrailAlert(
            alert_type="Seasonal Closure",
            note=f"Closed {closure[0]:%b %d, %Y} – {closure[1]:%b %d, %Y}.",
        ))
    if tags.get("trail_visibility") in ("bad", "horrible", "no"):
        alerts.append(TrailAlert(alert_type="Poor Trail Marking",
                                 note="The trail is faint or poorly marked in places."))
    if tags.get("surface") in _ROUGH_SURFACES:
        alerts.append(TrailAlert(alert_type="Rough Surface",
                                 note=f"Surface is {tags['surface']}; expect uneven footing."))
    if tags.get("dog") == "no":
        alerts.append(TrailAlert(alert_type="Pets", note="Dogs are not allowed on this trail."))
    elif tags.get("dog") == "leashed":
        alerts.append(TrailAlert(alert_type="Pets", note="Dogs must be kept on a leash."))
    if tags.get("fee") == "yes":
        alerts.append(TrailAlert(alert_type="Fee Required", note="A fee is charged to use this trail."))
    banned = [label for key, label in (("bicycle", "bicycles"), ("horse", "horses"),
                                       ("foot", "pedestrians")) if tags.get(key) == "no"]
    if banned:
        alerts.append(TrailAlert(alert_type="Use Restriction",
                                 note=f"No {', '.join(banned)} allowed."))
    return alerts
