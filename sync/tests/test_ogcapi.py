"""Tests for the OGC API - Tiles document generator (contracts.md §16,
task-14 brief: sync job's OGC API - Tiles documents, pure logic, no
network/AWS).

A small, hand-built ``full.json`` is used throughout (same rationale as
``test_wmts.py``/``_manifest_fixtures.py``): it needs to cover shapes that
rarely co-occur in a real crawl (a raster PMTiles tileset in more than one
tile type, a tileset with no published style, a catalog literally named
``basemaps``, a reserved collection-path segment, a malformed tileset
record, 2001 collections in one catalog).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from test_edge_accepts_our_urls import _route as _route_through_real_edge

from portolan_tiles_sync import documents, ogcapi, siteio, wmts

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "ogcapi"


def _header(
    *,
    tile_type: str = "mvt",
    minzoom: int = 0,
    maxzoom: int = 12,
    bounds: list[float] | None = None,
    center: list[float] | None = None,
) -> dict[str, Any]:
    return {
        "tile_type": tile_type,
        "tile_compression": "gzip",
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "bounds": bounds if bounds is not None else [-10.0, 35.0, 30.0, 60.0],
        "center": center if center is not None else [10.0, 47.0, 6],
    }


def _tileset(
    *,
    catalog: str = "trimet",
    collection_id: str = "roads",
    kind: str = "vector",
    title: str | None = "A Tileset",
    description: str | None = "A description.",
    header: dict[str, Any] | None = None,
    styles: list[str] | None = None,
    vector_layers: list[dict[str, Any]] | None = None,
    status: str = "ok",
    version: str = "abcdef012345",
) -> dict[str, Any]:
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://registry.example.com/collection.json",
        "title": title,
        "description": description,
        "kind": kind,
        "href": "https://publisher.example.com/data/archive.pmtiles",
        "read_url": "https://publisher.example.com/data/archive.pmtiles",
        "version": version,
        "size": 123,
        "etag": '"etag"',
        "last_modified": "Mon, 23 Nov 2026 00:00:00 GMT",
        "header": header if header is not None else _header(),
        "vector_layers": vector_layers if vector_layers is not None else [{"id": "roads"}],
        "default_layers": [],
        "attribution": None,
        "license": None,
        "status": status,
        "first_seen": "2026-01-01T00:00:00+00:00",
        "last_ok": "2026-11-25T00:00:00+00:00",
        "last_probed": "2026-11-25T00:00:00+00:00",
        "fail_count": 0,
        "fail_reason": None,
        "retired_since": None,
        "styles": styles if styles is not None else [],
    }


def _style(
    *,
    collection_id: str = "roads",
    title: str = "Default",
    is_default: bool = True,
    result: str = "ok",
    tileset_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "collection_id": collection_id,
        "tileset_ids": tileset_ids if tileset_ids is not None else ["trimet/roads"],
        "source_href": "https://publisher.example.com/styles/default.json",
        "title": title,
        "is_default": is_default,
        "result": result,
        "notes": [],
    }


def _raster(
    *,
    catalog: str = "trimet",
    collection_id: str = "imagery",
    presets: dict[str, dict[str, Any]] | None = None,
    bounds: list[float] | None = None,
    minzoom: int = 0,
    maxzoom: int = 12,
    status: str = "ok",
    title: str | None = "A Raster",
    description: str | None = "A raster description.",
    steps: list[str] | None = None,
    default_step: str | None = None,
) -> dict[str, Any]:
    """A ``full["rasters"]`` entry (contracts.md §18) -- mirrors
    ``test_wmts.py``'s own ``_raster`` fixture builder exactly, since both
    modules read the identical manifest shape. ``steps``/``default_step``
    (Task 3, task-8 brief) default to ``None``, exactly like a real
    non-temporal record's manifest fields, so every existing call site is
    unchanged."""
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://registry.example.com/collection.json",
        "title": title,
        "description": description,
        "kind": "cog",
        "href": "https://publisher.example.com/data/cog.tif",
        "read_url": "https://publisher.example.com/data/cog.tif",
        "asset_key": None,
        "variable": None,
        "crs": "EPSG:3857",
        "bounds": bounds if bounds is not None else [-10.0, 35.0, 30.0, 60.0],
        "band_count": 3,
        "dtype": "uint8",
        "nodata": None,
        "overview_count": 4,
        "levels": None,
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "attribution": None,
        "license": None,
        "status": status,
        "first_seen": "2026-01-01T00:00:00+00:00",
        "last_ok": "2026-11-25T00:00:00+00:00",
        "last_probed": "2026-11-25T00:00:00+00:00",
        "fail_count": 0,
        "fail_reason": None,
        "warnings": [],
        "presets": presets if presets is not None else {"natural": {"bidx": [1, 2, 3]}},
        "steps": steps,
        "default_step": default_step,
    }


def _minimal_full(**overrides: Any) -> dict[str, Any]:
    full: dict[str, Any] = {
        "schema": 1,
        "generated": "2026-11-25T04:31:07+00:00",
        "catalogs": {
            "trimet": {
                "title": "TriMet",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/trimet.json",
                "stac_valid": True,
                "tileset_count": 1,
                "warnings": [],
            }
        },
        "tilesets": {
            "trimet/roads": _tileset(styles=["default"]),
        },
        "styles": {
            "trimet/roads/default": _style(is_default=True, result="ok"),
        },
        "basemaps": {},
        "warnings": [],
    }
    full.update(overrides)
    return full


# ---------------------------------------------------------------------------
# collection_id / encoded_collection_id
# ---------------------------------------------------------------------------


def test_collection_id_is_the_tileset_id_unchanged() -> None:
    assert ogcapi.collection_id("trimet/roads") == "trimet/roads"


def test_collection_id_is_percent_encoded_in_every_href() -> None:
    assert ogcapi.encoded_collection_id("trimet/roads") == "trimet%2Froads"
    assert ogcapi.encoded_collection_id("trimet/roads/archive") == "trimet%2Froads%2Farchive"

    full = _minimal_full()
    collection_doc = ogcapi.collection_document(full, "trimet/roads")
    self_link = collection_doc["links"][0]
    assert self_link["rel"] == "self"
    assert "trimet%2Froads" in self_link["href"]
    assert "trimet/roads" not in self_link["href"].replace("trimet%2Froads", "")

    tilesets_doc = ogcapi.tilesets_document(full, "trimet/roads")
    assert "trimet%2Froads" in tilesets_doc["links"][0]["href"]

    # The item links' own tile routes (/vector/..., /rendered/...) key on
    # the tileset ID's literal path segments (contracts.md §2), never on
    # the percent-encoded collectionId -- only an OGC *resource* href
    # (collection/tiles/tileset-metadata, checked above) ever carries
    # `%2F`.
    tileset_doc = ogcapi.tileset_document(full, "trimet/roads")
    for link in tileset_doc["links"]:
        assert "%2F" not in link["href"]
        assert "trimet/roads" in link["href"]


# ---------------------------------------------------------------------------
# tilesets-vector / tilesets-map link rel (ETS triage #1, contracts.md §16
# Requirements 13/14: a collection's tiles link rel must be one of the
# three `tilesets-*`-prefixed values, never the generic `.../rel/ogc/1.0/tiles`)
# ---------------------------------------------------------------------------


def test_a_vector_tilesets_collection_entry_links_tilesets_vector() -> None:
    full = _minimal_full()
    doc = ogcapi.collection_document(full, "trimet/roads")
    tiles_link = next(link for link in doc["links"] if link["rel"] != "self")
    assert tiles_link["rel"] == "http://www.opengis.net/def/rel/ogc/1.0/tilesets-vector"


def test_a_raster_tilesets_collection_entry_links_tilesets_map() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="png"),
                vector_layers=[],
            )
        },
        styles={},
    )
    doc = ogcapi.collection_document(full, "trimet/imagery")
    tiles_link = next(link for link in doc["links"] if link["rel"] != "self")
    assert tiles_link["rel"] == "http://www.opengis.net/def/rel/ogc/1.0/tilesets-map"


# ---------------------------------------------------------------------------
# tilesets_document()'s per-tileset link rel (ETS triage round 2, #2-5:
# the OGC tileSet-item.yaml schema requires a 'self' link on each
# tilesets[] entry; the ETS traversal in conformance.Tile matches on
# exact rel=="self", never "item" -- "item" is reserved elsewhere in this
# document tree for the collection -> tiles-list relationship)
# ---------------------------------------------------------------------------


def test_the_tilesets_document_entry_link_rel_is_self_not_item() -> None:
    full = _minimal_full()
    doc = ogcapi.tilesets_document(full, "trimet/roads")
    entry_link = doc["tilesets"][0]["links"][0]
    assert entry_link["rel"] == "self"
    assert entry_link["href"].endswith(f"/tiles/{ogcapi.TILE_MATRIX_SET_ID}")


# ---------------------------------------------------------------------------
# conformance / landing / root / api
# ---------------------------------------------------------------------------


def test_conformance_lists_exactly_the_declared_classes() -> None:
    doc = ogcapi.conformance_document()
    assert doc == {"conformsTo": list(ogcapi.CONFORMANCE_CLASSES)}
    assert "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/dataset-tilesets" not in doc[
        "conformsTo"
    ]
    assert "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/core" in doc["conformsTo"]
    assert "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/mvt" in doc["conformsTo"]
    assert "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/png" in doc["conformsTo"]
    assert "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/oas30" in doc["conformsTo"]
    assert "http://www.opengis.net/spec/tms/2.0/conf/json-tilesetmetadata" in doc["conformsTo"]


def test_landing_links_self_service_desc_conformance_data_and_tiling_schemes() -> None:
    full = _minimal_full()
    doc = ogcapi.landing_document(full, "trimet")
    rels = {link["rel"]: link for link in doc["links"]}
    assert rels["self"]["href"] == "https://tiles.portolan-sdi.org/ogc/trimet/"
    assert rels["service-desc"]["href"] == "https://tiles.portolan-sdi.org/ogc/trimet/api"
    assert rels["conformance"]["href"] == "https://tiles.portolan-sdi.org/ogc/trimet/conformance"
    assert rels["data"]["href"] == "https://tiles.portolan-sdi.org/ogc/trimet/collections"
    assert (
        rels["http://www.opengis.net/def/rel/ogc/1.0/tiling-schemes"]["href"]
        == "https://tiles.portolan-sdi.org/ogc/tileMatrixSets"
    )


def test_landing_links_the_catalog_html_page_as_its_alternate() -> None:
    full = _minimal_full()
    doc = ogcapi.landing_document(full, "trimet")
    rels = {link["rel"]: link for link in doc["links"]}
    assert rels["alternate"]["type"] == "text/html"
    assert rels["alternate"]["href"] == "https://tiles.portolan-sdi.org/catalogs/trimet/"


def test_root_document_lists_catalogs_but_excludes_basemaps() -> None:
    full = _minimal_full(
        catalogs={
            "trimet": {"title": "TriMet"},
            "basemaps": {"title": "Basemaps"},
        }
    )
    doc = ogcapi.root_document(full)
    item_hrefs = [link["href"] for link in doc["links"] if link["rel"] == "item"]
    assert item_hrefs == ["https://tiles.portolan-sdi.org/ogc/trimet/"]


def test_api_document_has_parameterised_paths_not_one_per_collection() -> None:
    full = _minimal_full(
        tilesets={f"trimet/roads-{i}": _tileset(collection_id=f"roads-{i}") for i in range(5)}
    )
    doc = ogcapi.api_document(full, "trimet")
    assert doc["openapi"].startswith("3.0")
    assert "/collections/{collectionId}/tiles/{tileMatrixSetId}" in doc["paths"]
    assert len(doc["paths"]) == 6


def test_api_document_tile_operations_have_table_11_operation_ids() -> None:
    # ETS triage #2 (docs/contracts.md §16 oas30 Requirement 23 /
    # Table 11): the two tile-related operations must have an
    # operationId ending in the Table-11 suffix for their resource type.
    # A catalog with any vector tileset uses the `.vector.` suffix (mvt
    # is the universally-declared class) -- see api_document()'s own
    # comment for the known limitation on a mixed vector/raster catalog.
    full = _minimal_full()
    doc = ogcapi.api_document(full, "trimet")
    tiles_op = doc["paths"]["/collections/{collectionId}/tiles"]["get"]
    tileset_op = doc["paths"]["/collections/{collectionId}/tiles/{tileMatrixSetId}"]["get"]
    assert tiles_op["operationId"].endswith(".collection.vector.getTileSetsList")
    assert tileset_op["operationId"].endswith(".collection.vector.getTileSet")


def test_api_document_uses_map_suffix_for_an_all_raster_catalog() -> None:
    # Ruling (ets-triage.md implementation notes): a catalog's api
    # document is per-catalog with parameterised paths, so a single
    # shared path can't always pick vector-vs-map correctly for a
    # catalog that mixes both kinds -- but a catalog with NO vector
    # tileset at all should get the map suffix, not vector.
    full = _minimal_full(
        tilesets={
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="png"),
                vector_layers=[],
            )
        },
        styles={},
    )
    doc = ogcapi.api_document(full, "trimet")
    tiles_op = doc["paths"]["/collections/{collectionId}/tiles"]["get"]
    tileset_op = doc["paths"]["/collections/{collectionId}/tiles/{tileMatrixSetId}"]["get"]
    assert tiles_op["operationId"].endswith(".collection.map.getTileSetsList")
    assert tileset_op["operationId"].endswith(".collection.map.getTileSet")


def test_api_document_uses_vector_suffix_for_a_mixed_catalog() -> None:
    # Same ruling: a catalog with ANY vector tileset uses the vector
    # suffix, even when it also has raster tilesets (mvt is the
    # universally-declared class -- contracts.md §16's conf/mvt is
    # always declared, conf/png only describes rendered raster output).
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="png"),
                vector_layers=[],
            ),
        }
    )
    doc = ogcapi.api_document(full, "trimet")
    tiles_op = doc["paths"]["/collections/{collectionId}/tiles"]["get"]
    assert tiles_op["operationId"].endswith(".collection.vector.getTileSetsList")


# ---------------------------------------------------------------------------
# collections / collection
# ---------------------------------------------------------------------------


def test_collections_document_entry_shape() -> None:
    full = _minimal_full()
    doc = ogcapi.collections_document(full, "trimet")
    assert len(doc["collections"]) == 1
    entry = doc["collections"][0]
    assert entry["id"] == "trimet/roads"
    assert entry["title"] == "A Tileset"
    assert entry["extent"]["spatial"]["bbox"] == [[-10.0, 35.0, 30.0, 60.0]]
    assert entry["crs"] == [ogcapi.CRS_3857]
    assert isinstance(entry["links"], list) and entry["links"]


def test_collections_document_truncates_at_2000_with_the_true_count() -> None:
    tilesets = {
        f"trimet/roads-{i:04d}": _tileset(collection_id=f"roads-{i:04d}") for i in range(2001)
    }
    full = _minimal_full(tilesets=tilesets, styles={})
    doc = ogcapi.collections_document(full, "trimet")
    assert len(doc["collections"]) == ogcapi.MAX_COLLECTIONS_IN_LIST
    assert doc["numberMatched"] == 2001
    assert doc["numberReturned"] == ogcapi.MAX_COLLECTIONS_IN_LIST


# ---------------------------------------------------------------------------
# tileset document fields / item links
# ---------------------------------------------------------------------------


def test_tileset_document_fields() -> None:
    full = _minimal_full()
    doc = ogcapi.tileset_document(full, "trimet/roads")
    assert doc["title"] == "A Tileset"
    assert doc["tileMatrixSetURI"] == ogcapi.TILE_MATRIX_SET_URI
    assert doc["crs"] == ogcapi.CRS_3857
    assert doc["dataType"] == "vector"
    assert isinstance(doc["tileMatrixSetLimits"], list) and doc["tileMatrixSetLimits"]
    assert doc["layers"] == [{"id": "roads"}]
    assert doc["centerPoint"]["coordinates"] == [10.0, 47.0]
    assert isinstance(doc["links"], list) and doc["links"]


def test_tileset_item_links_are_templated_mvt_and_png() -> None:
    full = _minimal_full()
    doc = ogcapi.tileset_document(full, "trimet/roads")
    by_type = {link["type"]: link for link in doc["links"]}
    mvt = by_type["application/vnd.mapbox-vector-tile"]
    assert mvt["href"] == (
        "https://tiles.portolan-sdi.org/vector/trimet/roads/"
        "{tileMatrix}/{tileCol}/{tileRow}.mvt"
    )
    png = by_type["image/png"]
    assert png["href"] == (
        "https://tiles.portolan-sdi.org/rendered/trimet/roads/default/"
        "{tileMatrix}/{tileCol}/{tileRow}.png"
    )


def test_a_tileset_with_no_published_style_has_no_png_item_link() -> None:
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=[])},
        styles={},
    )
    doc = ogcapi.tileset_document(full, "trimet/roads")
    types = [link["type"] for link in doc["links"]]
    assert types == ["application/vnd.mapbox-vector-tile"]


def test_a_raster_pmtiles_tileset_has_dataType_map_and_a_png_item_link_to_vector() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="png"),
                vector_layers=[],
            )
        },
        styles={},
    )
    doc = ogcapi.tileset_document(full, "trimet/imagery")
    assert doc["dataType"] == "map"
    assert len(doc["links"]) == 1
    link = doc["links"][0]
    assert link["type"] == "image/png"
    assert link["href"] == (
        "https://tiles.portolan-sdi.org/vector/trimet/imagery/"
        "{tileMatrix}/{tileCol}/{tileRow}.png"
    )


def test_a_raster_pmtiles_tileset_with_webp_tiles_gets_the_real_mime_type() -> None:
    # Generalization of the brief's "png item link to vector" wording
    # (task-13's lesson): a raster PMTiles archive's real tile type may be
    # jpg/webp/avif, never silently image/png.
    full = _minimal_full(
        tilesets={
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="webp"),
                vector_layers=[],
            )
        },
        styles={},
    )
    doc = ogcapi.tileset_document(full, "trimet/imagery")
    link = doc["links"][0]
    assert link["type"] == "image/webp"
    assert link["href"].endswith(".webp")


def test_limits_come_from_the_archive_header() -> None:
    header = _header(minzoom=0, maxzoom=6, bounds=[-10.0, 35.0, 30.0, 60.0])
    full = _minimal_full(tilesets={"trimet/roads": _tileset(header=header, styles=[])}, styles={})
    doc = ogcapi.tileset_document(full, "trimet/roads")
    expected = [
        {
            "tileMatrix": str(limit["tile_matrix"]),
            "minTileRow": limit["min_tile_row"],
            "maxTileRow": limit["max_tile_row"],
            "minTileCol": limit["min_tile_col"],
            "maxTileCol": limit["max_tile_col"],
        }
        for limit in wmts.layer_limits(header)
    ]
    assert doc["tileMatrixSetLimits"] == expected


# ---------------------------------------------------------------------------
# tile matrix set documents
# ---------------------------------------------------------------------------


def test_tile_matrix_set_document_matches_wmts_matrix_set_numbers() -> None:
    doc = ogcapi.tile_matrix_set_document()
    assert doc["id"] == "WebMercatorQuad"
    assert len(doc["tileMatrices"]) == 23
    assert [m["id"] for m in doc["tileMatrices"]] == [str(n) for n in range(23)]

    definition = wmts.matrix_set("WebMercatorQuad")
    for level, matrix in zip(definition["levels"], doc["tileMatrices"], strict=True):
        assert matrix["scaleDenominator"] == level["scale_denominator"]
        assert matrix["pointOfOrigin"] == list(level["top_left_corner"])
        assert matrix["tileWidth"] == 256
        assert matrix["tileHeight"] == 256
        assert matrix["matrixWidth"] == level["matrix_width"]
        assert matrix["matrixHeight"] == level["matrix_height"]
        assert matrix["cellSize"] == pytest.approx(
            level["scale_denominator"] * 0.00028
        )


# ---------------------------------------------------------------------------
# eligibility / reserved segments / basemaps / status
# ---------------------------------------------------------------------------


def test_a_collection_segment_named_tiles_is_excluded_with_a_reason() -> None:
    full = _minimal_full(
        tilesets={"trimet/tiles": _tileset(collection_id="tiles")},
        styles={},
    )
    eligible, reason = ogcapi.is_eligible(full, "trimet/tiles")
    assert eligible is False
    assert reason is not None and "reserved" in reason


def test_a_collection_segment_named_tileMatrixSets_is_excluded() -> None:
    full = _minimal_full(
        tilesets={"trimet/tileMatrixSets": _tileset(collection_id="tileMatrixSets")},
        styles={},
    )
    eligible, _reason = ogcapi.is_eligible(full, "trimet/tileMatrixSets")
    assert eligible is False


# I2 (final review): contracts.md §5 says "contains a segment", not "whose
# FIRST segment is" -- the previous implementation checked only the first
# collection-path segment (reusing wmts._first_collection_segment, which is
# correct for WMTS sharding but wrong here), so `cat/a/tiles/b` was
# wrongly advertised even though the edge's routeOgc grammar (which
# searches the raw /ogc/ path for "/tiles" at its LAST occurrence) refuses
# the equivalent decoded form -- exactly the ambiguity §5's rule exists to
# prevent.
def test_a_collection_segment_named_tiles_is_excluded_even_when_not_first() -> None:
    full = _minimal_full(
        tilesets={"trimet/a/tiles": _tileset(collection_id="a/tiles")},
        styles={},
    )
    eligible, reason = ogcapi.is_eligible(full, "trimet/a/tiles")
    assert eligible is False
    assert reason is not None and "reserved" in reason


def test_a_collection_segment_named_tileMatrixSets_is_excluded_even_when_not_first() -> None:
    full = _minimal_full(
        tilesets={"trimet/a/tileMatrixSets": _tileset(collection_id="a/tileMatrixSets")},
        styles={},
    )
    eligible, _reason = ogcapi.is_eligible(full, "trimet/a/tileMatrixSets")
    assert eligible is False


def test_a_non_reserved_multi_segment_collection_path_is_still_eligible() -> None:
    """Sanity check against the fix above: an ordinary multi-segment
    collection path with no reserved segment anywhere is unaffected."""
    full = _minimal_full(tilesets={"trimet/a/roads": _tileset(collection_id="a/roads")})
    eligible, reason = ogcapi.is_eligible(full, "trimet/a/roads")
    assert eligible is True, reason


def test_a_catalog_named_basemaps_is_excluded() -> None:
    full = _minimal_full(
        catalogs={"basemaps": {"title": "Basemaps"}},
        tilesets={"basemaps/roads": _tileset(catalog="basemaps")},
        styles={},
    )
    eligible, reason = ogcapi.is_eligible(full, "basemaps/roads")
    assert eligible is False
    assert reason is not None and "basemaps" in reason

    docs = ogcapi.documents_for(full)
    assert not any(key.startswith("ogc/basemaps/") for key in docs)


def test_a_retired_tileset_is_not_eligible() -> None:
    full = _minimal_full(tilesets={"trimet/roads": _tileset(status="retired")})
    eligible, reason = ogcapi.is_eligible(full, "trimet/roads")
    assert eligible is False
    assert reason is not None


def test_a_tileset_with_no_header_bounds_is_not_eligible() -> None:
    bad_header = _header()
    del bad_header["bounds"]
    full = _minimal_full(tilesets={"trimet/roads": _tileset(header=bad_header)})
    eligible, reason = ogcapi.is_eligible(full, "trimet/roads")
    assert eligible is False
    assert reason is not None and "bounds" in reason


# ---------------------------------------------------------------------------
# raster collections (contracts.md §16/§18, task-16 brief)
# ---------------------------------------------------------------------------


def test_ogc_raster_collection_has_dataType_map_and_one_png_item_link_per_preset() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={
                    "natural": {"bidx": [1, 2, 3]},
                    "classes": {"colormap_name": "viridis"},
                }
            )
        },
    )
    doc = ogcapi.raster_tileset_document(full, "trimet/imagery")
    assert doc["dataType"] == "map"
    links = doc["links"]
    assert len(links) == 2
    types = [link["type"] for link in links]
    assert types == ["image/png", "image/png"]
    hrefs = {link["href"] for link in links}
    assert hrefs == {
        "https://tiles.portolan-sdi.org/raster/trimet/imagery/classes/"
        "{tileMatrix}/{tileCol}/{tileRow}.png",
        "https://tiles.portolan-sdi.org/raster/trimet/imagery/natural/"
        "{tileMatrix}/{tileCol}/{tileRow}.png",
    }


def test_a_temporal_raster_item_link_carries_a_datetime_placeholder() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={"natural": {"bidx": [1, 2, 3]}},
                steps=["2025.Q3", "2025.Q4"],
                default_step="2025.Q4",
            )
        },
    )
    doc = ogcapi.raster_tileset_document(full, "trimet/imagery")
    hrefs = {link["href"] for link in doc["links"]}
    assert hrefs == {
        "https://tiles.portolan-sdi.org/raster/trimet/imagery/natural/{datetime}/"
        "{tileMatrix}/{tileCol}/{tileRow}.png"
    }


def test_a_temporal_raster_collection_has_no_extent_temporal() -> None:
    """task-8 review, R13: a step label like ``"2025.Q4"`` is not a
    verified RFC 3339 date-time, and ``extent.temporal.interval`` is a
    position strict OGC API clients parse as one -- so a temporal raster
    collection carries no ``extent.temporal`` at all. The step list stays
    discoverable through the WMTS ``<Dimension>`` and this collection's own
    ``{datetime}``-templated item link instead."""
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={"natural": {"bidx": [1, 2, 3]}},
                steps=["2025.Q3", "2025.Q4"],
                default_step="2025.Q4",
            )
        },
    )
    docs = ogcapi.documents_for(full)
    collection_doc = docs["ogc/trimet/collections/trimet/imagery/index.json"]
    assert "temporal" not in collection_doc["extent"]


def test_a_non_temporal_raster_collection_has_no_temporal_extent() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster()},
    )
    docs = ogcapi.documents_for(full)
    collection_doc = docs["ogc/trimet/collections/trimet/imagery/index.json"]
    assert "temporal" not in collection_doc["extent"]


def test_ogc_raster_collection_has_no_mvt_item_link() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster()},
    )
    doc = ogcapi.raster_tileset_document(full, "trimet/imagery")
    for link in doc["links"]:
        assert link["type"] != "application/vnd.mapbox-vector-tile"


def test_raster_collection_entry_is_percent_encoded_and_has_tilesets_map_rel() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster()},
    )
    docs = ogcapi.documents_for(full)
    collection_doc = docs["ogc/trimet/collections/trimet/imagery/index.json"]
    rels = {link["rel"]: link for link in collection_doc["links"]}
    assert rels["self"]["href"].endswith("trimet%2Fimagery")
    # ETS lesson: a collection's tiles-resource link rel must be one of the
    # tilesets-* values (OGC API - Tiles 1.0 GeoData Tilesets Requirements
    # 13/14), never the generic .../rel/ogc/1.0/tiles -- map, since a raster
    # collection's dataType is always "map".
    assert (
        rels["http://www.opengis.net/def/rel/ogc/1.0/tilesets-map"]["href"]
        == f"{collection_doc['links'][0]['href']}/tiles"
    )


def test_raster_collection_entry_has_a_describedby_link_per_preset() -> None:
    """F7a (2027-01-01 adversarial review, finding 7): without this, an
    OGC-JSON agent has no way to discover a temporal record's step values
    short of parsing WMTS XML -- extent.temporal is deliberately omitted
    (R13 above) and the item link's {datetime} segment is templated, not
    enumerated. A describedby link per preset, pointing at that preset's
    own TileJSON (which carries steps/default_step, contracts.md §8),
    closes the dead end."""
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={"natural": {"bidx": [1, 2, 3]}, "ndvi": {"expression": "x"}},
                steps=["2025.Q3", "2025.Q4"],
                default_step="2025.Q4",
            )
        },
    )
    docs = ogcapi.documents_for(full)
    collection_doc = docs["ogc/trimet/collections/trimet/imagery/index.json"]
    describedby = [link for link in collection_doc["links"] if link["rel"] == "describedby"]
    hrefs = {link["href"] for link in describedby}
    assert hrefs == {
        documents.raster_tilejson_url("trimet/imagery", "natural"),
        documents.raster_tilejson_url("trimet/imagery", "ndvi"),
    }
    for link in describedby:
        assert link["type"] == "application/json"
        assert "TileJSON" in link["title"]
        # Temporal record: the parenthetical is earned -- this record's
        # TileJSON really does carry steps/default_step (contracts.md §8).
        assert "steps" in link["title"] and "default_step" in link["title"]


def test_raster_collection_entry_describedby_title_has_no_steps_claim_when_not_temporal() -> (
    None
):
    """Review finding on Batch D (F7a follow-up): the parenthetical
    "(lists steps and default_step)" only holds for a temporal record --
    asserting it unconditionally for every preset's describedby link would
    be the same overclaim class F6 fixed in llms.txt, since a non-temporal
    record's TileJSON carries neither field (contracts.md §8)."""
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster(presets={"natural": {"bidx": [1, 2, 3]}})},
    )
    docs = ogcapi.documents_for(full)
    collection_doc = docs["ogc/trimet/collections/trimet/imagery/index.json"]
    describedby = [link for link in collection_doc["links"] if link["rel"] == "describedby"]
    assert len(describedby) == 1
    assert describedby[0]["title"] == "TileJSON for preset 'natural'"


