"""Distance, resampling and bounding-box maths."""
import math
import pytest
from outermap.geometry import (
    _haversine_m, _line_length_m, _dist_to_line_m, _resample,
    _inside, _element_center, _pad_bbox, _bbox_area, _in_bbox, _element_lines,
)

def test_haversine_known_distance():
    # One degree of latitude is ~111.2 km anywhere on the globe.
    assert _haversine_m(0, 0, 1, 0) == pytest.approx(111_195, rel=0.01)

def test_haversine_is_symmetric_and_zero_for_same_point():
    assert _haversine_m(48.7, -96.6, 48.7, -96.6) == 0
    assert _haversine_m(1, 2, 3, 4) == pytest.approx(_haversine_m(3, 4, 1, 2))

def test_line_length_sums_segments():
    line = [(0.0, 0.0), (0.0, 1.0), (0.0, 2.0)]
    assert _line_length_m(line) == pytest.approx(2 * _haversine_m(0, 0, 0, 1))

def test_line_length_degenerate():
    assert _line_length_m([]) == 0
    assert _line_length_m([(1.0, 2.0)]) == 0

def test_dist_to_line_zero_on_the_line():
    assert _dist_to_line_m(0.0, 0.5, [(0.0, 0.0), (0.0, 1.0)]) == pytest.approx(0, abs=50)

def test_dist_to_line_offset():
    d = _dist_to_line_m(0.01, 0.5, [(0.0, 0.0), (0.0, 1.0)])
    assert d == pytest.approx(1112, rel=0.05)

def test_resample_returns_requested_count_and_keeps_endpoints():
    line = [(0.0, 0.0), (0.0, 1.0)]
    out = _resample(line, 5)
    assert len(out) == 5
    assert out[0] == pytest.approx(line[0]) and out[-1] == pytest.approx(line[-1])

def test_resample_is_evenly_spaced():
    # The duration maths divides length by (n-1); that is only valid if the
    # points really are evenly spaced.
    out = _resample([(0.0, 0.0), (0.0, 1.0)], 11)
    gaps = [_haversine_m(*a, *b) for a, b in zip(out, out[1:])]
    assert max(gaps) == pytest.approx(min(gaps), rel=0.01)

def test_resample_degenerate_inputs():
    assert len(_resample([(0.0, 0.0), (0.0, 1.0)], 1)) == 2
    assert len(_resample([(1.0, 1.0), (1.0, 1.0)], 5)) == 2

def test_bbox_helpers():
    bbox = (0.0, 0.0, 1.0, 1.0)
    assert _bbox_area(bbox) == pytest.approx(1.0)
    assert _in_bbox(0.5, 0.5, bbox) and not _in_bbox(2.0, 2.0, bbox)
    padded = _pad_bbox(bbox, 1000)
    assert padded[0] < bbox[0] and padded[2] > bbox[2]

def test_element_center_prefers_explicit_center():
    assert _element_center({"center": {"lat": 1.0, "lon": 2.0}}) == (1.0, 2.0)
    assert _element_center({"lat": 3.0, "lon": 4.0}) == (3.0, 4.0)
    assert _element_center({}) is None

def test_element_lines_reads_way_geometry():
    el = {"type": "way", "geometry": [{"lat": 0.0, "lon": 0.0}, {"lat": 0.0, "lon": 1.0}]}
    assert _element_lines(el) == [[(0.0, 0.0), (0.0, 1.0)]]
    assert _element_lines({}) == []

def test_element_lines_reads_relation_members():
    rel = {"type": "relation", "members": [
        {"type": "way", "geometry": [{"lat": 0.0, "lon": 0.0}, {"lat": 0.0, "lon": 1.0}]},
        {"type": "node", "geometry": None},
    ]}
    assert _element_lines(rel) == [[(0.0, 0.0), (0.0, 1.0)]]

def test_element_lines_splits_at_clipped_points():
    # Overpass emits null for points outside the output bbox; a line must not
    # be joined across the gap or it would measure a shortcut that isn't there.
    el = {"type": "way", "geometry": [
        {"lat": 0.0, "lon": 0.0}, {"lat": 0.0, "lon": 1.0}, None,
        {"lat": 5.0, "lon": 5.0}, {"lat": 5.0, "lon": 6.0},
    ]}
    assert _element_lines(el) == [[(0.0, 0.0), (0.0, 1.0)], [(5.0, 5.0), (5.0, 6.0)]]

def test_element_lines_drops_single_point_fragments():
    el = {"type": "way", "geometry": [{"lat": 0.0, "lon": 0.0}, None, {"lat": 1.0, "lon": 1.0}]}
    assert _element_lines(el) == []

def test_inside_detects_enclosure():
    square = [[(0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0), (0.0, 0.0)]]
    assert _inside(0.5, 0.5, square)
    assert not _inside(5.0, 5.0, square)
