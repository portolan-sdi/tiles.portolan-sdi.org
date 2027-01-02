"""Build-level tests for task 15b: wiring ``rasters.py``/``presets.py``
into ``manifest.prepare_manifests`` so ``full["rasters"]`` actually gets
populated (Task 15, commit b548ed4, only ever consumed an already-built
section; nothing built it).

No real network access (global-constraints.md): every registry is a tiny
synthetic parquet file this module writes with ``duckdb`` (the same tool
``crawl.load_collection_rows`` itself reads parquet with), and every COG/
Zarr/PMTiles-archive probe goes through ``httpx.MockTransport`` against
bytes built in-memory (``_raster_fixtures.build_cog_bytes``,
``_pmtiles_fixtures.build_archive``) or the real committed Zarr fixtures
under ``fixtures/rasters/``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import httpx
import jsonschema
from _pmtiles_fixtures import build_archive
from _raster_fixtures import build_cog_bytes

from portolan_tiles_sync import manifest, sources
from portolan_tiles_sync import temporal as temporal_mod
from portolan_tiles_sync.models import Collection

FIXTURES = Path(__file__).parent / "fixtures" / "rasters"
SCHEMA_DIR = Path(__file__).parent.parent.parent / "schema"
NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _load_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / name).read_text())


def _write_registry_parquet(path: Path, rows: list[dict]) -> None:
    """A minimal ``collections.parquet`` -- just the four columns
    ``crawl.load_collection_rows`` actually selects."""
    connection = duckdb.connect()
    connection.execute(
        'CREATE TABLE t ("portolan_registry:id" VARCHAR, id VARCHAR, href VARCHAR, '
        "original VARCHAR, type VARCHAR)"
    )
    connection.executemany(
        'INSERT INTO t VALUES (?, ?, ?, ?, ?)',
        [
            (row["catalog"], row["id"], row["href"], json.dumps(row["original"]), "Collection")
            for row in rows
        ],
    )
    connection.execute(f"COPY t TO '{path.as_posix()}' (FORMAT PARQUET)")


def _write_catalogs_json(path: Path, catalog_ids: list[str]) -> None:
    document = {
        "type": "Catalog",
        "id": "test-registry",
        "links": [
            {
                "rel": "child",
                "href": f"https://example.com/{catalog_id}/catalog.json",
                "portolan_registry:id": catalog_id,
                "portolan_registry:status": "valid",
            }
            for catalog_id in catalog_ids
        ],
    }
    path.write_text(json.dumps(document))


def _range_response(blob: bytes, request: httpx.Request) -> httpx.Response:
    range_header = request.headers["Range"]
    start_s, end_s = range_header[len("bytes=") :].split("-")
    start = int(start_s)
    end = min(int(end_s), len(blob) - 1)
    chunk = blob[start : end + 1]
    return httpx.Response(
        206,
        content=chunk,
        headers={
            "ETag": '"etag-1"',
            "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT",
            "Content-Range": f"bytes {start}-{end}/{len(blob)}",
        },
    )


def _make_handler(blobs_by_url: dict[str, bytes], json_by_url: dict[str, bytes] | None = None):
    """Serve each known URL from either ``blobs_by_url`` (Range reads --
    PMTiles archives and COGs alike) or ``json_by_url`` (a flat capped
    GET -- Zarr's ``zarr.json``); anything else is a 404, which every
    probe already turns into a harmless, isolated failure."""
    json_by_url = json_by_url or {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in blobs_by_url:
            return _range_response(blobs_by_url[url], request)
        if url in json_by_url:
            return httpx.Response(200, content=json_by_url[url])
        return httpx.Response(404)

    return handler


def _cog_asset(href: str) -> dict:
    return {
        "data": {
            "href": href,
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
        }
    }


def _zarr_asset(href: str) -> dict:
    return {"data": {"href": href, "type": "application/vnd+zarr"}}


def _collection_original(
    *, links: list[dict] | None = None, assets: dict | None = None, renders: dict | None = None
) -> dict:
    doc: dict = {
        "title": "A collection",
        "description": "A test collection",
        "license": "CC0-1.0",
        "links": links or [],
        "assets": assets or {},
    }
    if renders is not None:
        doc["renders"] = renders
    return doc


def _run(coro):
    return asyncio.run(coro)


async def _prepare(
    *,
    registry_parquet: str,
    registry_catalogs: str,
    client: httpx.AsyncClient,
    previous_path=None,
    sources_dir=None,
):
    async with client:
        return await manifest.prepare_manifests(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            previous_path=previous_path,
            catalog_filter=None,
            full_probe=False,
            probe_deadline_seconds=30.0,
            now=NOW,
            client=client,
            sources_dir=sources_dir,
        )


# ---------------------------------------------------------------------------
# synthetic registry -> full.json carries rasters, with presets
# ---------------------------------------------------------------------------


def test_prepare_manifests_builds_raster_records_with_presets(tmp_path):
    cog_href = "https://example.com/synthcat/imagery/data.tif"
    zarr_href = "https://example.com/synthcat/features/alpha.zarr"
    cog_blob = build_cog_bytes(band_count=3, overview_count=1)
    zarr_json_bytes = (FIXTURES / "ftw_features_zarr.json").read_bytes()

    rows = [
        {
            "catalog": "synthcat",
            "id": "imagery",
            "href": "https://example.com/synthcat/imagery",
            "original": _collection_original(assets=_cog_asset(cog_href)),
        },
        {
            "catalog": "synthcat",
            "id": "features",
            "href": "https://example.com/synthcat/features",
            # KNOWN-CORRECT OUTCOME (task 15b): no `cube:variables` at all,
            # the real FTW-features shape -- no invented override, so the
            # ladder falls all the way through with no preset.
            "original": _collection_original(assets=_zarr_asset(zarr_href)),
        },
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])

    handler = _make_handler(
        {cog_href: cog_blob}, {f"{zarr_href}/zarr.json": zarr_json_bytes}
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    rasters_section = result.full["rasters"]
    assert set(rasters_section) == {"synthcat/imagery", "synthcat/features"}

    imagery = rasters_section["synthcat/imagery"]
    assert imagery["status"] == "ok"
    assert imagery["kind"] == "cog"
    assert imagery["presets"]  # a 3-band 8-bit COG always gets the rgb rung's "natural" preset
    assert "natural" in imagery["presets"]

    features = rasters_section["synthcat/features"]
    assert features["status"] == "ok"
    assert features["kind"] == "zarr"
    assert features["presets"] == {}
    assert any("rung" in warning or "no preset" in warning for warning in features["warnings"])

    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


# ---------------------------------------------------------------------------
# overrides.yaml title/attribution (fix round 1, I2)
# ---------------------------------------------------------------------------


def _single_imagery_raster_fixture(tmp_path: Path):
    cog_href = "https://example.com/synthcat/imagery/data.tif"
    cog_blob = build_cog_bytes(band_count=3, overview_count=1)
    rows = [
        {
            "catalog": "synthcat",
            "id": "imagery",
            "href": "https://example.com/synthcat/imagery",
            "original": _collection_original(assets=_cog_asset(cog_href)),
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])
    handler = _make_handler({cog_href: cog_blob})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return parquet_path, catalogs_path, client


def test_prepare_manifests_raster_override_replaces_the_title(tmp_path):
    # fix round 1, I2: ``RasterOverrideEntry.title`` was accepted but
    # inert -- this proves it now actually replaces the record's
    # display title, the same role a tileset's ``OverrideEntry.title``
    # already plays (``sources.apply_overrides``).
    parquet_path, catalogs_path, client = _single_imagery_raster_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/imagery:\n    title: Nicer Raster Title\n"
    )

    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )

    assert result.full["rasters"]["synthcat/imagery"]["title"] == "Nicer Raster Title"


def test_prepare_manifests_raster_override_replaces_the_attribution(tmp_path):
    # fix round 1, I2: ``RasterOverrideEntry.attribution`` was accepted
    # but inert -- this proves it now actually replaces the record's
    # display attribution.
    parquet_path, catalogs_path, client = _single_imagery_raster_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/imagery:\n    attribution: Nicer Raster Attribution\n"
    )

    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )

    assert (
        result.full["rasters"]["synthcat/imagery"]["attribution"]
        == "Nicer Raster Attribution"
    )


# ---------------------------------------------------------------------------
# carry-forward keeps ids
# ---------------------------------------------------------------------------


def test_prepare_manifests_raster_ids_are_sticky_across_runs(tmp_path):
    cog_href = "https://example.com/synthcat/imagery/data.tif"
    cog_blob = build_cog_bytes(band_count=3, overview_count=1)
    rows = [
        {
            "catalog": "synthcat",
            "id": "imagery",
            "href": "https://example.com/synthcat/imagery",
            "original": _collection_original(assets=_cog_asset(cog_href)),
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])

    handler = _make_handler({cog_href: cog_blob})
    client1 = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    first = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client1
        )
    )
    assert "synthcat/imagery" in first.full["rasters"]
    previous_path = tmp_path / "previous-full.json"
    previous_path.write_text(json.dumps(first.full))

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    second = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client2,
            previous_path=previous_path,
        )
    )
    assert "synthcat/imagery" in second.full["rasters"]
    assert (
        second.full["rasters"]["synthcat/imagery"]["href"]
        == first.full["rasters"]["synthcat/imagery"]["href"]
    )


# ---------------------------------------------------------------------------
# collision drops with warning
# ---------------------------------------------------------------------------


def test_prepare_manifests_raster_vs_tileset_collision_drops_the_raster(tmp_path):
    archive_href = "https://example.com/synthcat/both/archive.pmtiles"
    cog_href = "https://example.com/synthcat/both/data.tif"
    archive = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )
    cog_blob = build_cog_bytes(band_count=3, overview_count=1)
    rows = [
        {
            "catalog": "synthcat",
            "id": "both",
            "href": "https://example.com/synthcat/both",
            "original": _collection_original(
                links=[{"rel": "pmtiles", "href": archive_href}],
                assets=_cog_asset(cog_href),
            ),
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])

    handler = _make_handler({archive_href: archive, cog_href: cog_blob})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    # Both the tileset and the raster candidate share the same bare id
    # ("synthcat/both") -- the tileset wins (contracts.md §18), the raster
    # record is excluded with a warning, and the tileset is unaffected.
    assert "synthcat/both" in result.full["tilesets"]
    assert "synthcat/both" not in result.full["rasters"]
    assert any(
        "collides with a tileset" in warning and "synthcat/both" in warning
        for warning in result.warnings
    )


# ---------------------------------------------------------------------------
# a probe failure costs one record, not the batch
# ---------------------------------------------------------------------------


def test_prepare_manifests_one_bad_raster_probe_costs_only_its_own_record(tmp_path):
    good_href = "https://example.com/synthcat/good/data.tif"
    bad_href = "https://example.com/synthcat/bad/data.tif"
    good_blob = build_cog_bytes(band_count=3, overview_count=1)
    rows = [
        {
            "catalog": "synthcat",
            "id": "good",
            "href": "https://example.com/synthcat/good",
            "original": _collection_original(assets=_cog_asset(good_href)),
        },
        {
            "catalog": "synthcat",
            "id": "bad",
            "href": "https://example.com/synthcat/bad",
            "original": _collection_original(assets=_cog_asset(bad_href)),
        },
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])

    # ``bad_href`` is never served (404 from `_make_handler`'s fallback) --
    # a brand-new candidate that has never probed successfully, so
    # contracts.md §7 says it is not written anywhere at all.
    handler = _make_handler({good_href: good_blob})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    assert "synthcat/good" in result.full["rasters"]
    assert result.full["rasters"]["synthcat/good"]["status"] == "ok"
    assert "synthcat/bad" not in result.full["rasters"]
    assert any("probe failed" in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# a Zarr record carries its real variable name (task 15c, Bug 1)
# ---------------------------------------------------------------------------


def test_prepare_manifests_zarr_record_carries_its_real_variable_name(tmp_path):
    # task 15c, Bug 1: ``_build_record`` used to hardcode ``"variable":
    # None`` for every Zarr record, forever -- ``manifest/raster.json``'s
    # compact ``"v"`` key was always omitted, and
    # ``XarrayReader(variable=None, ...)`` raised for every single Zarr
    # tile ever served from a sync-built manifest. The real variable name
    # is the STAC datacube extension's own ``cube:variables`` key (FTW's
    # real shape, live-verified: key ``"variables"``).
    zarr_href = "https://example.com/synthcat/imagery/data.zarr"
    zarr_json_bytes = (FIXTURES / "ftw_features_zarr.json").read_bytes()
    original = _collection_original(assets=_zarr_asset(zarr_href))
    original["cube:dimensions"] = {
        "y": {"type": "spatial", "axis": "y"},
        "x": {"type": "spatial", "axis": "x"},
    }
    original["cube:variables"] = {"variables": {"dimensions": ["y", "x"], "type": "data"}}
    rows = [
        {
            "catalog": "synthcat",
            "id": "imagery",
            "href": "https://example.com/synthcat/imagery",
            "original": original,
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])

    handler = _make_handler({}, {f"{zarr_href}/zarr.json": zarr_json_bytes})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    record = result.full["rasters"]["synthcat/imagery"]
    assert record["kind"] == "zarr"
    assert record["variable"] == "variables"


# ---------------------------------------------------------------------------
# issue #41: a mosaic record carries the item-mirror URL it was built from,
# and lookup.json keys it under exactly that URL
# ---------------------------------------------------------------------------


def _write_items_parquet(
    path: Path,
    rows: list[dict],
    *,
    temporal_columns: tuple[str, ...] = (),
    extra_columns: dict[str, str] | None = None,
) -> None:
    """A tiny items table shaped like a real registry one -- an ``id``
    column, a ``bbox`` struct and an ``assets`` struct of ``href``s
    (``mosaics.py``'s own measured shape; ``test_mosaics.py`` has the
    fuller version of this helper, kept separate so neither module has
    to import the other's privates).

    ``temporal_columns`` names which of ``temporal.TEMPORAL_COLUMNS`` the
    table carries at all -- opt-in, because a collection with no time axis
    carries none of them and that absence is exactly what
    ``temporal.classify`` reads (naming a missing column would fail the
    whole scan). ``extra_columns`` is any further ``{name: DuckDB type}``
    the table carries -- a publisher's own partition-key column
    (``{"quarter": "VARCHAR"}``), which no constant here can enumerate
    because the publisher names it. A row may carry each such key or omit
    it for a NULL."""
    asset_keys = sorted({key for row in rows for key in row["assets"]})
    asset_fields = ", ".join(f"{key} STRUCT(href VARCHAR)" for key in asset_keys)
    # The type a stac-geoparquet mirror's datetime columns read back as
    # (``test_mosaics.py``'s own ``_TEMPORAL_COLUMN_TYPE``).
    declared = [(name, "TIMESTAMP WITH TIME ZONE") for name in temporal_columns]
    declared += list((extra_columns or {}).items())
    extra_fields = "".join(f', "{name}" {type_}' for name, type_ in declared)
    connection = duckdb.connect()
    connection.execute(
        f"CREATE TABLE items (id VARCHAR, "
        f"bbox STRUCT(xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE), "
        f"assets STRUCT({asset_fields}){extra_fields})"
    )
    for row in rows:
        xmin, ymin, xmax, ymax = row["bbox"]
        # A ``None`` href is a NULL asset struct -- the shape a row that
        # carries no such asset has, and the one that makes a step's own
        # ``mosaic_for`` come back empty.
        values = ", ".join(
            f"{key}: "
            + (f"{{href: '{row['assets'][key]}'}}" if row["assets"].get(key) else "NULL")
            for key in asset_keys
        )
        extra_values = ", ?" * len(declared)
        connection.execute(
            f"INSERT INTO items VALUES ('{row['id']}', "
            f"{{xmin: {xmin}, ymin: {ymin}, xmax: {xmax}, ymax: {ymax}}}, "
            f"{{{values}}}{extra_values})",
            [row.get(name) for name, _ in declared],
        )
    connection.execute(f"COPY items TO '{path.as_posix()}' (FORMAT PARQUET)")


def test_prepare_manifests_mosaic_record_carries_its_item_mirror_url(tmp_path):
    from portolan_tiles_sync import documents

    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": "N00_E006",
                "bbox": (6.0, 0.0, 7.0, 1.0),
                "assets": {"dem": "https://example.com/N00_E006_DEM.tif"},
            }
        ],
    )
    original = _collection_original(
        assets={"geoparquet-items": {"href": "./items.parquet"}},
        renders={"dem": {"assets": ["dem"], "colormap_name": "terrain", "rescale": [[0, 4000]]}},
    )
    collection_href = f"file://{tmp_path.as_posix()}/collection.json"
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [{"catalog": "synthcat", "id": "grid", "href": collection_href, "original": original}],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/grid/mosaic/dem:\n    mosaic: true\n"
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/dem"]
    items_url = f"file://{items_path.as_posix()}"
    # The URL the mosaic was actually scanned from -- the collection's own
    # relative "./items.parquet" resolved against its collection href.
    assert record["items_url"] == items_url
    assert record["href"] is None
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))

    # ... and that is the key the raster branch of lookup.json uses, so a
    # client holding the mirror URL resolves it to this mosaic (issue #41).
    lookup = documents.build_lookup(result.full, result.gateway, "2026-12-07T12:00:00Z")
    assert lookup["by_raster_href"][items_url] == [
        {
            "id": "synthcat/grid/mosaic/dem",
            "kind": "cog-mosaic",
            "asset_key": "dem",
            "presets": ["dem"],
        }
    ]


def test_prepare_manifests_an_auto_detected_mosaic_is_keyed_into_the_lookup_too(tmp_path):
    """#36 G2a (PR #46) finds a mosaic with no ``sources/`` entry at all;
    issue #41 must key THAT record into ``by_raster_href`` exactly like an
    override-opted one -- ``items_url`` is set inside the one ``targets``
    loop, which covers both, rather than on the override path alone."""
    from portolan_tiles_sync import documents

    item_href = "https://example.com/naip/2024/mo_30cm_38090/visual.tif"
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": "mo_30cm_38090",
                "bbox": (-90.5, 38.5, -90.4, 38.6),
                "assets": {"visual": item_href},
            }
        ],
    )
    original = _collection_original(
        assets={
            "geoparquet-items": {
                "href": "./items.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["collection-mirror"],
            }
        },
    )
    original["item_assets"] = {
        "visual": {
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "roles": ["visual"],
        }
    }
    original["extent"] = {"spatial": {"bbox": [[-90.5, 38.5, -90.4, 38.6]]}}
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "naip-2024",
                "href": f"file://{tmp_path.as_posix()}/collection.json",
                "original": original,
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    # A real 3-band 8-bit COG at the item href: #36 G2b's representative
    # probe reads it and the rgb rung earns the mosaic its "natural"
    # preset, without which there would be no TileJSON to resolve to.
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(_make_handler({item_href: build_cog_bytes(band_count=3)}))
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
        )
    )

    # No sources_dir was passed at all -- this mosaic is auto-detected.
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    items_url = f"file://{items_path.as_posix()}"
    assert record["items_url"] == items_url
    assert set(record["presets"]) == {"natural"}

    lookup = documents.build_lookup(result.full, result.gateway, "2026-12-07T12:00:00Z")
    assert lookup["by_raster_href"][items_url] == [
        {
            "id": "synthcat/naip-2024/mosaic/visual",
            "kind": "cog-mosaic",
            "asset_key": "visual",
            "presets": ["natural"],
        }
    ]


# ---------------------------------------------------------------------------
# #50: the bounded pool, the per-run item budget, and its admission tiers
#
# The outage: auto-detection (#36 G2a, PR #46) made ``candidates_for``
# propose 3,158 mosaics across the live registry instead of
# ``overrides.yaml``'s seven, and each one cost a serial, networked
# item-mirror scan (measured 1.2-3.7 s, latency-bound). The resulting ~53
# minutes overran ``sync.yml``'s 45-minute ``timeout-minutes``, so no sync
# published anything from 2026-12-13 20:04 UTC until this change. These
# cover the ``manifest`` half: the pool, and the tier a target is priced
# under.
# ---------------------------------------------------------------------------


class _Override:
    """Just the ``mosaic`` attribute ``_opted_in_mosaic`` reads."""

    def __init__(self, mosaic):
        self.mosaic = mosaic


def test_opted_in_mosaic_reads_the_override_entry_not_the_target_source():
    """The bug the live measurement caught: ``_mosaic_targets`` records
    ``source="overrides.yaml"`` only for an id auto-detection did NOT
    already propose, and since #46 all seven real ``mosaic: true`` ids ARE
    auto-detected -- so keying the opted-in tier off ``target.source``
    left every one of them in ``ADMIT_NEW`` and deferred."""
    overrides = {
        "cat/coll/mosaic/dem": _Override(True),
        "cat/coll/mosaic/off": _Override(False),
        "cat/coll/mosaic/none": _Override(None),
    }
    assert manifest._opted_in_mosaic(overrides, "cat/coll/mosaic/dem") is True
    assert manifest._opted_in_mosaic(overrides, "cat/coll/mosaic/off") is False
    assert manifest._opted_in_mosaic(overrides, "cat/coll/mosaic/none") is False
    assert manifest._opted_in_mosaic(overrides, "cat/coll/mosaic/absent") is False


def test_in_pool_runs_a_single_key_without_starting_a_pool():
    """One mosaic (every fixture in this module, and a ``--catalog`` run)
    stays single-threaded, so a failure is debuggable in the caller's own
    thread."""
    import threading

    seen: list[int] = []

    def work(key: str) -> str:
        seen.append(threading.get_ident())
        return key.upper()

    assert manifest._in_pool(["a"], work, workers=16) == {"a": "A"}
    assert seen == [threading.get_ident()]


def test_in_pool_keys_every_result_by_its_own_input():
    """Results are keyed, never positional: the caller merges them
    sequentially afterwards, so nothing may depend on completion order."""
    results = manifest._in_pool(["a", "b", "c"], lambda key: key * 2, workers=4)
    assert results == {"a": "aa", "b": "bb", "c": "cc"}


def test_count_mirrors_prices_each_distinct_mirror_and_collects_its_warnings(tmp_path):
    good = tmp_path / "good.parquet"
    _write_items_parquet(
        good, [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "a.tif"}}]
    )
    good_url = f"file://{good.as_posix()}"
    missing_url = f"file://{(tmp_path / 'missing.parquet').as_posix()}"
    warnings: list[str] = []

    counts, emitted = manifest._count_mirrors([good_url, missing_url], warnings=warnings)

    assert counts == {good_url: 1, missing_url: None}
    assert len(warnings) == 1
    assert "could not read item count" in warnings[0]
    # Finding 5: the texts are handed back so the build phase can drop the
    # identical repeat ``mosaic_for``'s own retry would produce.
    assert emitted == frozenset(warnings)


def _mosaic_collection_original(*, asset_keys: tuple[str, ...], bbox: tuple) -> dict:
    """A collection that auto-detection proposes one mosaic per
    ``asset_keys`` entry for (#36 G2a): a conformant item mirror plus
    COG-typed ``item_assets``."""
    original = _collection_original(
        assets={
            "geoparquet-items": {
                "href": "./items.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["collection-mirror"],
            }
        },
    )
    original["item_assets"] = {
        key: {"type": "image/tiff; application=geotiff; profile=cloud-optimized"}
        for key in asset_keys
    }
    original["extent"] = {"spatial": {"bbox": [list(bbox)]}}
    return original


def _mosaic_collection(
    *, catalog: str, collection_id: str, asset_keys: tuple[str, ...]
) -> Collection:
    """A ``Collection`` carrying collection-declared mosaic metadata for
    ``asset_keys`` (#36 G2a auto-detection), for calling
    ``manifest._mosaic_targets`` directly -- no items table or network
    needed, since id derivation never scans items."""
    return Collection(
        catalog=catalog,
        id=collection_id,
        href=f"https://example.com/{catalog}/{collection_id}",
        title=None,
        description=None,
        license=None,
        tilesets=(),
        styles=(),
        raster_assets=(),
        zarr_assets=(),
        original=_mosaic_collection_original(
            asset_keys=asset_keys, bbox=(0.0, 0.0, 1.0, 1.0)
        ),
    )


# ---------------------------------------------------------------------------
# mosaic asset-key dot collapsing -- the openlandmap-ecodatacube bug
#
# 37 of that catalog's raster records carry a depth-band asset key like
# ``bd.core_iso...b0cm..20cm``: a literal ".." survived into the
# published raster ID because ``rasters.sanitize_asset_key`` replaced
# disallowed characters but never collapsed adjacent dots the way
# ``ids.sanitize_segment`` already did for every other identifier
# segment. The catalog index kept advertising ``tilejson_url``/
# ``tiles_url`` built from that ID, but every request 404s at the edge
# (``edge/viewer-request.js``'s ``isMalformed``: any URI containing the
# substring ".." is rejected before origin is ever consulted) -- so the
# failure was neither a dropped record nor a missing document, but an
# advertised URL the edge structurally refuses to route.
# ---------------------------------------------------------------------------


def test_mosaic_targets_sanitizes_a_dotted_asset_key_with_no_double_dot(tmp_path):
    collection = _mosaic_collection(
        catalog="openlandmap-ecodatacube",
        collection_id="edc-bd-core_iso-11272-2017-g-cm3",
        asset_keys=("bd.core_iso.11272.2017.g.cm3_m_30m_b0cm..20cm",),
    )
    warnings: list[str] = []

    targets = manifest._mosaic_targets([collection], {}, warnings=warnings)

    assert len(targets) == 1
    raster_id = targets[0].raster_id
    assert ".." not in raster_id
    assert raster_id == (
        "openlandmap-ecodatacube/edc-bd-core_iso-11272-2017-g-cm3/mosaic/"
        "bd.core_iso.11272.2017.g.cm3_m_30m_b0cm__20cm"
    )
    assert warnings == []


def test_mosaic_targets_resolves_a_dot_collapse_collision_with_a_warning():
    """Collision-safety check (task-brief ruling): if dot-collapsing ever
    makes two distinct item_assets keys sanitize to the same mosaic id --
    here ``b0cm..20cm`` and a sibling literally spelled ``b0cm__20cm`` --
    ``_mosaic_targets``' own existing first-wins rule resolves it (#39
    review, finding 1): exactly one target survives, its id never
    contains "..", and the loser is named in a warning rather than
    silently served under -- or merged into -- the winner's id."""
    collection = _mosaic_collection(
        catalog="cat",
        collection_id="col",
        asset_keys=("b0cm..20cm", "b0cm__20cm"),
    )
    warnings: list[str] = []

    targets = manifest._mosaic_targets([collection], {}, warnings=warnings)

    assert len(targets) == 1
    assert targets[0].raster_id == "cat/col/mosaic/b0cm__20cm"
    assert any(
        "sanitizes to the id already claimed by" in warning for warning in warnings
    ), warnings


# ---------------------------------------------------------------------------
# Item-level mirror detection (task-3 brief)
#
# The sentinel-2 quarterly shape: the collection carries no mirror of its
# own, and each quarter is an Item whose assets hold that quarter's
# items.parquet and overview COG. An override id names the quarter BEFORE
# ``/mosaic/`` -- the form ``_mosaic_targets`` used to reject outright.
# ---------------------------------------------------------------------------

_ITEM_MIRROR_DOC = {
    "type": "Feature",
    "id": "2025.Q4",
    "assets": {
        "data": {
            "href": "./items.parquet",
            "type": "application/vnd.apache.parquet",
            "roles": ["data"],
        },
        "overview": {
            "href": "./overview.tif",
            "type": "image/tiff; application=geotiff",
            "roles": ["overview"],
        },
    },
}


def _item_mosaic_collection(
    *,
    catalog: str = "s2",
    collection_id: str = "mosaics",
    asset_keys: tuple[str, ...] = ("B04", "B03", "B02"),
    item_ids: tuple[str, ...] = ("2025.Q4",),
    with_own_mirror: bool = False,
) -> Collection:
    """A collection whose quarters are Items: ``item_assets`` naming the
    bands, one ``rel="item"`` link per quarter, and (unless
    ``with_own_mirror``) no mirror asset of its own -- so auto-detection
    proposes nothing and a test's target list is exactly the override's."""
    original = _collection_original(
        links=[
            {"rel": "item", "href": f"./quarter={item_id}/{item_id}.json"}
            for item_id in item_ids
        ],
        assets=(
            {
                "geoparquet-items": {
                    "href": "./items.parquet",
                    "type": "application/vnd.apache.parquet",
                    "roles": ["collection-mirror"],
                }
            }
            if with_own_mirror
            else {}
        ),
    )
    original["item_assets"] = {
        key: {"type": "image/tiff; application=geotiff; profile=cloud-optimized"}
        for key in asset_keys
    }
    original["extent"] = {"spatial": {"bbox": [[0.0, 0.0, 1.0, 1.0]]}}
    return Collection(
        catalog=catalog,
        id=collection_id,
        href=f"https://example.com/{catalog}/{collection_id}/collection.json",
        title=None,
        description=None,
        license=None,
        tilesets=(),
        styles=(),
        raster_assets=(),
        zarr_assets=(),
        original=original,
    )


def _band_group_override(
    assets: tuple[str, ...], *, quadkey_zoom: int | None = None
) -> sources.RasterOverrideEntry:
    return sources.RasterOverrideEntry(
        title=None,
        attribution=None,
        presets=None,
        mosaic=True,
        assets=assets,
        quadkey_zoom=quadkey_zoom,
    )


def test_an_item_level_override_id_resolves_to_its_collection_and_band_group():
    # The regression this task exists for: the quarter sits BEFORE /mosaic/.
    fetched: list[str] = []

    def fetch_item(href: str):
        fetched.append(href)
        return _ITEM_MIRROR_DOC

    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {
            "s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(
                ("B04", "B03", "B02"), quadkey_zoom=10
            )
        },
        warnings=warnings,
        fetch_item=fetch_item,
    )

    assert [(t.raster_id, t.item_id, t.asset_keys) for t in targets] == [
        ("s2/mosaics/2025.Q4/mosaic/B04-B03-B02", "2025.Q4", ("B04", "B03", "B02"))
    ]
    assert warnings == []
    # The ITEM's own mirror, not the collection's -- the downstream build
    # must scan that quarter's parquet and no other.
    assert targets[0].items_href == (
        "https://example.com/s2/mosaics/quarter=2025.Q4/items.parquet"
    )
    # The SAME Item's overview COG, resolved by role -- carried so
    # attaching it costs no second fetch of this document.
    assert targets[0].overview_href == (
        "https://example.com/s2/mosaics/quarter=2025.Q4/overview.tif"
    )
    # Controller ruling: carried verbatim from the override entry.
    assert targets[0].quadkey_zoom == 10
    # ``asset_key`` stays readable for every untouched call site.
    assert targets[0].asset_key == "B04"
    assert fetched == ["https://example.com/s2/mosaics/quarter=2025.Q4/2025.Q4.json"]


def test_an_item_level_override_coexists_with_the_collections_own_mosaics():
    """The realistic shape: the collection ALSO carries a mirror, so
    auto-detection proposes one single-band mosaic per item asset and the
    item-level band group is an addition, not a replacement. Each
    collection-level target keeps the collection's own mirror."""
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection(with_own_mirror=True)],
        {
            "s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(
                ("B04", "B03", "B02")
            )
        },
        warnings=[],
        fetch_item=lambda href: _ITEM_MIRROR_DOC,
    )

    assert [target.raster_id for target in targets] == [
        "s2/mosaics/2025.Q4/mosaic/B04-B03-B02",
        "s2/mosaics/mosaic/B02",
        "s2/mosaics/mosaic/B03",
        "s2/mosaics/mosaic/B04",
    ]
    assert [target.items_href for target in targets[1:]] == [None, None, None]
    # A collection-level target resolves its mirror AND its overview the
    # way it always has, in phase 1 and ``_attach_mosaic_overviews`` --
    # neither is carried on the target.
    assert [target.overview_href for target in targets[1:]] == [None, None, None]
    assert targets[0].item_id == "2025.Q4"