def test_a_raster_with_no_preset_is_excluded_with_a_reason() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster(presets={})},
    )
    eligible, reason = ogcapi.raster_is_eligible(full, "trimet/imagery")
    assert eligible is False
    assert reason is not None and "preset" in reason


def test_a_raster_whose_id_has_a_reserved_segment_is_excluded() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/tiles": _raster(collection_id="tiles"),
            "trimet/tileMatrixSets": _raster(collection_id="tileMatrixSets"),
            "trimet/tilejson": _raster(collection_id="tilejson"),
            "trimet/info": _raster(collection_id="info"),
            "trimet/a/tiles": _raster(collection_id="a/tiles"),
        },
    )
    for raster_id in (
        "trimet/tiles",
        "trimet/tileMatrixSets",
        "trimet/tilejson",
        "trimet/info",
        "trimet/a/tiles",
    ):
        eligible, reason = ogcapi.raster_is_eligible(full, raster_id)
        assert eligible is False, raster_id
        assert reason is not None and "reserved" in reason


def test_a_colliding_raster_id_is_excluded_from_both_document_families() -> None:
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=["default"])},
        styles={"trimet/roads/default": _style(is_default=True, result="ok")},
        rasters={"trimet/roads": _raster(collection_id="roads")},
    )
    tileset_eligible, _ = ogcapi.is_eligible(full, "trimet/roads")
    assert tileset_eligible is True
    raster_eligible, raster_reason = ogcapi.raster_is_eligible(full, "trimet/roads")
    assert raster_eligible is False
    assert raster_reason is not None and "collide" in raster_reason

    docs = ogcapi.documents_for(full)
    # the tileset wins: its collection document is present...
    assert "ogc/trimet/collections/trimet/roads/index.json" in docs
    collection_doc = docs["ogc/trimet/collections/trimet/roads/index.json"]
    # ...and it is the VECTOR tileset's entry, never overwritten by the
    # raster's. task-16 review round 1, M1: ``rel.startswith(".../1.0/tiles")``
    # would ALSO match the raster's own ".../1.0/tilesets-map" rel ("tiles"
    # is a literal prefix of "tilesets-map"), so that assertion alone would
    # not fail even if the collision logic regressed and the raster entry
    # won -- assert the EXACT rel string, plus ``title`` (unique to the
    # ``_tileset``/``_raster`` fixtures: "A Tileset" vs "A Raster"), so a
    # regression that let the raster win is actually caught.
    assert collection_doc["title"] == "A Tileset"
    rels = {link["rel"] for link in collection_doc["links"]}
    assert "http://www.opengis.net/def/rel/ogc/1.0/tilesets-vector" in rels
    assert "http://www.opengis.net/def/rel/ogc/1.0/tilesets-map" not in rels


