"""Task 15c: the seam test. Neither side's own tests ever caught Bugs 1
and 2 (sync's ``rasters.py``/``manifest.py`` always hardcoding
``"variable": None`` had no tileset-side effect to notice; raster-data's
own ``zarrlevels.py`` unit tests fed it a hand-written ``"e"`` list,
never a real sync-built dict) precisely because nothing ran a sync-BUILT
compact record through the engine's own manifest-load-then-resolve path.
This module is that missing seam: it builds a raster record with the
real ``manifest.prepare_manifests`` pipeline, compacts it with the real
``documents.build_raster_manifest``, loads the resulting bytes with the
engine's own ``portolan_raster_data.manifest.ManifestStore``, resolves it
with the engine's own ``resolve``/``zarrlevels``, and asserts the exact
``variable``/``sel`` kwargs a real ``XarrayReader(...)`` call would
receive.

This is a one-way, test-only import of ``engines/raster-data``'s source
from ``sync``'s test suite -- never the reverse, and never a runtime
dependency (``sync``'s own package imports nothing from
``portolan_raster_data``, and this is test code, not shipped). The three
``portolan_raster_data`` modules imported here
(``manifest``/``resolve``/``zarrlevels``) are each explicitly
pure/dependency-free by their own module docstrings (no I/O beyond a
caller-supplied ``fetch`` callable, no titiler, no rasterio) -- reached
by a plain ``sys.path`` insert, with no need to install raster-data's own
(heavy: rasterio/titiler/fastapi) virtualenv into sync's.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
from test_manifest_rasters import _write_catalogs_json, _write_registry_parquet

from portolan_tiles_sync import documents, manifest

FIXTURES = Path(__file__).parent / "fixtures" / "rasters"
NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

_RASTER_DATA_SRC = Path(__file__).parent.parent.parent / "engines" / "raster-data" / "src"
if str(_RASTER_DATA_SRC) not in sys.path:
    sys.path.insert(0, str(_RASTER_DATA_SRC))

rd_manifest = importlib.import_module("portolan_raster_data.manifest")
rd_resolve = importlib.import_module("portolan_raster_data.resolve")
rd_zarrlevels = importlib.import_module("portolan_raster_data.zarrlevels")


def _make_handler(json_by_url: dict[str, bytes]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in json_by_url:
            return httpx.Response(200, content=json_by_url[url])
        return httpx.Response(404)

    return handler


def test_a_sync_built_zarr_record_resolves_to_correct_reader_kwargs_in_the_engine(tmp_path):
    # The real FTW predictions-zarr shape (ftw-overrides-report.md): a
    # top-level cube:variables key "variables" with "time"/"band"
    # dimensions both of size > 1 (so only an override preset, pinning
    # both via "sel", can ever render) -- exactly the case Bugs 1 and 2
    # together made unrenderable.
    zarr_href = "https://example.com/synthcat/predictions/data.zarr"
    zarr_json_bytes = (FIXTURES / "ftw_predictions_zarr.json").read_bytes()
    original = {
        "title": "Predictions",
        "description": "Predictions",
        "license": "CC0-1.0",
        "links": [],
        "assets": {"data": {"href": zarr_href, "type": "application/vnd+zarr"}},
        "cube:dimensions": {
            "time": {"type": "temporal", "values": ["2024-01-01", "2024-07-01"]},
            "band": {"type": "bands", "values": ["field", "boundaries"]},
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        },
        "cube:variables": {
            "variables": {"dimensions": ["time", "band", "y", "x"], "type": "data"}
        },
    }
    rows = [
        {
            "catalog": "synthcat",
            "id": "predictions",
            "href": "https://example.com/synthcat/predictions",
            "original": original,
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  synthcat/predictions:\n"
        "    presets:\n"
        "      fields:\n"
        "        sel:\n"
        "          time: '2024-07-01'\n"
        "          band: field\n"
        "        rescale: [[0, 1]]\n"
        "        colormap_name: viridis\n"
    )

    handler = _make_handler({f"{zarr_href}/zarr.json": zarr_json_bytes})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=str(parquet_path),
                registry_catalogs=str(catalogs_path),
                previous_path=None,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
                sources_dir=sources_dir,
            )

    result = asyncio.run(run())

    full_record = result.full["rasters"]["synthcat/predictions"]
    assert full_record["variable"] == "variables"
    assert full_record["presets"]["fields"]["sel"] == {"time": "2024-07-01", "band": "field"}

    # sync's own real compact serialization -- not a hand-written dict.
    compact = documents.build_raster_manifest(result.full, NOW.isoformat())
    assert "synthcat/predictions" in compact["rasters"]

    # the engine's own manifest load.
    store = rd_manifest.ManifestStore(fetch=lambda: json.dumps(compact).encode())
    store.refresh()
    loaded = store.get()
    assert loaded is not None

    # the engine's own resolve.
    resolved = rd_resolve.resolve(loaded, ["synthcat", "predictions"])
    assert resolved is not None
    record, asset_or_variable = resolved
    assert asset_or_variable is None
    assert record["v"] == "variables"

    preset = rd_resolve.resolve_preset(record, "fields")
    assert preset is not None

    # the exact reader kwargs: variable + the parsed sel.
    root_level_entry = next(entry for entry in record["l"] if entry["path"] == ".")
    level = rd_zarrlevels.Level(**root_level_entry)
    group, kwargs = rd_zarrlevels.group_and_sel(record, preset, level)
    assert group is None  # root level, never a real subgroup name
    reader_kwargs = {"variable": record["v"], "group": group, **kwargs}
    assert reader_kwargs == {
        "variable": "variables",
        "group": None,
        "sel": ["time=2024-07-01", "band=field"],
    }


# ---------------------------------------------------------------------------
# #42 (#36 G5): the sharded mosaic seam. sync splits one mosaic payload into a
# root document plus quadkey-prefix shards; the engine finds the shard by
# deriving its URL from the record's own read_url. Neither side's own tests
# can catch a disagreement about that derivation, or about shard-LOCAL index
# resolution -- this runs sync's real documents through the engine's real
# MosaicCache/resolve_hrefs.
# ---------------------------------------------------------------------------

rd_mosaic = importlib.import_module("portolan_raster_data.mosaic")


def _mosaic_payload(item_count: int) -> dict:
    """``mosaic_for``-shaped, NAIP-shaped footprints -- the sync-side
    fixture, kept local so this module stays importable on its own."""
    from portolan_tiles_sync import mosaics

    quad = 0.0625
    items: list[str] = []
    tiles: dict[str, list[int]] = {}
    for index in range(item_count):
        x0 = -125.0 + (index % 64) * quad
        y0 = 30.0 + (index // 64) * quad
        items.append(f"https://data.source.coop/nthh/naip/x/{index:06d}.tif")
        for key in mosaics.quadkeys_for_bbox(
            [x0, y0, x0 + quad, y0 + quad], mosaics.MOSAIC_QUADKEY_ZOOM
        ):
            tiles.setdefault(key, []).append(index)
    return {
        "quadkey_zoom": mosaics.MOSAIC_QUADKEY_ZOOM,
        "minzoom": 12,
        "maxzoom": 22,
        "bounds": [-125.0, 30.0, -121.0, 34.0],
        "items": items,
        "tiles": {key: tiles[key] for key in sorted(tiles)},
        "item_count": item_count,
    }


def _tile_in(quadkey: str, z: int) -> tuple[int, int]:
    """A tile at ``z`` inside ``quadkey`` -- the quadkey's own (x, y)
    shifted left, i.e. its top-left descendant."""
    x = y = 0
    for digit in quadkey:
        x, y = x * 2, y * 2
        if digit in ("1", "3"):
            x += 1
        if digit in ("2", "3"):
            y += 1
    shift = z - len(quadkey)
    return x << shift, y << shift


def test_a_sync_built_sharded_mosaic_resolves_through_the_engines_own_reader():
    from portolan_tiles_sync import mosaics, siteio

    raster_id = "synthcat/naip-2024/mosaic/visual"
    payload = _mosaic_payload(600)
    documents_by_key = mosaics.documents_for(
        {"rasters": {raster_id: {"kind": "cog-mosaic", "mosaic": payload}}}
    )
    # The bytes sync actually writes -- compact_json_body, through the
    # same encoder ``documents.write_documents`` uses for a mosaic.
    bodies = {
        key: siteio.compact_json_body(doc).encode("utf-8")
        for key, doc in documents_by_key.items()
    }
    root_key = documents.raster_mosaic_url(raster_id)
    assert root_key in bodies, sorted(bodies)
    assert len(bodies) > 1, "fixture must shard into at least one shard plus the root"

    fetched: list[str] = []

    def fetch(key: str) -> bytes:
        fetched.append(key)
        # Exactly the production S3 access mode's own contract: the
        # engine hands this a site-bucket KEY, nothing else.
        return bodies[key]

    cache = rd_mosaic.MosaicCache(fetch=fetch)

    quadkey_zoom = payload["quadkey_zoom"]
    for quadkey, indices in payload["tiles"].items():
        x, y = _tile_in(quadkey, quadkey_zoom)
        resolved = rd_mosaic.resolve_hrefs(cache, root_key, x, y, quadkey_zoom)
        # Task 8: the engine resolves one ITEM to the ordered tuple of its
        # own bands' hrefs, so a single-asset document's items come back as
        # 1-tuples -- and the cap counts those items, not hrefs.
        expected = [(payload["items"][i],) for i in indices][
            : rd_mosaic.MAX_MOSAIC_ITEMS_PER_TILE
        ]
        assert resolved == expected, quadkey

    # Two documents per cold quadkey prefix at most -- the root once, then
    # one shard per prefix -- never the whole index.
    assert fetched[0] == root_key
    assert set(fetched[1:]) == {
        mosaics.shard_document_key(raster_id, prefix)
        for prefix in documents_by_key[root_key]["shards"]
    }
    assert len(fetched) == 1 + len(documents_by_key[root_key]["shards"])


def test_a_tile_outside_every_shard_costs_no_shard_fetch():
    from portolan_tiles_sync import mosaics, siteio

    raster_id = "synthcat/naip-2024/mosaic/visual"
    payload = _mosaic_payload(64)
    bodies = {
        key: siteio.compact_json_body(doc).encode("utf-8")
        for key, doc in mosaics.documents_for(
            {"rasters": {raster_id: {"kind": "cog-mosaic", "mosaic": payload}}}
        ).items()
    }
    root_key = documents.raster_mosaic_url(raster_id)
    fetched: list[str] = []

    def fetch(key: str) -> bytes:
        fetched.append(key)
        return bodies[key]

    cache = rd_mosaic.MosaicCache(fetch=fetch)
    # A tile on the far side of the world: its quadkey prefix is not one
    # this mosaic ever wrote, so the root alone answers "no coverage".
    resolved = rd_mosaic.resolve_hrefs(cache, root_key, 200, 200, 8)
    assert resolved == []
    assert fetched == [root_key]


def test_the_engine_still_reads_a_pre_sharding_monolithic_document():
    """Rollout compatibility (#42): a root document with no ``prefix_len``
    is the pre-#42 single document, read directly -- the three live
    mosaics keep serving from already-published bytes until the next sync
    rewrites them."""
    from portolan_tiles_sync import siteio

    raster_id = "synthcat/naip-2024/mosaic/visual"
    payload = _mosaic_payload(64)
    root_key = documents.raster_mosaic_url(raster_id)
    body = siteio.compact_json_body(payload).encode("utf-8")
    fetched: list[str] = []

    def fetch(key: str) -> bytes:
        fetched.append(key)
        assert key == root_key, "a monolithic document must never make a shard fetch"
        return body

    cache = rd_mosaic.MosaicCache(fetch=fetch)
    quadkey, indices = next(iter(payload["tiles"].items()))
    x, y = _tile_in(quadkey, payload["quadkey_zoom"])
    resolved = rd_mosaic.resolve_hrefs(cache, root_key, x, y, payload["quadkey_zoom"])
    assert resolved == [(payload["items"][i],) for i in indices][
        : rd_mosaic.MAX_MOSAIC_ITEMS_PER_TILE
    ]
    assert fetched == [root_key]


# ---------------------------------------------------------------------------
# Review of #111: the band-group seam. The flat case above is covered, but a
# band group's document is a DIFFERENT shape -- per-band href arrays keyed by
# asset key, one shared quadkey index addressing the same position of every
# array, and an ``assets`` list naming the band order that sync repeats onto
# every shard. Each side tested that shape only against its own hand-written
# fixtures, so nothing proved the two agree across the real serialize/
# deserialize boundary -- exactly the gap this module exists to close.
# ---------------------------------------------------------------------------

GROUP_KEYS = ("B04", "B03", "B02")


def _band_group_payload(
    item_count: int, *, quadkey_zoom: int = 10, spread: bool = False
) -> dict:
    """``mosaic_for``-shaped for a three-band group: equal-length per-band
    arrays, one shared ``tiles`` index, ``assets`` in declared (NON-sorted)
    band order.

    ``quadkey_zoom`` is 10, the real sentinel-2 record's own raised floor,
    so the shard derivation is exercised at a per-record zoom rather than
    the global default. ``spread`` scatters the items across all four
    top-level quadrants instead of one region, so the payload really does
    split into several shard prefixes (a single region shares one prefix
    and shards into exactly one, which proves nothing about rebasing)."""
    from portolan_tiles_sync import mosaics

    quad = 360.0 / (2**quadkey_zoom)
    items_by_key: dict[str, list[str]] = {key: [] for key in GROUP_KEYS}
    tiles: dict[str, list[int]] = {}
    for index in range(item_count):
        if spread:
            # Walk longitude and latitude across the whole world, so
            # consecutive items land under different top-level quadkeys.
            x0 = -180.0 + (index * 360.0 / item_count)
            y0 = -70.0 + ((index * 37) % 140)
        else:
            x0 = -125.0 + (index % 64) * quad
            y0 = 30.0 + (index // 64) * quad
        for key in GROUP_KEYS:
            items_by_key[key].append(
                f"https://data.source.coop/tge/s2/{index:06d}/{key}.tif"
            )
        for quadkey in mosaics.quadkeys_for_bbox([x0, y0, x0 + quad, y0 + quad], quadkey_zoom):
            tiles.setdefault(quadkey, []).append(index)
    return {
        "quadkey_zoom": quadkey_zoom,
        "minzoom": 10,
        "maxzoom": 14,
        "bounds": [-125.0, 30.0, -121.0, 34.0],
        "assets": list(GROUP_KEYS),
        "items": items_by_key,
        "tiles": {key: tiles[key] for key in sorted(tiles)},
        "item_count": item_count,
    }


def test_a_sync_built_band_group_sharded_mosaic_resolves_through_the_engines_own_reader():
    from portolan_tiles_sync import mosaics, siteio

    raster_id = "tge/s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    payload = _band_group_payload(600)
    documents_by_key = mosaics.documents_for(
        {"rasters": {raster_id: {"kind": "cog-mosaic", "mosaic": payload}}}
    )
    bodies = {
        key: siteio.compact_json_body(doc).encode("utf-8")
        for key, doc in documents_by_key.items()
    }
    root_key = documents.raster_mosaic_url(raster_id)
    assert root_key in bodies, sorted(bodies)
    assert len(bodies) > 1, "fixture must shard into at least one shard plus the root"

    # Every shard must carry the band order itself, so a shard is readable
    # alone -- the root is authoritative, but a shard is not left guessing.
    for key, doc in documents_by_key.items():
        if key == root_key:
            continue
        assert doc["assets"] == list(GROUP_KEYS), key

    def fetch(key: str) -> bytes:
        return bodies[key]

    cache = rd_mosaic.MosaicCache(fetch=fetch)
    quadkey_zoom = payload["quadkey_zoom"]
    for quadkey, indices in payload["tiles"].items():
        x, y = _tile_in(quadkey, quadkey_zoom)
        resolved = rd_mosaic.resolve_hrefs(cache, root_key, x, y, quadkey_zoom)
        # One ITEM is one ordered tuple of ITS OWN bands' hrefs, in the
        # document's declared order -- never re-sorted, and never one
        # item's red beside another's green.
        expected = [
            tuple(payload["items"][key][i] for key in GROUP_KEYS) for i in indices
        ][: rd_mosaic.MAX_MOSAIC_ITEMS_PER_TILE]
        assert resolved == expected, quadkey


def test_a_sync_built_band_groups_shard_indices_are_rebased_not_global():
    """The defect this would catch: a shard whose per-band arrays hold only
    its own items while ``tiles`` still carries GLOBAL indices would read
    past the end of every band array (or, worse, silently resolve the wrong
    item) for every quadkey outside the first shard.

    Asserting against the UNSHARDED computation is the point -- a shard is
    only correct if it answers exactly what the whole index would have."""
    from portolan_tiles_sync import mosaics, siteio

    raster_id = "tge/s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    payload = _band_group_payload(600, spread=True)
    documents_by_key = mosaics.documents_for(
        {"rasters": {raster_id: {"kind": "cog-mosaic", "mosaic": payload}}}
    )
    root_key = documents.raster_mosaic_url(raster_id)
    shard_prefixes = documents_by_key[root_key]["shards"]
    assert len(shard_prefixes) > 1, "fixture must produce more than one shard"

    bodies = {
        key: siteio.compact_json_body(doc).encode("utf-8")
        for key, doc in documents_by_key.items()
    }
    cache = rd_mosaic.MosaicCache(fetch=lambda key: bodies[key])

    # The same lookup against the whole, unsharded payload.
    whole = rd_mosaic.MosaicCache(
        fetch=lambda _key: siteio.compact_json_body(payload).encode("utf-8")
    )

    checked_prefixes = set()
    for quadkey in payload["tiles"]:
        x, y = _tile_in(quadkey, payload["quadkey_zoom"])
        sharded = rd_mosaic.resolve_hrefs(cache, root_key, x, y, payload["quadkey_zoom"])
        monolithic = rd_mosaic.resolve_hrefs(
            whole, "mono.json", x, y, payload["quadkey_zoom"]
        )
        assert sharded == monolithic, quadkey
        assert sharded, quadkey
        checked_prefixes.add(quadkey[: documents_by_key[root_key]["prefix_len"]])
    # The equality above must have been exercised across every shard, not
    # just whichever one happened to hold the first quadkey.
    assert checked_prefixes == set(shard_prefixes)