def test_an_item_level_override_is_built_when_the_item_declares_no_overview():
    """A missing overview is not a refusal: the mosaic still builds, and
    the target simply carries no overview href for a later task to
    attach."""
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {"s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(("B04", "B03", "B02"))},
        warnings=[],
        fetch_item=lambda href: {
            "assets": {k: v for k, v in _ITEM_MIRROR_DOC["assets"].items() if k == "data"}
        },
    )

    assert len(targets) == 1
    assert targets[0].items_href is not None
    assert targets[0].overview_href is None


def test_an_override_naming_an_undeclared_band_warns_and_drops_the_group():
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {"s2/mosaics/2025.Q4/mosaic/B4-B03-B02": _band_group_override(("B4", "B03", "B02"))},
        warnings=warnings,
        fetch_item=lambda href: _ITEM_MIRROR_DOC,
    )

    assert targets == []
    assert any("B4" in warning for warning in warnings), warnings


def test_an_override_repeating_a_band_warns_and_drops_the_group():
    """A duplicate key is a typo, not a band order: the scan would emit
    one href array of three times the items and an ``assets`` list
    claiming three bands, a shape contracts.md §8 says cannot exist.
    Reported HERE, where the raster id that carries the typo is known."""
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {"s2/mosaics/2025.Q4/mosaic/B04-B04-B02": _band_group_override(("B04", "B04", "B02"))},
        warnings=warnings,
        fetch_item=lambda href: _ITEM_MIRROR_DOC,
    )

    assert targets == []
    assert any("'B04'" in warning and "repeat" in warning for warning in warnings), warnings