def test_a_raster_with_unavailable_or_retired_status_is_excluded() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/unavailable": _raster(collection_id="unavailable", status="unavailable"),
            "trimet/retired": _raster(collection_id="retired", status="retired"),
        },
    )
    assert ogcapi.raster_is_eligible(full, "trimet/unavailable")[0] is False
    assert ogcapi.raster_is_eligible(full, "trimet/retired")[0] is False


def test_a_raster_in_the_basemaps_catalog_is_excluded_but_still_manifest() -> None:
    # task-16 review round 1, I1 (RULED): a 5th raster-exclusion reason,
    # mirroring the vector precedent (``is_eligible``'s own
    # ``_RESERVED_BASEMAPS_CATALOG`` check) -- ogc/basemaps/... is reserved
    # for the service's OWN basemaps document, so a raster record filed
    # under a catalog literally named "basemaps" gets no OGC collection
    # either, even though it still serves tiles normally (contracts.md
    # §2: "basemaps" is NOT reserved under /raster/) and still appears in
    # manifest/raster.json (``documents.build_raster_manifest``, built
    # from ``renderable_rasters``, which has no catalog check at all).
    full = _minimal_full(
        catalogs={
            "basemaps": {
                "title": "Basemaps",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/basemaps.json",
                "stac_valid": True,
                "tileset_count": 0,
                "warnings": [],
            }
        },
        tilesets={},
        styles={},
        rasters={"basemaps/imagery": _raster(catalog="basemaps", collection_id="imagery")},
    )
    eligible, reason = ogcapi.raster_is_eligible(full, "basemaps/imagery")
    assert eligible is False
    assert reason is not None and "basemaps" in reason

    docs = ogcapi.documents_for(full)
    assert not any(key.startswith("ogc/basemaps/") for key in docs)

    manifest = documents.build_raster_manifest(full, "2026-12-07T00:00:00+00:00")
    assert "basemaps/imagery" in manifest["rasters"]


