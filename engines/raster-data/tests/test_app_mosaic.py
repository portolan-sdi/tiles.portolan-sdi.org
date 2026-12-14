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
):
    mosaic_path = tmp_path / "mosaic.json"
    mosaic_path.write_text(json.dumps(mosaic_doc))

    manifest_doc = {
        "schema": 1,
        "generated": "2026-12-07T00:00:00Z",
        "rasters": {
            MOSAIC_ID: {
                "u": mosaic_url or f"file://{mosaic_path}",
                "k": "cog-mosaic",
                "c": None,
                "b": [-180, -85, 180, 85],
                "z": [REQUEST_Z, 22],
                "p": presets if presets is not None else {"default": {}},
            },
        },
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


def test_a_tile_reads_at_most_MAX_MOSAIC_ASSETS_PER_TILE_cogs(tmp_path: Path):
    quadkey = quadkey_for_tile(REQUEST_X, REQUEST_Y, REQUEST_Z, 8)

    # 10 constituent hrefs for the one requested quadkey -- more than
    # MAX_MOSAIC_ASSETS_PER_TILE (8). Every one is WHOLLY NODATA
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


def test_a_sharded_mosaic_caps_one_tile_at_MAX_MOSAIC_ASSETS_PER_TILE(tmp_path: Path):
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
    assert app.state.cache.opens == MAX_MOSAIC_ASSETS_PER_TILE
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
        "a.tif",
        "b.tif",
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
        assert resolved == ["a.tif", "b.tif"], bad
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