def test_an_item_level_override_is_dropped_when_the_segment_is_not_the_band_group():
    """The id's last segment must BE what ``band_group_segment``
    synthesizes: a mismatch would publish the group's tiles at a path the
    override author never wrote."""
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {"s2/mosaics/2025.Q4/mosaic/rgb": _band_group_override(("B04", "B03", "B02"))},
        warnings=warnings,
        fetch_item=lambda href: _ITEM_MIRROR_DOC,
    )

    assert targets == []
    assert any("'B04-B03-B02'" in warning and "'rgb'" in warning for warning in warnings), warnings


def test_an_item_level_override_refuses_an_item_id_outside_the_segment_grammar():
    """Review finding 1. ``item_hrefs`` keys by the item JSON's filename
    stem, so a hive-named file ``quarter=2025.Q4.json`` yields the stem
    ``quarter=2025`` -- an override author copying the publisher's own
    stems would otherwise build a raster id carrying ``=``, outside §18's
    ``^[A-Za-z0-9._~:@-]{1,64}$``, and the edge would refuse every URL the
    catalog index then advertises."""
    fetched: list[str] = []
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection(item_ids=("quarter=2025",))],
        {
            "s2/mosaics/quarter=2025/mosaic/B04-B03-B02": _band_group_override(
                ("B04", "B03", "B02")
            )
        },
        warnings=warnings,
        fetch_item=fetched.append,
    )

    assert targets == []
    # Refused on the id alone: no link lookup, no request.
    assert fetched == []
    assert any(
        "'quarter=2025'" in warning and "segment" in warning for warning in warnings
    ), warnings


def test_an_item_level_override_refuses_an_over_long_item_id():
    long_id = "q" * 65
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection(item_ids=(long_id,))],
        {f"s2/mosaics/{long_id}/mosaic/B04-B03-B02": _band_group_override(("B04", "B03", "B02"))},
        warnings=warnings,
        fetch_item=lambda href: _ITEM_MIRROR_DOC,
    )

    assert targets == []
    assert any("segment" in warning for warning in warnings), warnings


def test_two_band_groups_on_one_quarter_fetch_that_item_once():
    """Review finding 3: the Item document and the collection's own
    ``rel="item"`` map are memoized per ``_mosaic_targets`` call, so N
    band groups on one quarter cost one GET, not N."""
    fetched: list[str] = []

    def fetch_item(href: str):
        fetched.append(href)
        return _ITEM_MIRROR_DOC

    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {
            "s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(
                ("B04", "B03", "B02")
            ),
            "s2/mosaics/2025.Q4/mosaic/B03-B04-B02": _band_group_override(
                ("B03", "B04", "B02")
            ),
        },
        warnings=warnings,
        fetch_item=fetch_item,
    )

    assert [target.raster_id for target in targets] == [
        "s2/mosaics/2025.Q4/mosaic/B03-B04-B02",
        "s2/mosaics/2025.Q4/mosaic/B04-B03-B02",
    ]
    assert warnings == []
    assert fetched == ["https://example.com/s2/mosaics/quarter=2025.Q4/2025.Q4.json"]


def test_an_item_whose_read_failed_is_not_retried_for_a_second_band_group():
    """The memo remembers a FAILURE too: a 404 on one quarter costs one
    request however many groups name it, and each id still gets its own
    warning."""
    fetched: list[str] = []

    def fetch_item(href: str):
        fetched.append(href)
        raise OSError("not found")

    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {
            "s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(
                ("B04", "B03", "B02")
            ),
            "s2/mosaics/2025.Q4/mosaic/B03-B04-B02": _band_group_override(
                ("B03", "B04", "B02")
            ),
        },
        warnings=warnings,
        fetch_item=fetch_item,
    )

    assert targets == []
    assert len(fetched) == 1
    assert len([w for w in warnings if "not found" in w]) == 2, warnings


def test_an_item_level_override_naming_an_unlinked_item_warns_and_fetches_nothing():
    fetched: list[str] = []
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection(item_ids=("2025.Q4",))],
        {"s2/mosaics/2024.Q1/mosaic/B04-B03-B02": _band_group_override(("B04", "B03", "B02"))},
        warnings=warnings,
        fetch_item=fetched.append,
    )

    assert targets == []
    assert fetched == []
    assert any("2024.Q1" in warning for warning in warnings), warnings


def test_an_item_level_override_whose_item_cannot_be_read_warns_and_is_skipped():
    def fetch_item(href: str):
        raise OSError("connection reset")

    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {"s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(("B04", "B03", "B02"))},
        warnings=warnings,
        fetch_item=fetch_item,
    )

    assert targets == []
    assert any("connection reset" in warning for warning in warnings), warnings


def test_an_item_level_override_whose_item_carries_no_mirror_warns():
    warnings: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection()],
        {"s2/mosaics/2025.Q4/mosaic/B04-B03-B02": _band_group_override(("B04", "B03", "B02"))},
        warnings=warnings,
        fetch_item=lambda href: {"type": "Feature", "assets": {}},
    )

    assert targets == []
    assert any("no item-mirror asset" in warning for warning in warnings), warnings


def test_detection_fetches_no_item_document_for_a_collection_with_no_item_override():
    # The crawl fetches zero item documents today; this must stay true for
    # the other 460 collections -- including one carrying a plain
    # COLLECTION-level mosaic override, which names no item at all.
    fetches: list[str] = []
    targets = manifest._mosaic_targets(
        [_item_mosaic_collection(catalog="other", collection_id="coll", with_own_mirror=True)],
        {
            "other/coll/mosaic/B04": sources.RasterOverrideEntry(
                title=None, attribution=None, presets=None, mosaic=True
            )
        },
        warnings=[],
        fetch_item=fetches.append,
    )

    assert fetches == []
    assert [target.raster_id for target in targets] == [
        "other/coll/mosaic/B02",
        "other/coll/mosaic/B03",
        "other/coll/mosaic/B04",
    ]


# ---------------------------------------------------------------------------
# Task 11: an item-level band group's OWN overview, at its own raised floor
# ---------------------------------------------------------------------------


def _item_level_overview_fixture(tmp_path: Path, *, quadkey_zoom: int | None = None):
    """A realistic ``sentinel-2-quarterly-cloudless-mosaics`` shape: the
    collection carries no mirror/overview of its own at all -- each
    quarter is an Item that carries its OWN items-table mirror (a real
    local parquet, so ``mosaic_for`` actually scans it) and its OWN
    overview COG (served over https and probed for real, through
    ``httpx.MockTransport``, the same way ``test_mosaics.py``'s
    ``_naip_fixture`` probes a collection-level one). Returns everything
    a test needs to drive ``_prepare``/``_run`` and then check the
    record it produces."""
    directory = tmp_path / "quarter"
    directory.mkdir()
    items_path = directory / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": f"tile-{index}",
                "bbox": (float(index), 0.0, float(index) + 1.0, 1.0),
                "assets": {
                    "B04": f"https://example.com/{index}-B04.tif",
                    "B03": f"https://example.com/{index}-B03.tif",
                    "B02": f"https://example.com/{index}-B02.tif",
                },
            }
            for index in range(2)
        ],
    )
    item_href = "https://example.com/s2/mosaics/quarter=2025.Q4/2025.Q4.json"
    overview_href = "https://example.com/s2/mosaics/quarter=2025.Q4/overview.tif"
    item_document = {
        "type": "Feature",
        "id": "2025.Q4",
        "assets": {
            "data": {
                "href": f"file://{items_path.as_posix()}",
                "type": "application/vnd.apache.parquet",
                "roles": ["collection-mirror"],
            },
            "overview": {
                "href": overview_href,
                "type": "image/tiff; application=geotiff",
                "roles": ["overview"],
            },
        },
    }

    original = _collection_original(
        links=[{"rel": "item", "href": item_href}],
    )
    original["item_assets"] = {
        key: {"type": "image/tiff; application=geotiff; profile=cloud-optimized"}
        for key in ("B04", "B03", "B02")
    }
    original["extent"] = {"spatial": {"bbox": [[0.0, 0.0, 2.0, 1.0]]}}
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "s2",
                "id": "mosaics",
                "href": "https://example.com/s2/mosaics/collection.json",
                "original": original,
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["s2"])

    overview_blob = build_cog_bytes(band_count=3, nodata=None, overview_count=1)
    served = {overview_href: overview_blob}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url not in served:
            return httpx.Response(404)
        range_header = request.headers.get("Range", "bytes=0-16383")
        start_s, end_s = range_header[len("bytes=") :].split("-")
        start = int(start_s)
        end = min(int(end_s), len(served[url]) - 1)
        return httpx.Response(
            206,
            content=served[url][start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(served[url])}"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    quadkey_line = f"    quadkey_zoom: {quadkey_zoom}\n" if quadkey_zoom is not None else ""
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  s2/mosaics/2025.Q4/mosaic/B04-B03-B02:\n"
        "    mosaic: true\n"
        "    assets: [B04, B03, B02]\n"
        f"{quadkey_line}"
        "    presets:\n"
        "      natural:\n"
        "        rescale: [[0, 2500], [0, 2500], [0, 2500]]\n"
        "        nodata: -32768\n"
    )

    return {
        "parquet_path": parquet_path,
        "catalogs_path": catalogs_path,
        "client": client,
        "sources_dir": sources_dir,
        "item_href": item_href,
        "item_document": item_document,
        "overview_href": overview_href,
    }


