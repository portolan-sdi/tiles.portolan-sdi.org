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
    ZARR_RGBA_ID,
)
from fastapi.testclient import TestClient
from rasterio.io import MemoryFile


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


def test_the_crs_override_fixes_a_group_wrongly_declaring_epsg_4326(loaded_app):
    """task 8 brief, item 6 (review round 1, Important 1): ``app.py``'s
    opener must force the record's own declared CRS onto every group it
    opens. Group "1" of ``zarr_crs_bug_store`` carries its own
    ``spatial_ref`` coordinate variable whose linked attributes resolve
    to a real, definite, but WRONG EPSG:4326 -- not merely absent CRS
    metadata -- while its x/y coordinate values stay in projected metres
    (the exact contradiction a live read of the real Italy store's own
    non-root groups showed). Without the override this 502s
    (``InvalidGeographicBounds``) instead of rendering."""
    client = TestClient(loaded_app)
    fz, fx, fy = GOOD_TILE
    cz, cx, cy = COARSE_TILE

    fine = client.get(f"/raster/{ZARR_CRS_BUG_ID}/default/{fz}/{fx}/{fy}.png")
    assert fine.status_code == 200

    coarse = client.get(f"/raster/{ZARR_CRS_BUG_ID}/default/{cz}/{cx}/{cy}.png")
    assert coarse.status_code == 200
    assert len(coarse.content) > 0


def test_a_wholly_transparent_rgba_zarr_tile_is_204_not_a_transparent_png(loaded_app):
    """Issue #113: a Zarr RGBA read whose every pixel is alpha == 0
    carries no mask of its own (the store declares no nodata, so
    rio-tiler's mask is all-false), so the wholly-nodata gate has to see
    the FOLDED mask -- the one ``_drop_zarr_rgba_alpha_band`` builds from
    the source's own alpha -- rather than the raw one. Before the fix
    this answered a 334-byte fully transparent PNG with HTTP 200, which
    §17's table gives no row for: "wholly nodata" is a 204.

    The tile is ``GOOD_TILE``'s bottom-right child, which is exactly
    ``write_zarr_rgba_store``'s own alpha == 0 quadrant."""
    client = TestClient(loaded_app)
    z, x, y = GOOD_TILE

    blank = client.get(f"/raster/{ZARR_RGBA_ID}/natural/{z + 1}/{2 * x + 1}/{2 * y + 1}.png")
    assert blank.status_code == 204
    assert blank.content == b""

    # Control: the opaque top-left child of the same tile still renders,
    # so the gate closed on transparency alone, not on the whole store.
    opaque = client.get(f"/raster/{ZARR_RGBA_ID}/natural/{z + 1}/{2 * x}/{2 * y}.png")
    assert opaque.status_code == 200
    assert len(opaque.content) > 0


def test_a_4band_rgba_zarr_variable_renders_under_the_real_bidx_free_preset(loaded_app):
    """review round 1, Critical: sync's real Zarr ``rgb`` preset rung
    emits ``{"natural": Preset()}`` -- no ``bidx`` at all (Task 4's C2
    ruling) -- for a variable shaped exactly like Italy's own ``rgba``
    (4 bands). Live-confirmed (task 8 review) that this combination 502s
    against the real store today: rio-tiler's own render step appends its
    own mask as a 5th band on top of an already-4-band array, and
    PNG/WEBP refuse 5 bands. This must render, and the source's own
    fully-transparent quadrant (``write_zarr_rgba_store``'s bottom-right,
    alpha == 0) must still read back as masked -- proving the fix folds
    the source alpha into the output mask rather than just discarding it
    to dodge the band count."""
    client = TestClient(loaded_app)
    z, x, y = GOOD_TILE

    resp = client.get(f"/raster/{ZARR_RGBA_ID}/natural/{z}/{x}/{y}.png")
    assert resp.status_code == 200
    assert len(resp.content) > 0

    with MemoryFile(resp.content) as memfile, memfile.open() as dataset:
        # 3 colour bands plus rio-tiler's own mask band -- never the
        # 5-band write that made this 502 before the fix.
        assert dataset.count == 4
        mask_band = dataset.read(4)
        half = mask_band.shape[0] // 2
        # The source's own alpha == 0 quadrant stays masked...
        assert (mask_band[half:, half:] == 0).all()
        # ...and the rest, where the source was fully opaque, does not.
        assert (mask_band[:half, :half] != 0).all()
