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
import logging
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from make_fixtures import (  # noqa: E402
    OUTSIDE_TILE,
    TILE_X,
    TILE_Y,
    TILE_Z,
    write_nodata_cog,
    write_rgb_cog,
    write_single_band_cog,
)

from portolan_raster_data.app import create_app  # noqa: E402
from portolan_raster_data.config import (  # noqa: E402
    DEFAULT_DATASET_CACHE_SIZE,
    load_config,
)
from portolan_raster_data.mosaic import MAX_MOSAIC_ITEMS_PER_TILE, quadkey_for_tile  # noqa: E402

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
    steps: list[str] | None = None,
    default_step: str | None = None,
    step_docs: dict[str, dict] | None = None,
):
    mosaic_path = tmp_path / "mosaic.json"
    mosaic_path.write_text(json.dumps(mosaic_doc))

    # Task 7: sync writes a stepped mosaic's per-step documents at
    # `raster/{id}/{step}/mosaic.json`, and the RECORD's own read URL is
    # the DEFAULT step's document among them -- the bare root is never
    # published for such a record (`manifest.py`'s stepped branch; sync's
    # `test_a_quarterly_collection_records_its_steps_newest_last`). The
    # fixture lays out exactly that: `mosaic_doc` IS the default step's
    # document, each other step gets its own, and the engine's derivation
    # from "u" has to land on these files.
    for step, doc in (step_docs or {}).items():
        step_dir = tmp_path / step
        step_dir.mkdir(parents=True, exist_ok=True)
        (step_dir / "mosaic.json").write_text(json.dumps(doc))
    if steps is not None:
        default_dir = tmp_path / (default_step or steps[-1])
        default_dir.mkdir(parents=True, exist_ok=True)
        default_path = default_dir / "mosaic.json"
        if not default_path.exists():
            default_path.write_text(json.dumps(mosaic_doc))
        mosaic_path = default_path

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
    if steps is not None:
        # contracts.md §18's compact "t": a STEPPED mosaic carries "s"/"d"
        # and no "m" -- its per-step URLs are derived from "u".
        record["t"] = {"s": steps, "d": default_step or steps[-1]}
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
    # app.py's own resolve_hrefs returns [], _render_mosaic_tile raises
    # TileOutsideBounds exactly like a single-reader COG whose bounds
    # don't cover the tile, and the caller's existing (TileOutsideBounds,
    # _WhollyNodata) branch answers 204, never 404 (404 would wrongly
    # imply the raster ID/preset themselves are the problem).
    resp = client.get(_request_path(x=EMPTY_REQUEST_X))
    assert resp.status_code == 204
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_a_tile_reads_at_most_MAX_MOSAIC_ITEMS_PER_TILE_cogs(tmp_path: Path):
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)

    # 10 constituent hrefs for the one requested quadkey -- more than
    # MAX_MOSAIC_ITEMS_PER_TILE (8). Every one is WHOLLY NODATA
    # (write_nodata_cog): rio_tiler's own FirstMethod never reports
    # "is_done" for a fully-masked read, so mosaic_reader tries every
    # asset it is GIVEN -- proving the cap is enforced by this project's
    # own hrefs_for_tile truncation inside resolve_hrefs (never reached
    # assets 9/10), not by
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
    assert app.state.cache.opens == MAX_MOSAIC_ITEMS_PER_TILE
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

    # Task 9: the preset's READ-time arguments now reach a mosaic's
    # constituent reads too (they reached the single-asset path only
    # before), so this preset's own ``"i"`` is no longer inert here. Asserted
    # on the image rather than the PNG: a 3-band and a 1-band read both
    # encode to a plausible PNG, so only the band count can tell them apart.
    from portolan_raster_data import app as app_module

    for bidx, bands in (([1, 2, 3], 3), ([1], 1)):
        image, _colormap = app_module._render_mosaic_tile(
            app.state.cache,
            app.state.mosaic_cache,
            {"u": f"file://{tmp_path / 'mosaic.json'}", "k": "cog-mosaic"},
            {"i": bidx},
            REQUEST_Z,
            REQUEST_X,
            REQUEST_Y,
            {},
        )
        assert image.array.shape[0] == bands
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
    # Task 8: one ITEM comes back as the ordered tuple of its own bands'
    # hrefs, so a single-asset document's items are 1-tuples.
    assert hrefs_for_tile(doc, REQUEST_X, REQUEST_Y, REQUEST_Z) == [("third.tif",), ("first.tif",)]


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
    # And the index is not merely unused but never FETCHED (#42's own
    # counter): the swap happens before the render path, so neither the
    # root document nor any shard is pulled for a below-floor tile.
    assert app.state.mosaic_cache.fetches == 0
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
    # a pure upsample, costing up to MAX_MOSAIC_ITEMS_PER_TILE ranged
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
    # Refused before any root or shard fetch (#42's own counter), not
    # after resolving a quadkey that would have cost two requests.
    assert app.state.mosaic_cache.fetches == 0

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


# ---------------------------------------------------------------------------
# #42 (#36 G5): a SHARDED mosaic -- a small root document at the record's own
# "u" plus one shard per quadkey prefix beside it. Every test above serves a
# pre-#42 MONOLITHIC document (no ``prefix_len``), so they are themselves the
# rollout-compatibility coverage; these are the sharded twin.
# ---------------------------------------------------------------------------


def _write_sharded(tmp_path: Path, quadkey: str, hrefs: list[str], *, prefix_len: int = 2) -> dict:
    """Write the document set ``sync`` writes -- ``mosaic.json`` (root)
    plus ``mosaic/{prefix}.json`` (shards) -- for one quadkey, and return
    the root. The layout is exactly what ``mosaic.shard_url`` derives
    from the root's own URL: ``.json`` replaced by ``/{prefix}.json``."""
    prefix = quadkey[:prefix_len]
    shard = {"quadkey_zoom": 8, "items": hrefs, "tiles": {quadkey: list(range(len(hrefs)))}}
    (tmp_path / "mosaic").mkdir(exist_ok=True)
    (tmp_path / "mosaic" / f"{prefix}.json").write_text(json.dumps(shard))
    return {
        "quadkey_zoom": 8,
        "prefix_len": prefix_len,
        "minzoom": REQUEST_Z,
        "maxzoom": 22,
        "bounds": [-180, -85, 180, 85],
        "item_count": len(hrefs),
        "shard_count": 1,
        "shards": [prefix],
    }


