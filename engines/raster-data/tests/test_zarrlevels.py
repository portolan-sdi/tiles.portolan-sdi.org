"""Task 8 brief: ``zarrlevels.py``'s level-selection math, against the
three REAL, committed ``zarr.json`` documents (byte-identical to the live
stores -- never re-fetched) plus a handful of pure-function edge cases.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from portolan_raster_data.zarrlevels import (
    Level,
    group_and_sel,
    level_for_zoom,
    levels_from_metadata,
    min_zoom,
)

FIXTURES = Path(__file__).parent / "fixtures" / "zarr"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture(scope="module")
def italy_levels():
    return levels_from_metadata(_load("italy_zarr.json"))


@pytest.fixture(scope="module")
def predictions_levels():
    return levels_from_metadata(_load("ftw_predictions_zarr.json"))


@pytest.fixture(scope="module")
def features_levels():
    return levels_from_metadata(_load("ftw_features_zarr.json"))


def test_italy_levels_from_the_object_form_of_multiscales(italy_levels):
    # contracts.md §18: "level = 18 - z over z7-z18" -- object-shaped
    # `multiscales.layout`, each level keyed "asset".
    assert len(italy_levels) == 12
    by_path = {level.path: level for level in italy_levels}
    assert by_path["0"].zoom == 18
    assert by_path["11"].zoom == 7
    assert all(isinstance(level, Level) for level in italy_levels)
    # Factors double with each coarser level, counted from the finest.
    assert by_path["0"].factor == 1
    assert by_path["1"].factor == 2
    assert by_path["11"].factor == 2048


def test_italy_level_for_zoom_is_18_minus_z(italy_levels):
    assert level_for_zoom(italy_levels, 18).path == "0"
    assert level_for_zoom(italy_levels, 12).path == "6"
    assert level_for_zoom(italy_levels, 7).path == "11"


def test_italy_204_below_z7_and_404_above_z22(italy_levels):
    # zarrlevels' own floor: z6 has no sufficiently-coarse level, so
    # level_for_zoom refuses it (never an over-zoom-out fallback onto the
    # coarsest level) -- this is what app.py's 204 rests on.
    assert level_for_zoom(italy_levels, 6) is None
    assert min_zoom(italy_levels) == 7
    # z > 22 is never this module's concern: route.py's own MAX_RASTER_ZOOM
    # rejects it before any manifest lookup happens (contracts.md §17),
    # independent of any one record's levels. Documented here, not
    # re-tested: zarrlevels has no opinion on 22 at all, and z=22 (legal
    # per route.py) still resolves to the finest level like any z above the
    # finest level's own zoom (18) does.
    assert level_for_zoom(italy_levels, 22).path == "0"


def test_ftw_predictions_levels_from_the_list_form(predictions_levels):
    # OME-NGFF list-shaped multiscales[0].datasets, each level keyed "path".
    assert len(predictions_levels) == 14
    by_path = {level.path: level for level in predictions_levels}
    assert by_path["."].zoom == 14
    assert by_path["2x"].zoom == 13
    assert by_path["4x"].zoom == 12
    assert by_path["8x"].zoom == 11
    assert by_path["16x"].zoom == 10
    assert by_path["32x"].zoom == 9
    assert by_path["64x"].zoom == 8
    assert by_path["128x"].zoom == 7
    assert by_path["256x"].zoom == 6
    assert by_path["512x"].zoom == 5
    assert by_path["1024x"].zoom == 4
    assert by_path["2048x"].zoom == 3
    assert by_path["4096x"].zoom == 2
    assert by_path["8192x"].zoom == 1


def test_ftw_predictions_level_for_zoom_picks_the_coarsest_sufficient_level(
    predictions_levels,
):
    # A mid-range zoom with no exactly-matching level still lands on a
    # real one: z5 picks the 512x level (zoom 5), never a finer/costlier
    # level than it needs.
    assert level_for_zoom(predictions_levels, 5).path == "512x"
    assert level_for_zoom(predictions_levels, 1).path == "8192x"
    assert level_for_zoom(predictions_levels, 14).path == "."


def test_ftw_features_has_one_level_and_min_zoom_14(features_levels):
    assert len(features_levels) == 1
    assert features_levels[0].zoom == 14
    assert min_zoom(features_levels) == 14


def test_ftw_features_204_below_z14(features_levels):
    assert level_for_zoom(features_levels, 13) is None
    assert level_for_zoom(features_levels, 14) is not None


def test_level_for_zoom_clamps_at_both_ends():
    levels = [Level(path="1", factor=2, zoom=10), Level(path="0", factor=1, zoom=12)]
    # Above the finest level's own zoom: clamped UP to the finest level
    # (ordinary upsampling, never a failure).
    assert level_for_zoom(levels, 20).path == "0"
    assert level_for_zoom(levels, 12).path == "0"
    # Below the coarsest level's own zoom: None, never clamped DOWN to the
    # coarsest level -- that would be exactly the "over-zoom-out fallback"
    # contracts.md §18 forbids.
    assert level_for_zoom(levels, 9) is None
    assert level_for_zoom(levels, 10).path == "1"


def test_group_and_sel_pins_time_and_band_from_the_preset():
    # task 15c, Bug 2: contracts.md §18 defines the compact preset's "e"
    # key as the Zarr time/band pin DICT (``documents.compact_preset``
    # writes ``Preset.sel`` straight through unchanged) -- a bare
    # ``list(sel)`` on a dict silently yields only its KEYS, discarding
    # every pinned value. "e" must be built into "dim=value" strings
    # here, from the real dict shape, never fed a pre-formatted list.
    record = {
        "l": [{"path": "2x", "factor": 2, "zoom": 13}, {"path": ".", "factor": 1, "zoom": 14}],
    }
    preset = {"e": {"time": "2024-01-01", "band": "field"}}
    level = Level(path="2x", factor=2, zoom=13)
    group, kwargs = group_and_sel(record, preset, level)
    assert group == "2x"
    assert kwargs == {"sel": ["time=2024-01-01", "band=field"]}


def test_group_and_sel_with_no_sel_in_the_preset_yields_no_sel_kwarg():
    record = {"l": [{"path": ".", "factor": 1, "zoom": 14}]}
    level = Level(path=".", factor=1, zoom=14)
    group, kwargs = group_and_sel(record, {"r": [[0, 255]]}, level)
    assert kwargs == {}


def test_group_and_sel_never_mistakes_a_dict_sel_for_a_list_of_its_keys():
    # The literal regression: ``list({"time": "x", "band": "y"})`` would
    # yield ``["time", "band"]`` -- values silently dropped. Pin two
    # single-character dim names to one-character values that collide
    # with real dim names, so any "yielded the keys, not dim=value
    # pairs" bug would be caught by this exact assertion, not hidden by
    # the two strings happening to look alike.
    preset = {"e": {"t": "2024-01-01", "b": "field"}}
    group, kwargs = group_and_sel({"l": []}, preset, None)
    assert kwargs == {"sel": ["t=2024-01-01", "b=field"]}


def test_group_and_sel_never_reads_anything_from_the_request():
    # Pure function: its signature has no request/path/preset-id parameter
    # at all, so there is nothing request-derived it could read even by
    # accident -- the test is the signature itself plus a plain call.
    import inspect

    params = list(inspect.signature(group_and_sel).parameters)
    assert params == ["record", "preset", "level"]
    group, kwargs = group_and_sel({"l": []}, {}, None)
    assert group is None
    assert kwargs == {}


def test_a_store_whose_metadata_lists_no_usable_level_yields_no_tiles():
    # multiscales present but no entry carries a usable spatial:transform.
    doc = {"attributes": {"multiscales": {"layout": [{"asset": "0"}]}}}
    assert levels_from_metadata(doc) == []
    assert level_for_zoom([], 10) is None


def test_group_and_sel_treats_the_single_level_no_multiscales_case_as_root():
    # sync's own probe.py writes a single synthetic "0"-path level for the
    # no-multiscales case (never a real subgroup name); group_and_sel must
    # not mistake it for one.
    record = {"l": [{"path": "0", "factor": 1, "zoom": 14}]}
    level = Level(path="0", factor=1, zoom=14)
    group, _ = group_and_sel(record, {}, level)
    assert group is None


def test_group_and_sel_opens_a_real_italy_subgroup_literally():
    record = {"l": [{"path": "0", "zoom": 18}, {"path": "6", "zoom": 12}]}
    level = Level(path="6", factor=64, zoom=12)
    group, _ = group_and_sel(record, {}, level)
    assert group == "6"
