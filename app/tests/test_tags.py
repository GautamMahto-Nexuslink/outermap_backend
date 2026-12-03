"""Turning OSM tags into response fields."""
import pytest
from outermap.tags import (
    _parse_osm_hours, _resolve_osm_days, _extract_phone, _extract_email,
    _extract_website, _build_amenities, _infer_trail_activity, _trail_status,
    _trail_synonyms, _difficulty, _estimate_duration_min,
)

# ── opening hours ────────────────────────────────────────────────────────────

def test_hours_24_7():
    hours = _parse_osm_hours("24/7")
    assert len(hours) == 7
    assert all(h.open == "00:00" and h.close == "23:59" for h in hours)

def test_hours_weekday_range():
    hours = {h.day: h for h in _parse_osm_hours("Mo-Fr 08:00-17:00")}
    assert (hours["Monday"].open, hours["Monday"].close) == ("08:00", "17:00")
    assert hours["Saturday"].is_closed

def test_hours_multiple_rules():
    hours = {h.day: h for h in _parse_osm_hours("Mo-Fr 08:00-17:00; Sa 09:00-12:00")}
    assert (hours["Saturday"].open, hours["Saturday"].close) == ("09:00", "12:00")

def test_hours_explicit_off():
    hours = {h.day: h for h in _parse_osm_hours("Mo-Su 06:00-22:00; Tu off")}
    assert hours["Tuesday"].is_closed
    assert not hours["Monday"].is_closed

def test_hours_comma_list():
    hours = {h.day: h for h in _parse_osm_hours("Sa,Su 10:00-16:00")}
    assert hours["Sunday"].open == "10:00"
    assert hours["Monday"].is_closed

@pytest.mark.parametrize("spec", ["sunrise-sunset", "", "nonsense"])
def test_hours_unparseable_is_closed_not_crash(spec):
    assert all(h.is_closed for h in _parse_osm_hours(spec))

def test_resolve_osm_days():
    assert _resolve_osm_days("Mo-We") == ["Monday", "Tuesday", "Wednesday"]
    assert _resolve_osm_days("Sa,Su") == ["Saturday", "Sunday"]
    assert _resolve_osm_days("Xx") == []

# ── contact ──────────────────────────────────────────────────────────────────

def test_contact_extraction_prefers_plain_key():
    assert _extract_phone({"phone": "+1 1", "contact:phone": "+1 2"}) == "+1 1"
    assert _extract_phone({"contact:phone": "+1 2"}) == "+1 2"
    assert _extract_phone({}) is None
    assert _extract_email({"contact:email": "a@b.c"}) == "a@b.c"
    assert _extract_website({"website": "https://x"}) == "https://x"

# ── amenities ────────────────────────────────────────────────────────────────

def test_amenities_dedupe_and_skip_unknown():
    out = _build_amenities(
        [{"amenity": "parking"}, {"amenity": "parking"}, {"amenity": "toilets"},
         {"amenity": "bank"}], {})
    assert out.count("Parking") == 1
    assert "Restrooms" in out
    assert not any("bank" in o.lower() for o in out)

def test_amenities_wheelchair_from_place_tags():
    assert "Wheelchair Accessible" in _build_amenities([], {"wheelchair": "yes"})
    assert "Wheelchair Accessible" not in _build_amenities([], {"wheelchair": "no"})

# ── activity ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tags,name,expected", [
    ({"route": "hiking"}, "X", "Hiking"),
    ({"route": "mtb"}, "X", "Mountain Biking"),
    ({"horse": "designated"}, "Meander Trail", "Horseback Riding"),
    ({"highway": "bridleway"}, "X", "Horseback Riding"),
    ({"bicycle": "designated"}, "X", "Cycling"),
    # foot=designated outranks bicycle=designated: a shared path is a footpath
    ({"bicycle": "designated", "foot": "designated"}, "X", "Hiking"),
    ({}, "Old Bike Loop", "Mountain Biking"),
    ({}, "X", "Hiking"),
])
def test_activity_inference(tags, name, expected):
    assert _infer_trail_activity(tags, name) == expected

# ── status ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tags,expected", [
    ({}, "Open"),
    ({"access": "no"}, "Closed"),
    ({"access": "private"}, "Closed"),
    ({"highway": "construction"}, "Under Maintenance"),
])
def test_trail_status(tags, expected):
    assert _trail_status(tags, None) == expected

# ── synonyms ─────────────────────────────────────────────────────────────────

def test_synonyms_strip_suffix_and_include_alt_names():
    out = _trail_synonyms("Meander Trail", {"alt_name": "Meander Loop"})
    assert "Meander" in out
    assert "Meander Loop" in out
    assert "Meander Trail" not in out          # never echo the name itself