def test_a_catalog_of_only_rasters_still_gets_a_document() -> None:
    full = _minimal_full(
        catalogs={
            "pics": {
                "title": "Pics",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/pics.json",
                "stac_valid": True,
                "tileset_count": 0,
                "warnings": [],
            }
        },
        tilesets={},
        styles={},
        rasters={"pics/imagery": _raster(catalog="pics", collection_id="imagery")},
    )
    docs = ogcapi.documents_for(full)
    assert "ogc/pics/index.json" in docs
    assert "ogc/pics/collections/index.json" in docs
    assert docs["ogc/pics/collections/index.json"]["numberMatched"] == 1
    assert "ogc/pics/collections/pics/imagery/index.json" in docs
    assert "ogc/pics/collections/pics/imagery/tiles/index.json" in docs
    assert "ogc/pics/collections/pics/imagery/tiles/WebMercatorQuad/index.json" in docs


def test_an_unparseable_raster_record_skips_only_its_three_documents() -> None:
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=["default"])},
        styles={"trimet/roads/default": _style(is_default=True, result="ok")},
        rasters={
            "trimet/imagery": _raster(),
            "trimet/broken": "not even a dict",
        },
    )
    docs = ogcapi.documents_for(full)
    assert "ogc/trimet/collections/trimet/imagery/index.json" in docs
    assert "ogc/trimet/collections/trimet/broken/index.json" not in docs
    assert "ogc/trimet/index.json" in docs


