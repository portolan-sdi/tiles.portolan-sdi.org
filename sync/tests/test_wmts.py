"""Tests for the WMTS capabilities generator (contracts.md §15, task-13
brief: sync job's WMTS capabilities document, pure logic, no network/AWS).

A small, hand-built ``full.json`` is used throughout rather than a derived
one (same rationale as ``_manifest_fixtures.py``): it needs to cover shapes
that rarely co-occur in a real crawl (a raster PMTiles tileset, a catalog
literally named ``basemaps``, a tileset missing ``header.bounds``, a
malformed tileset record, 501 layers in one catalog, publisher text with
``<script>``/``&``).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from portolan_tiles_sync import documents, wmts

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "wmts"

NS = {
    "wmts": "http://www.opengis.net/wmts/1.0",
    "ows": "http://www.opengis.net/ows/1.1",
    "xlink": "http://www.w3.org/1999/xlink",
}


def _header(
    *,
    tile_type: str = "mvt",
    minzoom: int = 0,
    maxzoom: int = 12,
    bounds: list[float] | None = None,
) -> dict[str, Any]:
    return {
        "tile_type": tile_type,
        "tile_compression": "gzip",
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "bounds": bounds if bounds is not None else [-10.0, 35.0, 30.0, 60.0],
        "center": [10.0, 47.0, 6],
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
        "vector_layers": [],
        "default_layers": [],
        "attribution": None,
        "license": None,
        "status": "ok",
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
    kind: str = "cog",
    steps: list[str] | None = None,
    default_step: str | None = None,
) -> dict[str, Any]:
    """A ``full["rasters"]`` entry (contracts.md §18) -- note that, unlike
    a tileset record, there is no ``header``: ``bounds``/``minzoom``/
    ``maxzoom`` live directly on the record, and ``bounds`` may be
    ``None`` (every COG record today, per §18's own "known gap" note).

    ``steps``/``default_step`` (Task 3, task-8 brief) default to ``None``,
    exactly like a real non-temporal record's manifest fields
    (``manifest.py:3275-3276``), so every existing call site is unchanged."""
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://registry.example.com/collection.json",
        "title": title,
        "description": description,
        "kind": kind,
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
            "trimet/roads": _tileset(styles=["default", "muted"]),
        },
        "styles": {
            "trimet/roads/default": _style(is_default=True, result="ok"),
            "trimet/roads/muted": _style(title="Muted", is_default=False, result="ok_with_notes"),
        },
        "basemaps": {},
        "warnings": [],
    }
    full.update(overrides)
    return full


# ---------------------------------------------------------------------------
# matrix_set / layer_limits
# ---------------------------------------------------------------------------


def test_layer_limits_from_bounds_and_zooms() -> None:
    header = _header(minzoom=0, maxzoom=6, bounds=[-10.0, 35.0, 30.0, 60.0])
    limits = wmts.layer_limits(header)
    by_level = {entry["tile_matrix"]: entry for entry in limits}

    assert by_level[0] == {
        "tile_matrix": 0,
        "min_tile_row": 0,
        "max_tile_row": 0,
        "min_tile_col": 0,
        "max_tile_col": 0,
    }
    # a bbox over Europe at z6 (computed from the standard WebMercator tile
    # formula, verified independently -- see task-13 report).
    assert by_level[6] == {
        "tile_matrix": 6,
        "min_tile_row": 18,
        "max_tile_row": 25,
        "min_tile_col": 30,
        "max_tile_col": 37,
    }
    assert [entry["tile_matrix"] for entry in limits] == list(range(7))


def test_layer_limits_clamp_to_zoom_22() -> None:
    header = _header(minzoom=0, maxzoom=27, bounds=[-10.0, 35.0, 30.0, 60.0])
    limits = wmts.layer_limits(header)
    assert [entry["tile_matrix"] for entry in limits] == list(range(0, wmts.MAX_WMTS_ZOOM + 1))
    assert limits[-1]["tile_matrix"] == 22


def test_matrix_sets_have_identical_geometry() -> None:
    gmc = wmts.matrix_set("GoogleMapsCompatible")
    wmq = wmts.matrix_set("WebMercatorQuad")
    assert gmc["identifier"] != wmq["identifier"]
    gmc_rest = {k: v for k, v in gmc.items() if k not in ("identifier", "crs")}
    wmq_rest = {k: v for k, v in wmq.items() if k not in ("identifier", "crs")}
    assert gmc_rest == wmq_rest


def test_matrix_set_has_23_levels_and_256px_tiles() -> None:
    for identifier in wmts.MATRIX_SET_IDS:
        definition = wmts.matrix_set(identifier)
        levels = definition["levels"]
        assert len(levels) == 23
        assert [lvl["identifier"] for lvl in levels] == [str(n) for n in range(23)]
        for level_index, level in enumerate(levels):
            assert level["tile_width"] == 256
            assert level["tile_height"] == 256
            assert level["matrix_width"] == 2**level_index
            assert level["matrix_height"] == 2**level_index
            assert level["top_left_corner"] == (-20037508.3427892, 20037508.3427892)
        assert levels[0]["scale_denominator"] == 559082264.028717
        assert levels[1]["scale_denominator"] == 559082264.028717 / 2
        assert levels[22]["scale_denominator"] == 559082264.028717 / (2**22)


# ---------------------------------------------------------------------------
# layer_records: eligibility
# ---------------------------------------------------------------------------


def test_only_tilesets_with_a_published_style_become_layers() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/no-style": _tileset(collection_id="no-style", styles=[]),
        },
        styles={"trimet/roads/default": _style(is_default=True, result="ok")},
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = [r["identifier"] for r in records]
    assert identifiers == ["trimet/roads"]


def test_a_rejected_style_is_not_a_style_element() -> None:
    # styles.py only ever adds a style id to a tileset's own ``styles`` list
    # when that style published successfully, but a hand-built fixture can
    # still name a rejected style key: the catalog's full ``styles`` map is
    # also consulted when building each <Style>, so a stale/rejected entry
    # must not surface here either.
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=["default", "broken"])},
        styles={
            "trimet/roads/default": _style(is_default=True, result="ok"),
            "trimet/roads/broken": _style(
                title="Broken", is_default=False, result="rejected", tileset_ids=[]
            ),
        },
    )
    records = wmts.layer_records(full, "trimet")
    assert len(records) == 1
    style_ids = [s["id"] for s in records[0]["styles"]]
    assert style_ids == ["default"]


def test_a_raster_pmtiles_tileset_gets_a_default_style_pointing_at_vector() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="png"),
            )
        },
        styles={},
    )
    records = wmts.layer_records(full, "trimet")
    assert len(records) == 1
    record = records[0]
    assert [s["id"] for s in record["styles"]] == ["default"]
    assert record["styles"][0]["is_default"] is True
    assert record["styles"][0]["format"] == "image/png"
    url = record["resource_urls"]["default"]
    assert url.startswith("https://tiles.portolan-sdi.org/vector/trimet/imagery/")
    assert "{TileMatrix}" in url and "{TileCol}" in url and "{TileRow}" in url
    # column before row.
    assert url.index("{TileCol}") < url.index("{TileRow}")


def test_raster_tileset_format_matches_real_tile_type() -> None:
    # fix round 1, I1: a raster PMTiles tileset's declared Format/
    # ResourceURL@format must match its own tile type, not be hard-coded
    # to image/png -- webp here, never rasterized, so the mismatch would
    # be a lie about what the URL actually serves.
    full = _minimal_full(
        tilesets={
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="webp"),
            )
        },
        styles={},
    )
    records = wmts.layer_records(full, "trimet")
    assert len(records) == 1
    record = records[0]
    assert record["styles"][0]["format"] == "image/webp"

    xml_text = wmts.capabilities_xml(records, title="TriMet", truncated_total=None)
    root = ET.fromstring(xml_text)
    layer_el = root.find(f".//{{{NS['wmts']}}}Layer")
    assert layer_el is not None

    format_el = layer_el.find(f"{{{NS['wmts']}}}Format")
    assert format_el is not None
    assert format_el.text == "image/webp"

    resource_el = layer_el.find(f"{{{NS['wmts']}}}ResourceURL")
    assert resource_el is not None
    assert resource_el.get("format") == "image/webp"
    assert resource_el.get("template", "").endswith(".webp")


def test_an_unknown_raster_tile_type_skips_only_that_layer() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/imagery": _tileset(
                collection_id="imagery",
                kind="raster",
                styles=[],
                header=_header(tile_type="bogus"),
            ),
        },
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = [r["identifier"] for r in records]
    assert identifiers == ["trimet/roads"]
    reasons = wmts.excluded_reasons(full, "trimet")
    assert any("imagery" in reason for reason in reasons)


def test_styles_are_ordered_default_first_then_by_id() -> None:
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=["zzz", "aaa", "default"])},
        styles={
            "trimet/roads/zzz": _style(title="Z", is_default=False, result="ok"),
            "trimet/roads/aaa": _style(title="A", is_default=False, result="ok"),
            "trimet/roads/default": _style(title="D", is_default=True, result="ok"),
        },
    )
    records = wmts.layer_records(full, "trimet")
    style_ids = [s["id"] for s in records[0]["styles"]]
    assert style_ids == ["default", "aaa", "zzz"]


def test_resource_url_template_is_absolute_and_column_before_row() -> None:
    full = _minimal_full()
    records = wmts.layer_records(full, "trimet")
    record = records[0]
    url = record["resource_urls"]["default"]
    assert url == (
        "https://tiles.portolan-sdi.org/rendered/trimet/roads/default/"
        "{TileMatrix}/{TileCol}/{TileRow}.png"
    )
    assert url.index("{TileCol}") < url.index("{TileRow}")


def test_a_catalog_named_basemaps_is_excluded_with_a_warning() -> None:
    full = _minimal_full(
        catalogs={
            "basemaps": {
                "title": "Basemaps",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/basemaps.json",
                "stac_valid": True,
                "tileset_count": 1,
                "warnings": [],
            }
        },
        tilesets={"basemaps/roads": _tileset(catalog="basemaps", styles=["default"])},
        styles={"basemaps/roads/default": _style(tileset_ids=["basemaps/roads"])},
    )
    records = wmts.layer_records(full, "basemaps")
    assert records == []
    reasons = wmts.excluded_reasons(full, "basemaps")
    assert any("basemaps" in reason for reason in reasons)

    documents = wmts.documents_for(full)
    assert "wmts/basemaps/roads/1.0.0/WMTSCapabilities.xml" not in documents
    assert not any(key.startswith("wmts/basemaps/roads") for key in documents)


def test_a_tileset_with_no_header_bounds_is_skipped_with_a_warning() -> None:
    bad_header = _header()
    del bad_header["bounds"]
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/no-bounds": _tileset(collection_id="no-bounds", header=bad_header),
        },
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = [r["identifier"] for r in records]
    assert "trimet/no-bounds" not in identifiers
    assert "trimet/roads" in identifiers
    reasons = wmts.excluded_reasons(full, "trimet")
    assert any("no-bounds" in reason and "bounds" in reason for reason in reasons)


def test_an_unparseable_tileset_record_skips_only_that_layer() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(styles=["default"]),
            "trimet/broken": "not even a dict",
        },
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = [r["identifier"] for r in records]
    assert identifiers == ["trimet/roads"]


# I2 (final review): the reviewer's "contains a segment equal to tiles/
# tileMatrixSets" exclusion (contracts.md §5:363-365) is a rule about the
# OGC API's own `/ogc/` URL grammar, where `/tiles` is a structural marker
# routeOgc searches the raw path for. WMTS layers never use that grammar
# -- their tile/style URLs are `/vector/{id}/...` and
# `/rendered/{catalog}/{collection path}/...` (`routeVector`/
# `routeRendered`), both parsed by FIXED SEGMENT COUNT from the right, with
# no marker search at all -- so a collection-path segment literally named
# "tiles" or "tileMatrixSets" is not ambiguous there and WMTS deliberately
# excludes NEITHER (checked explicitly here, since ogcapi.is_eligible's
# equivalent check -- fixed by this same review round for only checking
# the first segment, see test_ogcapi.py -- made it worth confirming WMTS
# never had a parallel bug to begin with, first segment or otherwise).
def test_a_tiles_or_tileMatrixSets_collection_segment_is_not_excluded_from_wmts() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/tiles": _tileset(collection_id="tiles", styles=["default"]),
            "trimet/a/tiles": _tileset(collection_id="a/tiles", styles=["default"]),
            "trimet/tileMatrixSets": _tileset(collection_id="tileMatrixSets", styles=["default"]),
        },
        styles={
            "trimet/tiles/default": _style(tileset_ids=["trimet/tiles"]),
            "trimet/a/tiles/default": _style(tileset_ids=["trimet/a/tiles"]),
            "trimet/tileMatrixSets/default": _style(tileset_ids=["trimet/tileMatrixSets"]),
        },
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = {r["identifier"] for r in records}
    assert identifiers == {"trimet/tiles", "trimet/a/tiles", "trimet/tileMatrixSets"}
    reasons = wmts.excluded_reasons(full, "trimet")
    assert not any("reserved" in reason for reason in reasons)


# ---------------------------------------------------------------------------
# raster records (contracts.md §15/§18, task-16 brief)
# ---------------------------------------------------------------------------


def test_a_raster_with_two_presets_becomes_one_layer_with_two_styles() -> None:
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
    records = wmts.layer_records(full, "trimet")
    assert len(records) == 1
    record = records[0]
    assert record["identifier"] == "trimet/imagery"
    style_ids = [s["id"] for s in record["styles"]]
    assert style_ids == ["classes", "natural"]
    for style in record["styles"]:
        assert style["format"] == "image/png"


def test_a_temporal_raster_layer_advertises_a_time_dimension() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={"natural": {}}, steps=["2025.Q3", "2025.Q4"], default_step="2025.Q4"
            )
        },
    )
    record = wmts.layer_records(full, "trimet")[0]
    assert record["dimensions"] == [
        {"identifier": "TIME", "default": "2025.Q4", "values": ["2025.Q3", "2025.Q4"]}
    ]


def test_a_temporal_raster_resource_url_carries_the_time_placeholder() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={"natural": {}}, steps=["2025.Q3", "2025.Q4"], default_step="2025.Q4"
            )
        },
    )
    record = wmts.layer_records(full, "trimet")[0]
    assert record["resource_urls"]["natural"] == (
        "https://tiles.portolan-sdi.org/raster/trimet/imagery/natural/{TIME}/"
        "{TileMatrix}/{TileCol}/{TileRow}.png"
    )


def _layer_record_with_dimension() -> dict[str, Any]:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                presets={"natural": {}}, steps=["2025.Q3", "2025.Q4"], default_step="2025.Q4"
            )
        },
    )
    return wmts.layer_records(full, "trimet")[0]


def test_the_dimension_element_sits_after_format_and_before_tilematrixsetlink() -> None:
    xml = wmts.capabilities_xml([_layer_record_with_dimension()], title="t", truncated_total=None)
    layer = ET.fromstring(xml).find(".//{*}Layer")
    assert layer is not None
    tags = [child.tag.rsplit("}", 1)[-1] for child in layer]
    assert tags.index("Dimension") > tags.index("Format")
    assert tags.index("Dimension") < tags.index("TileMatrixSetLink")


def test_the_dimension_element_has_identifier_default_and_values() -> None:
    xml = wmts.capabilities_xml([_layer_record_with_dimension()], title="t", truncated_total=None)
    dimension = ET.fromstring(xml).find(".//{*}Layer/{*}Dimension")
    assert dimension is not None
    assert dimension.find("{*}Identifier").text == "TIME"
    assert dimension.find("{http://www.opengis.net/wmts/1.0}Default").text == "2025.Q4"
    values = [
        el.text for el in dimension.findall("{http://www.opengis.net/wmts/1.0}Value")
    ]
    assert values == ["2025.Q3", "2025.Q4"]


def test_a_non_temporal_raster_layer_has_no_dimension_element() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster(presets={"natural": {}})},
    )
    record = wmts.layer_records(full, "trimet")[0]
    assert "dimensions" not in record
    xml = wmts.capabilities_xml([record], title="t", truncated_total=None)
    assert "Dimension" not in xml


def test_raster_resource_url_is_absolute_and_column_before_row() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster(presets={"natural": {"bidx": [1, 2, 3]}})},
    )
    records = wmts.layer_records(full, "trimet")
    url = records[0]["resource_urls"]["natural"]
    assert url == (
        "https://tiles.portolan-sdi.org/raster/trimet/imagery/natural/"
        "{TileMatrix}/{TileCol}/{TileRow}.png"
    )
    assert url.index("{TileCol}") < url.index("{TileRow}")


def test_raster_layer_limits_come_from_the_record_not_an_archive_header() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/imagery": _raster(
                bounds=[-10.0, 35.0, 30.0, 60.0],
                minzoom=0,
                maxzoom=6,
                presets={"natural": {"bidx": [1, 2, 3]}},
            )
        },
    )
    records = wmts.layer_records(full, "trimet")
    record = records[0]
    expected = wmts.layer_limits({"bounds": [-10.0, 35.0, 30.0, 60.0], "minzoom": 0, "maxzoom": 6})
    assert record["limits"] == expected
    assert record["bbox"] == [-10.0, 35.0, 30.0, 60.0]


def test_a_zarr_store_with_no_pyramid_advertises_only_z14_and_deeper() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/predictions": _raster(
                collection_id="predictions",
                minzoom=14,
                maxzoom=14,
                presets={"default": {}},
            )
        },
    )
    records = wmts.layer_records(full, "trimet")
    record = records[0]
    assert [limit["tile_matrix"] for limit in record["limits"]] == [14]


def test_a_raster_with_no_preset_is_excluded_with_a_reason() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster(presets={})},
    )
    records = wmts.layer_records(full, "trimet")
    assert records == []
    reasons = wmts.excluded_reasons(full, "trimet")
    assert any("imagery" in r and "preset" in r for r in reasons)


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
    records = wmts.layer_records(full, "trimet")
    assert records == []
    reasons = wmts.excluded_reasons(full, "trimet")
    assert len(reasons) == 5
    assert all("reserved" in r for r in reasons)


def test_a_colliding_raster_id_is_excluded_from_both_document_families() -> None:
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=["default"])},
        styles={"trimet/roads/default": _style(is_default=True, result="ok")},
        rasters={"trimet/roads": _raster(collection_id="roads")},
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = [r["identifier"] for r in records]
    assert identifiers == ["trimet/roads"]
    assert len(records) == 1
    reasons = wmts.excluded_reasons(full, "trimet")
    assert any("collide" in r for r in reasons)


def test_a_raster_in_the_basemaps_catalog_is_excluded_but_still_manifest() -> None:
    # task-16 review round 1, I1 (RULED): a 5th raster-exclusion reason,
    # mirroring the vector precedent -- wmts/basemaps/... is reserved for
    # the service's OWN basemaps document, so a raster record filed under
    # a catalog literally named "basemaps" gets no WMTS layer either, even
    # though it still serves tiles normally (contracts.md §2: "basemaps"
    # is NOT reserved under /raster/) and still appears in
    # manifest/raster.json (a different document, built from
    # ``renderable_rasters``, which has no catalog check at all).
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
    records = wmts.layer_records(full, "basemaps")
    assert records == []

    documents_out = wmts.documents_for(full)
    assert not any(key.startswith("wmts/basemaps/imagery") for key in documents_out)
    # the reserved "wmts/basemaps/1.0.0/..." document itself is still the
    # service's OWN basemaps document (empty here, since no basemap SET is
    # configured), never the raster record's.
    basemaps_key = "wmts/basemaps/1.0.0/WMTSCapabilities.xml"
    if basemaps_key in documents_out:
        root = ET.fromstring(documents_out[basemaps_key])
        assert root.findall(f".//{{{NS['wmts']}}}Layer") == []

    manifest = documents.build_raster_manifest(full, "2026-12-07T00:00:00+00:00")
    assert "basemaps/imagery" in manifest["rasters"]


def test_a_raster_with_unavailable_or_retired_status_is_excluded() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={
            "trimet/unavailable": _raster(collection_id="unavailable", status="unavailable"),
            "trimet/retired": _raster(collection_id="retired", status="retired"),
        },
    )
    records = wmts.layer_records(full, "trimet")
    assert records == []


def test_rasters_count_towards_MAX_WMTS_LAYERS_PER_DOCUMENT() -> None:
    rasters: dict[str, Any] = {
        f"many/raster-{n:03d}": _raster(catalog="many", collection_id=f"raster-{n:03d}")
        for n in range(501)
    }
    full = _minimal_full(
        catalogs={
            "many": {
                "title": "Many",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/many.json",
                "stac_valid": True,
                "tileset_count": 0,
                "warnings": [],
            }
        },
        tilesets={},
        styles={},
        rasters=rasters,
    )
    documents = wmts.documents_for(full)
    catalog_key = "wmts/many/1.0.0/WMTSCapabilities.xml"
    assert catalog_key in documents
    assert "truncated" in documents[catalog_key].lower()
    root = ET.fromstring(documents[catalog_key])
    assert len(root.findall(f".//{{{NS['wmts']}}}Layer")) == wmts.MAX_WMTS_LAYERS_PER_DOCUMENT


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
    documents = wmts.documents_for(full)
    key = "wmts/pics/1.0.0/WMTSCapabilities.xml"
    assert key in documents
    root = ET.fromstring(documents[key])
    assert len(root.findall(f".//{{{NS['wmts']}}}Layer")) == 1


def test_an_unparseable_raster_record_skips_only_its_layer() -> None:
    full = _minimal_full(
        tilesets={"trimet/roads": _tileset(styles=["default"])},
        styles={"trimet/roads/default": _style(is_default=True, result="ok")},
        rasters={
            "trimet/imagery": _raster(),
            "trimet/broken": "not even a dict",
        },
    )
    records = wmts.layer_records(full, "trimet")
    identifiers = {r["identifier"] for r in records}
    assert identifiers == {"trimet/roads", "trimet/imagery"}


def test_capabilities_xml_escapes_every_raster_publisher_string() -> None:
    full = _minimal_full(
        tilesets={},
        styles={},
        rasters={"trimet/imagery": _raster(title="<script>alert(1)</script>", description="A & B")},
    )
    records = wmts.layer_records(full, "trimet")
    xml_text = wmts.capabilities_xml(records, title="TriMet", truncated_total=None)
    assert "<script>" not in xml_text
    assert "&lt;script&gt;" in xml_text
    assert "A &amp; B" in xml_text


def test_documents_for_is_deterministic_with_rasters() -> None:
    full = _minimal_full(
        rasters={"trimet/imagery": _raster()},
    )
    first = wmts.documents_for(full)
    second = wmts.documents_for(full)
    assert first == second
    assert list(first.items()) == list(second.items())


def test_golden_raster_document_matches_the_fixture() -> None:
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
    documents = wmts.documents_for(full)
    key = "wmts/trimet/1.0.0/WMTSCapabilities.xml"
    assert key in documents
    expected = (FIXTURES_DIR / "raster-capabilities.xml").read_text(encoding="utf-8")
    assert documents[key] == expected


# ---------------------------------------------------------------------------
# capabilities_xml
# ---------------------------------------------------------------------------


def test_capabilities_xml_escapes_every_publisher_string() -> None:
    full = _minimal_full(
        tilesets={
            "trimet/roads": _tileset(
                title="<script>alert(1)</script>",
                description="A & B",
                styles=["default", "muted"],
            )
        },
    )
    records = wmts.layer_records(full, "trimet")
    xml_text = wmts.capabilities_xml(records, title="TriMet", truncated_total=None)

    assert "<script>" not in xml_text
    assert "&lt;script&gt;" in xml_text
    assert "A &amp; B" in xml_text

    # and it still parses back to the original (unescaped) text.
    root = ET.fromstring(xml_text)
    title_el = root.find(f".//{{{NS['wmts']}}}Layer/{{{NS['ows']}}}Title")
    assert title_el is not None
    assert title_el.text == "<script>alert(1)</script>"


def test_layer_element_order_matches_ows_schema() -> None:
    # fix round 1, C1: OWS Common 1.1's DatasetDescriptionSummaryBaseType
    # (which WMTS's LayerType extends) requires WGS84BoundingBox before
    # Identifier -- confirmed against the live schema
    # (schemas.opengis.net/ows/1.1.0/owsContents.xsd). A schema-validating
    # client can reject a document that gets this backwards, even though
    # bare xml.etree.ElementTree (and a count-only test) never notices.
    full = _minimal_full()
    records = wmts.layer_records(full, "trimet")
    xml_text = wmts.capabilities_xml(records, title="TriMet", truncated_total=None)
    root = ET.fromstring(xml_text)
    layer_el = root.find(f".//{{{NS['wmts']}}}Layer")
    assert layer_el is not None
    tags = [child.tag for child in layer_el]

    def wmts_tag(tag: str) -> str:
        return f"{{{NS['wmts']}}}{tag}"

    def ows_tag(tag: str) -> str:
        return f"{{{NS['ows']}}}{tag}"

    assert tags[0] == ows_tag("Title")
    assert tags[1] == ows_tag("Abstract")
    assert tags[2] == ows_tag("WGS84BoundingBox")
    assert tags[3] == ows_tag("Identifier")

    style_indices = [i for i, t in enumerate(tags) if t == wmts_tag("Style")]
    format_indices = [i for i, t in enumerate(tags) if t == wmts_tag("Format")]
    link_indices = [i for i, t in enumerate(tags) if t == wmts_tag("TileMatrixSetLink")]
    resource_indices = [i for i, t in enumerate(tags) if t == wmts_tag("ResourceURL")]
    assert style_indices and format_indices and link_indices and resource_indices
    # every Style, then every Format, then every TileMatrixSetLink, then
    # every ResourceURL -- contiguous blocks, in that order, no interleaving.
    assert max(style_indices) < min(format_indices)
    assert max(format_indices) < min(link_indices)
    assert max(link_indices) < min(resource_indices)


def test_capabilities_xml_parses_and_has_the_expected_element_counts() -> None:
    full = _minimal_full()
    records = wmts.layer_records(full, "trimet")
    xml_text = wmts.capabilities_xml(records, title="TriMet", truncated_total=None)
    root = ET.fromstring(xml_text)

    layers = root.findall(f".//{{{NS['wmts']}}}Layer")
    assert len(layers) == len(records) == 1

    # direct children of <Contents> only -- a <TileMatrixSetLink> also
    # contains a <TileMatrixSet> element of its own (the reference by name),
    # which ``.//`` would otherwise also match.
    contents_el = root.find(f"{{{NS['wmts']}}}Contents")
    assert contents_el is not None
    matrix_sets = contents_el.findall(f"{{{NS['wmts']}}}TileMatrixSet")
    assert len(matrix_sets) == 2
    matrix_set_ids = {el.find(f"{{{NS['ows']}}}Identifier").text for el in matrix_sets}
    assert matrix_set_ids == set(wmts.MATRIX_SET_IDS)

    for matrix_set_el in matrix_sets:
        tile_matrices = matrix_set_el.findall(f"{{{NS['wmts']}}}TileMatrix")
        assert len(tile_matrices) == 23

    styles = layers[0].findall(f"{{{NS['wmts']}}}Style")
    assert len(styles) == 2

    links = layers[0].findall(f"{{{NS['wmts']}}}TileMatrixSetLink")
    assert len(links) == 2


def test_over_500_layers_shards_by_first_segment_and_truncates_the_catalog_document() -> None:
    tilesets: dict[str, Any] = {}
    styles: dict[str, Any] = {}
    for segment in ("alpha", "bravo"):
        for n in range(300):
            tileset_id = f"many/{segment}/layer-{n:03d}"
            tilesets[tileset_id] = _tileset(
                catalog="many", collection_id=f"{segment}/layer-{n:03d}", styles=["default"]
            )
            styles[f"many/{segment}/layer-{n:03d}/default"] = _style(tileset_ids=[tileset_id])
    full = _minimal_full(
        catalogs={
            "many": {
                "title": "Many",
                "source": "registry",
                "catalog_url": "https://registry.example.com/catalogs/many.json",
                "stac_valid": True,
                "tileset_count": len(tilesets),
                "warnings": [],
            }
        },
        tilesets=tilesets,
        styles=styles,
    )

    documents = wmts.documents_for(full)

    alpha_key = "wmts/many/alpha/1.0.0/WMTSCapabilities.xml"
    bravo_key = "wmts/many/bravo/1.0.0/WMTSCapabilities.xml"
    catalog_key = "wmts/many/1.0.0/WMTSCapabilities.xml"
    assert alpha_key in documents
    assert bravo_key in documents

    alpha_root = ET.fromstring(documents[alpha_key])
    assert len(alpha_root.findall(f".//{{{NS['wmts']}}}Layer")) == 300

    assert catalog_key in documents
    catalog_text = documents[catalog_key]
    assert "truncated" in catalog_text.lower()
    catalog_root = ET.fromstring(catalog_text)
    catalog_layers = catalog_root.findall(f".//{{{NS['wmts']}}}Layer")
    assert len(catalog_layers) == wmts.MAX_WMTS_LAYERS_PER_DOCUMENT


# ---------------------------------------------------------------------------
# documents_for / determinism / golden fixture
# ---------------------------------------------------------------------------


def test_documents_for_is_deterministic() -> None:
    full = _minimal_full()
    first = wmts.documents_for(full)
    second = wmts.documents_for(full)
    assert first == second
    assert list(first.items()) == list(second.items())


def test_golden_document_matches_the_fixture() -> None:
    full = _minimal_full()
    documents = wmts.documents_for(full)
    key = "wmts/trimet/1.0.0/WMTSCapabilities.xml"
    assert key in documents
    expected = (FIXTURES_DIR / "trimet-capabilities.xml").read_text(encoding="utf-8")
    assert documents[key] == expected


def test_basemap_layer_records_and_document() -> None:
    full = _minimal_full(
        basemaps={
            "protomaps-light": {
                "build": "2026-11-20",
                "read_url": "https://basemap.example.org/build.pmtiles",
                "version": "0123456789ab",
                "header": _header(minzoom=0, maxzoom=14, bounds=[-180.0, -85.0, 180.0, 85.0]),
                "vector_layers": [],
                "attribution": "Basemap data & friends",
                "license": "ODbL",
                "styles": ["protomaps-light"],
                "previous_build": None,
                "previous_read_url": None,
                "previous_version": None,
                "previous_header": None,
                "previous_last_probed": None,
                "previous_last_ok": None,
            }
        }
    )
    records = wmts.basemap_layer_records(full)
    assert [r["identifier"] for r in records] == ["protomaps-light"]
    documents = wmts.documents_for(full)
    assert "wmts/basemaps/1.0.0/WMTSCapabilities.xml" in documents
    root = ET.fromstring(documents["wmts/basemaps/1.0.0/WMTSCapabilities.xml"])
    assert len(root.findall(f".//{{{NS['wmts']}}}Layer")) == 1


def test_rendered_template_shape() -> None:
    url = wmts.rendered_template("trimet", "roads", "default")
    assert url == (
        "https://tiles.portolan-sdi.org/rendered/trimet/roads/default/"
        "{TileMatrix}/{TileCol}/{TileRow}.png"
    )
    basemap_url = wmts.rendered_template("basemaps", "", "protomaps-light")
    assert basemap_url == (
        "https://tiles.portolan-sdi.org/rendered/basemaps/protomaps-light/"
        "{TileMatrix}/{TileCol}/{TileRow}.png"
    )


# ---------------------------------------------------------------------------
# tiered truncation of a catalog-level document (#50)
# ---------------------------------------------------------------------------


def _many_catalogs() -> dict[str, Any]:
    return {
        "many": {
            "title": "Many",
            "source": "registry",
            "catalog_url": "https://registry.example.com/catalogs/many.json",
            "stac_valid": True,
            "tileset_count": 0,
            "warnings": [],
        }
    }


def _crowded_full(mosaics: int, explicit: int) -> dict[str, Any]:
    """A catalog whose auto-detected mosaics all sort BEFORE its
    explicitly-published rasters by tileset ID, which is the shape that
    broke ``global-data`` live: ``aaa-...`` stands in for the 369
    ``.../mosaic/...`` identifiers that took the document's slots, and
    ``zzz-...`` for ``global-data/ftw-raster-2024`` which they pushed
    out."""
    rasters: dict[str, Any] = {
        f"many/aaa-mosaic-{n:04d}": _raster(
            catalog="many", collection_id=f"aaa-mosaic-{n:04d}", kind="cog-mosaic"
        )
        for n in range(mosaics)
    }
    rasters.update(
        {
            f"many/zzz-explicit-{n:04d}": _raster(
                catalog="many", collection_id=f"zzz-explicit-{n:04d}", kind="cog"
            )
            for n in range(explicit)
        }
    )
    return _minimal_full(catalogs=_many_catalogs(), tilesets={}, styles={}, rasters=rasters)


def _catalog_identifiers(documents: dict[str, str]) -> list[str]:
    root = ET.fromstring(documents["wmts/many/1.0.0/WMTSCapabilities.xml"])
    return [
        layer.find(f"{{{NS['ows']}}}Identifier").text
        for layer in root.findall(f".//{{{NS['wmts']}}}Layer")
    ]


def test_an_auto_detected_mosaic_never_displaces_an_explicit_raster() -> None:
    """#50, the WMTS half. Auto-detection (#36 G2a) proposed 369
    ``.../mosaic/...`` layers for ``global-data``; they sort early by
    tileset ID, so purely alphabetical truncation gave them 369 of the
    catalog document's 500 slots and pushed
    ``global-data/ftw-raster-2024`` -- an explicitly-published COG, and
    what phase3-check assertion 3 reads -- out of the live document
    entirely (verified 2026-12-14)."""
    full = _crowded_full(mosaics=400, explicit=200)
    identifiers = _catalog_identifiers(wmts.documents_for(full))

    assert len(identifiers) == wmts.MAX_WMTS_LAYERS_PER_DOCUMENT
    # Every explicit raster is in, even though all 400 mosaics sort first.
    assert sum(1 for i in identifiers if "zzz-explicit" in i) == 200
    assert sum(1 for i in identifiers if "aaa-mosaic" in i) == 300


def test_a_truncated_catalog_document_still_lists_layers_in_identifier_order() -> None:
    """The tier decides MEMBERSHIP only. Layer ORDER is unchanged from
    what contracts.md §15 has always described, so no published document's
    layer sequence moves as a result of this fix."""
    identifiers = _catalog_identifiers(wmts.documents_for(_crowded_full(400, 200)))
    assert identifiers == sorted(identifiers)


def test_tiering_does_not_change_a_catalog_that_fits() -> None:
    """A catalog at or under the limit never chooses between layers, so
    its document is byte-identical to what it was before #50."""
    full = _crowded_full(mosaics=10, explicit=10)
    identifiers = _catalog_identifiers(wmts.documents_for(full))
    assert len(identifiers) == 20
    assert identifiers == sorted(identifiers)


def test_tilesets_outrank_rasters_in_a_truncated_document() -> None:
    """A PMTiles tileset is always something an admin published, so it
    takes a slot ahead of any raster record."""
    full = _crowded_full(mosaics=600, explicit=0)
    tilesets = dict(full["tilesets"])
    styles = dict(full["styles"])
    tileset_id = "many/zzz-vector"
    tilesets[tileset_id] = _tileset(catalog="many", collection_id="zzz-vector", styles=["default"])
    styles["many/zzz-vector/default"] = _style(tileset_ids=[tileset_id])
    full = {**full, "tilesets": tilesets, "styles": styles}

    identifiers = _catalog_identifiers(wmts.documents_for(full))
    assert tileset_id in identifiers


def test_a_mosaic_left_out_of_the_catalog_document_is_still_in_its_segment_document():
    """contracts.md §15 shards a catalog over the limit "in addition to,
    never instead of" the catalog-level document, and the per-segment
    documents are not truncated -- so the tier costs an overview entry,
    never an advertisement. Verified live: the layer missing from
    ``wmts/global-data/1.0.0/...`` was present in
    ``wmts/global-data/ftw-raster-2024/1.0.0/...``."""
    documents = wmts.documents_for(_crowded_full(mosaics=600, explicit=0))
    catalog_identifiers = set(_catalog_identifiers(documents))
    omitted = "many/aaa-mosaic-0599"
    assert omitted not in catalog_identifiers
    shard_key = "wmts/many/aaa-mosaic-0599/1.0.0/WMTSCapabilities.xml"
    assert shard_key in documents
    assert omitted in documents[shard_key]


def test_documents_for_catalog_names_what_the_truncation_left_out() -> None:
    """#50 asks a cap to say what it dropped, the same rule the mosaic
    item budget follows -- and to say the layer is still reachable, so an
    operator does not go hunting a tile endpoint that works."""
    _out, _dropped, notes = wmts.documents_for_catalog(_crowded_full(400, 200), "many")

    assert len(notes) == 1
    note = notes[0]
    assert "wmts/many/1.0.0/WMTSCapabilities.xml is truncated to 500 of 600 layers" in note
    assert "per-segment documents" in note
    # The layers it names are the ones actually left out: the LAST mosaics
    # by identifier, never an explicit raster.
    assert "many/aaa-mosaic-0300" in note
    assert "zzz-explicit" not in note
    # Bounded, with the remainder counted rather than listed.
    assert f"and {100 - wmts.MAX_NAMED_TRUNCATED_LAYERS} more" in note


def test_documents_for_catalog_has_no_note_when_nothing_is_truncated() -> None:
    _out, _dropped, notes = wmts.documents_for_catalog(_crowded_full(10, 10), "many")
    assert notes == []


def test_layer_tier_classifies_each_kind_of_layer() -> None:
    full = _crowded_full(mosaics=1, explicit=1)
    assert wmts.layer_tier(full, "many/aaa-mosaic-0000") == wmts.LAYER_TIER_AUTO_MOSAIC
    assert wmts.layer_tier(full, "many/zzz-explicit-0000") == wmts.LAYER_TIER_EXPLICIT_RASTER
    # Not a raster record at all, so it came from full["tilesets"].
    assert wmts.layer_tier(full, "many/some-vector-tileset") == wmts.LAYER_TIER_TILESET


# One admin-published tier must not shut the other out (2026-12-18)


def _tiered_case(
    tilesets: int, explicit: int, mosaics: int
) -> tuple[dict[str, object], list[dict[str, str]]]:
    """``(full, records)`` for a catalog of the given shape.

    Tileset identifiers sort before the rasters' so that a plain
    tier-order walk would hand every slot to the tilesets, which is the
    shape the live catalog had.
    """
    full: dict[str, object] = {"rasters": {}}
    rasters = full["rasters"]
    assert isinstance(rasters, dict)
    records: list[dict[str, str]] = []
    for i in range(tilesets):
        records.append({"identifier": f"many/aaa-tileset-{i:04d}"})
    for i in range(explicit):
        rid = f"many/zzz-explicit-{i:04d}"
        rasters[rid] = {"kind": "cog"}
        records.append({"identifier": rid})
    for i in range(mosaics):
        rid = f"many/aab-mosaic-{i:04d}"
        rasters[rid] = {"kind": "cog-mosaic"}
        records.append({"identifier": rid})
    return full, records


def _kept_counts(full: dict[str, object], records: list[dict[str, str]]) -> dict[str, int]:
    kept, _omitted = wmts.admitted_catalog_layers(full, records)
    ids = [record["identifier"] for record in kept]
    return {
        "total": len(ids),
        "tilesets": len([i for i in ids if "tileset" in i]),
        "explicit": len([i for i in ids if "explicit" in i]),
        "mosaics": len([i for i in ids if "mosaic" in i]),
    }


def test_tilesets_alone_over_the_cap_do_not_shut_out_every_explicit_raster() -> None:
    """The live regression: ``global-data`` reached 611 tilesets, so tier 0
    filled all 500 slots and not one of its 101 explicitly-published
    rasters reached the catalog-level document.

    phase3-check reads exactly this -- it asserts
    ``global-data/ftw-raster-2024`` is advertised there -- and it had been
    failing on every main run since the catalog grew past the cap.
    """
    full, records = _tiered_case(tilesets=611, explicit=101, mosaics=448)
    counts = _kept_counts(full, records)
    assert counts == {"total": 500, "tilesets": 399, "explicit": 101, "mosaics": 0}


def test_an_oversized_raster_tier_cannot_starve_the_tilesets_either() -> None:
    """The reservation is capped at half the document, so the guarantee
    cannot simply invert."""
    full, records = _tiered_case(tilesets=400, explicit=400, mosaics=0)
    counts = _kept_counts(full, records)
    assert counts == {"total": 500, "tilesets": 250, "explicit": 250, "mosaics": 0}


def test_a_tier_with_no_rival_still_uses_the_whole_budget() -> None:
    """Reserving for a tier that has no layers must not waste slots."""
    full, records = _tiered_case(tilesets=900, explicit=0, mosaics=100)
    assert _kept_counts(full, records)["tilesets"] == wmts.MAX_WMTS_LAYERS_PER_DOCUMENT

    full, records = _tiered_case(tilesets=0, explicit=900, mosaics=100)
    assert _kept_counts(full, records)["explicit"] == wmts.MAX_WMTS_LAYERS_PER_DOCUMENT


def test_auto_mosaics_still_come_last_and_reserve_nothing() -> None:
    """#50's rule is unchanged: a bulk third-party proposal never displaces
    a layer an admin published."""
    full, records = _tiered_case(tilesets=450, explicit=100, mosaics=400)
    counts = _kept_counts(full, records)
    assert counts["mosaics"] == 0
    assert counts["tilesets"] == 400
    assert counts["explicit"] == 100


def test_everything_is_kept_when_the_catalog_fits() -> None:
    full, records = _tiered_case(tilesets=300, explicit=50, mosaics=0)
    kept, omitted = wmts.admitted_catalog_layers(full, records)
    assert len(kept) == 350
    assert omitted == []


def test_a_duplicated_identifier_is_still_reported_as_omitted() -> None:
    """`omitted` is collected as the loop goes, not by subtracting kept
    identifiers from the input.

    Two records can carry the same identifier (a tileset ID colliding with
    a raster ID). Derived as a set difference, the omitted copy looks kept,
    `omitted` comes back empty, and `_add_catalog_documents` then emits NO
    truncation warning at all while the XML still says the document was
    truncated.
    """
    full: dict[str, object] = {"rasters": {}}
    records: list[dict[str, str]] = [{"identifier": f"many/{i:04d}"} for i in range(499)]
    records += [{"identifier": "many/zzzz"}, {"identifier": "many/zzzz"}]
    kept, omitted = wmts.admitted_catalog_layers(full, records)

    assert len(kept) == wmts.MAX_WMTS_LAYERS_PER_DOCUMENT
    assert omitted == ["many/zzzz"]
    assert len(kept) + len(omitted) == len(records)


def test_a_future_tier_cannot_starve_the_tilesets(monkeypatch) -> None:
    """The reserve is an allow-list with a share derived from its length.

    Written as "every tier except the mosaics" with a hardcoded half, a
    fourth tier would take 250 and leave LAYER_TIER_TILESET with nothing,
    which is the bug the reserve exists to prevent, one tier later and
    just as silent.
    """

    def tier_of(_full: object, identifier: str) -> int:
        if "aa" in identifier:
            return wmts.LAYER_TIER_TILESET
        return wmts.LAYER_TIER_EXPLICIT_RASTER if "bb" in identifier else 3

    monkeypatch.setattr(wmts, "layer_tier", tier_of)
    records = [{"identifier": f"x/{p}{i:04d}"} for p in ("aa", "bb", "cc") for i in range(300)]
    kept, _omitted = wmts.admitted_catalog_layers({"rasters": {}}, records)

    identifiers = {record["identifier"] for record in kept}
    assert len([i for i in identifiers if "aa" in i]) == 250
    assert len([i for i in identifiers if "bb" in i]) == 250
    assert len([i for i in identifiers if "cc" in i]) == 0