def _patch_item_fetch(monkeypatch, documents: dict[str, dict]) -> None:
    """Route ``_fetch_item_document``'s own ``read_text`` call to canned
    documents, keyed by item href -- never a real request -- the same
    network boundary ``textio.read_text`` itself is, patched as the
    module-level name ``manifest.py`` looks it up through. Covers both
    detection's own item fetch and (task-11 review, IMPORTANT 1)
    ``_default_step_overview``'s further fetch of a DIFFERENT item, when
    a test's axis extends past the override's own anchor."""

    def fake_read_text(source: str) -> str:
        assert source in documents, (source, sorted(documents))
        return json.dumps(documents[source])

    monkeypatch.setattr(manifest, "read_text", fake_read_text)


def test_a_band_group_record_takes_its_overview_from_its_own_item(tmp_path, monkeypatch):
    # Not the collection-level overview -- there is none here at all, so
    # the record's overview can only have come from the ITEM's own
    # ``mosaics.item_mirror_assets`` resolution, carried on the target
    # since detection (task-3 brief) and, until this task, never read by
    # the record-building phase.
    fixture = _item_level_overview_fixture(tmp_path)
    _patch_item_fetch(monkeypatch, {fixture["item_href"]: fixture["item_document"]})

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    raster_id = "s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    assert raster_id in result.full["rasters"], result.warnings
    record = result.full["rasters"][raster_id]
    assert record["overview_href"] == fixture["overview_href"]
    assert record["overview_href"].endswith("quarter=2025.Q4/overview.tif")
    assert record["minzoom"] == 0


def test_a_band_group_representative_probe_is_attempted_and_warns_when_it_fails(
    tmp_path, monkeypatch
):
    """Review finding: ``manifest.py``'s representative-probe wiring
    (#36 G2b) only ever set ``probe_hrefs.representatives[raster_id]``
    when ``mosaic_doc["items"]`` was a flat list of strings; for a band
    group ``items`` is a dict, so the representative was silently never
    set at all. Two consequences this guards against: (1) the
    "representative item could not be probed" warning could never fire
    for a band group, and (2) the overview shape comparison below ran
    with ``representative_probe=None`` always, never a real probe.

    The representative is now the first band's first href -- the
    document's own ``assets`` order (``B04`` here), never the record's
    ``asset_keys`` -- which this fixture's transport does not serve (only
    the overview is), so the probe must fail and the warning must fire.

    The sentinel-2-shaped case itself must NOT change its published
    shape: a failed probe is not a ``CogProbe``, so ``same_shape`` is
    still False and the record still takes the neutral-overview branch
    (``overview_preset`` the derived ``natural``/``bidx [1, 2, 3]``
    preset, ``overview_href`` and ``minzoom`` unchanged from before this
    fix -- see ``test_a_band_group_record_takes_its_overview_from_its_own_item``
    above for the pre-existing assertions this one does not disturb)."""
    fixture = _item_level_overview_fixture(tmp_path)
    _patch_item_fetch(monkeypatch, {fixture["item_href"]: fixture["item_document"]})

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    raster_id = "s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    assert raster_id in result.full["rasters"], result.warnings
    record = result.full["rasters"][raster_id]

    assert any(
        "representative item" in warning
        and "0-B04.tif" in warning
        and "could not be probed" in warning
        for warning in result.warnings
    ), result.warnings

    # Unchanged by this fix: still the neutral-overview branch.
    assert record["overview_href"] == fixture["overview_href"]
    assert record["overview_preset"] is not None
    assert record["overview_preset"]["bidx"] == [1, 2, 3]
    assert record["minzoom"] == 0


def test_the_overview_switch_zoom_equals_the_records_raised_floor(tmp_path, monkeypatch):
    from portolan_tiles_sync import documents

    fixture = _item_level_overview_fixture(tmp_path, quadkey_zoom=10)
    _patch_item_fetch(monkeypatch, {fixture["item_href"]: fixture["item_document"]})

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    raster_id = "s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    record = result.full["rasters"][raster_id]
    assert record["mosaic_minzoom"] == 10

    manifest_doc = documents.build_raster_manifest(
        result.full, "2026-12-07T12:00:00Z", warnings=[]
    )
    compact = manifest_doc["rasters"][raster_id]
    assert compact["o"]["z"] == 10


def _extended_axis_overview_fixture(
    tmp_path: Path,
    *,
    labels: tuple[str, ...] = ("2025.Q4", "2026.Q1"),
    steps_without_overview: tuple[str, ...] = (),
    shared_overview: bool = False,
    steps_with_insecure_overview: tuple[str, ...] = (),
):
    """The regression task-11 review IMPORTANT 1 exists for: the SAME
    item-level override as ``_item_level_overview_fixture``, but the
    collection also declares a ``cube:dimensions`` temporal axis whose
    ``values`` name a SECOND quarter, ``2026.Q1``, past the override's
    own anchor (``2025.Q4``) -- so ``temporal.step_url_overrides``
    extends the record's axis and ``default_step`` becomes ``2026.Q1``,
    the LAST declared label, never the anchor. Both quarters are real
    Items, each with its own local parquet mirror and its own overview
    COG (served for real, over ``httpx.MockTransport``) -- so a test can
    tell whether the record's overview tracks the axis's actual default
    or stays frozen to the id's own anchor segment.

    One band href (task-11 review, minor take) is ALSO served as a real
    single-band COG, so the fixture does not reach its assertions merely
    because nothing else was ever probed -- a band group never carries a
    representative href (`mosaic_for`'s ``items`` entries are lists, not
    bare strings, for a group), so ``same_shape`` can never be true here
    regardless; this proves that by giving the probe something real to
    find, not by leaving the lookup empty.

    ``labels`` extends the axis past two quarters (issue #108's per-step
    overviews need three to tell "one step missing" from "all but the
    default missing"); ``steps_without_overview`` names the labels whose
    Item declares no ``overview`` asset at all.

    ``shared_overview`` makes every step's Item declare the SAME
    overview href -- what a publisher gets for free by writing a
    RELATIVE ``overview.tif`` into flat sibling Item JSON, and the one
    layout in which per-step resolution succeeds for every step while
    still being one date's pixels. ``steps_with_insecure_overview``
    names labels whose overview href is ``http://``, so the per-step
    half of the ``_cog_skip_reason`` host/scheme gate gets exercised
    rather than only the default step's. The defaults are the original
    two-quarter shape, byte for byte."""
    directory = tmp_path / "two-quarters"
    directory.mkdir()
    quarters = {}
    for label in labels:
        partition = directory / f"quarter={label}"
        partition.mkdir()
        items_path = partition / "items.parquet"
        _write_items_parquet(
            items_path,
            [
                {
                    "id": f"{label}-tile-{index}",
                    "bbox": (float(index), 0.0, float(index) + 1.0, 1.0),
                    "assets": {
                        "B04": f"https://example.com/{label}-{index}-B04.tif",
                        "B03": f"https://example.com/{label}-{index}-B03.tif",
                        "B02": f"https://example.com/{label}-{index}-B02.tif",
                    },
                }
                for index in range(2)
            ],
        )
        quarters[label] = {
            "items_path": items_path,
            "item_href": f"https://example.com/s2/mosaics/quarter={label}/{label}.json",
            "overview_href": (
                "https://example.com/s2/mosaics/overview.tif"
                if shared_overview
                else (
                    f"http://example.com/s2/mosaics/quarter={label}/overview.tif"
                    if label in steps_with_insecure_overview
                    else f"https://example.com/s2/mosaics/quarter={label}/overview.tif"
                )
            ),
        }

    documents = {}
    served = {}
    for label, info in quarters.items():
        assets = {
            "data": {
                "href": f"file://{info['items_path'].as_posix()}",
                "type": "application/vnd.apache.parquet",
                "roles": ["collection-mirror"],
            },
        }
        if label not in steps_without_overview:
            assets["overview"] = {
                "href": info["overview_href"],
                "type": "image/tiff; application=geotiff",
                "roles": ["overview"],
            }
            served[info["overview_href"]] = build_cog_bytes(
                band_count=3, nodata=None, overview_count=1
            )
        documents[info["item_href"]] = {
            "type": "Feature",
            "id": label,
            "assets": assets,
        }
    # The minor take: a real single-band COG behind one of the fixture's
    # own item-asset hrefs, so a representative probe -- if one were ever
    # attempted for a band group, which it is not -- would find real
    # bytes rather than a 404.
    served["https://example.com/2025.Q4-0-B04.tif"] = build_cog_bytes(
        band_count=1, nodata="-32768", overview_count=1
    )

    original = _collection_original(
        links=[{"rel": "item", "href": info["item_href"]} for info in quarters.values()],
    )
    original["item_assets"] = {
        key: {"type": "image/tiff; application=geotiff; profile=cloud-optimized"}
        for key in ("B04", "B03", "B02")
    }
    original["extent"] = {"spatial": {"bbox": [[0.0, 0.0, 2.0, 1.0]]}}
    original["partition:strategy"] = "temporal"
    original["partition:keys"] = [{"name": "quarter"}]
    original["cube:dimensions"] = {
        "time": {
            "type": "temporal",
            "extent": ["2025-10-01T00:00:00Z", "2026-01-01T00:00:00Z"],
            "values": list(labels),
        }
    }
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "s2",
                "id": "mosaics",
                "href": "https://example.com/s2/mosaics/collection.json",
                "original": original,
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["s2"])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url not in served:
            return httpx.Response(404)
        range_header = request.headers.get("Range", "bytes=0-16383")
        start_s, end_s = range_header[len("bytes=") :].split("-")
        start = int(start_s)
        end = min(int(end_s), len(served[url]) - 1)
        return httpx.Response(
            206,
            content=served[url][start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(served[url])}"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  s2/mosaics/2025.Q4/mosaic/B04-B03-B02:\n"
        "    mosaic: true\n"
        "    assets: [B04, B03, B02]\n"
        "    quadkey_zoom: 10\n"
        "    presets:\n"
        "      natural:\n"
        "        rescale: [[0, 2500], [0, 2500], [0, 2500]]\n"
        "        nodata: -32768\n"
    )

    return {
        "parquet_path": parquet_path,
        "catalogs_path": catalogs_path,
        "client": client,
        "sources_dir": sources_dir,
        "documents": documents,
        "overview_href_by_step": {
            label: info["overview_href"] for label, info in quarters.items()
        },
        # Stop serving one declared href's bytes, so its probe fails the
        # way an unreachable publisher URL does (the transport 404s every
        # url it does not hold).
        "unserve": served.pop,
    }


def test_the_overview_follows_the_default_step_past_its_own_anchor(tmp_path, monkeypatch):
    """Task-11 review, IMPORTANT 1: when the axis extends past the
    override's own anchor Item, the record's overview must follow
    ``default_step`` -- the SAME Item a step-less request actually
    renders (R10(a)) -- never stay frozen to the id's own anchor
    segment (``2025.Q4``), which would serve a stale quarter's pixels
    under a 200 once the publisher has moved on."""
    fixture = _extended_axis_overview_fixture(tmp_path)
    _patch_item_fetch(monkeypatch, fixture["documents"])

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    raster_id = "s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    assert raster_id in result.full["rasters"], result.warnings
    record = result.full["rasters"][raster_id]
    assert record["steps"] == ["2025.Q4", "2026.Q1"]
    assert record["default_step"] == "2026.Q1"
    # The load-bearing assertion: NOT the anchor's own overview (what the
    # pre-fix code would have frozen to), but the default step's.
    assert record["overview_href"] == fixture["overview_href_by_step"]["2026.Q1"]
    assert record["overview_href"] != fixture["overview_href_by_step"]["2025.Q4"]
    assert record["minzoom"] == 0


def test_every_step_resolves_its_own_overview_onto_the_record(tmp_path, monkeypatch):
    """Issue #108, the sync half: a STEPPED item-level mosaic resolves an
    overview per step, not only for the default one. The default's still
    lands in ``overview_href`` (``o.u``); every OTHER step's lands in
    ``step_overview_hrefs`` (``o.s``), so the engine can serve that
    quarter's own pixels below the switch zoom instead of R10(b)'s 204."""
    fixture = _extended_axis_overview_fixture(
        tmp_path, labels=("2025.Q4", "2026.Q1", "2026.Q2")
    )
    _patch_item_fetch(monkeypatch, fixture["documents"])

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    raster_id = "s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    assert raster_id in result.full["rasters"], result.warnings
    record = result.full["rasters"][raster_id]
    assert record["steps"] == ["2025.Q4", "2026.Q1", "2026.Q2"]
    assert record["default_step"] == "2026.Q2"
    # Unchanged by this task: the default step's own overview, and the
    # floor it drops to 0.
    assert record["overview_href"] == fixture["overview_href_by_step"]["2026.Q2"]
    assert record["minzoom"] == 0
    # The new half: the other two steps, each its OWN url.
    assert record["step_overview_hrefs"] == {
        "2025.Q4": fixture["overview_href_by_step"]["2025.Q4"],
        "2026.Q1": fixture["overview_href_by_step"]["2026.Q1"],
    }
    assert len(set(record["step_overview_hrefs"].values())) == 2
    assert record["overview_href"] not in record["step_overview_hrefs"].values()


