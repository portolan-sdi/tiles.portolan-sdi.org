"""Tests for ``portolan_raster_data.route`` (task 5 brief): parsing
``/raster`` request paths (``docs/contracts.md`` §2, §17). Pure grammar,
no manifest, no I/O -- every case here must run in milliseconds."""

from __future__ import annotations

import pytest

from portolan_raster_data.route import (
    MAX_RASTER_ZOOM,
    RASTER_EXTENSIONS,
    SEGMENT_RE,
    RasterPath,
    parse_raster_path,
)


def test_parses_a_collection_tile():
    result = parse_raster_path("/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png")
    assert result == RasterPath(
        kind="tile",
        prefix_segments=("wb-fwi", "fwi-rp10"),
        preset="fwi",
        z=4,
        x=8,
        y=5,
        ext="png",
    )


def test_parses_a_deep_collection_path():
    result = parse_raster_path(
        "/raster/global-mangrove-watch/annual-extent/extent-raster/classes/4/8/5.webp"
    )
    assert result == RasterPath(
        kind="tile",
        prefix_segments=("global-mangrove-watch", "annual-extent", "extent-raster"),
        preset="classes",
        z=4,
        x=8,
        y=5,
        ext="webp",
    )


def test_parses_an_asset_tile():
    result = parse_raster_path("/raster/copernicus-dem/glo-30-2024-1/dem/overview/4/8/5.png")
    assert result == RasterPath(
        kind="tile",
        prefix_segments=("copernicus-dem", "glo-30-2024-1", "dem"),
        preset="overview",
        z=4,
        x=8,
        y=5,
        ext="png",
    )


def test_a_step_segment_is_offered_as_a_candidate_without_being_assumed():
    # task 6 (contracts.md §17's two-lookup rule): the one right-anchored
    # reading already carries everything a step-bearing path needs. This
    # does not assert the path *is* a step -- that distinction is Task 7's
    # resolve.py, picking by lookup -- only that the candidate step reads
    # out of the same preset/prefix_segments fields as any other path.
    parsed = parse_raster_path("/raster/cat/col/natural/2025.Q4/8/1/2.png")
    assert parsed is not None and parsed.kind == "tile"
    assert parsed.preset == "2025.Q4"
    assert parsed.prefix_segments == ("cat", "col", "natural")


def test_a_path_with_no_step_parses_exactly_as_it_does_today():
    parsed = parse_raster_path("/raster/cat/col/natural/8/1/2.png")
    assert parsed is not None
    assert parsed.preset == "natural" and parsed.prefix_segments == ("cat", "col")


def test_parses_tilejson_and_info():
    tilejson = parse_raster_path("/raster/wb-fwi/fwi-rp10/fwi/tilejson.json")
    assert tilejson == RasterPath(
        kind="tilejson",
        prefix_segments=("wb-fwi", "fwi-rp10"),
        preset="fwi",
        z=None,
        x=None,
        y=None,
        ext=None,
    )

    info = parse_raster_path("/raster/copernicus-dem/glo-30-2024-1/dem/info")
    assert info == RasterPath(
        kind="info",
        prefix_segments=("copernicus-dem", "glo-30-2024-1", "dem"),
        preset=None,
        z=None,
        x=None,
        y=None,
        ext=None,
    )

    # The info row has no {preset} segment at all (contracts.md §2: "no
    # {preset} segment") -- a two-segment, no-asset collection works too.
    info_no_asset = parse_raster_path("/raster/wb-fwi/fwi-rp10/info")
    assert info_no_asset == RasterPath(
        kind="info",
        prefix_segments=("wb-fwi", "fwi-rp10"),
        preset=None,
        z=None,
        x=None,
        y=None,
        ext=None,
    )


_INVALID_PATHS = [
    "/raster/a/b/c/4/8/5.jpg",
    "/raster/a/b/c/4/8/5.jpeg",
    "/raster/a/b/c/4/8/5@2x.png",
    "/raster/a/b/c/4/8/5.tif",
    "/raster/a/b/c/23/8/5.png",
    "/raster/a/b/c/4/16/5.png",
    "/raster/a/b/c/4/08/5.png",
    "/raster/a/b/4/8/5.png",  # too few segments
    "/raster/a/b/c%2Fd/4/8/5.png",
    "/raster/a/../c/4/8/5.png",
    "/raster/a//c/4/8/5.png",
    "/raster/a/b/c\\d/4/8/5.png",
    "/raster/a/b/c/4/8/5.png\x00",
    "/raster/a/b/c/statistics/4/8/5.png",
    "/raster/a/b/c/4/8/5.png/../../etc/passwd",
    "/raster/",
    "/raster",
    "",
    "/vector/a/b/4/8/5.png",
    "/raster/" + "a" * 1100,  # a 1,100-character path
    "/raster/a/b/c/4/8/5\x01.png",  # a path with a control character
]


@pytest.mark.parametrize("path", _INVALID_PATHS)
def test_rejects_every_malformed_or_out_of_grammar_path(path):
    assert parse_raster_path(path) is None


@pytest.mark.parametrize(
    "path",
    [
        "/raster/a/b/crop/4/8/5.png",
        "/raster/a/b/preview/4/8/5.png",
        "/raster/a/b/part/4/8/5.png",
        "/raster/a/b/point/4/8/5.png",
        "/raster/a/b/feature/4/8/5.png",
        "/raster/a/b/bbox/4/8/5.png",
    ],
)
def test_rejects_titiler_s_other_reserved_dynamic_endpoint_names_as_a_preset(path):
    # contracts.md §17/§2: "statistics, crop, preview, part, point,
    # feature and bbox are 404 at the edge and not registered on the
    # factory" -- none of titiler's non-tile sibling endpoints to "info"
    # may ever occupy the {preset} position.
    assert parse_raster_path(path) is None


def test_max_raster_zoom_and_extensions_are_the_documented_values():
    assert MAX_RASTER_ZOOM == 22
    assert RASTER_EXTENSIONS == ("png", "webp")


def test_segment_re_matches_the_edge_grammar():
    assert SEGMENT_RE.fullmatch("wb-fwi_v2.1~a:b@c") is not None
    assert SEGMENT_RE.fullmatch("a/b") is None
    assert SEGMENT_RE.fullmatch("") is None
    assert SEGMENT_RE.fullmatch("a b") is None
