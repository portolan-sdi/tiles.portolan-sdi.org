"""Task-17 brief: serving a ``kind: "cog-mosaic"`` record (``docs/
contracts.md`` §17/§18). Fully offline, same fixture conventions as
``test_app.py``: real COG files under ``tmp_path``, a real
``mosaic.json`` document on disk, and the record's own ``"u"`` pointing
at that document through a ``file://`` URL (``fetch_url`` handles it
natively, same as ``manifest_url``'s own fixture).

The request tile is always ``z=8`` (``MOSAIC_QUADKEY_ZOOM`` in the real
documents ``sync`` writes), a true descendant of the shared
``TILE_Z=5, TILE_X=10, TILE_Y=11`` fixture bounds every COG fixture in
this suite covers exactly (``2**(8-5) == 8``, so ``TILE_X*8 == 80`` /
``TILE_Y*8 == 88`` is the finest-grid tile sharing that same footprint)
-- this lets every constituent asset below be either the real
``write_rgb_cog``/``write_nodata_cog`` fixture or a byte-for-byte copy of
one, each still covering the one requested tile exactly.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from make_fixtures import (  # noqa: E402
    OUTSIDE_TILE,
    TILE_X,
    TILE_Y,
    TILE_Z,
    write_nodata_cog,
    write_rgb_cog,
)

from portolan_raster_data.app import create_app  # noqa: E402
from portolan_raster_data.config import load_config  # noqa: E402
from portolan_raster_data.mosaic import MAX_MOSAIC_ASSETS_PER_TILE, quadkey_for_tile  # noqa: E402

MOSAIC_ID = "cat/dem-mosaic"
#: The request tile this whole module uses: the real descendant of the
#: shared fixture tile at the quadkey-index zoom every mosaic document
#: in this phase uses (module docstring).
REQUEST_Z = 8
REQUEST_X = TILE_X * (2 ** (REQUEST_Z - TILE_Z))
REQUEST_Y = TILE_Y * (2 ** (REQUEST_Z - TILE_Z))
#: A sibling tile at the same zoom -- mathematically valid, but named by
#: NO quadkey any fixture document below ever writes.
EMPTY_REQUEST_X = REQUEST_X + 1


def _mosaic_doc(quadkey: str, hrefs: list[str], **overrides) -> dict:
    """A mosaic document for ONE quadkey, in ``sync``'s own real shape:
    ``items`` holds each href exactly once, ``tiles`` maps the quadkey to
    a list of INDICES into ``items``, first-wins order preserved (``sync``'s
    ``mosaics.py`` module docstring has the full reasoning -- measured
    live, writing hrefs directly into ``tiles`` ran 4-10x over the 8 MiB
    document cap for every one of this phase's three real collections)."""
    doc = {
        "quadkey_zoom": 8,
        "minzoom": REQUEST_Z,
        "maxzoom": 22,
        "bounds": [-180, -85, 180, 85],
        "items": hrefs,
        "tiles": {quadkey: list(range(len(hrefs)))},
    }
    doc.update(overrides)
    return doc


def _make_app(
    tmp_path: Path,
    mosaic_doc: dict,
    *,
    dataset_cache_size: int = 8,
    presets: dict | None = None,
    mosaic_url: str | None = None,
    tile_timeout_s: int | None = None,
    zooms: list[int] | None = None,
    overview: dict | None = None,
):
    mosaic_path = tmp_path / "mosaic.json"
    mosaic_path.write_text(json.dumps(mosaic_doc))

    record: dict = {
        "u": mosaic_url or f"file://{mosaic_path}",
        "k": "cog-mosaic",
        "c": None,
        "b": [-180, -85, 180, 85],
        "z": zooms if zooms is not None else [REQUEST_Z, 22],
        "p": presets if presets is not None else {"default": {}},
    }
    if overview is not None:
        # contracts.md §18's compact "o" sub-object (#36 G3): the overview
        # COG's URL, the zoom the engine switches to the item mosaic at,
        # and optionally the neutral preset to render it with.
        record["o"] = overview
    manifest_doc = {
        "schema": 1,
        "generated": "2026-12-07T00:00:00Z",
        "rasters": {MOSAIC_ID: record},
    }
    manifest_path = tmp_path / "raster.json"
    manifest_path.write_text(json.dumps(manifest_doc))

    env = {
        "RASTER_MANIFEST_URL": f"file://{manifest_path}",
        "DATASET_CACHE_SIZE": str(dataset_cache_size),
    }
    if tile_timeout_s is not None:
        env["TILE_TIMEOUT_S"] = str(tile_timeout_s)
    config = load_config(env)
    app = create_app(config)
    app.state.manifest_store.refresh()
    assert app.state.manifest_store.loaded
    return app


def _request_path(preset: str = "default", *, x: int = REQUEST_X, ext: str = "png") -> str:
    return f"/raster/{MOSAIC_ID}/{preset}/{REQUEST_Z}/{x}/{REQUEST_Y}.{ext}"


def test_a_tile_outside_every_quadkey_is_204_not_404(tmp_path: Path):
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    mosaic_doc = _mosaic_doc(quadkey, [str(rgb_path)])
    app = _make_app(tmp_path, mosaic_doc)
    client = TestClient(app)

    # EMPTY_REQUEST_X's own quadkey is simply never a key in "tiles" --
    # app.py's own hrefs_for_tile returns [], _render_mosaic_tile raises
    # TileOutsideBounds exactly like a single-reader COG whose bounds
    # don't cover the tile, and the caller's existing (TileOutsideBounds,
    # _WhollyNodata) branch answers 204, never 404 (404 would wrongly
    # imply the raster ID/preset themselves are the problem).
    resp = client.get(_request_path(x=EMPTY_REQUEST_X))
    assert resp.status_code == 204
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_a_tile_reads_at_most_MAX_MOSAIC_ASSETS_PER_TILE_cogs(tmp_path: Path):
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)

    # 10 constituent hrefs for the one requested quadkey -- more than
    # MAX_MOSAIC_ASSETS_PER_TILE (8). Every one is WHOLLY NODATA
    # (write_nodata_cog): rio_tiler's own FirstMethod never reports
    # "is_done" for a fully-masked read, so mosaic_reader tries every
    # asset it is GIVEN -- proving the cap is enforced by this project's
    # own hrefs_for_tile truncation (never reached assets 9/10), not by
    # rio_tiler stopping early on its own.
    hrefs = []
    for i in range(10):
        path = tmp_path / f"nodata-{i}.tif"
        write_nodata_cog(path)
        hrefs.append(str(path))

    mosaic_doc = _mosaic_doc(quadkey, hrefs)
    app = _make_app(tmp_path, mosaic_doc, dataset_cache_size=16)
    client = TestClient(app)

    resp = client.get(_request_path())
    # Every constituent is wholly nodata -> the merged tile is too -> the
    # SAME 204 a single-reader wholly-nodata COG gets (never a 502: a
    # clean, fully-masked read is not a dataset read error).
    assert resp.status_code == 204
    assert app.state.cache.opens == MAX_MOSAIC_ASSETS_PER_TILE
    app.state.cache.close_all()