def test_a_step_whose_item_declares_no_overview_gets_no_per_step_entry(
    tmp_path, monkeypatch
):
    """A missing fallback beats a wrong one (R10(b)): the step with no
    overview of its own simply has no entry, and the other steps keep
    theirs rather than the whole map being suppressed."""
    fixture = _extended_axis_overview_fixture(
        tmp_path,
        labels=("2025.Q4", "2026.Q1", "2026.Q2"),
        steps_without_overview=("2026.Q1",),
    )
    _patch_item_fetch(monkeypatch, fixture["documents"])

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    raster_id = "s2/mosaics/2025.Q4/mosaic/B04-B03-B02"
    record = result.full["rasters"][raster_id]
    assert record["step_overview_hrefs"] == {
        "2025.Q4": fixture["overview_href_by_step"]["2025.Q4"]
    }
    assert record["overview_href"] == fixture["overview_href_by_step"]["2026.Q2"]
    assert record["minzoom"] == 0
    # One aggregate line at most, never one warning per step -- a
    # collection with 36 quarters would otherwise spend the whole of
    # ``guard.MAX_WARNINGS_PER_KIND`` saying the same thing.
    per_step_warnings = [w for w in result.warnings if "2026.Q1" in w]
    assert len(per_step_warnings) <= 1, result.warnings


def test_a_plain_mosaic_resolves_no_per_step_overviews(tmp_path, monkeypatch):
    # No time axis at all (one quarter, no ``cube:dimensions``): the
    # record carries no per-step map, so ``o`` stays exactly §18's
    # pre-#108 three keys.
    fixture = _item_level_overview_fixture(tmp_path)
    _patch_item_fetch(monkeypatch, {fixture["item_href"]: fixture["item_document"]})

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    record = result.full["rasters"]["s2/mosaics/2025.Q4/mosaic/B04-B03-B02"]
    assert not record.get("steps")
    assert not record.get("step_overview_hrefs")


def test_a_per_step_overview_that_cannot_be_probed_is_dropped(tmp_path, monkeypatch):
    """The probe gate, mirroring the default overview's own: an
    unprobeable per-step URL published into ``o.s`` would be a 502 at
    request time, so it gets no entry. Here the older quarter's overview
    is declared but its bytes are never served (404), while the default
    step's are."""
    fixture = _extended_axis_overview_fixture(tmp_path)
    _patch_item_fetch(monkeypatch, fixture["documents"])
    stale = fixture["overview_href_by_step"]["2025.Q4"]
    fixture["unserve"](stale)

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    record = result.full["rasters"]["s2/mosaics/2025.Q4/mosaic/B04-B03-B02"]
    assert record["overview_href"] == fixture["overview_href_by_step"]["2026.Q1"]
    assert record.get("step_overview_hrefs", {}) == {}
    assert any(
        "per-step overview COG(s) could not be probed" in warning and "2025.Q4" in warning
        for warning in result.warnings
    ), result.warnings


def test_steps_sharing_one_overview_href_get_no_per_step_entries(tmp_path, monkeypatch):
    """Review of PR #117: per-step resolution SUCCEEDING for every step is
    not the same as every step having its own pixels. A publisher whose
    Items sit as flat siblings and declare a relative ``overview.tif``
    resolves all three quarters to ONE url -- each from its own Item's own
    asset, so every gate upstream of this one passes. Publishing that map
    would answer all three quarters below the floor with one date's pixels
    under a confident 200, which is the stale-pixels failure R10 exists to
    prevent and strictly worse than the 204 it replaces. So the shared
    href is refused and those steps keep their 204."""
    fixture = _extended_axis_overview_fixture(
        tmp_path, labels=("2025.Q4", "2026.Q1", "2026.Q2"), shared_overview=True
    )
    _patch_item_fetch(monkeypatch, fixture["documents"])

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    record = result.full["rasters"]["s2/mosaics/2025.Q4/mosaic/B04-B03-B02"]
    # The default step still gets its overview and its floor of 0: o.u is
    # one known date's pixels for a step-less request, which is R10(a) and
    # exactly right.
    assert record["overview_href"] == "https://example.com/s2/mosaics/overview.tif"
    assert record["minzoom"] == 0
    # The load-bearing assertion: NOT {"2025.Q4": <that same url>, ...}.
    assert record.get("step_overview_hrefs", {}) == {}
    assert any(
        "one COG cannot be two dates' own pixels" in warning for warning in result.warnings
    ), result.warnings


def test_a_per_step_overview_on_a_refused_scheme_is_dropped(tmp_path, monkeypatch):
    """The per-step half of the ``_cog_skip_reason`` host/scheme gate,
    which the default step's own overview has had a test since task-11.
    An ``http://`` overview never reaches the probe batch, so the step
    keeps its hard floor rather than publishing a url the engine would
    refuse to open."""
    fixture = _extended_axis_overview_fixture(
        tmp_path,
        labels=("2025.Q4", "2026.Q1", "2026.Q2"),
        steps_with_insecure_overview=("2025.Q4",),
    )
    _patch_item_fetch(monkeypatch, fixture["documents"])

    result = _run(
        _prepare(
            registry_parquet=str(fixture["parquet_path"]),
            registry_catalogs=str(fixture["catalogs_path"]),
            client=fixture["client"],
            sources_dir=fixture["sources_dir"],
        )
    )

    record = result.full["rasters"]["s2/mosaics/2025.Q4/mosaic/B04-B03-B02"]
    # The https step keeps its entry; the http one has none.
    assert record["step_overview_hrefs"] == {
        "2026.Q1": fixture["overview_href_by_step"]["2026.Q1"]
    }
    assert any(
        "per-step overview asset(s) skipped (refused host or scheme)" in warning
        for warning in result.warnings
    ), result.warnings


def test_the_overrides_entry_declares_the_quarter_group():
    overrides = sources.load_overrides_file(
        Path(__file__).resolve().parents[2] / "sources" / "overrides.yaml"
    ).overrides
    entry = overrides.rasters[
        "sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02"
    ]
    assert entry.mosaic is True
    assert entry.assets == ("B04", "B03", "B02")
    assert entry.presets["natural"]["rescale"] == [[0, 2500], [0, 2500], [0, 2500]]
    # `color_operations.gamma` is `arr ** (1.0 / g)`, so the publisher's
    # documented exponent 0.55 ("stretched 0..2500 reflectance units to
    # 0..255 with exponent 0.55") is spelled as its RECIPROCAL here.
    # Writing 0.55 directly applied 1.818 and rendered the mosaic several
    # times too dark against its own overview (review of #111), so this
    # asserts the exponent is a BRIGHTENING one rather than just matching a
    # string.
    formula = entry.presets["natural"]["color_formula"]
    assert formula == "gamma rgb 1.818"
    assert float(formula.rsplit(" ", 1)[1]) > 1.0
    assert entry.presets["natural"]["nodata"] == -32768


def test_a_band_group_survives_the_preset_ladder_end_to_end(tmp_path):
    """Task-7 review, CRITICAL finding: a genuine multi-key band group
    used to crash ``presets.presets_for``'s "classes" rung
    (``_asset_entry``'s ``dict.get(list)`` -- ``TypeError: unhashable
    type: 'list'``), which ``guard.item_guard`` swallows into a warning
    -- so the record silently kept its seeded empty ``presets`` and
    dropped out of ``manifest/raster.json``, every per-preset TileJSON,
    WMTS and OGC, with no other signal than that one warning line.

    Drives a REAL 3-key band group all the way through
    ``_attach_raster_mosaics`` -> ``_attach_raster_presets`` ->
    ``rasters.mosaic_record`` (the override form, never item-level, so
    no network fetch is needed) and checks the record survives with its
    override preset AND its ordered ``asset_key`` list intact."""
    from portolan_tiles_sync import documents

    directory = tmp_path / "grid"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"tile-{index}",
                "bbox": (float(index), 0.0, float(index) + 1.0, 1.0),
                "assets": {
                    "B04": f"https://example.com/{index}-B04.tif",
                    "B03": f"https://example.com/{index}-B03.tif",
                    "B02": f"https://example.com/{index}-B02.tif",
                },
            }
            for index in range(2)
        ],
    )
    original = _collection_original(assets={"geoparquet-items": {"href": "./items.parquet"}})
    original["item_assets"] = {
        key: {"type": "image/tiff; application=geotiff; profile=cloud-optimized"}
        for key in ("B04", "B03", "B02")
    }
    original["extent"] = {"spatial": {"bbox": [[0.0, 0.0, 2.0, 1.0]]}}
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "s2",
                "id": "mosaics",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": original,
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["s2"])
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  s2/mosaics/mosaic/B04-B03-B02:\n"
        "    mosaic: true\n"
        "    assets: [B04, B03, B02]\n"
        "    presets:\n"
        "      rgb:\n"
        "        bidx: [1, 2, 3]\n"
    )

    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=_no_network_client(),
            sources_dir=sources_dir,
        )
    )

    raster_id = "s2/mosaics/mosaic/B04-B03-B02"
    assert not any(
        "TypeError" in warning and raster_id in warning for warning in result.warnings
    ), result.warnings
    assert raster_id in result.full["rasters"], result.warnings
    record = result.full["rasters"][raster_id]
    assert record["asset_key"] == ["B04", "B03", "B02"]
    assert "rgb" in record["presets"], record["warnings"]

    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))

    manifest_doc = documents.build_raster_manifest(result.full, "2026-12-07T12:00:00Z", warnings=[])
    assert raster_id in manifest_doc["rasters"], "the record must still be renderable"
    assert manifest_doc["rasters"][raster_id]["a"] == ["B04", "B03", "B02"]
    jsonschema.validate(manifest_doc, _load_schema("manifest-raster.schema.json"))


def _prepare_two_mosaic_collections(tmp_path, *, small_rows: int, big_rows: int):
    """Two auto-detected single-asset mosaic collections in one synthetic
    registry: ``big`` (``big_rows`` items) and ``small`` (``small_rows``),
    each with its own mirror. Returns the ``prepare_manifests`` kwargs."""
    for name, count in (("big", big_rows), ("small", small_rows)):
        directory = tmp_path / name
        directory.mkdir()
        _write_items_parquet(
            directory / "items.parquet",
            [
                {
                    "id": f"{name}-{index}",
                    "bbox": (0.0, 0.0, 1.0, 1.0),
                    "assets": {"data": f"https://example.com/{name}/{index}.tif"},
                }
                for index in range(count)
            ],
        )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": name,
                "href": f"file://{(tmp_path / name).as_posix()}/collection.json",
                "original": _mosaic_collection_original(
                    asset_keys=("data",), bbox=(0.0, 0.0, 1.0, 1.0)
                ),
            }
            for name in ("big", "small")
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return str(parquet_path), str(catalogs_path)


def _no_network_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))


def test_prepare_manifests_defers_a_mosaic_past_the_per_run_item_budget(tmp_path, monkeypatch):
    """The volume half of the #50 fix, end to end: the 1,283 candidates
    that survive ``MAX_RASTERS_PER_CATALOG`` against the live registry
    carry 24,303,563 item rows between them (measured 2026-12-14), at
    148-545 bytes of ``full.json`` each -- several GB that no
    ``timeout-minutes`` raise can fix. Past the budget, a mosaic is
    deferred to a later run and NAMED, never silently dropped."""
    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 3)
    registry_parquet, registry_catalogs = _prepare_two_mosaic_collections(
        tmp_path, small_rows=2, big_rows=5
    )

    result = _run(
        _prepare(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            client=_no_network_client(),
        )
    )

    rasters = result.full["rasters"]
    # Smallest first within the tier: the 2-item mosaic fits the budget of
    # 3, the 5-item one cannot and waits for a later run.
    assert "synthcat/small/mosaic/data" in rasters
    assert "synthcat/big/mosaic/data" not in rasters
    assert any(
        "'synthcat/big/mosaic/data' deferred to a later run" in warning
        for warning in result.warnings
    ), result.warnings
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_prepare_manifests_keeps_an_opted_in_mosaic_when_the_budget_is_tight(
    tmp_path, monkeypatch
):
    """``ADMIT_OPTED_IN`` end to end: the id ``overrides.yaml`` names is
    exempt from the budget entirely and is built even when nothing else
    fits -- the regression the live measurement caught, where ordering by
    size alone deferred all three collections this feature was built
    for in favour of auto-detected ML-training-chip mosaics."""
    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 1)
    registry_parquet, registry_catalogs = _prepare_two_mosaic_collections(
        tmp_path, small_rows=2, big_rows=5
    )
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/big/mosaic/data:\n    mosaic: true\n"
    )

    result = _run(
        _prepare(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            client=_no_network_client(),
            sources_dir=sources_dir,
        )
    )

    rasters = result.full["rasters"]
    assert "synthcat/big/mosaic/data" in rasters
    assert "synthcat/small/mosaic/data" not in rasters


def test_prepare_manifests_keeps_an_already_served_mosaic_when_the_budget_is_tight(
    tmp_path, monkeypatch
):
    """``ADMIT_SERVING`` end to end: a mosaic the previous manifest
    already carries is being served right now, so the budget never
    retires it -- the exemption that keeps this change from dropping ~350
    of the 1,283 mosaics run 49298515164 had just published."""
    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 1)
    registry_parquet, registry_catalogs = _prepare_two_mosaic_collections(
        tmp_path, small_rows=2, big_rows=5
    )
    previous_path = tmp_path / "previous.json"
    previous_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-12-13T20:04:22Z",
                "rasters": {
                    "synthcat/big/mosaic/data": {
                        "catalog": "synthcat",
                        "collection_id": "big",
                        "kind": "cog-mosaic",
                        "asset_key": "data",
                        "href": None,
                        "status": "ok",
                        "first_seen": "2026-12-01T00:00:00Z",
                    }
                },
            }
        )
    )

    result = _run(
        _prepare(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            client=_no_network_client(),
            previous_path=previous_path,
        )
    )

    rasters = result.full["rasters"]
    assert "synthcat/big/mosaic/data" in rasters
    assert "synthcat/small/mosaic/data" not in rasters


def test_prepare_manifests_builds_several_mosaics_through_the_pool_deterministically(tmp_path):
    """The time half of the fix: more than one admitted mosaic goes
    through ``_in_pool``, and the records it produces must not depend on
    how the pool scheduled anything -- every mutation happens in the
    sequential phase afterwards, in target order."""
    registry_parquet, registry_catalogs = _prepare_two_mosaic_collections(
        tmp_path, small_rows=2, big_rows=5
    )

    runs = [
        _run(
            _prepare(
                registry_parquet=registry_parquet,
                registry_catalogs=registry_catalogs,
                client=_no_network_client(),
            )
        ).full["rasters"]
        for _ in range(2)
    ]

    assert set(runs[0]) >= {"synthcat/big/mosaic/data", "synthcat/small/mosaic/data"}
    # Byte-identical between runs, key order included.
    assert json.dumps(runs[0], sort_keys=False) == json.dumps(runs[1], sort_keys=False)
    assert runs[0]["synthcat/big/mosaic/data"]["mosaic"]["item_count"] == 5
    assert runs[0]["synthcat/small/mosaic/data"]["mosaic"]["item_count"] == 2