def test_collections_document_includes_raster_collections() -> None:
    full = _minimal_full(
        rasters={"trimet/imagery": _raster()},
    )
    doc = ogcapi.collections_document(full, "trimet")
    ids_in_doc = {entry["id"] for entry in doc["collections"]}
    assert ids_in_doc == {"trimet/roads", "trimet/imagery"}
    assert doc["numberMatched"] == 2


def test_api_document_operation_id_is_map_for_an_all_raster_catalog() -> None:
    full = _minimal_full(
        catalogs={
            "pics": {
                "title": "Pics",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/pics.json",
                "stac_valid": True,
                "tileset_count": 0,
                "warnings": [],
            }
        },
        tilesets={},
        styles={},
        rasters={"pics/imagery": _raster(catalog="pics", collection_id="imagery")},
    )
    doc = ogcapi.api_document(full, "pics")
    tileset_op = doc["paths"]["/collections/{collectionId}/tiles/{tileMatrixSetId}"]["get"]
    assert tileset_op["operationId"] == "pics.collection.map.getTileSet"
    tilesets_op = doc["paths"]["/collections/{collectionId}/tiles"]["get"]
    assert tilesets_op["operationId"] == "pics.collection.map.getTileSetsList"


def test_api_document_operation_id_is_vector_for_a_mixed_catalog() -> None:
    full = _minimal_full(
        rasters={"trimet/imagery": _raster()},
    )
    doc = ogcapi.api_document(full, "trimet")
    tileset_op = doc["paths"]["/collections/{collectionId}/tiles/{tileMatrixSetId}"]["get"]
    assert tileset_op["operationId"] == "trimet.collection.vector.getTileSet"


