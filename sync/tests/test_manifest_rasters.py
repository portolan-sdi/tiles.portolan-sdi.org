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
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx
import jsonschema
from _pmtiles_fixtures import build_archive
from _raster_fixtures import build_cog_bytes

from portolan_tiles_sync import manifest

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