def _many_mosaic_collections(tmp_path, names: list[str]):
    """One synthetic registry with a single-item mosaic collection per
    name, each with its own mirror, all in catalog ``synthcat``."""
    for name in names:
        directory = tmp_path / name
        directory.mkdir()
        _write_items_parquet(
            directory / "items.parquet",
            [
                {
                    "id": f"{name}-0",
                    "bbox": (0.0, 0.0, 1.0, 1.0),
                    "assets": {"data": f"https://example.com/{name}/0.tif"},
                }
            ],
        )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": name,
                "href": f"file://{(tmp_path / name).as_posix()}/collection.json",
                "original": _mosaic_collection_original(
                    asset_keys=("data",), bbox=(0.0, 0.0, 1.0, 1.0)
                ),
            }
            for name in names
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return str(parquet_path), str(catalogs_path)


def test_per_catalog_cap_does_not_displace_an_opted_in_mosaic(tmp_path, monkeypatch):
    """Review of #50, finding 3: ``MAX_RASTERS_PER_CATALOG`` used to be
    charged while walking targets in raster-ID order, BEFORE any tier was
    known -- so a catalog with more than the cap's worth of
    alphabetically-early ``ADMIT_NEW`` candidates spent its whole quota on
    them and dropped an ``overrides.yaml`` ``mosaic: true`` id that sorted
    later, silently bypassing the exemption the budget guarantees.

    Here ``aaa``/``bbb`` sort before ``zzz`` and the cap is 2, so the old
    order gave the quota to the two newcomers. The opted-in ``zzz`` must
    win it instead."""
    monkeypatch.setattr(manifest.rasters_mod, "MAX_RASTERS_PER_CATALOG", 2)
    registry_parquet, registry_catalogs = _many_mosaic_collections(
        tmp_path, ["aaa", "bbb", "zzz"]
    )
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/zzz/mosaic/data:\n    mosaic: true\n"
    )

    result = _run(
        _prepare(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            client=_no_network_client(),
            sources_dir=sources_dir,
        )
    )

    rasters = result.full["rasters"]
    assert "synthcat/zzz/mosaic/data" in rasters, sorted(rasters)
    # The cap still bounds the catalog to exactly its quota.
    assert len([rid for rid in rasters if "/mosaic/" in rid]) == 2


def test_per_catalog_cap_does_not_displace_an_already_served_mosaic(tmp_path, monkeypatch):
    """The same finding for ``ADMIT_SERVING``: a quota spent on newcomers
    must not retire a mosaic the previous manifest already carries."""
    monkeypatch.setattr(manifest.rasters_mod, "MAX_RASTERS_PER_CATALOG", 2)
    registry_parquet, registry_catalogs = _many_mosaic_collections(
        tmp_path, ["aaa", "bbb", "zzz"]
    )
    previous_path = tmp_path / "previous.json"
    previous_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-12-14T13:37:36Z",
                "rasters": {
                    "synthcat/zzz/mosaic/data": {
                        "catalog": "synthcat",
                        "collection_id": "zzz",
                        "kind": "cog-mosaic",
                        "asset_key": "data",
                        "href": None,
                        "status": "ok",
                        "first_seen": "2026-12-01T00:00:00Z",
                    }
                },
            }
        )
    )

    result = _run(
        _prepare(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            client=_no_network_client(),
            previous_path=previous_path,
        )
    )

    rasters = result.full["rasters"]
    assert "synthcat/zzz/mosaic/data" in rasters, sorted(rasters)
    assert len([rid for rid in rasters if "/mosaic/" in rid]) == 2


def test_an_unpriceable_mirror_is_reported_once_not_twice(tmp_path):
    """Review of #50, finding 5: a mirror that cannot be priced leaves its
    candidate admitted free of charge, and ``mosaic_for`` then retries the
    same ``count(*)``. An identical second failure must not print the
    identical line again -- once per candidate sharing that mirror."""
    original = _mosaic_collection_original(asset_keys=("data", "udm"), bbox=(0.0, 0.0, 1.0, 1.0))
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    # No items.parquet is ever written, so pricing AND the retry both fail.
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "broken",
                "href": f"file://{tmp_path.as_posix()}/collection.json",
                "original": original,
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])

    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=_no_network_client(),
        )
    )

    count_warnings = [w for w in result.warnings if "could not read item count" in w]
    # Two candidates share the one unreadable mirror; it is named once.
    assert len(count_warnings) == 1, count_warnings


def test_per_catalog_build_log_counts_each_mirror_once(tmp_path, caplog):
    """Review of #50, finding 4: the per-catalog stage line summed
    ``counts[items_url]`` once per TARGET, and several of one collection's
    ``item_assets`` keys are each their own candidate against ONE
    ``items.parquet`` -- so a 3-asset collection reported 3x its real item
    count (9x for a real FTW collection)."""
    directory = tmp_path / "grid"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"g{index}",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {
                    "data": f"https://example.com/{index}-data.tif",
                    "udm": f"https://example.com/{index}-udm.tif",
                    "visual": f"https://example.com/{index}-visual.tif",
                },
            }
            for index in range(4)
        ],
    )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "grid",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": _mosaic_collection_original(
                    asset_keys=("data", "udm", "visual"), bbox=(0.0, 0.0, 1.0, 1.0)
                ),
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])

    with caplog.at_level(logging.INFO, logger="portolan_tiles_sync.manifest"):
        result = _run(
            _prepare(
                registry_parquet=str(parquet_path),
                registry_catalogs=str(catalogs_path),
                client=_no_network_client(),
            )
        )

    # Three mosaics were built, all against one 4-row mirror.
    assert len([rid for rid in result.full["rasters"] if "/mosaic/" in rid]) == 3
    lines = [m for m in (r.getMessage() for r in caplog.records) if "mosaic build catalog=" in m]
    assert len(lines) == 1, lines
    # 4, the mirror's real row count -- not 12.
    assert "mosaics=3" in lines[0]
    assert "mirrors=1" in lines[0]
    assert "items=4" in lines[0]


# ---------------------------------------------------------------------------
# Task 6: a target's own ``quadkey_zoom`` override reaches the built document
#
# ``_MosaicTarget.quadkey_zoom`` was already carried verbatim from
# ``overrides.yaml`` by task 3 (see ``test_an_item_level_override_id_
# resolves_to_its_collection_and_band_group`` above) but nothing read it --
# this is that later task.
# ---------------------------------------------------------------------------


def test_a_targets_quadkey_zoom_override_reaches_the_built_document(tmp_path):
    collection = _mosaic_collection(catalog="cat", collection_id="col", asset_keys=("data",))
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": "a",
                "bbox": (-180.0, -85.0, 180.0, 85.0),
                "assets": {"data": "https://example.com/a.tif"},
            }
        ],
    )
    target = manifest._MosaicTarget(
        raster_id="cat/col/mosaic/data",
        collection=collection,
        asset_keys=("data",),
        source="overrides.yaml",
        quadkey_zoom=10,
    )

    outcomes = manifest._build_mosaics(
        [(target, str(items_path), None)],
        denied_hosts=frozenset(),
        allowed_item_hosts=None,
    )

    document = outcomes[target.raster_id].document
    assert document is not None
    assert document["quadkey_zoom"] == 10
    assert document["minzoom"] == 10


def test_a_target_with_no_override_keeps_the_global_floor(tmp_path):
    """The other half of the controller ruling: untouched records stay
    byte-for-byte today's behavior."""
    collection = _mosaic_collection(catalog="cat", collection_id="col", asset_keys=("data",))
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": "a",
                "bbox": (-180.0, -85.0, 180.0, 85.0),
                "assets": {"data": "https://example.com/a.tif"},
            }
        ],
    )
    target = manifest._MosaicTarget(
        raster_id="cat/col/mosaic/data",
        collection=collection,
        asset_keys=("data",),
        source="collection",
    )

    outcomes = manifest._build_mosaics(
        [(target, str(items_path), None)],
        denied_hosts=frozenset(),
        allowed_item_hosts=None,
    )

    document = outcomes[target.raster_id].document
    assert document is not None
    assert document["quadkey_zoom"] == 8
    assert document["minzoom"] == 8


def test_a_series_targets_quadkey_zoom_override_reaches_its_minzoom(tmp_path):
    """Review finding (controller ruling): a SERIES target builds no
    quadkey index at all, but its ``minzoom`` must still honor the same
    ``quadkey_zoom`` override a STEPPED/PLAIN build of the same mirror
    would -- the target's time SHAPE must not silently decide whether
    its own override takes effect."""
    collection = _mosaic_collection(catalog="cat", collection_id="col", asset_keys=("data",))
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": f"a-{month}",
                "bbox": (5.0, 45.0, 6.0, 46.0),
                "assets": {"data": f"https://example.com/a-{month}.tif"},
                "start_datetime": f"2000-{month}-15T00:00:00Z",
            }
            for month in ("01", "02")
        ],
        temporal_columns=("start_datetime",),
    )
    target = manifest._MosaicTarget(
        raster_id="cat/col/mosaic/data",
        collection=collection,
        asset_keys=("data",),
        source="overrides.yaml",
        quadkey_zoom=10,
    )
    plan_key = manifest._plan_key(collection, str(items_path))
    plans = {plan_key: manifest._TimeAxisPlan(shape=temporal_mod.Shape.SERIES)}

    outcomes = manifest._build_mosaics(
        [(target, str(items_path), None)],
        denied_hosts=frozenset(),
        allowed_item_hosts=None,
        plans=plans,
    )

    outcome = outcomes[target.raster_id]
    assert outcome.document is None
    assert outcome.series_meta is not None
    assert outcome.series_meta["minzoom"] == 10


def test_a_stepped_targets_quadkey_zoom_override_reaches_every_step(tmp_path):
    """The minor finding: a multi-step STEPPED target must apply the same
    override to EVERY step's own document, not just the first."""
    collection = _mosaic_collection(catalog="cat", collection_id="col", asset_keys=("data",))
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": f"a-{label}",
                "bbox": (5.0, 45.0, 6.0, 46.0),
                "assets": {"data": f"https://example.com/a-{label}.tif"},
                "step": label,
            }
            for label in ("2025.Q3", "2025.Q4")
        ],
        extra_columns={"step": "VARCHAR"},
    )
    target = manifest._MosaicTarget(
        raster_id="cat/col/mosaic/data",
        collection=collection,
        asset_keys=("data",),
        source="overrides.yaml",
        quadkey_zoom=10,
    )
    plan_key = manifest._plan_key(collection, str(items_path))
    plans = {
        plan_key: manifest._TimeAxisPlan(
            shape=temporal_mod.Shape.STEPPED,
            step_column="step",
            labels=("2025.Q3", "2025.Q4"),
        )
    }

    outcomes = manifest._build_mosaics(
        [(target, str(items_path), None)],
        denied_hosts=frozenset(),
        allowed_item_hosts=None,
        plans=plans,
    )

    outcome = outcomes[target.raster_id]
    assert outcome.steps == ["2025.Q3", "2025.Q4"]
    assert set(outcome.step_mosaics) == {"2025.Q3", "2025.Q4"}
    for label, step_document in outcome.step_mosaics.items():
        assert step_document["quadkey_zoom"] == 10, label
        assert step_document["minzoom"] == 10, label


# ---------------------------------------------------------------------------
# Task 3 (temporal rasters): the record carries its time axis
# ---------------------------------------------------------------------------


def _temporal_collection_original(
    *,
    asset_key: str,
    presets: tuple[str, ...],
    bbox: tuple,
    partition_key: str | None = None,
    extra_partition_keys: tuple[str, ...] = (),
    declared: bool = False,
) -> dict:
    """An auto-detected mosaic collection (``_mosaic_collection_original``)
    plus whichever of the two temporal-metadata halves a case needs:
    ``partition:strategy``/``partition:keys`` (what makes a partition value
    a STEP axis at all) and a ``cube:dimensions`` temporal declaration
    (which ``temporal.classify`` honours before it issues any SQL).

    ``renders`` is what earns the mosaic its presets -- a mosaic that can
    earn none is refused before the scan is paid for
    (``presets.no_rung_can_match``), so a temporal fixture that wants to
    reach the step build has to carry one.
    """
    original = _mosaic_collection_original(asset_keys=(asset_key,), bbox=bbox)
    original["renders"] = {
        preset: {"assets": [asset_key], "colormap_name": "terrain", "rescale": [[0, 4000]]}
        for preset in presets
    }
    if partition_key is not None:
        original["partition:strategy"] = "temporal"
        original["partition:keys"] = [
            {"name": name} for name in (partition_key, *extra_partition_keys)
        ]
    if declared:
        original["cube:dimensions"] = {
            "time": {"type": "temporal", "extent": ["2000-01-01T00:00:00Z", None]}
        }
    return original


def _stamp(index: int) -> str:
    """One step's timestamp -- a day apart, so a step's own ordering is
    the order its label was given in (``step_labels`` orders by the step's
    earliest timestamp, never by the label's spelling)."""
    return (datetime(2000, 1, 1, tzinfo=UTC) + timedelta(days=index)).isoformat()


