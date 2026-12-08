"""Unit and build-level tests for task-17: opt-in item-level COG mosaics
(``docs/contracts.md`` §6/§8/§17/§18).

Offline only (global-constraints.md): every items table this module reads
is a tiny local parquet file written with ``duckdb`` directly (the real
schema shape measured live against ``copernicus-dem/glo-30-2024-1``,
``glc-fcs30d`` and ``gwl-fcs30d``'s own ``items.parquet`` tables: an
``id`` column, a ``bbox`` struct of ``xmin``/``ymin``/``xmax``/``ymax``,
and an ``assets`` struct keyed by asset name, each holding at least
``href``).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx

from portolan_tiles_sync import manifest, mosaics

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _all_hrefs(document: dict) -> set[str]:
    """Every href any quadkey in ``document["tiles"]`` resolves to, via
    ``document["items"]`` (``mosaics.mosaic_for``'s own index-referencing
    shape -- see its module docstring for why ``tiles`` holds indices,
    not hrefs, directly)."""
    items = document["items"]
    return {items[index] for indices in document["tiles"].values() for index in indices}


def _write_items_parquet(path: Path, rows: list[dict]) -> None:
    """``rows`` -- each ``{"id": ..., "bbox": (xmin, ymin, xmax, ymax),
    "assets": {key: href_or_None, ...}}`` -- written as a parquet file
    shaped like a real registry items table (measured live, see module
    docstring)."""
    asset_keys = sorted({key for row in rows for key in row["assets"]})
    asset_fields = ", ".join(f"{key} STRUCT(href VARCHAR)" for key in asset_keys)
    connection = duckdb.connect()
    connection.execute(
        f"""
        CREATE TABLE items (
            id VARCHAR,
            bbox STRUCT(xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE),
            assets STRUCT({asset_fields})
        )
        """
    )
    for row in rows:
        xmin, ymin, xmax, ymax = row["bbox"]
        asset_values = ", ".join(
            f"{key}: " + (f"{{href: '{row['assets'][key]}'}}" if row["assets"][key] else "NULL")
            for key in asset_keys
        )
        connection.execute(
            "INSERT INTO items VALUES (?, "
            f"{{xmin: {xmin}, ymin: {ymin}, xmax: {xmax}, ymax: {ymax}}}, "
            f"{{{asset_values}}})",
            [row["id"]],
        )
    connection.execute(f"COPY items TO '{path.as_posix()}' (FORMAT PARQUET)")


# ---------------------------------------------------------------------------
# items_asset_href / collection_bbox
# ---------------------------------------------------------------------------


def test_items_asset_href_prefers_geoparquet_items_then_items_then_quads():
    original = {
        "assets": {
            "quads": {"href": "https://example.com/quads.parquet"},
            "items": {"href": "https://example.com/items.parquet"},
            "geoparquet-items": {"href": "https://example.com/geoparquet-items.parquet"},
        }
    }
    assert mosaics.items_asset_href(original) == "https://example.com/geoparquet-items.parquet"
    del original["assets"]["geoparquet-items"]
    assert mosaics.items_asset_href(original) == "https://example.com/items.parquet"
    del original["assets"]["items"]
    assert mosaics.items_asset_href(original) == "https://example.com/quads.parquet"


def test_items_asset_href_returns_none_when_no_known_key():
    assert mosaics.items_asset_href({"assets": {"overview": {"href": "x"}}}) is None
    assert mosaics.items_asset_href({}) is None


def test_collection_bbox_reads_extent_spatial_bbox():
    original = {"extent": {"spatial": {"bbox": [[-180.0, -85.0, 180.0, 85.0]]}}}
    assert mosaics.collection_bbox(original) == [-180.0, -85.0, 180.0, 85.0]


def test_collection_bbox_none_when_missing_or_malformed():
    assert mosaics.collection_bbox({}) is None
    assert mosaics.collection_bbox({"extent": {"spatial": {"bbox": []}}}) is None
    assert mosaics.collection_bbox({"extent": {"spatial": {}}}) is None


# ---------------------------------------------------------------------------
# mosaic_minzoom: "from the items' resolution"
# ---------------------------------------------------------------------------


def test_mosaic_minzoom_comes_from_the_items_resolution():
    # A 1 degree DEM tile (copernicus-dem's own real shape) lands close to
    # MOSAIC_QUADKEY_ZOOM itself.
    one_degree = mosaics.mosaic_minzoom([0.0, 0.0, 1.0, 1.0])
    assert one_degree == mosaics.MOSAIC_QUADKEY_ZOOM

    # A much smaller item footprint demands a higher floor -- otherwise a
    # coarse tile would need to merge far more items than
    # MAX_MOSAIC_ASSETS_PER_TILE ever allows.
    tiny = mosaics.mosaic_minzoom([0.0, 0.0, 0.01, 0.01])
    assert tiny > one_degree

    # Never below the quadkey index's own zoom, even for a huge item.
    huge = mosaics.mosaic_minzoom([-180.0, -85.0, 180.0, 85.0])
    assert huge == mosaics.MOSAIC_QUADKEY_ZOOM


# ---------------------------------------------------------------------------
# quadkey math
# ---------------------------------------------------------------------------


def test_quadkey_matches_the_standard_bing_encoding():
    # A known-correct value (Microsoft's own quadkey documentation
    # example): tile (x=3, y=5, z=3) -> "213".
    assert mosaics.quadkey(3, 5, 3) == "213"


def test_quadkeys_for_bbox_covers_the_whole_span():
    keys = mosaics.quadkeys_for_bbox([-1.0, -1.0, 1.0, 1.0], 4)
    assert len(keys) >= 1
    assert len(set(keys)) == len(keys)


# ---------------------------------------------------------------------------
# mosaic_for
# ---------------------------------------------------------------------------


def test_mosaic_for_reads_only_id_bbox_and_the_named_asset(tmp_path: Path):
    # Absolute https hrefs throughout this file (never a bare relative
    # path) -- final review, I1: a resolved href that is not https is
    # now skipped by mosaic_for's own gate, so a realistic (and this
    # module's own offline-only, module-docstring) fixture needs an
    # absolute https href to exercise the REST of the logic under test;
    # relative-resolution itself is covered directly by
    # test_resolve_item_href_joins_relative_hrefs_against_the_items_item_directory.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {
                    "dem": "https://example.com/a/a_DEM.tif",
                    "hem": "https://example.com/a/a_HEM.tif",
                },
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {
                    "dem": "https://example.com/b/b_DEM.tif",
                    "hem": "https://example.com/b/b_HEM.tif",
                },
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "dem", None)
    assert warnings == []
    assert document is not None
    all_hrefs = _all_hrefs(document)
    assert any(href.endswith("a_DEM.tif") for href in all_hrefs)
    assert any(href.endswith("b_DEM.tif") for href in all_hrefs)
    # Never the OTHER asset's hrefs -- only "dem" was named.
    assert not any("HEM" in href for href in all_hrefs)


def test_mosaic_quadkeys_cover_every_item_bbox(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"data": "https://example.com/a/data.tif"},
            },
            {
                "id": "b",
                "bbox": (10.0, 10.0, 11.0, 11.0),
                "assets": {"data": "https://example.com/b/data.tif"},
            },
            {
                "id": "c",
                "bbox": (-50.0, -40.0, -45.0, -35.0),
                "assets": {"data": "https://example.com/c/data.tif"},
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "data", None)
    assert warnings == []
    assert document is not None
    all_hrefs = _all_hrefs(document)
    for item_id in ("a", "b", "c"):
        assert any(f"/{item_id}/data.tif" in href for href in all_hrefs)


def test_resolve_item_href_joins_relative_hrefs_against_the_items_item_directory():
    # _resolve_item_href is pure string logic (no I/O) -- tested directly
    # here with an https items_url, since an end-to-end mosaic_for test
    # of the SAME relative-resolution behaviour would need the resolved
    # href to pass I1's own https gate below, which (with a REAL https
    # items_url) would make duckdb's read_parquet a real network call --
    # this module stays fully offline otherwise (module docstring).
    resolved = mosaics._resolve_item_href(
        "https://example.com/col/items.parquet", "N00_E006", "./N00_E006_DEM.tif"
    )
    assert resolved == "https://example.com/col/N00_E006/N00_E006_DEM.tif"


def test_over_MAX_MOSAIC_ITEMS_is_refused_with_a_warning_naming_the_count(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": str(i),
                "bbox": (float(i), 0.0, float(i) + 1, 1.0),
                "assets": {"data": f"./{i}.tif"},
            }
            for i in range(5)
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "data", None, max_items=3)
    assert document is None
    assert len(warnings) == 1
    assert "5" in warnings[0]
    assert "3" in warnings[0]


def test_mosaic_for_returns_none_for_an_unknown_asset_key(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url, [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "./a.tif"}}]
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "nope", None)
    assert document is None
    assert warnings != []


# ---------------------------------------------------------------------------
# mosaic_for's href gate (final review, I1): items.parquet is third-party,
# attacker-influenced publisher data -- a resolved href must pass the same
# https/deny-host checks rasters._cog_skip_reason already applies to
# collection-level COG/Zarr assets before it is ever handed to GDAL.
# ---------------------------------------------------------------------------


def test_mosaic_for_skips_a_non_https_item_href(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "http://example.com/a.tif"}},
            {"id": "b", "bbox": (1.0, 0.0, 2.0, 1.0), "assets": {"data": "https://example.com/b.tif"}},
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "data", None)
    assert document is not None
    all_hrefs = _all_hrefs(document)
    assert all_hrefs == {"https://example.com/b.tif"}
    assert any("1 item href(s) skipped" in warning for warning in warnings)


def test_mosaic_for_skips_an_item_href_on_a_denied_host(tmp_path: Path):
    # The attack this guards against: a publisher's items.parquet row
    # pointing at a cloud metadata service or another internal host --
    # https, so _is_https alone would let it through.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"data": "https://metadata.internal.example/a.tif"},
            },
            {"id": "b", "bbox": (1.0, 0.0, 2.0, 1.0), "assets": {"data": "https://example.com/b.tif"}},
        ],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), "data", None, denied_hosts=frozenset({"metadata.internal.example"})
    )
    assert document is not None
    all_hrefs = _all_hrefs(document)
    assert all_hrefs == {"https://example.com/b.tif"}
    assert any("1 item href(s) skipped" in warning for warning in warnings)


def test_mosaic_for_gate_still_applies_when_an_absolute_href_overrides_urljoin(tmp_path: Path):
    # _resolve_item_href joins each row's href against the item's own
    # directory with urljoin -- but urljoin's own standard behaviour lets
    # an ABSOLUTE href in the row completely override that base. A
    # hostile items.parquet row exploiting exactly that (to point
    # anywhere, regardless of the real items_url's own host) is still
    # caught by the gate below, since the gate runs on the final
    # RESOLVED href, not on the row's own (relative-looking) text.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "http://evil.example/a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "data", None)
    assert document is None
    assert any("1 item href(s) skipped" in warning for warning in warnings)
    assert any("no item carries that asset" in warning for warning in warnings)


def test_mosaic_for_keeps_an_https_href_not_on_the_deny_list(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), "data", None, denied_hosts=frozenset({"denied.example"})
    )
    assert warnings == []
    assert document is not None
    assert _all_hrefs(document) == {"https://example.com/a.tif"}


def test_mosaic_for_skips_items_with_no_href_for_that_asset(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"dem": "https://example.com/a.tif", "hem": None},
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {"dem": None, "hem": "https://example.com/b.tif"},
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), "dem", None)
    assert warnings == []
    assert document is not None
    assert document["item_count"] == 1
    all_hrefs = _all_hrefs(document)
    assert len(all_hrefs) == 1
    assert "a.tif" in next(iter(all_hrefs))


def test_mosaic_documents_are_deterministic(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {"id": "b", "bbox": (1.0, 0.0, 2.0, 1.0), "assets": {"data": "https://example.com/b.tif"}},
            {"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}},
        ],
    )
    first, _ = mosaics.mosaic_for(str(items_url), "data", [-180.0, -85.0, 180.0, 85.0])
    second, _ = mosaics.mosaic_for(str(items_url), "data", [-180.0, -85.0, 180.0, 85.0])
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_mosaic_for_stores_each_href_once_even_when_several_quadkeys_share_it(tmp_path: Path):
    # Live-verification finding (module docstring): a 1-degree item
    # routinely overlaps MORE than one MOSAIC_QUADKEY_ZOOM tile (a z8
    # tile is ~1.406 degrees wide) -- its href must still appear only
    # ONCE in "items", referenced by the same index from every quadkey
    # that overlaps it.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "N00_E006", "bbox": (6.0, 0.0, 7.0, 1.0), "assets": {"dem": "https://example.com/a.tif"}}],
    )
    document, _ = mosaics.mosaic_for(str(items_url), "dem", None)
    assert document is not None
    assert len(document["items"]) == 1
    quadkeys_touched = [key for key, indices in document["tiles"].items() if indices]
    assert len(quadkeys_touched) > 1, "test fixture must straddle more than one quadkey"
    for key in quadkeys_touched:
        assert document["tiles"][key] == [0]


def test_mosaic_for_uses_the_passed_bbox_as_document_bounds(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}}],
    )
    document, _ = mosaics.mosaic_for(str(items_url), "data", [-180.0, -85.0, 180.0, 85.0])
    assert document["bounds"] == [-180.0, -85.0, 180.0, 85.0]


def test_mosaic_for_falls_back_to_the_items_bbox_when_none_given(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}}],
    )
    document, _ = mosaics.mosaic_for(str(items_url), "data", None)
    assert document["bounds"] == [0.0, 0.0, 1.0, 1.0]


# ---------------------------------------------------------------------------
# documents_for
# ---------------------------------------------------------------------------


def test_documents_for_emits_one_key_per_cog_mosaic_record_with_a_payload():
    full = {
        "rasters": {
            "cat/col/dem": {
                "kind": "cog-mosaic",
                "mosaic": {
                    "quadkey_zoom": 8,
                    "minzoom": 8,
                    "maxzoom": 22,
                    "bounds": [0, 0, 1, 1],
                    "tiles": {},
                },
            },
            "cat/col/other": {"kind": "cog", "mosaic": None},
        }
    }
    docs = mosaics.documents_for(full)
    assert set(docs) == {"raster/cat/col/dem/mosaic.json"}
    assert docs["raster/cat/col/dem/mosaic.json"]["quadkey_zoom"] == 8


def test_documents_for_empty_when_no_mosaic_records():
    assert mosaics.documents_for({"rasters": {}}) == {}
    assert mosaics.documents_for({}) == {}


# ---------------------------------------------------------------------------
# End-to-end through manifest.prepare_manifests: opt-in, absent by default
# ---------------------------------------------------------------------------


def _write_registry_parquet(path: Path, rows: list[dict]) -> None:
    connection = duckdb.connect()
    connection.execute(
        'CREATE TABLE t ("portolan_registry:id" VARCHAR, id VARCHAR, href VARCHAR, '
        "original VARCHAR, type VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO t VALUES (?, ?, ?, ?, ?)",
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


def _run(coro):
    return asyncio.run(coro)


def _grid_fixture(tmp_path: Path, *, with_renders: bool = True):
    """One ``synthcat/grid`` collection shaped like ``copernicus-dem``:
    a local ``items.parquet`` (``geoparquet-items``), two item asset
    keys (``dem``/``hem``), and a collection-level ``renders.dem`` entry
    (the real shape measured live) so an opted-in ``dem`` mosaic gets at
    least one preset."""
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": "N00_E006",
                "bbox": (6.0, 0.0, 7.0, 1.0),
                "assets": {
                    "dem": "https://example.com/N00_E006_DEM.tif",
                    "hem": "https://example.com/N00_E006_HEM.tif",
                },
            },
            {
                "id": "N00_E007",
                "bbox": (7.0, 0.0, 8.0, 1.0),
                "assets": {
                    "dem": "https://example.com/N00_E007_DEM.tif",
                    "hem": "https://example.com/N00_E007_HEM.tif",
                },
            },
        ],
    )
    collection_href = f"file://{tmp_path.as_posix()}/collection.json"
    original: dict = {
        "title": "Grid",
        "description": "A grid collection",
        "license": "CC0-1.0",
        "assets": {"geoparquet-items": {"href": f"file://{items_path.as_posix()}"}},
        "extent": {"spatial": {"bbox": [[6.0, 0.0, 8.0, 1.0]]}},
    }
    if with_renders:
        original["renders"] = {
            "dem": {"assets": ["dem"], "colormap_name": "terrain", "rescale": [[0, 4000]]},
        }
    rows = [
        {
            "catalog": "synthcat",
            "id": "grid",
            "href": collection_href,
            "original": original,
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    return parquet_path, catalogs_path, client


async def _prepare(*, registry_parquet, registry_catalogs, client, sources_dir=None):
    async with client:
        return await manifest.prepare_manifests(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            previous_path=None,
            catalog_filter=None,
            full_probe=False,
            probe_deadline_seconds=30.0,
            now=NOW,
            client=client,
            sources_dir=sources_dir,
        )


def test_mosaic_is_opt_in_and_absent_by_default(tmp_path: Path):
    parquet_path, catalogs_path, client = _grid_fixture(tmp_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    # No overrides.yaml at all -- no mosaic, no record of any kind for
    # this collection (it has no collection-level raster asset either).
    assert result.full["rasters"] == {}


def test_copernicus_dem_yields_one_mosaic_per_item_asset_key(tmp_path: Path):
    parquet_path, catalogs_path, client = _grid_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  synthcat/grid/mosaic/dem:\n"
        "    mosaic: true\n"
        "  synthcat/grid/mosaic/hem:\n"
        "    mosaic: true\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    rasters_section = result.full["rasters"]
    assert set(rasters_section) == {"synthcat/grid/mosaic/dem", "synthcat/grid/mosaic/hem"}

    dem = rasters_section["synthcat/grid/mosaic/dem"]
    assert dem["kind"] == "cog-mosaic"
    assert dem["asset_key"] == "dem"
    assert dem["minzoom"] == mosaics.MOSAIC_QUADKEY_ZOOM
    assert dem["bounds"] == [6.0, 0.0, 8.0, 1.0]
    # The collection's own "renders.dem" entry reaches this mosaic
    # record through the SAME preset ladder a COG record uses.
    assert "dem" in dem["presets"]
    all_hrefs = _all_hrefs(dem["mosaic"])
    assert any("N00_E006_DEM.tif" in href for href in all_hrefs)
    assert any("N00_E007_DEM.tif" in href for href in all_hrefs)

    hem = rasters_section["synthcat/grid/mosaic/hem"]
    assert hem["kind"] == "cog-mosaic"
    # "hem" has no "renders" entry in this fixture -- no preset, so it is
    # excluded from the catalog-facing "renderable" set, but the record
    # (and its warnings) still exist.
    assert hem["presets"] == {}


def test_mosaic_record_classification_presets_via_item_assets_fallback(tmp_path: Path):
    # glc-fcs30d/gwl-fcs30d's own real shape, measured live: no top-level
    # "renders", no top-level "data" asset at all -- the classification
    # ladder rung must fall back to "item_assets.data" (presets.py's own
    # ``_asset_entry`` fallback) to find anything.
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [{"id": "a", "bbox": (0.0, 0.0, 5.0, 5.0), "assets": {"data": "https://example.com/a/a.tif"}}],
    )
    collection_href = f"file://{tmp_path.as_posix()}/collection.json"
    original = {
        "title": "Land cover",
        "description": None,
        "license": "CC0-1.0",
        "assets": {"items": {"href": f"file://{items_path.as_posix()}"}},
        "item_assets": {
            "data": {
                "classification:classes": [
                    {"value": 0, "name": "no-data", "color_hint": "000000", "nodata": True},
                    {"value": 10, "name": "cropland", "color_hint": "FFFF64"},
                ]
            }
        },
    }
    rows = [
        {"catalog": "synthcat", "id": "landcover", "href": collection_href, "original": original}
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/landcover/mosaic/data:\n    mosaic: true\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    record = result.full["rasters"]["synthcat/landcover/mosaic/data"]
    assert record["kind"] == "cog-mosaic"
    assert "classes" in record["presets"]
