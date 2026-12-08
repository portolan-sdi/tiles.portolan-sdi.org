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

from portolan_tiles_sync import ogcapi, siteio, wmts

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
        }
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
        }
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