def _prepare_quarterly(
    tmp_path,
    *,
    quarters: list[str],
    presets: tuple[str, ...] = ("visual",),
    client: httpx.AsyncClient | None = None,
    assetless_quarters: tuple[str, ...] = (),
    extra_partition_keys: tuple[str, ...] = (),
):
    """A STEPPED collection: one mirror whose ``quarter`` column holds
    ``quarters``, two footprints at one timestamp inside each (the measured
    Sentinel-2 shape -- a complete spatial mosaic per step), a temporal
    partition key, and a ``cube:dimensions`` declaration.

    The declaration is load-bearing and not decoration: over the WHOLE
    mirror (every quarter at once -- the partition glob's own shape)
    inference sees many footprints at many timestamps and answers
    ``SCENES``, which is Task 2's measured finding 6. A publisher who means
    "these partitions are my steps" says so with ``cube:dimensions``, and
    the declaration always wins (the design's own rule).
    """
    directory = tmp_path / "grid"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"{quarter}-{tile}",
                "bbox": (6.0 + tile, 0.0, 7.0 + tile, 1.0),
                "assets": {
                    "visual": (
                        None
                        if quarter in assetless_quarters
                        else f"https://example.com/{quarter}-{tile}.tif"
                    )
                },
                "datetime": _stamp(index),
                "quarter": quarter,
            }
            for index, quarter in enumerate(quarters)
            for tile in (0, 1)
        ],
        temporal_columns=("datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "grid",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": _temporal_collection_original(
                    asset_key="visual",
                    presets=presets,
                    bbox=(6.0, 0.0, 8.0, 1.0),
                    partition_key="quarter",
                    extra_partition_keys=extra_partition_keys,
                    declared=True,
                ),
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return _prepare(
        registry_parquet=str(parquet_path),
        registry_catalogs=str(catalogs_path),
        client=client or _no_network_client(),
    )


def _prepare_plain_mosaic(tmp_path):
    """Today's mosaic, unchanged: no time column anywhere, so
    ``temporal.classify`` answers ``PLAIN`` on the first rule."""
    directory = tmp_path / "grid"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"N00_E00{tile}",
                "bbox": (6.0 + tile, 0.0, 7.0 + tile, 1.0),
                "assets": {"dem": f"https://example.com/N00_E00{tile}_DEM.tif"},
            }
            for tile in (0, 1)
        ],
    )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "grid",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": _temporal_collection_original(
                    asset_key="dem", presets=("dem",), bbox=(6.0, 0.0, 8.0, 1.0)
                ),
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return _prepare(
        registry_parquet=str(parquet_path),
        registry_catalogs=str(catalogs_path),
        client=_no_network_client(),
    )


def _prepare_scene_archive(tmp_path):
    """A scene archive: a temporal partition key whose ONE partition holds
    many footprints at many timestamps (``tge-labs/s2-stac-geoparquet``'s
    measured shape, minus seven orders of magnitude). No declaration, so
    inference decides -- and it answers ``SCENES``."""
    directory = tmp_path / "scenes"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"S2-{index}-{tile}",
                "bbox": (6.0 + tile, 0.0, 7.0 + tile, 1.0),
                "assets": {"visual": f"https://example.com/S2-{index}-{tile}.tif"},
                "datetime": _stamp(index),
                "year": "2025",
            }
            for index in (0, 1)
            for tile in (0, 1)
        ],
        temporal_columns=("datetime",),
        extra_columns={"year": "VARCHAR"},
    )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "scenes",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": _temporal_collection_original(
                    asset_key="visual",
                    presets=("visual",),
                    bbox=(6.0, 0.0, 8.0, 1.0),
                    partition_key="year",
                ),
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return _prepare(
        registry_parquet=str(parquet_path),
        registry_catalogs=str(catalogs_path),
        client=_no_network_client(),
    )


def _prepare_series(tmp_path, *, months: list[str], client: httpx.AsyncClient | None = None):
    """A pure time SERIES: ONE footprint, one item per month, no partition
    key at all -- ``openlandmap-ecodatacube``'s LST shape, which inference
    answers ``SERIES`` on (``distinct_bbox == 1``, many timestamps)."""
    directory = tmp_path / "lst"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"lst-{month}",
                "bbox": (6.0, 0.0, 7.0, 1.0),
                "assets": {"lst": f"https://example.com/lst-{month}.tif"},
                "datetime": f"{month}-15T00:00:00Z",
            }
            for month in months
        ],
        temporal_columns=("datetime",),
    )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "lst",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": _temporal_collection_original(
                    asset_key="lst", presets=("lst",), bbox=(6.0, 0.0, 7.0, 1.0)
                ),
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return _prepare(
        registry_parquet=str(parquet_path),
        registry_catalogs=str(catalogs_path),
        client=client or _no_network_client(),
    )


def test_a_quarterly_collection_records_its_steps_newest_last(tmp_path):
    result = _run(_prepare_quarterly(tmp_path, quarters=["2025.Q3", "2025.Q4"]))

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["2025.Q3", "2025.Q4"]
    assert record["default_step"] == "2025.Q4"
    # A stepped mosaic's per-step URL is derivable from the raster id and
    # the label, so nothing is listed per step (unlike a series).
    assert record["step_urls"] is None
    # One mosaic document per step, each only that step's two items, and
    # the record reads the newest step by default.
    assert sorted(record["step_mosaics"]) == ["2025.Q3", "2025.Q4"]
    assert record["step_mosaics"]["2025.Q4"]["item_count"] == 2
    assert record["read_url"] == "raster/synthcat/grid/mosaic/visual/2025.Q4/mosaic.json"
    assert "mosaic" not in record
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_a_non_temporal_mosaic_carries_no_time_axis(tmp_path):
    result = _run(_prepare_plain_mosaic(tmp_path))

    record = result.full["rasters"]["synthcat/grid/mosaic/dem"]
    assert record["steps"] is None
    assert record["default_step"] is None
    assert record["step_urls"] is None
    # The plain path is untouched: one whole-collection payload at the
    # record's own root document key.
    assert record["mosaic"]["item_count"] == 2
    assert record["read_url"] == "raster/synthcat/grid/mosaic/dem/mosaic.json"
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_more_steps_than_the_cap_keeps_the_most_recent_and_warns(tmp_path, monkeypatch):
    """REVIEW FOCUS 4: the cap truncates NEWEST-first -- the steps a
    client is most likely to ask for survive, and the drop is named."""
    monkeypatch.setattr(manifest.rasters_mod, "MAX_STEPS_PER_RASTER", 3)
    result = _run(_prepare_quarterly(tmp_path, quarters=["a", "b", "c", "d", "e"]))

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["c", "d", "e"]
    assert record["default_step"] == "e"
    assert any("step" in w for w in result.warnings)
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_a_scene_archive_gets_no_mosaic_record_at_all(tmp_path):
    result = _run(_prepare_scene_archive(tmp_path))

    assert "synthcat/scenes/mosaic/visual" not in result.full["rasters"]
    assert any("scene" in w.lower() for w in result.warnings)


def test_a_scene_archive_is_never_priced_against_the_run_budget(tmp_path, monkeypatch):
    """Review finding I4: a SCENES candidate builds nothing, so pricing it
    cost a ``count(*)`` over a possibly-huge third-party mirror AND
    charged those items against ``MAX_MOSAIC_ITEMS_PER_RUN``, where they
    could defer a candidate that really would have been built. It drops
    out of the candidate set before pricing; only the decline warning,
    which comes from the plan, survives."""
    priced: list[list[str]] = []
    real = manifest._count_mirrors

    def spy(urls, *, warnings):
        priced.append(list(urls))
        return real(urls, warnings=warnings)

    monkeypatch.setattr(manifest, "_count_mirrors", spy)
    result = _run(_prepare_scene_archive(tmp_path))

    assert priced, "the pricing phase should still have run"
    assert all(not urls for urls in priced), priced
    # The decline is still said, once, and no budget line names it.
    assert any("scene archive" in w for w in result.warnings), result.warnings
    assert not any("scenes" in w and "deferred" in w for w in result.warnings), result.warnings


def test_a_step_label_equal_to_a_preset_id_is_refused_at_build(tmp_path):
    """REVIEW FOCUS 1: a step label that is also one of the record's own
    preset ids makes ``/raster/{id}/{segment}/...`` ambiguous, so the
    whole axis is refused -- never half of it."""
    result = _run(
        _prepare_quarterly(
            tmp_path, quarters=["2025.Q3", "natural"], presets=("natural", "visual")
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] is None
    assert record["default_step"] is None
    assert any("natural" in w and "preset" in w for w in result.warnings)
    # Refused means refused: no step documents are left behind for a step
    # nothing advertises.
    assert "step_mosaics" not in record
    # ... and COLLAPSED, not deleted, which is the whole point: the
    # newest step's own payload becomes the record's plain mosaic at its
    # root document key, so the layer still serves.
    assert record["mosaic"]["item_count"] == 2
    assert record["read_url"] == "raster/synthcat/grid/mosaic/visual/mosaic.json"
    # The zoom range is that one payload's, not the multi-step min/max.
    assert record["minzoom"] == record["mosaic"]["minzoom"]
    assert record["maxzoom"] == record["mosaic"]["maxzoom"]
    assert record["mosaic_minzoom"] == record["mosaic"]["minzoom"]
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_a_time_series_record_reads_the_publishers_own_cog_per_step(tmp_path):
    """A SERIES gets no quadkey index at all (the design's headline
    saving): its steps are the publisher's own COGs, so the record is a
    plain ``kind: "cog"`` one whose ``read_url`` is the newest step."""
    cog_blob = build_cog_bytes(band_count=3, overview_count=1)
    newest = "https://example.com/lst-2000-03.tif"
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(_make_handler({newest: cog_blob}))
    )
    result = _run(
        _prepare_series(tmp_path, months=["2000-01", "2000-02", "2000-03"], client=client)
    )

    record = result.full["rasters"]["synthcat/lst/mosaic/lst"]
    assert record["kind"] == "cog"
    assert record["steps"] == ["2000-01", "2000-02", "2000-03"]
    assert record["default_step"] == "2000-03"
    assert record["step_urls"]["2000-03"] == newest
    assert record["read_url"] == newest
    assert record["href"] == newest
    # No index of any kind, which is where the 45.8 MB goes away.
    assert "mosaic" not in record
    assert "step_mosaics" not in record
    assert record["presets"]
    # §6: the mosaic-only fields are ABSENT from a series, exactly as
    # they are from any other kind: "cog" record -- there is no item
    # index for a floor to belong to and no overview fallback below one.
    for mosaic_only in ("mosaic_minzoom", "overview_href", "overview_preset"):
        assert mosaic_only not in record, mosaic_only
    # The documented exception: the mirror it was discovered through
    # stays, so a client holding EITHER href resolves this record.
    assert record["items_url"].endswith("items.parquet")
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def _prepare_declared_stepped_without_the_key_column(tmp_path):
    """The shape production actually meets (Task 2's finding 4): a
    collection that DECLARES a temporal axis and a ``quarter`` partition
    key, whose mirror is ONE partition's own parquet and so carries no
    ``quarter`` column at all. ``step_labels`` falls back to month labels
    and every ``mosaic_for(step=..., step_column="quarter")`` then refuses,
    because there is no such column to filter on."""
    directory = tmp_path / "grid"
    directory.mkdir()
    _write_items_parquet(
        directory / "items.parquet",
        [
            {
                "id": f"{month}-{tile}",
                "bbox": (6.0 + tile, 0.0, 7.0 + tile, 1.0),
                "assets": {"visual": f"https://example.com/{month}-{tile}.tif"},
                "datetime": f"2000-{month}-15T00:00:00Z",
            }
            # Two MONTHS, so the timestamp fallback derives two labels and
            # the single-step rule does not swallow the case first.
            for month in ("01", "02")
            for tile in (0, 1)
        ],
        temporal_columns=("datetime",),
    )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "grid",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": _temporal_collection_original(
                    asset_key="visual",
                    presets=("visual",),
                    bbox=(6.0, 0.0, 8.0, 1.0),
                    partition_key="quarter",
                    declared=True,
                ),
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return _prepare(
        registry_parquet=str(parquet_path),
        registry_catalogs=str(catalogs_path),
        client=_no_network_client(),
    )


def test_a_step_with_no_mosaic_is_dropped_from_the_axis_and_named(tmp_path):
    """Task-2 hand-off 3 / REVIEW FOCUS 3's other half: ``steps`` is the
    steps that actually BUILT. ``step_labels`` sees a placeable row in
    2025.Q3 and so derives the label, but no item in that quarter carries
    the asset at all, so its mosaic comes back empty."""
    result = _run(
        _prepare_quarterly(
            tmp_path, quarters=["2025.Q3", "2025.Q4"], assetless_quarters=("2025.Q3",)
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["2025.Q4"]
    assert record["default_step"] == "2025.Q4"
    assert sorted(record["step_mosaics"]) == ["2025.Q4"]
    assert any("2025.Q3" in w and "no mosaic" in w for w in result.warnings), result.warnings
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_a_stepped_collection_whose_every_step_refuses_falls_back_to_one_mosaic(tmp_path):
    """Fall-through 2, and the branch production will actually hit: the
    collection keeps the plain mosaic this service serves today rather
    than losing its only raster layer, and the reason is named."""
    result = _run(_prepare_declared_stepped_without_the_key_column(tmp_path))

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] is None
    assert record["default_step"] is None
    assert "step_mosaics" not in record
    # One whole-mirror mosaic of all four items, at the record's own root.
    assert record["mosaic"]["item_count"] == 4
    assert record["read_url"] == "raster/synthcat/grid/mosaic/visual/mosaic.json"
    assert any("none of the 2 step(s) could be built" in w for w in result.warnings), (
        result.warnings
    )
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_more_than_one_temporal_partition_key_names_the_one_that_is_the_axis(tmp_path):
    """A collection may declare several temporal partition keys; only the
    first is a step axis here, and the rest are reported rather than
    silently ignored."""
    result = _run(
        _prepare_quarterly(
            tmp_path, quarters=["2025.Q3", "2025.Q4"], extra_partition_keys=("zone",)
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    # Still stepped, on the FIRST key.
    assert record["steps"] == ["2025.Q3", "2025.Q4"]
    assert any(
        "2 temporal partition keys" in w and "'quarter'" in w for w in result.warnings
    ), result.warnings


def test_a_stepped_mirror_is_charged_for_every_step_scan_it_will_make(tmp_path, monkeypatch):
    """IMPORTANT 2: a stepped build reads its mirror once per step, so the
    run's item budget charges ``items x scans`` -- otherwise a 400-step
    mirror of a million rows would make 400 passes the budget had priced
    as one. Four items over two steps is three passes (two steps plus the
    fall-through), so 12 is the charge: a budget of 12 fits it and 11
    does not, where pricing the mirror alone would have admitted it at 4.

    Past the WHOLE budget the collection is not deferred but DEGRADED to
    its plain mosaic (task 3's deferred minor, fixed under R9): no later
    run has a larger budget, so "deferred to a later run" was untrue every
    run, and the collection would have been silently served nothing at
    all."""
    fits_dir = tmp_path / "fits"
    deferred_dir = tmp_path / "deferred"
    fits_dir.mkdir()
    deferred_dir.mkdir()
    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 12)
    fits = _run(_prepare_quarterly(fits_dir, quarters=["2025.Q3", "2025.Q4"]))
    assert fits.full["rasters"]["synthcat/grid/mosaic/visual"]["steps"] == [
        "2025.Q3",
        "2025.Q4",
    ]

    # One under the charge: the time axis goes, the layer stays, and the
    # warning names the passes rather than pretending the build was one
    # scan -- or that a later run would do better.
    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 11)
    degraded = _run(_prepare_quarterly(deferred_dir, quarters=["2025.Q3", "2025.Q4"]))
    record = degraded.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] is None
    assert record["mosaic"]["item_count"] == 4
    assert any(
        "ONE plain mosaic" in w and "over 3 scan(s)" in w and "no later run" in w
        for w in degraded.warnings
    ), degraded.warnings
    assert not any("deferred to a later run" in w for w in degraded.warnings)