def test_a_sharded_mosaic_renders_a_tile_from_its_shard(tmp_path: Path):
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    root = _write_sharded(tmp_path, quadkey, [str(rgb_path)])
    app = _make_app(tmp_path, root, presets={"natural": {"i": [1, 2, 3]}})
    client = TestClient(app)

    resp = client.get(_request_path(preset="natural"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 0
    app.state.cache.close_all()


def test_a_sharded_mosaic_caps_one_tile_at_MAX_MOSAIC_ITEMS_PER_TILE(tmp_path: Path):
    """The 8-assets-per-tile cap is unchanged by sharding: it is applied
    to the SHARD's own quadkey list, which is the same list (and the same
    first-wins order) the monolithic document carried."""
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    hrefs = []
    for i in range(10):
        path = tmp_path / f"nodata-{i}.tif"
        write_nodata_cog(path)
        hrefs.append(str(path))
    root = _write_sharded(tmp_path, quadkey, hrefs)
    app = _make_app(tmp_path, root, dataset_cache_size=16)
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 204
    assert app.state.cache.opens == MAX_MOSAIC_ITEMS_PER_TILE
    app.state.cache.close_all()


def test_a_tile_whose_prefix_has_no_shard_is_204_with_no_shard_fetch(tmp_path: Path):
    """The root's own ``shards`` list answers "outside this mosaic" with
    no second fetch at all -- the common case for any continental mosaic,
    where most of the world's tiles name a prefix no shard was written
    for. Asserted on the mosaic cache's own ``fetches`` counter (fetch
    ATTEMPTS, so a doomed shard read would show): exactly one, the root.
    """
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    root = _write_sharded(tmp_path, quadkey, [str(rgb_path)])
    # A prefix that is NOT the one shard written above.
    root["shards"] = ["33"]
    app = _make_app(tmp_path, root)
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 204
    assert resp.content == b""
    assert app.state.cache.opens == 0
    assert app.state.mosaic_cache.fetches == 1
    app.state.cache.close_all()


def test_a_covered_tile_fetches_exactly_the_root_and_one_shard(tmp_path: Path):
    """The counter's other half, so the test above cannot pass merely
    because nothing is ever fetched: a tile the mosaic DOES cover costs
    the root plus exactly one shard, and a second request for the same
    tile costs neither (both are cached, well inside the TTL)."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    root = _write_sharded(tmp_path, quadkey, [str(rgb_path)])
    app = _make_app(tmp_path, root, presets={"natural": {"i": [1, 2, 3]}})
    client = TestClient(app)

    assert client.get(_request_path(preset="natural")).status_code == 200
    assert app.state.mosaic_cache.fetches == 2
    assert client.get(_request_path(preset="natural")).status_code == 200
    assert app.state.mosaic_cache.fetches == 2
    app.state.cache.close_all()


def test_a_sharded_root_with_no_shards_list_is_a_502_and_fetches_no_shard(tmp_path: Path):
    """Review of #42: a root with a usable ``prefix_len`` but no
    ``shards`` list is a document this build never writes. Without the
    list, "no shard for this prefix" and "the shard did not load" cannot
    be told apart -- and they are different status codes -- so the read
    error is reported (502) rather than coverage invented (204), and no
    shard fetch that could only be doomed is attempted at all."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    root = _write_sharded(tmp_path, quadkey, [str(rgb_path)])
    del root["shards"]
    app = _make_app(tmp_path, root)
    client = TestClient(app)

    # Even for a tile the written shard DOES cover: the root is the thing
    # this build cannot trust, not the tile.
    resp = client.get(_request_path())
    assert resp.status_code == 502
    assert app.state.mosaic_cache.fetches == 1
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_a_sharded_root_whose_shards_field_is_not_a_list_is_a_502(tmp_path: Path):
    from portolan_raster_data.mosaic import MosaicCache, resolve_hrefs

    root = {
        "quadkey_zoom": 8,
        "prefix_len": 2,
        "minzoom": REQUEST_Z,
        "maxzoom": 22,
        "bounds": [-180, -85, 180, 85],
        "item_count": 0,
        "shard_count": 0,
        "shards": "03",
    }
    cache = MosaicCache(fetch=lambda _url: json.dumps(root).encode())
    assert resolve_hrefs(cache, "raster/a/b/mosaic.json", REQUEST_X, REQUEST_Y, REQUEST_Z) is None
    assert cache.fetches == 1


def test_a_missing_shard_is_a_502_never_a_404(tmp_path: Path):
    """A root that fetches fine but a shard that has NEVER fetched
    successfully is the same "dataset read error" a whole-document
    failure was before sharding -- never a 404 (which would blame the
    raster ID or preset) and never a 204 (which would claim, falsely,
    that the mosaic does not cover this tile)."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    root = _write_sharded(tmp_path, quadkey, [str(rgb_path)])
    (tmp_path / "mosaic" / f"{quadkey[:2]}.json").unlink()
    app = _make_app(tmp_path, root)
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 502
    app.state.cache.close_all()


def test_a_monolithic_document_makes_no_shard_fetch_at_all(tmp_path: Path):
    """Rollout compatibility, asserted rather than implied: with no
    positive-integer ``prefix_len`` the root IS the index, and no shard
    URL is ever constructed (there is no ``mosaic/`` directory here to
    find one in)."""
    from portolan_raster_data.mosaic import MosaicCache, resolve_hrefs

    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    doc = _mosaic_doc(quadkey, ["a.tif", "b.tif"])
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        return json.dumps(doc).encode()

    cache = MosaicCache(fetch=fetch)
    assert resolve_hrefs(cache, "s3key/mosaic.json", REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("a.tif",),
        ("b.tif",),
    ]
    assert fetched == ["s3key/mosaic.json"]
    assert cache.fetches == 1

    # ... and the same for a ``prefix_len`` that is present but not a
    # positive integer (0, a float, a string): the discriminator is the
    # VALUE, not the key's presence, so these read as monolithic too
    # rather than deriving a nonsense shard URL.
    for bad in (0, -1, 1.5, "2", None):
        doc["prefix_len"] = bad
        fresh = MosaicCache(fetch=fetch)
        resolved = resolve_hrefs(fresh, "s3key/mosaic.json", REQUEST_X, REQUEST_Y, REQUEST_Z)
        assert resolved == [("a.tif",), ("b.tif",)], bad
        assert fresh.fetches == 1, bad  # the root alone, never a shard


def test_shard_url_is_the_root_url_with_the_prefix_appended():
    from portolan_raster_data.mosaic import shard_url

    assert shard_url("raster/cat/col/mosaic/image/mosaic.json", "013") == (
        "raster/cat/col/mosaic/image/mosaic/013.json"
    )
    assert shard_url("https://example.com/raster/a/b/mosaic.json", "0") == (
        "https://example.com/raster/a/b/mosaic/0.json"
    )
    # A record shape this build never writes: treated as unreadable, so
    # the caller's 502, never a silently wrong URL.
    assert shard_url("raster/cat/col/mosaic", "0") is None


def test_resolve_hrefs_is_none_when_the_root_itself_never_loads():
    from portolan_raster_data.mosaic import MosaicCache, resolve_hrefs

    def fetch(_url: str) -> bytes:
        raise OSError("no such document")

    cache = MosaicCache(fetch=fetch)
    assert resolve_hrefs(cache, "raster/a/b/mosaic.json", 1, 1, 8) is None


# --- MosaicCache eviction is LRU-by-use, not FIFO-by-fetch-time (the
#     fix this module exists for): a temporal record can expose many
#     step documents through one shared, bounded cache, and the entries
#     actually being hit must survive over ones that merely happened to
#     be fetched more recently. ``_fetched_at`` still means "last
#     FETCHED" and is never touched by a hit -- that is what keeps TTL
#     semantics exactly as they were.


def _tick_time(monkeypatch, values: list[float]):
    """Replace ``mosaic``'s own ``time`` import with a stub whose
    ``monotonic()`` returns each of ``values`` in order -- one call per
    ``get_or_fetch`` invocation (the function calls ``time.monotonic()``
    exactly once), so the whole test is deterministic without sleeping."""
    from types import SimpleNamespace

    from portolan_raster_data import mosaic as mosaic_module

    ticks = iter(values)
    monkeypatch.setattr(mosaic_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))


def test_eviction_is_lru_by_use_a_hot_entry_survives_a_merely_recently_fetched_one(
    monkeypatch,
):
    """Four URLs through a ``maxsize=3`` cache. ``a``, ``b``, ``c`` are
    fetched in order (ticks 0, 1, 2) and fit exactly at the bound. ``a``
    is then HIT again (tick 3, well inside the TTL -- no new fetch), so
    its fetch time stays the oldest (0) while its USE time becomes the
    newest (3). A fourth URL, ``d``, is then fetched (tick 4) and must
    evict one entry.

    The old FIFO-by-fetch-time bug would evict ``a`` (``_fetched_at``
    still the smallest). True LRU evicts ``b`` instead: it was fetched
    more recently than ``a`` but has not been touched since, so its USE
    time (1) is the smallest."""
    from portolan_raster_data.mosaic import MosaicCache

    # Ticks 0-4 drive the setup below; 5-7 are spent on the three
    # post-eviction verification calls (each a cache hit, so each costs
    # exactly one more ``time.monotonic()`` call).
    _tick_time(monkeypatch, [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])

    def fetch(url: str) -> bytes:
        return json.dumps({"url": url}).encode()

    cache = MosaicCache(fetch=fetch, maxsize=3, ttl_s=1000.0)
    cache.get_or_fetch("a")  # tick 0: fetch, insert
    cache.get_or_fetch("b")  # tick 1: fetch, insert
    cache.get_or_fetch("c")  # tick 2: fetch, insert -- cache now at maxsize, no eviction yet
    cache.get_or_fetch("a")  # tick 3: cache HIT -- refreshes a's use time only
    assert cache.fetches == 3

    cache.get_or_fetch("d")  # tick 4: fetch, insert -- now over maxsize, evicts one
    assert cache.fetches == 4

    assert cache.get_or_fetch("a") is not None  # survived: recently USED
    assert cache.get_or_fetch("c") is not None  # survived: never evicted
    assert cache.get_or_fetch("d") is not None  # survived: just inserted
    # ``b`` -- fetched more recently than ``a`` but never reused -- is the
    # one that was evicted.
    assert "b" not in cache._docs


def test_ttl_expiry_still_refetches_a_stale_entry_even_though_it_was_recently_used(
    monkeypatch,
):
    """Recency tracking must never leak into the TTL check: an entry
    hit repeatedly, well inside the TTL each time, must still refetch
    once its ORIGINAL fetch ages past the TTL -- hits do not reset
    ``_fetched_at``, only ``_last_used``."""
    from portolan_raster_data.mosaic import MosaicCache

    # Fetched at t=0. Hit at t=1,2,3,4 (all < ttl_s=5 since fetch). At
    # t=6, (6 - 0) >= 5, so this call must refetch rather than hit.
    _tick_time(monkeypatch, [0.0, 1.0, 2.0, 3.0, 4.0, 6.0])

    fetch_calls = {"n": 0}

    def fetch(_url: str) -> bytes:
        fetch_calls["n"] += 1
        return json.dumps({"n": fetch_calls["n"]}).encode()

    cache = MosaicCache(fetch=fetch, maxsize=10, ttl_s=5.0)
    cache.get_or_fetch("x")  # t=0: fetch
    assert cache.fetches == 1
    for _ in range(4):  # t=1,2,3,4: hits -- recency moves, no refetch
        cache.get_or_fetch("x")
    assert cache.fetches == 1

    cache.get_or_fetch("x")  # t=6: past the TTL despite the recent uses
    assert cache.fetches == 2


def test_the_last_used_dict_never_outgrows_maxsize():
    """The recency bookkeeping added for LRU eviction must stay exactly
    as bounded as ``_docs``/``_fetched_at`` -- it is popped alongside
    them on every eviction, never left to grow on its own."""
    from portolan_raster_data.mosaic import MosaicCache

    def fetch(url: str) -> bytes:
        return json.dumps({"url": url}).encode()

    cache = MosaicCache(fetch=fetch, maxsize=5, ttl_s=1000.0)
    for i in range(50):
        cache.get_or_fetch(f"url-{i}")

    assert len(cache._docs) == 5
    assert len(cache._fetched_at) == 5
    assert len(cache._last_used) == 5
    assert set(cache._docs) == set(cache._fetched_at) == set(cache._last_used)


# --- task 7: serving one step of a stepped mosaic (contracts.md §17's
#     two-lookup rule, §18's compact "t"). The step is the segment
#     immediately before {z}/{x}/{y}; route.py parses it into the preset
#     slot with the real preset as the last prefix segment (task 6), and
#     the resolve re-interprets it without a third manifest lookup.


def _step_request_path(preset: str, step: str, *, x: int = REQUEST_X) -> str:
    return f"/raster/{MOSAIC_ID}/{preset}/{step}/{REQUEST_Z}/{x}/{REQUEST_Y}.png"


def test_a_step_segment_on_a_non_temporal_layer_is_404(tmp_path: Path):
    # REVIEW FOCUS 5. The record carries no "t" at all, so "2025.Q4" is
    # not a step and "default" is not a preset -- there is no reading of
    # this path that resolves, and it must not fall through to rendering
    # the undated mosaic as though the step had been honoured.
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(tmp_path, _mosaic_doc(quadkey, [str(rgb_path)]))
    client = TestClient(app)

    resp = client.get(_step_request_path("default", "2025.Q4"))
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}
    # Nothing was opened: the 404 happens entirely in the resolve.
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_an_unknown_step_is_404_with_the_fixed_body_naming_nothing(tmp_path: Path):
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(
        tmp_path,
        _mosaic_doc(quadkey, [str(rgb_path)]),
        presets={"natural": {"i": [1, 2, 3]}},
        steps=["2025.Q4"],
    )
    client = TestClient(app)

    resp = client.get(_step_request_path("natural", "1999-01"))
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}
    # §17: never request-derived text -- not the step, not the preset,
    # not the raster ID.
    assert "1999-01" not in resp.text
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


def test_an_unknown_preset_with_a_known_step_is_still_404(tmp_path: Path):
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(
        tmp_path,
        _mosaic_doc(quadkey, [str(rgb_path)]),
        presets={"natural": {"i": [1, 2, 3]}},
        steps=["2025.Q4"],
        step_docs={"2025.Q4": _mosaic_doc(quadkey, [str(rgb_path)])},
    )
    client = TestClient(app)

    # A real step, but the segment before it names no preset of this
    # record: the step reading needs BOTH halves to resolve.
    resp = client.get(_step_request_path("nope", "2025.Q4"))
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}
    app.state.cache.close_all()


def test_a_known_step_renders_that_step_s_own_mosaic_document(tmp_path: Path):
    """The proof the swap actually reaches the per-step document: the ROOT
    document names a quadkey the request tile does not fall in (so the
    same request without a step is a 204), and only the step document
    covers it."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    other_quadkey = quadkey_for_tile(EMPTY_REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    assert other_quadkey != quadkey

    app = _make_app(
        tmp_path,
        _mosaic_doc(other_quadkey, [str(rgb_path)]),
        presets={"natural": {"i": [1, 2, 3]}},
        steps=["2025.Q3", "2025.Q4"],
        step_docs={"2025.Q3": _mosaic_doc(quadkey, [str(rgb_path)])},
    )
    client = TestClient(app)

    # Baseline: without a step, the root document has nothing here.
    assert client.get(_request_path(preset="natural")).status_code == 204

    resp = client.get(_step_request_path("natural", "2025.Q3"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert int(resp.headers["content-length"]) == len(resp.content)
    app.state.cache.close_all()


def test_a_step_request_costs_no_extra_manifest_lookup(tmp_path: Path):
    """contracts.md §17's two-lookup rule: re-reading a path as a step
    re-uses the record the two lookups already produced -- it never goes
    back to the manifest for a third."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(
        tmp_path,
        _mosaic_doc(quadkey, [str(rgb_path)]),
        presets={"natural": {"i": [1, 2, 3]}},
        steps=["2025.Q3"],
        step_docs={"2025.Q3": _mosaic_doc(quadkey, [str(rgb_path)])},
    )

    lookups: list[str] = []
    document = app.state.manifest_store.get()
    rasters = dict(document["rasters"])

    class CountingRasters(dict):
        def get(self, key, default=None):
            lookups.append(key)
            return super().get(key, default)

        def __contains__(self, key):  # pragma: no cover - defensive
            lookups.append(key)
            return super().__contains__(key)

    app.state.manifest_store._manifest = {**document, "rasters": CountingRasters(rasters)}

    resp = TestClient(app).get(_step_request_path("natural", "2025.Q3"))
    assert resp.status_code == 200
    # Exactly the same two keys a step-less request asks for, in the same
    # order: the full prefix, then the prefix minus its last segment.
    assert lookups == [f"{MOSAIC_ID}/natural", MOSAIC_ID]
    app.state.cache.close_all()


def test_naming_the_default_step_serves_the_record_s_own_document(tmp_path: Path):
    """The record's read URL IS the default step's document, so asking for
    the default step by name must land back on it -- never one segment
    deeper (which would 204 on a document that does not exist)."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(
        tmp_path,
        _mosaic_doc(quadkey, [str(rgb_path)]),
        presets={"natural": {"i": [1, 2, 3]}},
        steps=["2025.Q3", "2025.Q4"],
    )
    client = TestClient(app)

    resp = client.get(_step_request_path("natural", "2025.Q4"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    app.state.cache.close_all()


# --- review round 1, R10: a step and the overview fallback. The overview
#     COG is ONE date's pixels (sync declares a single collection-level
#     overview; nothing in STAC declares a per-step one, §18), so it may
#     stand in for the DEFAULT step -- which is exactly what the step-less
#     URL already serves -- and for no other step.


def _stepped_overview_app(tmp_path: Path, steps: list[str], **overrides):
    step_rgb = tmp_path / "step.tif"
    write_rgb_cog(step_rgb)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    return _overview_app(
        tmp_path,
        presets={"natural": {"i": [1, 2, 3]}},
        steps=steps,
        step_docs={step: _mosaic_doc(quadkey, [str(step_rgb)]) for step in steps[:-1]},
        **overrides,
    )


def test_the_default_step_below_the_floor_is_byte_identical_to_no_step(tmp_path: Path):
    # R10's first half: the step-less URL IS the default step (its "u" is
    # that step's own document), so naming the default must behave exactly
    # like omitting it -- at every zoom, overview substitution included.
    app = _stepped_overview_app(tmp_path, ["2025.Q3", "2025.Q4"])
    client = TestClient(app)

    stepless = client.get(f"/raster/{MOSAIC_ID}/natural/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png")
    default_step = client.get(
        f"/raster/{MOSAIC_ID}/natural/2025.Q4/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert stepless.status_code == 200
    assert default_step.status_code == 200
    assert default_step.content == stepless.content
    app.state.cache.close_all()


def test_a_non_default_step_below_the_floor_is_204_never_another_date(tmp_path: Path):
    # R10's second half, and the bug it came from: with the substitution
    # left in place, EVERY step's low-zoom tile returned the one overview
    # COG's pixels -- byte-identical quarters, under a confident 200. The
    # engine's standard no-data answer is the honest one.
    app = _stepped_overview_app(tmp_path, ["2025.Q3", "2025.Q4"])
    client = TestClient(app)

    below = client.get(
        f"/raster/{MOSAIC_ID}/natural/2025.Q3/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert below.status_code == 204
    assert below.content == b""
    # Nothing was opened or fetched for it: the suppression happens where
    # the substitution would have, before the render path.
    assert app.state.cache.opens == 0
    assert app.state.mosaic_cache.fetches == 0

    # The same step at a zoom the index itself serves is a real tile --
    # the suppression is the overview fallback's, not the step's.
    renderable = client.get(_step_request_path("natural", "2025.Q3"))
    assert renderable.status_code == 200
    assert renderable.headers["content-type"] == "image/png"
    app.state.cache.close_all()


# --- issue #108: per-step overviews. R10(b)'s 204 was honest about what
#     the build resolved, not about what STAC offers -- every quarter of
#     the sentinel-2 collection declares its own overview.tif. Where the
#     build publishes one per step, the substitution is that step's own
#     pixels; where it does not, R10(b) stands exactly as before.


def test_a_non_default_step_below_the_floor_renders_its_own_overview(tmp_path: Path):
    """The gap #108 closes. Falsifiable against the default quarter's
    overview, which is a different colour here: serving the wrong date's
    pixels under a 200 is the failure R10 exists to prevent, so "a 200"
    alone is not enough to assert."""
    past = tmp_path / "overview-2025.Q3.tif"
    write_rgb_cog(past, values=(20, 40, 60))
    app = _stepped_overview_app(
        tmp_path, ["2025.Q3", "2025.Q4"], overview={"s": {"2025.Q3": str(past)}}
    )
    client = TestClient(app)

    below = client.get(
        f"/raster/{MOSAIC_ID}/natural/2025.Q3/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    default = client.get(
        f"/raster/{MOSAIC_ID}/natural/2025.Q4/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert below.status_code == 200
    assert below.headers["content-type"] == "image/png"
    assert default.status_code == 200
    assert below.content != default.content
    # Read as an ordinary single COG under its own ReaderCache key, never
    # through the mosaic index -- the same swap the default step gets.
    assert app.state.mosaic_cache.fetches == 0
    app.state.cache.close_all()


def test_a_step_the_build_published_no_overview_for_is_still_204(tmp_path: Path):
    """R10(b)'s residue, unchanged: per-step overviews exist only where
    the publisher's own Items declare them, so a step with none must
    still answer 204 rather than fall back to the default quarter's
    pixels."""
    past = tmp_path / "overview-2025.Q3.tif"
    write_rgb_cog(past, values=(20, 40, 60))
    app = _stepped_overview_app(
        tmp_path,
        ["2025.Q2", "2025.Q3", "2025.Q4"],
        overview={"s": {"2025.Q3": str(past)}},
    )
    client = TestClient(app)

    resp = client.get(
        f"/raster/{MOSAIC_ID}/natural/2025.Q2/{OVERVIEW_Z}/{OVERVIEW_X}/{OVERVIEW_Y}.png"
    )
    assert resp.status_code == 204
    assert resp.content == b""
    assert app.state.cache.opens == 0
    app.state.cache.close_all()


# ---------------------------------------------------------------------------
# Task 8 (multi-asset RGB mosaics): the engine resolves ITEM GROUPS.
#
# A band-group document (contracts.md §8) carries ``items`` as a dict of
# equal-length per-band href arrays plus a sibling ``assets`` naming the
# band order, and ONE shared ``tiles`` index addressing every array at
# once (``items[assets[n]][i]`` is band n of item i). The resolver
# therefore yields one ORDERED TUPLE per candidate item; a single-asset
# document yields 1-tuples, so the shape every caller sees is uniform.
# The stacking/rendering of a multi-band tuple is Task 9, not this.
# ---------------------------------------------------------------------------

#: The root URL every resolver test below hands ``resolve_hrefs``: an S3
#: key, the same shape the real records carry, never fetched for real
#: (``_cache`` serves the document from memory).
GROUP_URL = "s3key/mosaic.json"
#: The band order the fixtures below declare, red-green-blue, which is
#: deliberately NOT the sorted order of those same keys -- a resolver
#: that sorted or re-derived the order would pass with ["B02","B03","B04"]
#: and be wrong on every real Sentinel-2 group.
GROUP_ASSETS = ["B04", "B03", "B02"]


def _cache(doc: dict):
    """A ``MosaicCache`` serving exactly one document, from memory."""
    from portolan_raster_data.mosaic import MosaicCache

    return MosaicCache(fetch=lambda _url: json.dumps(doc).encode())


def _flat_doc(n_items: int = 2) -> dict:
    """Today's single-asset document: ``items`` a flat href list."""
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    return _mosaic_doc(quadkey, [f"{chr(ord('a') + i)}.tif" for i in range(n_items)])


def _group_doc(n_items: int = 2) -> dict:
    """A band-group document in ``sync``'s own real shape (contracts.md
    §8): parallel per-band arrays under ``items``, the band order under
    ``assets``, and one shared ``tiles`` index into both."""
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    doc = _mosaic_doc(quadkey, [])
    doc["assets"] = list(GROUP_ASSETS)
    doc["items"] = {
        key: [f"{chr(ord('a') + i)}_{key}.tif" for i in range(n_items)] for key in GROUP_ASSETS
    }
    doc["tiles"] = {quadkey: list(range(n_items))}
    doc["item_count"] = n_items
    return doc


def test_a_single_asset_document_resolves_to_one_tuples():
    from portolan_raster_data.mosaic import resolve_hrefs

    assert resolve_hrefs(_cache(_flat_doc()), GROUP_URL, REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("a.tif",),
        ("b.tif",),
    ]


def test_a_band_group_document_resolves_to_one_tuple_per_item_in_band_order():
    from portolan_raster_data.mosaic import resolve_hrefs

    assert resolve_hrefs(_cache(_group_doc()), GROUP_URL, REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("a_B04.tif", "a_B03.tif", "a_B02.tif"),
        ("b_B04.tif", "b_B03.tif", "b_B02.tif"),
    ]


def test_the_per_tile_cap_counts_items_not_hrefs():
    # The design's named anti-goal: an 8-HREF cap over a three-band group
    # would admit 2.67 items and thin coverage silently.
    from portolan_raster_data import mosaic as mosaic_mod

    groups = mosaic_mod.resolve_hrefs(
        _cache(_group_doc(n_items=20)), GROUP_URL, REQUEST_X, REQUEST_Y, REQUEST_Z
    )
    assert len(groups) == mosaic_mod.MAX_MOSAIC_ITEMS_PER_TILE == 8
    # ... and it is the FIRST eight in the document's own order, never a
    # re-sorted or sampled eight.
    assert groups[0] == ("a_B04.tif", "a_B03.tif", "a_B02.tif")
    assert groups[-1] == ("h_B04.tif", "h_B03.tif", "h_B02.tif")


def _sharded_group(shard: dict) -> tuple:
    """``(cache, root_url)`` for a sharded band-group mosaic whose one
    shard is ``shard`` -- the root names the shard and declares the band
    order, exactly as ``mosaics.shard_mosaic`` writes the pair."""
    from portolan_raster_data.mosaic import MosaicCache

    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    prefix = quadkey[:2]
    root = {
        "quadkey_zoom": 8,
        "prefix_len": 2,
        "minzoom": REQUEST_Z,
        "maxzoom": 22,
        "bounds": [-180, -85, 180, 85],
        "assets": list(GROUP_ASSETS),
        "item_count": 2,
        "shard_count": 1,
        "shards": [prefix],
    }
    docs = {GROUP_URL: root, f"s3key/mosaic/{prefix}.json": shard}
    return MosaicCache(fetch=lambda url: json.dumps(docs[url]).encode()), GROUP_URL


def test_a_band_group_shard_is_resolved_through_the_roots_band_order():
    """The sharded path (#42) carries the band group too -- and the band
    order comes from the ROOT, which is the only document guaranteed to
    carry it. The shard below deliberately carries NO ``assets`` of its
    own, so a resolver that read only the shard's copy resolves nothing
    at all; review round 1, Important 2 (the first version of this test
    left the shard's own copy in place and passed either way)."""
    from portolan_raster_data.mosaic import resolve_hrefs

    shard = _group_doc()
    del shard["minzoom"], shard["maxzoom"], shard["bounds"], shard["item_count"]
    del shard["assets"]
    cache, root_url = _sharded_group(shard)

    assert resolve_hrefs(cache, root_url, REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("a_B04.tif", "a_B03.tif", "a_B02.tif"),
        ("b_B04.tif", "b_B03.tif", "b_B02.tif"),
    ]
    assert cache.fetches == 2


def test_a_shards_own_band_order_never_overrides_the_roots():
    """Authority pinned the other way: a shard whose own ``assets`` is in
    a DIFFERENT order must still resolve in the root's -- ``sync`` repeats
    the root's order onto every shard, so a disagreeing copy is a
    document this build never wrote, and the root is the one to trust."""
    from portolan_raster_data.mosaic import resolve_hrefs

    shard = _group_doc()
    del shard["minzoom"], shard["maxzoom"], shard["bounds"], shard["item_count"]
    shard["assets"] = sorted(GROUP_ASSETS)  # ["B02", "B03", "B04"] -- BGR
    cache, root_url = _sharded_group(shard)

    assert resolve_hrefs(cache, root_url, REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("a_B04.tif", "a_B03.tif", "a_B02.tif"),
        ("b_B04.tif", "b_B03.tif", "b_B02.tif"),
    ]


def test_grouped_tiles_resolve_indices_against_the_band_arrays_in_order():
    """The grouped mirror of
    ``test_mosaic_tiles_resolve_indices_against_the_items_array_in_order``:
    a quadkey's own index list is resolved by POSITION, first-wins, never
    re-sorted -- and every group fixture elsewhere in this section uses
    ``range(n)``, where index order and iteration order happen to agree,
    so only this one can catch a resolver that walked the arrays instead
    of the index list (review round 1, Important 3)."""
    from portolan_raster_data.mosaic import resolve_hrefs

    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    doc = _group_doc(n_items=3)
    doc["tiles"] = {quadkey: [2, 0]}

    assert resolve_hrefs(_cache(doc), GROUP_URL, REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("c_B04.tif", "c_B03.tif", "c_B02.tif"),
        ("a_B04.tif", "a_B03.tif", "a_B02.tif"),
    ]


def test_a_malformed_band_group_document_is_empty_not_a_crash():
    """Sync guarantees a declared band order and equal-length arrays, so
    every shape below is one this build never writes. Each is rejected
    the way this module has always rejected a malformed document -- an
    empty list (the caller's 204), never an exception out of a request,
    and never a half-built group whose bands belong to different items."""
    from portolan_raster_data.mosaic import resolve_hrefs

    # No ``assets`` at all: nothing says which array is which band.
    no_assets = _group_doc()
    del no_assets["assets"]
    # ``assets`` naming a band the arrays do not carry.
    missing_band = _group_doc()
    missing_band["items"] = {"B04": ["a_B04.tif", "b_B04.tif"]}
    # Ragged arrays: no honest shared index could address these.
    ragged = _group_doc()
    ragged["items"]["B02"] = ["a_B02.tif"]
    # ``assets`` present but ``items`` flat -- the two shapes crossed.
    flat_with_assets = _flat_doc()
    flat_with_assets["assets"] = list(GROUP_ASSETS)
    # ``assets`` itself the wrong type, and an empty one.
    assets_not_a_list = _group_doc()
    assets_not_a_list["assets"] = "B04"
    assets_empty = _group_doc()
    assets_empty["assets"] = []
    # A band array that is not a list at all.
    band_not_a_list = _group_doc()
    band_not_a_list["items"]["B03"] = "b_B03.tif"
    # An ``assets`` element that is not a band key at all.
    assets_non_str_element = _group_doc()
    assets_non_str_element["assets"] = ["B04", 3, "B02"]
    # A DUPLICATED band key: the declared order is ambiguous about what
    # the tuple's positions mean, and nothing sync writes repeats a key.
    assets_duplicated = _group_doc()
    assets_duplicated["assets"] = ["B04", "B04", "B02"]

    for doc in (
        no_assets,
        missing_band,
        ragged,
        flat_with_assets,
        assets_not_a_list,
        assets_empty,
        band_not_a_list,
        assets_non_str_element,
        assets_duplicated,
    ):
        assert resolve_hrefs(_cache(doc), GROUP_URL, REQUEST_X, REQUEST_Y, REQUEST_Z) == [], doc


def test_a_band_group_item_whose_band_is_not_an_href_is_skipped_whole():
    """Per ITEM, not per band: a group that cannot be completed is
    dropped entirely, exactly as the flat path has always dropped a
    non-string ``items`` entry. Serving the bands that ARE present would
    silently change which band is which for everything after it."""
    from portolan_raster_data.mosaic import resolve_hrefs

    doc = _group_doc(n_items=2)
    doc["items"]["B03"] = [None, "b_B03.tif"]

    assert resolve_hrefs(_cache(doc), GROUP_URL, REQUEST_X, REQUEST_Y, REQUEST_Z) == [
        ("b_B04.tif", "b_B03.tif", "b_B02.tif"),
    ]


def test_a_timed_out_mosaic_read_poisons_every_href_of_every_group():
    """On a ``TILE_TIMEOUT_S`` expiry every band of every candidate item
    is poisoned, not just the first: which href actually blocked is not
    observable from there, which is exactly why the existing code poisons
    every constituent (``_poison_timed_out_entries``' own docstring)."""
    from portolan_raster_data import app as app_module
    from portolan_raster_data.mosaic import MosaicCache

    poisoned: list[tuple] = []

    class _RecordingCache:
        def poison(self, key):
            poisoned.append(key)

    doc = _group_doc(n_items=1)
    app_module._poison_timed_out_entries(
        _RecordingCache(),
        MosaicCache(fetch=lambda _url: json.dumps(doc).encode()),
        {"k": "cog-mosaic", "u": GROUP_URL},
        {},
        REQUEST_Z,
        REQUEST_X,
        REQUEST_Y,
    )
    assert set(poisoned) == {
        ("a_B04.tif", None, None),
        ("a_B03.tif", None, None),
        ("a_B02.tif", None, None),
    }


def test_a_band_group_tile_renders_every_band_of_every_item(tmp_path: Path):
    """The Task-8 gate's successor (it answered 204 for any group wider
    than one band, deliberately, until a stack existed). Publishing a band
    group is a DATA-only edit (an ``assets:`` list in ``sources/
    overrides.yaml``), so the render path meets one with no code change --
    and now composites it: every band of every candidate item is read and
    stacked, never the first band alone under a confident 200."""
    # REAL COGs, each covering the requested tile exactly.
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    items: dict[str, list[str]] = {}
    for key in GROUP_ASSETS:
        hrefs = []
        for name in ("a", "b"):
            path = tmp_path / f"{name}_{key}.tif"
            write_rgb_cog(path)
            hrefs.append(str(path))
        items[key] = hrefs
    doc = _mosaic_doc(quadkey, [])
    doc["assets"] = list(GROUP_ASSETS)
    doc["items"] = items
    doc["tiles"] = {quadkey: [0, 1]}
    app = _make_app(tmp_path, doc, dataset_cache_size=16, presets={"default": {"i": [1]}})
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 0
    # First-wins across ITEMS still holds: item "a" covers the tile wholly,
    # so item "b" is never opened -- three opens, one per band of the one
    # item that answered, never six.
    assert app.state.cache.opens == 3
    app.state.cache.close_all()


def test_a_single_asset_mosaic_still_renders_through_the_group_path(tmp_path: Path):
    """The stacking branch is on GROUP WIDTH, never on the document shape:
    a 1-tuple (every mosaic this service has published) is read exactly as
    it was before groups existed -- one open, one read, no stack."""
    rgb_path = tmp_path / "a.tif"
    write_rgb_cog(rgb_path)
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    app = _make_app(tmp_path, _mosaic_doc(quadkey, [str(rgb_path)]))
    client = TestClient(app)

    resp = client.get(_request_path())
    assert resp.status_code == 200
    assert app.state.cache.opens == 1
    app.state.cache.close_all()


# ---------------------------------------------------------------------------
# Task 9: stacking a band group, and the preset's read-time arguments
#
# A band group's constituents are SINGLE-BAND COGs (one per band of one
# item), so rendering one means reading N of them and stacking the reads
# into one N-band image whose mask is the UNION of their invalidity -- a
# pixel is valid only where EVERY band is. Everything the single-asset
# path already does (first-wins across items, §17's per-item failure
# degradation, timeout poisoning) then applies to that stacked image
# unchanged, because from ``mosaic_reader``'s point of view one item is
# still one read.
# ---------------------------------------------------------------------------


def _group_items(tmp_path: Path, groups: list[tuple[str, ...]]) -> dict:
    """A band-group document over ``groups`` (one href tuple per item, in
    ``GROUP_ASSETS`` order), in sync's own real shape."""
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)
    doc = _mosaic_doc(quadkey, [])
    doc["assets"] = list(GROUP_ASSETS)
    doc["items"] = {
        key: [group[band] for group in groups] for band, key in enumerate(GROUP_ASSETS)
    }
    doc["tiles"] = {quadkey: list(range(len(groups)))}
    doc["item_count"] = len(groups)
    return doc


def _good_group(
    tmp_path: Path,
    *,
    name: str = "a",
    values: tuple[int, int, int] = (10, 20, 30),
    nodata: int | None = -32768,
    fill_values: tuple[int | None, int | None, int | None] = (None, None, None),
    tile: tuple[int, int, int] | None = None,
) -> tuple[str, ...]:
    """One renderable item: three real single-band int16 COGs, each
    covering the requested tile exactly, in ``GROUP_ASSETS`` band order.

    ``fill_values`` puts the named value in the LOWER HALF of that band
    (``write_single_band_cog``'s own ``fill_value``); pass ``tile`` the
    tile under test so "lower half" is the lower half of what is rendered."""
    hrefs = []
    for key, value, fill_value in zip(GROUP_ASSETS, values, fill_values, strict=True):
        path = tmp_path / f"{name}_{key}.tif"
        write_single_band_cog(
            path,
            value=value,
            nodata=nodata,
            fill_value=fill_value,
            **({"tile": tile} if tile is not None else {}),
        )
        hrefs.append(str(path))
    return tuple(hrefs)


def _request_mosaic_tile(tmp_path: Path, *, groups: list[tuple[str, ...]], preset=None):
    """A real request against a band-group mosaic over ``groups``."""
    app = _make_app(
        tmp_path,
        _group_items(tmp_path, groups),
        dataset_cache_size=32,
        presets={"default": preset if preset is not None else {}},
    )
    try:
        return TestClient(app).get(_request_path())
    finally:
        app.state.cache.close_all()


def _render_groups(tmp_path: Path, groups: list[tuple[str, ...]], preset=None):
    """The merged ``ImageData`` for a band-group mosaic over ``groups`` --
    the render branch called directly, so a test can assert on the PIXELS
    and the MASK rather than on PNG bytes."""
    from portolan_raster_data import app as app_module

    app = _make_app(tmp_path, _group_items(tmp_path, groups), dataset_cache_size=32)
    record = {"u": f"file://{tmp_path / 'mosaic.json'}", "k": "cog-mosaic"}
    try:
        image, _colormap = app_module._render_mosaic_tile(
            app.state.cache,
            app.state.mosaic_cache,
            record,
            preset if preset is not None else {},
            REQUEST_Z,
            REQUEST_X,
            REQUEST_Y,
            {},
        )
        return image
    finally:
        app.state.cache.close_all()


def test_a_band_group_tile_fits_the_reader_cache_at_its_production_size(tmp_path: Path):
    """A band-group tile's readers must still be there on the next request.

    Review of #111: `DATASET_CACHE_SIZE` was 8, sized back when one mosaic
    item was one COG. A three-band group makes one item THREE reads, so a
    tile over `MAX_MOSAIC_ITEMS_PER_TILE` items opens 24 readers -- and at
    8 the cache evicted 16 of them *during the request that opened them*,
    then scored zero hits on an identical follow-up and re-opened all 24
    against remote storage. Every band-group test in this file had raised
    the cache above production (16, or 32), so nothing caught it.

    This test therefore pins the real default, not a test-only one: every
    item is wholly nodata so `FirstMethod` never reports `is_done` and all
    eight items are genuinely read, and the SECOND request must be served
    from the cache rather than re-opening."""
    groups = [
        _good_group(tmp_path, name=f"item{i}", values=(-32768, -32768, -32768))
        for i in range(MAX_MOSAIC_ITEMS_PER_TILE)
    ]
    # `_make_app` defaults to 8 -- the value this review found wanting --
    # so production's own constant is passed explicitly here. Lower
    # `DEFAULT_DATASET_CACHE_SIZE` below a band-group tile's fan-out and
    # this test fails, which is the entire point of it.
    app = _make_app(
        tmp_path, _group_items(tmp_path, groups), dataset_cache_size=DEFAULT_DATASET_CACHE_SIZE
    )
    client = TestClient(app)
    try:
        first = client.get(_request_path())
        assert first.status_code == 204
        opens_after_first = app.state.cache.opens
        # 8 items x 3 bands, none of them evicted on the way in.
        assert opens_after_first == MAX_MOSAIC_ITEMS_PER_TILE * len(GROUP_ASSETS)
        assert app.state.cache.evictions == 0

        second = client.get(_request_path())
        assert second.status_code == 204
        # The whole point: the repeat request re-opened nothing.
        assert app.state.cache.opens == opens_after_first
        assert app.state.cache.hits > 0
    finally:
        app.state.cache.close_all()


def _read_mosaic_tile(tmp_path: Path, *, bands: list[tuple[int, str]], preset=None):
    """``_render_groups`` over a ONE-item group whose bands hold ``bands``'
    values.

    Each fixture COG declares **no** nodata of its own: a file-declared
    ``-32768`` is masked by rio-tiler from the dataset's own metadata, so a
    nodata test over one would pass whether or not the preset ever reached
    the read (``write_single_band_cog``'s own docstring)."""
    assert [key for _value, key in bands] == GROUP_ASSETS
    group = _good_group(tmp_path, values=tuple(value for value, _key in bands), nodata=None)
    return _render_groups(tmp_path, [group], preset)


def test_three_single_band_cogs_stack_into_one_rgb_tile(tmp_path: Path):
    """The whole point: three one-band reads become ONE three-band image,
    in the document's own declared band order -- never three images, and
    never the first band alone."""
    image = _read_mosaic_tile(tmp_path, bands=[(10, "B04"), (20, "B03"), (30, "B02")])
    assert image.array.shape[0] == 3
    assert [int(image.array[b].compressed()[0]) for b in range(3)] == [10, 20, 30]


def test_a_preset_nodata_reaches_the_constituent_reads(tmp_path: Path):
    """Spec call 3. ``_render_mosaic_tile`` took no preset at all before
    this task, so ``_part_args``' ``nodata``/``indexes``/``resampling_method``
    reached the single-asset path only -- and Sentinel-2's own ``-32768``
    fill rendered as black pixels, not as transparency."""
    image = _read_mosaic_tile(
        tmp_path,
        bands=[(-32768, "B04"), (20, "B03"), (30, "B02")],
        preset={"d": -32768, "r": [[0, 2500]]},
    )
    assert bool(image.array.mask[0].all())


def test_a_pixel_is_valid_only_where_every_band_is_valid(tmp_path: Path):
    """Spec call 3's other half: the mask is the UNION of the bands'
    invalidity. One band's fill makes the pixel invalid in every band, so
    the stacked item is not "covering" there at all -- which is what lets
    first-wins hand the pixel to the next item instead of painting a
    two-thirds-complete colour."""
    image = _read_mosaic_tile(
        tmp_path,
        bands=[(-32768, "B04"), (20, "B03"), (30, "B02")],
        preset={"d": -32768},
    )
    assert bool(image.array.mask.all())


def test_the_mask_union_is_per_pixel_and_first_wins_falls_through_per_pixel(tmp_path: Path):
    """Review round 2, Important 3. Both mask tests above fill a band
    WHOLLY, so neither can tell this implementation's per-pixel
    ``logical_or`` along the band axis from a global "any fill anywhere,
    drop the whole item" collapse -- and neither exercises first-wins
    falling through for SOME of a stacked item's pixels, which is the
    behaviour §17 actually promises.

    Item A's red band is valid over the upper half of the requested tile
    and fill over the lower half; its other two bands are valid
    throughout. Item B is valid everywhere, and is second. So the tile must
    come out: A's triple on top (the union masks nothing there), B's triple
    below (A is honestly not-covering there), and no masked pixel at all.
    A global collapse would drop A entirely and paint B's triple on top
    too; no union at all would paint ``(B's red, A's green, A's blue)``
    below -- a colour from two different items, which is the anti-goal."""
    request_tile = (REQUEST_Z, REQUEST_X, REQUEST_Y)
    half = _good_group(
        tmp_path,
        name="a",
        values=(10, 20, 30),
        nodata=None,
        fill_values=(-32768, None, None),
        tile=request_tile,
    )
    whole = _good_group(
        tmp_path, name="b", values=(100, 110, 120), nodata=None, tile=request_tile
    )

    array = _render_groups(tmp_path, [half, whole], {"d": -32768}).array

    assert array.shape == (3, 256, 256)
    # Nothing is left uncovered: B fills in exactly where A dropped out.
    assert not bool(array.mask.any())
    assert [int(array[band, 0, 0]) for band in range(3)] == [10, 20, 30]
    assert [int(array[band, 255, 0]) for band in range(3)] == [100, 110, 120]
    # ... and the boundary is where the fill is, not somewhere a coarser
    # rule put it: the last valid row of A and the first row of B.
    assert [int(array[band, 127, 200]) for band in range(3)] == [10, 20, 30]
    assert [int(array[band, 128, 200]) for band in range(3)] == [100, 110, 120]


def test_a_wholly_nodata_band_group_is_204_not_a_black_tile(tmp_path: Path):
    """The request-level consequence of the rule above: a group whose red
    band is all fill answers the same 204 a wholly-nodata single COG does
    (§17's table), never a confident 200 over black."""
    group = _good_group(tmp_path, values=(-32768, 20, 30), nodata=None)
    resp = _request_mosaic_tile(tmp_path, groups=[group], preset={"d": -32768})
    assert resp.status_code == 204
    assert resp.content == b""


def test_an_item_whose_band_cannot_be_read_degrades_to_the_remaining_items(tmp_path: Path):
    """§17's per-asset failure rule, at GROUP granularity: a timeout or a
    404 on ANY band poisons the whole item (a two-thirds item is not an
    item), and the tile still renders from the items after it -- listed
    FIRST here, so a path that aborted the tile over one bad group could
    not pass by accident.

    The broken group's FIRST band is a real, readable COG (review round 2,
    minor 4): the failure therefore happens MID-STACK -- one band already
    read and held, the next one raising -- which is the shape a real
    timeout or a since-deleted item takes, and which a group of three
    uniformly-missing hrefs never reaches."""
    real_first = tmp_path / "broken_B04.tif"
    write_single_band_cog(real_first, value=10)
    broken = (real_first, *(tmp_path / name for name in ("missing.tif", "also_missing.tif")))
    resp = _request_mosaic_tile(
        tmp_path, groups=[tuple(str(href) for href in broken), _good_group(tmp_path)]
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 0


def test_a_group_that_cannot_produce_every_band_is_never_rendered_short(tmp_path: Path):
    """A 2-band image rendered as RGB would silently recolour the world, and
    a 4-band one is not the group the document declared either. A
    constituent that does not answer with exactly ONE band fails the whole
    item, so the only group here leaves nothing renderable: 204, never a
    200 over a mis-banded stack."""
    group = list(_good_group(tmp_path))
    # A real, readable, tile-covering COG -- with THREE bands, so a stack
    # that merely concatenated whatever each read returned would answer
    # 200 with five bands in RGB order nobody declared.
    wrong_width = tmp_path / "a_B03_rgb.tif"
    write_rgb_cog(wrong_width)
    group[1] = str(wrong_width)

    resp = _request_mosaic_tile(tmp_path, groups=[tuple(group)])
    assert resp.status_code == 204
    assert resp.content == b""


def test_a_group_that_cannot_be_stacked_says_so_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Review of #111: the 204 above is correct, and was also SILENT.

    `_ShortBandGroup` is caught inside `mosaic_reader`'s own per-candidate
    loop (`_MOSAIC_ALLOWED_EXCEPTIONS`) and reaches no handler of ours, so
    an operator had no way to tell a genuinely sparse quadkey from a
    publisher's broken band COG degrading every tile that touches it."""
    group = list(_good_group(tmp_path))
    wrong_width = tmp_path / "a_B03_rgb.tif"
    write_rgb_cog(wrong_width)
    group[1] = str(wrong_width)

    with caplog.at_level(logging.WARNING, logger="portolan_raster_data.app"):
        resp = _request_mosaic_tile(tmp_path, groups=[tuple(group)])
    assert resp.status_code == 204
    messages = [record.getMessage() for record in caplog.records]
    assert any("band group not stackable" in message for message in messages), messages
    # It must name the band that broke, not merely that something did.
    assert any(str(wrong_width) in message for message in messages), messages


def test_the_item_cap_says_when_it_thinned_a_tile(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Also review of #111: 17 names the cap as a real coverage risk for
    dense collections, and truncation left no trace either."""
    groups = [
        _good_group(tmp_path, name=f"item{i}", values=(-32768, -32768, -32768))
        for i in range(MAX_MOSAIC_ITEMS_PER_TILE + 3)
    ]
    with caplog.at_level(logging.INFO, logger="portolan_raster_data.mosaic"):
        resp = _request_mosaic_tile(tmp_path, groups=groups)
    assert resp.status_code == 204
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        f"{len(groups)} items cover this quadkey" in message
        and f"first {MAX_MOSAIC_ITEMS_PER_TILE}" in message
        for message in messages
    ), messages