# ── difficulty ───────────────────────────────────────────────────────────────

def test_difficulty_explicit_osm_tags_win():
    assert _difficulty({"sac_scale": "demanding_mountain_hiking"}, 1.0, 10, 15) == "Hard"
    assert _difficulty({"mtb:scale": "4"}, 1.0, 10, 15) == "Hard"
    assert _difficulty({"difficulty": "easy"}, 50.0, 3000, 900) == "Easy"

def test_difficulty_flat_and_long_is_not_hard():
    # The regression this rule was rewritten for: length alone used to say Hard.
    minutes = _estimate_duration_min(16.1, 0, "Hiking")
    assert _difficulty({}, 16.1, 0, minutes) == "Moderate"

def test_difficulty_steep_short_climb_is_hard():
    # 600 m of ascent in 2 km is a 30% grade; the Shenandoah rating alone
    # scores it only ~70, so the gradient floor has to catch it.
    minutes = _estimate_duration_min(2.0, 600, "Hiking")
    assert _difficulty({}, 2.0, 600, minutes) == "Hard"

def test_difficulty_long_steep_is_hard():
    minutes = _estimate_duration_min(7.71, 975, "Hiking")
    assert _difficulty({}, 7.71, 975, minutes) == "Hard"

def test_difficulty_short_stroll_is_easy():
    assert _difficulty({}, 1.0, 50, _estimate_duration_min(1.0, 50, "Hiking")) == "Easy"

def test_difficulty_very_long_flat_is_hard_on_stamina():
    assert _difficulty({}, 32.0, 0, _estimate_duration_min(32.0, 0, "Hiking")) == "Hard"

def test_difficulty_varies_with_activity():
    # Same flat 10 km: slower on foot than on a bike.
    on_foot = _difficulty({}, 10.0, 50, _estimate_duration_min(10.0, 50, "Hiking"))
    cycling = _difficulty({}, 10.0, 50, _estimate_duration_min(10.0, 50, "Cycling"))
    assert on_foot == "Moderate" and cycling == "Easy"

def test_difficulty_is_none_when_nothing_matched():
    # No OSM match means no distance and no climb; claiming "Easy" there was a
    # confident answer built on no data.
    assert _difficulty({}, None, None, None) is None

def test_difficulty_still_set_from_tags_without_distance():
    assert _difficulty({"sac_scale": "alpine_hiking"}, None, None, None) == "Hard"

def test_duration_is_none_when_elevation_unavailable():
    # Climb dominates walking time; a flat-ground guess understates a steep
    # trail badly (Mist Trail read 35 min against a real ~3 h).
    assert _estimate_duration_min(2.35, None, "Hiking", None, {}) is None

def test_duration_still_returned_for_a_measured_flat_trail():
    # gain=0 is a measurement, not a gap, and must still yield a duration.
    assert _estimate_duration_min(5.0, 0, "Hiking", None, {}) > 0

# ── duration ─────────────────────────────────────────────────────────────────

def test_duration_scales_with_distance():
    assert _estimate_duration_min(10.0, 0, "Hiking") > _estimate_duration_min(5.0, 0, "Hiking")

def test_duration_faster_on_horseback_than_on_foot():
    assert _estimate_duration_min(10.0, 0, "Horseback Riding") < _estimate_duration_min(10.0, 0, "Hiking")

def test_duration_climb_costs_time():
    assert _estimate_duration_min(5.0, 500, "Hiking") > _estimate_duration_min(5.0, 0, "Hiking")

def test_duration_sac_scale_slows_the_pace():
    plain = _estimate_duration_min(5.0, 100, "Hiking", None, {})
    technical = _estimate_duration_min(5.0, 100, "Hiking", None, {"sac_scale": "alpine_hiking"})
    assert technical > plain

def test_duration_none_without_distance():
    assert _estimate_duration_min(None, 100, "Hiking") is None

def test_duration_never_zero():
    assert _estimate_duration_min(0.001, 0, "Hiking") >= 1


def test_difficulty_is_none_when_elevation_unknown():
    # gain=None means the elevation lookup failed. Treating that as flat rated
    # Four Mile Trail (1600 m of ascent) as "Easy" — dangerous for a hiking app.
    assert _difficulty({}, 7.71, None, None) is None

def test_difficulty_distinguishes_measured_flat_from_missing():
    # gain == 0 is a measurement and must still produce a rating.
    assert _difficulty({}, 16.1, 0, _estimate_duration_min(16.1, 0, "Hiking")) is not None