def _prepare_partition_per_file(
    tmp_path,
    *,
    partitions: list[str],
    declared_values: list[str] | None = None,
    mirror: str | None = None,
    glob: bool = False,
):
    """The headline quarterly shape, as the catalog actually publishes it
    (ruling R9): one parquet PER quarter under its own
    ``quarter=<label>/`` directory, none of them carrying a ``quarter``
    column, and the collection declaring exactly ONE of them -- its newest
    -- as the mirror.

    ``glob`` declares the partition GLOB as the mirror instead
    (``./quarter=*/items.parquet``) -- the other real shape, where DuckDB
    derives the hive key as a COLUMN over every partition at once and the
    column path serves the steps.

    ``declared_values`` is the ``cube:dimensions`` temporal dimension's
    own ``values``: the partition labels the publisher says exist, which
    is the only thing that can extend the axis past the mirror's own
    partition (nothing can list a remote prefix). A value with no
    directory here is a quarter that does not exist -- the 404 case.
    """
    directory = tmp_path / "grid"
    directory.mkdir()
    for index, quarter in enumerate(partitions):
        partition = directory / f"quarter={quarter}"
        partition.mkdir()
        _write_items_parquet(
            partition / "items.parquet",
            [
                {
                    "id": f"{quarter}-{tile}",
                    "bbox": (6.0 + tile, 0.0, 7.0 + tile, 1.0),
                    "assets": {"visual": f"https://example.com/{quarter}-{tile}.tif"},
                    "datetime": _stamp(index),
                }
                for tile in (0, 1)
            ],
            temporal_columns=("datetime",),
        )
    original = _temporal_collection_original(
        asset_key="visual",
        presets=("visual",),
        bbox=(6.0, 0.0, 8.0, 1.0),
        partition_key="quarter",
        declared=True,
    )
    original["assets"]["geoparquet-items"]["href"] = (
        "./quarter=*/items.parquet"
        if glob
        else f"./quarter={mirror or partitions[-1]}/items.parquet"
    )
    if declared_values is not None:
        original["cube:dimensions"]["time"]["values"] = declared_values
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(
        parquet_path,
        [
            {
                "catalog": "synthcat",
                "id": "grid",
                "href": f"file://{directory.as_posix()}/collection.json",
                "original": original,
            }
        ],
    )
    _write_catalogs_json(catalogs_path, ["synthcat"])
    return _prepare(
        registry_parquet=str(parquet_path),
        registry_catalogs=str(catalogs_path),
        client=_no_network_client(),
    )


def test_a_partition_per_file_catalog_serves_every_declared_quarter(tmp_path):
    """R9's headline: the declared mirror is ONE quarter's parquet, and
    the declaration's ``values`` extend the axis to every quarter by
    substituting the ``quarter=`` path segment. Each step is built from
    its OWN table, with no step filter -- the table IS the step."""
    result = _run(
        _prepare_partition_per_file(
            tmp_path,
            partitions=["2025.Q2", "2025.Q3", "2025.Q4"],
            declared_values=["2025.Q2", "2025.Q3", "2025.Q4"],
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["2025.Q2", "2025.Q3", "2025.Q4"]
    assert record["default_step"] == "2025.Q4"
    # Each step holds only its own partition's two items.
    assert record["step_mosaics"]["2025.Q2"]["item_count"] == 2
    assert record["step_mosaics"]["2025.Q4"]["item_count"] == 2
    assert record["read_url"] == "raster/synthcat/grid/mosaic/visual/2025.Q4/mosaic.json"
    # The record still holds the ONE mirror the collection declares.
    assert record["items_url"].endswith("quarter=2025.Q4/items.parquet")
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_a_declared_quarter_with_no_partition_drops_out_of_the_axis(tmp_path):
    """The H3 rule, through the built-steps intersection: a declaration
    naming a quarter that does not exist yet degrades to the quarters
    that do, rather than advertising a step that 404s."""
    result = _run(
        _prepare_partition_per_file(
            tmp_path,
            partitions=["2025.Q3", "2025.Q4"],
            declared_values=["2025.Q3", "2025.Q4", "2026.Q1"],
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["2025.Q3", "2025.Q4"]
    assert record["default_step"] == "2025.Q4"
    assert any("2026.Q1" in w and "no mosaic" in w for w in result.warnings), result.warnings
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_a_partition_mirror_without_a_declaration_stays_a_plain_mosaic(tmp_path):
    """The single-step rule stands: with no declared values the axis is
    the mirror's own one partition, which is no axis at all -- today's
    single-quarter mosaic, unchanged."""
    result = _run(
        _prepare_partition_per_file(tmp_path, partitions=["2025.Q3", "2025.Q4"])
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] is None
    assert record["default_step"] is None
    assert record["mosaic"]["item_count"] == 2
    assert record["read_url"] == "raster/synthcat/grid/mosaic/visual/mosaic.json"
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


def test_the_step_cap_truncates_an_extended_axis_newest_first(tmp_path, monkeypatch):
    """``MAX_STEPS_PER_RASTER`` applies to the extended axis too, and it
    truncates NEWEST-first like every other axis."""
    monkeypatch.setattr(manifest.rasters_mod, "MAX_STEPS_PER_RASTER", 2)
    result = _run(
        _prepare_partition_per_file(
            tmp_path,
            partitions=["2025.Q2", "2025.Q3", "2025.Q4"],
            declared_values=["2025.Q2", "2025.Q3", "2025.Q4"],
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["2025.Q3", "2025.Q4"]
    assert any("MAX_STEPS_PER_RASTER" in w for w in result.warnings), result.warnings


def test_per_file_steps_are_charged_once_per_step_table_not_once_per_scan(tmp_path, monkeypatch):
    """Task 3's charging hand-off: per-URL steps read N DIFFERENT tables
    once each, so the run's budget is charged the SUM of those tables --
    six items over three quarters -- and never the ``scan_count``
    inflation that prices N filtered scans of ONE table (which would have
    charged 6 x 4 = 24 here).

    Past the whole budget it DEGRADES to the one quarter its mirror holds
    (review of R9, important 1): the sum of the step tables is what the
    stepped build costs, and a charge no run could ever pay must not be
    called "deferred to a later run" -- the plain pass over the mirror is
    two items and fits easily."""
    fits_dir = tmp_path / "fits"
    degraded_dir = tmp_path / "degraded"
    fits_dir.mkdir()
    degraded_dir.mkdir()
    quarters = ["2025.Q2", "2025.Q3", "2025.Q4"]
    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 6)
    fits = _run(
        _prepare_partition_per_file(
            fits_dir, partitions=quarters, declared_values=quarters
        )
    )
    assert fits.full["rasters"]["synthcat/grid/mosaic/visual"]["steps"] == quarters

    monkeypatch.setattr(manifest.mosaics_mod, "MAX_MOSAIC_ITEMS_PER_RUN", 5)
    degraded = _run(
        _prepare_partition_per_file(
            degraded_dir, partitions=quarters, declared_values=quarters
        )
    )
    record = degraded.full["rasters"]["synthcat/grid/mosaic/visual"]
    # The layer still serves -- as the one quarter the mirror itself is.
    assert record["steps"] is None
    assert record["mosaic"]["item_count"] == 2
    assert record["read_url"] == "raster/synthcat/grid/mosaic/visual/mosaic.json"
    assert any(
        "ONE plain mosaic" in w and "6 items" in w and "no later run" in w
        for w in degraded.warnings
    ), degraded.warnings
    # The charge is the sum, so the scan count is never named here -- each
    # of those tables is read once.
    assert not any("scan(s)" in w for w in degraded.warnings), degraded.warnings
    assert not any("deferred to a later run" in w for w in degraded.warnings)
    jsonschema.validate(degraded.full, _load_schema("manifest-full.schema.json"))


def test_a_hive_glob_mirror_still_serves_its_steps_through_the_column(tmp_path):
    """Review of R9, minor 1: the GLOB mirror's own ``quarter=*`` segment
    is no label, and falling through to the column path is the DESIGNED
    answer -- DuckDB derives the hive key as a column over every
    partition at once. So the axis is served, and nothing says otherwise:
    a warning here fired on every run of a collection whose partitions
    are served perfectly."""
    quarters = ["2025.Q2", "2025.Q3", "2025.Q4"]
    result = _run(
        _prepare_partition_per_file(
            tmp_path, partitions=quarters, declared_values=quarters, glob=True
        )
    )

    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == quarters
    assert record["default_step"] == "2025.Q4"
    assert record["step_mosaics"]["2025.Q4"]["item_count"] == 2
    assert not any("not served as steps" in w for w in result.warnings), result.warnings
    assert not any("not a legal URL segment" in w for w in result.warnings), result.warnings
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))


# ---------------------------------------------------------------------------
# _refuse_colliding_step_axes (review finding P3-l)
# ---------------------------------------------------------------------------


def _colliding_record(payload: dict) -> dict:
    """A stepped mosaic one of whose step labels is also one of its own
    preset ids -- the shape ``_refuse_colliding_step_axes`` collapses."""
    return {
        "presets": {"visual": {}},
        "steps": ["2025.Q3", "visual"],
        "default_step": "visual",
        "step_mosaics": {"2025.Q3": dict(payload), "visual": dict(payload)},
        "bounds": [0.0, 1.0, 2.0, 3.0],
        "minzoom": 5,
        "maxzoom": 12,
        "overview_href": None,
    }


def test_a_collapsed_step_axis_takes_the_surviving_payloads_bounds():
    payload = {"minzoom": 8, "maxzoom": 12, "bounds": [10.0, 11.0, 12.0, 13.0]}
    records = {"synthcat/grid/mosaic/visual": _colliding_record(payload)}
    warnings: list[str] = []
    manifest._refuse_colliding_step_axes(records, warnings=warnings)

    record = records["synthcat/grid/mosaic/visual"]
    assert record["steps"] is None
    assert record["bounds"] == [10.0, 11.0, 12.0, 13.0]
    assert len(warnings) == 1, warnings


def test_a_collapsed_step_axis_keeps_its_bounds_when_the_payload_has_none():
    """P3-l: a mosaic payload may carry no ``bounds``; writing ``None``
    over the record's own would hand every downstream reader a null where
    every other path guarantees a list."""
    payload = {"minzoom": 8, "maxzoom": 12}
    records = {"synthcat/grid/mosaic/visual": _colliding_record(payload)}
    warnings: list[str] = []
    manifest._refuse_colliding_step_axes(records, warnings=warnings)

    assert records["synthcat/grid/mosaic/visual"]["bounds"] == [0.0, 1.0, 2.0, 3.0]


def _band_group_keys(assets: tuple[str, ...], warnings: list[str]):
    """``_override_band_group_keys`` over a collection that declares every
    key in ``assets``, so only the group's own shape is under test."""
    collection = _item_mosaic_collection(asset_keys=assets or ("B04",))
    raster_id = f"s2/mosaics/2025.Q4/mosaic/{'-'.join(assets)}"
    return manifest._override_band_group_keys(
        raster_id,
        "-".join(assets),
        collection,
        _band_group_override(assets),
        warnings,
    )


def test_a_two_band_group_is_refused_with_a_warning():
    """Review of #111: a two-band stack has no renderable meaning.
    ``render_image(add_mask=True)`` appends the mask as a third channel, so
    such a group served 200 OK with the MASK painted into blue and no alpha
    -- silently, no warning and no 204. The single-asset ladder has always
    refused a declared count of 2 (``presets._UNSERVABLE_BAND_COUNTS``);
    the band-group path had no equivalent."""
    warnings: list[str] = []
    assert _band_group_keys(("B08", "B04"), warnings) is None
    assert len(warnings) == 1
    assert "declares 2 band(s)" in warnings[0]
    assert "band group dropped" in warnings[0]
    # The warning must name the id, so an operator can find the entry.
    assert "s2/mosaics/2025.Q4/mosaic/B08-B04" in warnings[0]


def test_a_five_band_group_is_refused_too():
    """5-or-more is outside every renderer the same way 2 is."""
    warnings: list[str] = []
    assert _band_group_keys(("B01", "B02", "B03", "B04", "B05"), warnings) is None
    assert "declares 5 band(s)" in warnings[0]


def test_one_three_and_four_band_groups_are_admitted():
    """1 degenerates to an ordinary single-asset mosaic, 3 is RGB, 4 RGBA."""
    for assets in (("B04",), ("B04", "B03", "B02"), ("B08", "B04", "B03", "B02")):
        warnings: list[str] = []
        assert _band_group_keys(assets, warnings) == assets, assets
        assert warnings == [], assets


def test_a_repeated_asset_key_is_refused_with_a_warning():
    """Adjacent arm, previously untested: a repeat leaves what a tuple
    position MEANS ambiguous, so it is a typo rather than a band order."""
    warnings: list[str] = []
    assert _band_group_keys(("B04", "B04", "B02"), warnings) is None
    assert len(warnings) == 1
    assert "repeat in assets" in warnings[0]
