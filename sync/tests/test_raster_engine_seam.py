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