# ---------------------------------------------------------------------------
# documents_for: keys, determinism, per-item isolation, golden fixtures
# ---------------------------------------------------------------------------


def test_every_key_ends_in_index_json_and_passes_siteio_validation(tmp_path: Path) -> None:
    full = _minimal_full()
    docs = ogcapi.documents_for(full)
    assert docs  # non-empty
    for key in docs:
        assert key.endswith("/index.json")
        siteio.site_path(tmp_path, key)  # raises ValueError on an unsafe key


def test_documents_for_is_deterministic() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/imagery": _tileset(
                collection_id="imagery", kind="raster", styles=[], header=_header(tile_type="jpg")
            ),
        }
    )
    first = ogcapi.documents_for(full)
    second = ogcapi.documents_for(full)
    assert first == second
    assert list(first.keys()) == list(second.keys())


def test_an_unparseable_tileset_record_skips_only_its_three_documents() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/broken": _tileset(
                collection_id="broken",
                kind="raster",
                styles=[],
                header=_header(tile_type="bogus"),
            ),
        }
    )
    docs = ogcapi.documents_for(full)
    # the good tileset's three documents are present, keyed with the
    # PLAIN (decoded) tileset ID -- contracts.md §5, fix round 1 C1: the
    # edge decodes %2F before building the key it looks up.
    assert "ogc/trimet/collections/trimet/roads/index.json" in docs
    assert "ogc/trimet/collections/trimet/roads/tiles/index.json" in docs
    assert "ogc/trimet/collections/trimet/roads/tiles/WebMercatorQuad/index.json" in docs
    # the broken tileset's three documents are absent.
    assert "ogc/trimet/collections/trimet/broken/index.json" not in docs
    assert "ogc/trimet/collections/trimet/broken/tiles/index.json" not in docs
    assert (
        "ogc/trimet/collections/trimet/broken/tiles/WebMercatorQuad/index.json" not in docs
    )
    # the catalog's own documents are unaffected.
    assert "ogc/trimet/index.json" in docs
    assert "ogc/trimet/collections/index.json" in docs


