"""Task 8 brief: the Zarr branch's level selection, group/CRS handling,
and cache keying -- against the real app, offline, through the tiny local
fixtures ``tests/fixtures/make_fixtures.py`` writes."""

from __future__ import annotations

from conftest import (
    COARSE_TILE,
    GOOD_TILE,
    ZARR_4D_ID,
    ZARR_CRS_BUG_ID,
    ZARR_ID,
)
from fastapi.testclient import TestClient


def test_200_from_the_fine_level_and_200_from_the_coarse_level(loaded_app):
    client = TestClient(loaded_app)
    fz, fx, fy = GOOD_TILE
    cz, cx, cy = COARSE_TILE

    fine = client.get(f"/raster/{ZARR_ID}/default/{fz}/{fx}/{fy}.png")
    assert fine.status_code == 200
    assert len(fine.content) > 0

    coarse = client.get(f"/raster/{ZARR_ID}/default/{cz}/{cx}/{cy}.png")
    assert coarse.status_code == 200
    assert len(coarse.content) > 0


def test_the_reader_cache_keys_on_group_and_sel(loaded_app):
    """The fine (root, group=None) and coarse (group="1") levels of the
    *same* record/preset are two distinct cache entries -- never
    collapsed onto one just because they share a ``read_url`` (task 8
    brief: cache key becomes ``(url, group, sel)``)."""
    client = TestClient(loaded_app)
    fz, fx, fy = GOOD_TILE
    cz, cx, cy = COARSE_TILE
    cache = loaded_app.state.cache

    client.get(f"/raster/{ZARR_ID}/default/{fz}/{fx}/{fy}.png")
    client.get(f"/raster/{ZARR_ID}/default/{cz}/{cx}/{cy}.png")

    assert cache.opens == 2
    assert len(cache) == 2

    # A second request against the fine level is a cache hit, not a
    # third open.
    client.get(f"/raster/{ZARR_ID}/default/{fz}/{fx}/{fy}.png")
    assert cache.opens == 2
    assert cache.hits >= 1


def test_a_4d_variable_without_a_sel_preset_is_a_404_not_a_500(loaded_app):
    client = TestClient(loaded_app)
    z, x, y = GOOD_TILE

    unpinned = client.get(f"/raster/{ZARR_4D_ID}/unpinned/{z}/{x}/{y}.png")
    assert unpinned.status_code == 404
    assert unpinned.json() == {"error": "not found"}

    # Control: the same variable, correctly pinned by its preset's own
    # "e", renders fine -- proving the store itself is not the fault.
    pinned = client.get(f"/raster/{ZARR_4D_ID}/pinned/{z}/{x}/{y}.png")
    assert pinned.status_code == 200
    assert len(pinned.content) > 0


def test_the_crs_override_fixes_a_group_with_no_crs_of_its_own(loaded_app):
    """task 8 brief, item 6: ``app.py``'s opener must force the record's
    own declared CRS onto every group it opens. Group "1" of
    ``zarr_crs_bug_store`` carries no CRS at all (task 1 R4's real Italy
    gap, reproduced offline); without the override this 502s
    (``InvalidGeographicBounds``) instead of rendering."""
    client = TestClient(loaded_app)
    fz, fx, fy = GOOD_TILE
    cz, cx, cy = COARSE_TILE

    fine = client.get(f"/raster/{ZARR_CRS_BUG_ID}/default/{fz}/{fx}/{fy}.png")
    assert fine.status_code == 200

    coarse = client.get(f"/raster/{ZARR_CRS_BUG_ID}/default/{cz}/{cx}/{cy}.png")
    assert coarse.status_code == 200
    assert len(coarse.content) > 0