def test_every_constituent_outside_bounds_is_204_not_502(tmp_path: Path):
    """Final review, C4: `rio_tiler.mosaic.mosaic_reader` raises
    `EmptyMosaicError` when EVERY constituent's own read raises
    `TileOutsideBounds` -- the realistic case `mosaics.py`'s own module
    docstring names (a z8 quadkey's item list routinely includes an item
    whose real footprint overlaps the quadkey but not the finer tile
    actually requested, e.g. a coastline or grid edge). Reproduced
    directly, no finer zoom needed: the one constituent registered under
    this request's own quadkey is a REAL COG (`write_rgb_cog`) whose
    true bounds are `OUTSIDE_TILE` -- a sibling of the fixture tile every
    OTHER test in this module covers -- so rio-tiler's own reader raises
    `TileOutsideBounds` for it, every time, and nothing is left to merge.
    Before this fix, `app.py` caught every OTHER exception at line ~643
    but not this one, so it fell through to the generic 502 handler."""
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)

    outside_path = tmp_path / "outside.tif"
    write_rgb_cog(outside_path, tile=OUTSIDE_TILE)

    mosaic_doc = _mosaic_doc(quadkey, [str(outside_path)])
    app = _make_app(tmp_path, mosaic_doc)
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 204
    assert resp.content == b""
    app.state.cache.close_all()