def test_no_document_contains_a_lambda_url_hostname() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/imagery": _tileset(
                collection_id="imagery", kind="raster", styles=[], header=_header(tile_type="png")
            ),
        },
        rasters={"trimet/cog-imagery": _raster(collection_id="cog-imagery")},
    )
    docs = ogcapi.documents_for(full)

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            assert "lambda-url" not in node
        elif isinstance(node, dict):
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for doc in docs.values():
        _walk(doc)


def test_golden_documents_match_the_fixtures() -> None:
    full = _minimal_full()
    docs = ogcapi.documents_for(full)

    import json

    for name, key in (
        ("landing.json", "ogc/trimet/index.json"),
        ("conformance.json", "ogc/trimet/conformance/index.json"),
        ("collections.json", "ogc/trimet/collections/index.json"),
        ("tileset.json", "ogc/trimet/collections/trimet/roads/tiles/WebMercatorQuad/index.json"),
    ):
        expected = json.loads((FIXTURES_DIR / name).read_text())
        assert docs[key] == expected, f"{name} does not match {key}"


def test_golden_raster_documents_match_the_fixtures() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={
                    "natural": {"bidx": [1, 2, 3]},
                    "classes": {"colormap_name": "viridis"},
                }
            )
        },
    )
    docs = ogcapi.documents_for(full)

    import json

    for name, key in (
        ("raster-collection.json", "ogc/trimet/collections/trimet/imagery/index.json"),
        (
            "raster-tileset.json",
            "ogc/trimet/collections/trimet/imagery/tiles/WebMercatorQuad/index.json",
        ),
    ):
        expected = json.loads((FIXTURES_DIR / name).read_text())
        assert docs[key] == expected, f"{name} does not match {key}"