def test_a_broken_item_href_degrades_to_the_remaining_assets(tmp_path: Path):
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)

    good_path = tmp_path / "good.tif"
    write_rgb_cog(good_path)
    broken_href = str(tmp_path / "does-not-exist.tif")

    # First-wins order: the broken href is listed FIRST -- a correct
    # implementation must still reach the good one after it, not abort
    # the whole tile over one bad item.
    mosaic_doc = _mosaic_doc(quadkey, [broken_href, str(good_path)])
    app = _make_app(tmp_path, mosaic_doc)
    client = TestClient(app)

    resp = client.get(_request_path(ext="png"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 0
    app.state.cache.close_all()


def test_a_hung_constituent_reader_is_poisoned_on_timeout_not_the_mosaic_url(
    tmp_path: Path, monkeypatch
):
    """Review round 1, Important 2: on a ``TILE_TIMEOUT_S`` expiry, the
    cache key poisoned must be the STUCK CONSTITUENT reader's own
    ``(href, None, None)`` key -- never ``record["u"]`` (the mosaic.json
    URL, which is never itself a ``ReaderCache`` key for a mosaic
    record). Poisoning the wrong key is a no-op: the real stuck entry
    (and its held lock) survives, so a SECOND request against the same
    quadkey/href would reuse that same lock and block on it too, for the
    same ``TILE_TIMEOUT_S`` budget, forever -- this is the scenario this
    test reproduces with a fake hanging reader, no network."""
    import threading

    from rio_tiler.io import Reader as RealCogReader

    import portolan_raster_data.app as app_module

    good_path = tmp_path / "good.tif"
    write_rgb_cog(good_path)
    # Never actually opened for real -- the patched "CogReader" factory
    # below never touches this path; it only needs to be a distinct,
    # stable string for this quadkey's one constituent href.
    slow_href = str(tmp_path / "slow.tif")

    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    mosaic_doc = _mosaic_doc(quadkey, [slow_href])
    app = _make_app(tmp_path, mosaic_doc, tile_timeout_s=1)
    client = TestClient(app)

    release = threading.Event()
    opens = {"n": 0}

    class _FakeReader:
        def __init__(self) -> None:
            opens["n"] += 1
            self.first = opens["n"] == 1

        def tile(self, *args, **kwargs):
            if self.first:
                # Simulates a worker thread genuinely stuck inside a
                # real `.tile()` call (e.g. a stalled TCP read) past
                # `TILE_TIMEOUT_S` -- `asyncio.wait_for` gives up on the
                # *await* long before this ever returns.
                release.wait()
            with RealCogReader(str(good_path)) as real:
                return real.tile(*args, **kwargs)

        colormap = None

    monkeypatch.setattr(app_module, "CogReader", lambda href: _FakeReader())

    try:
        resp = client.get(_request_path())
        assert resp.status_code == 502
        assert app.state.cache.timeouts == 1
        # The hung constituent's own key must actually be gone -- not
        # merely "poison() was called with SOME key" (the pre-fix code
        # also calls poison(), just with the wrong one, which is a
        # silent no-op since that key was never in the cache).
        assert len(app.state.cache) == 0

        # The real proof: a second request for the SAME tile/href must
        # NOT reuse the stale lock the still-hung first worker thread
        # holds (it never gets released in this test until `finally`
        # below) -- it must open a FRESH reader and succeed quickly.
        resp2 = client.get(_request_path())
        assert resp2.status_code == 200
        assert opens["n"] == 2
    finally:
        release.set()
        app.state.cache.close_all()


def test_a_cog_mosaic_tile_renders_real_pixels_through_a_preset(tmp_path: Path):
    """Baseline: a single-asset mosaic renders exactly like the same COG
    served directly (same fixture, same tile, same bidx preset) -- this
    module's other tests all build on top of this working at all."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    mosaic_doc = _mosaic_doc(quadkey, [str(rgb_path)])
    app = _make_app(tmp_path, mosaic_doc, presets={"natural": {"i": [1, 2, 3]}})
    client = TestClient(app)

    resp = client.get(_request_path(preset="natural"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert int(resp.headers["content-length"]) == len(resp.content)
    app.state.cache.close_all()


def test_mosaic_tiles_resolve_indices_against_the_items_array_in_order(tmp_path: Path):
    """A quadkey's own index list must resolve against ``items`` by
    POSITION -- catches an off-by-one or a wrong-item mixup between two
    distinct constituent hrefs, something a single-href fixture (every
    other test in this module) cannot exercise at all."""
    from portolan_raster_data.mosaic import hrefs_for_tile

    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    doc = {
        "quadkey_zoom": 8,
        "items": ["first.tif", "second.tif", "third.tif"],
        "tiles": {quadkey: [2, 0]},
    }
    assert hrefs_for_tile(doc, REQUEST_X, REQUEST_Y, REQUEST_Z) == ["third.tif", "first.tif"]


# ---------------------------------------------------------------------------
# #36 G3 / #40: the overview fallback below the item floor, and the
# GSD-derived zoom ceiling above it (contracts.md §17's "Overview
# fallback" / "Zoom ceiling", §18's overview preset rule)
# ---------------------------------------------------------------------------

#: One zoom below the mosaic's own item-index floor, and the true
#: WebMercator descendant of the shared fixture tile at that zoom -- so
#: every COG fixture in this suite covers it exactly, same as REQUEST_*.
OVERVIEW_Z = REQUEST_Z - 1
OVERVIEW_X = TILE_X * (2 ** (OVERVIEW_Z - TILE_Z))
OVERVIEW_Y = TILE_Y * (2 ** (OVERVIEW_Z - TILE_Z))
#: One zoom above a deliberately low, GSD-derived maxzoom, and the same
#: footprint again -- a tile the mosaic genuinely covers, refused only
#: because it is over-zoom.
OVER_ZOOM_Z = REQUEST_Z + 2
OVER_ZOOM_X = TILE_X * (2 ** (OVER_ZOOM_Z - TILE_Z))
OVER_ZOOM_Y = TILE_Y * (2 ** (OVER_ZOOM_Z - TILE_Z))


def _overview_app(tmp_path: Path, **overrides):
    """A mosaic whose record advertises z0 (an overview covers everything
    below the item floor), with one real COG as both the single mosaic
    constituent and the overview dataset -- the real shape sync writes
    for `gwl-fcs30d`, in miniature."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    overview_path = tmp_path / "overview.tif"
    write_rgb_cog(overview_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    overview = {"u": str(overview_path), "z": REQUEST_Z}
    overview.update(overrides.pop("overview", {}))
    return _make_app(
        tmp_path,
        _mosaic_doc(quadkey, [str(rgb_path)]),
        zooms=[0, 22],
        overview=overview,
        **overrides,
    )


def test_a_tile_below_the_item_floor_renders_the_overview_cog(tmp_path: Path):
    # The whole point of #36 G3: z0-z(floor-1) used to be a hard 204
    # ("never an over-zoom-out fallback", §18), which left a city-scale
    # mosaic drawing nothing at all over most of a basemap's range.
    app = _overview_app(tmp_path, presets={"natural": {"i": [1, 2, 3]}})
    client = TestClient(app)

    resp = client.get(
        f"/raster/{MOSAIC_ID}/natural/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    # The overview is read as an ORDINARY single COG, under its own
    # ReaderCache key -- never through the mosaic's quadkey index.
    assert app.state.cache.opens == 1
    app.state.cache.close_all()


def test_a_tile_below_the_floor_is_still_204_without_an_overview(tmp_path: Path):
    # §17's hard floor, unchanged for every record that carries no "o":
    # the fallback is strictly additive.
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(tmp_path, _mosaic_doc(quadkey, [str(rgb_path)]))
    client = TestClient(app)

    resp = client.get(f"/raster/{MOSAIC_ID}/default/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png")
    assert resp.status_code == 204
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_the_overviews_own_preset_replaces_the_requests_when_the_record_carries_one(
    tmp_path: Path,
):
    """§18's overview preset rule: when sync found the overview's bands
    incompatible with the mosaic's own presets, the record carries ONE
    neutral preset and the engine renders the overview with that instead
    of whatever the request named. Falsifiable both ways here -- the
    record's own preset names a band the 3-band overview does not have,
    so the same request is a 502 without the neutral preset and a 200
    with it."""
    impossible = {"natural": {"i": [1, 2, 3, 4, 5]}}

    app = _overview_app(tmp_path, presets=impossible)
    resp = TestClient(app).get(
        f"/raster/{MOSAIC_ID}/natural/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert resp.status_code == 502
    app.state.cache.close_all()

    app = _overview_app(
        tmp_path, presets=impossible, overview={"p": {"i": [1, 2, 3]}}
    )
    resp = TestClient(app).get(
        f"/raster/{MOSAIC_ID}/natural/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    app.state.cache.close_all()


def test_an_unknown_preset_is_still_404_below_the_floor(tmp_path: Path):
    # The overview swap happens AFTER §17's preset lookup, never instead
    # of it: an unknown preset is a 404 at any zoom.
    app = _overview_app(tmp_path)
    resp = TestClient(app).get(
        f"/raster/{MOSAIC_ID}/nope/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert resp.status_code == 404
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_a_tile_above_the_mosaics_maxzoom_is_refused_without_any_read(tmp_path: Path):
    # #36 G3's cost control: above the GSD-derived ceiling every tile is
    # a pure upsample, costing up to MAX_MOSAIC_ASSETS_PER_TILE ranged
    # reads into third-party COGs for no new information. 204 (§17's
    # "zoom outside the record's range" row), before any dataset is
    # opened at all.
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(
        tmp_path,
        _mosaic_doc(quadkey, [str(rgb_path)], maxzoom=REQUEST_Z + 1),
        zooms=[REQUEST_Z, REQUEST_Z + 1],
    )
    client = TestClient(app)

    resp = client.get(f"/raster/{MOSAIC_ID}/default/{OVER_ZOOM_Z}/{OVER_ZOOM_X}/{OVER_ZOOM_Y}.png")
    assert resp.status_code == 204
    assert app.state.cache.opens == 0

    # ... and the ceiling itself still renders (the refusal is strictly
    # ABOVE maxzoom, never at it).
    inside_z = REQUEST_Z + 1
    inside_x = TILE_X * (2 ** (inside_z - TILE_Z))
    inside_y = TILE_Y * (2 ** (inside_z - TILE_Z))
    resp = client.get(f"/raster/{MOSAIC_ID}/default/{inside_z}/{inside_x}/{inside_y}.png")
    assert resp.status_code == 200
    app.state.cache.close_all()


def test_a_plain_cog_record_is_not_refused_above_its_own_maxzoom(tmp_path: Path):
    """The asymmetry §17 documents, pinned: the zoom ceiling is enforced
    for `cog-mosaic` records only. A single-dataset COG record's
    `maxzoom` stays advertised-but-not-enforced -- its over-zoom tile is
    one upsampling read of a dataset this service already resolved, not
    a fan-out into someone else's bucket, and refusing it would be a
    behaviour change for every COG record live today."""
    cog_path = tmp_path / "plain.tif"
    write_rgb_cog(cog_path)
    manifest_path = tmp_path / "raster.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-12-07T00:00:00Z",
                "rasters": {
                    "cat/plain-cog": {
                        "u": str(cog_path),
                        "k": "cog",
                        "b": [-180, -85, 180, 85],
                        "z": [TILE_Z, REQUEST_Z],
                        "p": {"natural": {"i": [1, 2, 3]}},
                    }
                },
            }
        )
    )
    app = create_app(load_config({"RASTER_MANIFEST_URL": f"file://{manifest_path}"}))
    app.state.manifest_store.refresh()

    resp = TestClient(app).get(
        f"/raster/cat/plain-cog/natural/{OVER_ZOOM_Z}/{OVER_ZOOM_X}/{OVER_ZOOM_Y}.png"
    )
    assert resp.status_code == 200
    app.state.cache.close_all()


def test_mosaic_document_fetch_failure_is_a_502_never_a_404(tmp_path: Path):
    """``MosaicCache.get_or_fetch`` returning ``None`` (the record's own
    ``mosaic.json`` has never fetched successfully at all) is an upstream
    read failure, reported exactly like a transient COG read failure --
    never the 404 a missing raster ID/preset gets."""
    # A mosaic_doc is still written to disk (``_make_app`` always writes
    # one), but the manifest's own "u" points at a DIFFERENT, nonexistent
    # path instead -- the actual document on disk is simply irrelevant to
    # this test.
    mosaic_doc = {
        "quadkey_zoom": 8,
        "minzoom": REQUEST_Z,
        "maxzoom": 22,
        "bounds": None,
        "tiles": {},
    }
    app = _make_app(tmp_path, mosaic_doc, mosaic_url="file:///nonexistent/mosaic.json")
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 502