# ---------------------------------------------------------------------------
# §5 round-trip: every advertised /ogc/ href must rewrite, through the REAL
# edge (edge/viewer-request.js, via edge/test/harness.js -- the same
# subprocess driver test_edge_accepts_our_urls.py uses), to a key
# documents_for actually wrote.
#
# I1 (final review): this used to re-implement contracts.md §5's rewrite
# rule BY HAND, in Python (strip PUBLIC_BASE, decode %2F, strip a trailing
# slash, append /index.json) and assert hrefs against that
# reimplementation -- which cannot catch, and demonstrably did not catch,
# a divergence in routeOgc itself: task 14's own C1 (the real edge 404ing
# every bare-slash-bearing collectionId) was found by a reviewer, not by
# this test, even though this test was green at the time. Driving the real
# function closes that gap the same way test_edge_accepts_our_urls.py
# already does for the rest of the route grammar.
# ---------------------------------------------------------------------------

def _collect_ogc_hrefs(node: Any, out: list[str]) -> None:
    """Every ``href`` string anywhere in ``node`` that points at an
    ``/ogc/`` path -- a tile-route href (``/vector/...``, ``/rendered/...``)
    or a human page (``/catalogs/...``) is not one of this module's own
    documents and is skipped."""
    if isinstance(node, dict):
        href = node.get("href")
        if isinstance(href, str) and href.startswith(f"{ogcapi.PUBLIC_BASE}/ogc/"):
            out.append(href)
        for value in node.values():
            _collect_ogc_hrefs(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_ogc_hrefs(item, out)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_every_ogc_href_round_trips_to_a_real_key_per_section_5(tmp_path: Path) -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="png"),
                vector_layers=[],
            ),
        },
        # task-16 brief: a COG/Zarr raster record's own collection/tiles/
        # tileset documents (full["rasters"]) use the identical
        # encoded_collection_id/collection_id key machinery a vector
        # tileset's do, so their hrefs must round-trip through the real
        # edge exactly the same way.
        rasters={"trimet/cog-imagery": _raster(collection_id="cog-imagery")},
    )
    docs = ogcapi.documents_for(full)

    hrefs: list[str] = []
    for doc in docs.values():
        _collect_ogc_hrefs(doc, hrefs)
    assert hrefs  # the fixture must actually exercise this path

    base_prefix = f"{ogcapi.PUBLIC_BASE}"
    paths = [href[len(base_prefix) :] for href in hrefs]
    assert all(path.startswith("/") for path in paths), paths

    results = _route_through_real_edge(paths, tmp_path)
    checked = 0
    for path, result in zip(paths, results, strict=True):
        assert result["routed"], f"the real edge refused {path!r}: {result['why']}"
        rewritten_prefix = "rewritten to "
        assert result["why"].startswith(rewritten_prefix), result
        rewritten_uri = result["why"][len(rewritten_prefix) :]
        assert rewritten_uri.startswith("/"), rewritten_uri
        key = rewritten_uri[1:]
        assert key in docs, f"{path!r} rewrites to {key!r}, which documents_for never wrote"
        checked += 1
    assert checked > 0
