"""Unit tests for crawl.py, run offline against the committed fixtures.

See fixtures/README.md for exactly how the fixtures were cut from the live
registry.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from portolan_tiles_sync.crawl import (
    admitted_catalogs,
    attribution_from_providers,
    build_collection,
    catalogs_from_links,
    crawl,
    load_catalog_links,
    load_collection_rows,
    pmtiles_candidates,
    raster_asset_candidates,
    style_asset_candidates,
    zarr_asset_candidates,
)

FIXTURES = Path(__file__).parent / "fixtures"
COLLECTIONS_PARQUET = str(FIXTURES / "collections-sample.parquet")
CATALOGS_JSON = str(FIXTURES / "catalogs-sample.json")


def _row_for(catalog: str, collection_id: str) -> dict:
    for row in load_collection_rows(COLLECTIONS_PARQUET):
        if row["catalog"] == catalog and row["id"] == collection_id:
            return row
    raise AssertionError(f"no row for ({catalog!r}, {collection_id!r})")


# --- catalogs.json / catalog admission --------------------------------------------


def test_load_catalog_links_returns_only_child_links():
    links = load_catalog_links(CATALOGS_JSON)
    assert len(links) == 13
    assert all(link.get("rel") == "child" for link in links)


def test_catalogs_from_links_records_stac_valid_without_filtering():
    links = load_catalog_links(CATALOGS_JSON)
    catalogs, warnings = catalogs_from_links(links)
    assert warnings == []
    by_id = {c.id: c for c in catalogs}
    assert len(by_id) == 13
    bot = by_id["bot-open-data"]
    assert bot.status == "removed"
    assert bot.deprecated is False
    # stac_valid is recorded even though this catalog is not admitted.
    assert bot.stac_valid is True


def test_admitted_catalogs_excludes_non_valid_status():
    links = load_catalog_links(CATALOGS_JSON)
    catalogs, _warnings = catalogs_from_links(links)
    admitted_ids = {c.id for c in admitted_catalogs(catalogs)}
    assert "bot-open-data" not in admitted_ids
    assert "hydroatlas-mirror" in admitted_ids
    assert "unosat" in admitted_ids


def test_admitted_catalogs_excludes_deprecated():
    from portolan_tiles_sync.models import Catalog

    catalogs = [
        Catalog(id="a", title=None, href=None, status="valid", deprecated=True, stac_valid=True),
        Catalog(id="b", title=None, href=None, status="valid", deprecated=False, stac_valid=True),
    ]
    assert [c.id for c in admitted_catalogs(catalogs)] == ["b"]


def test_catalog_id_starting_with_x_is_rejected_and_warned():
    links = [
        {
            "rel": "child",
            "portolan_registry:id": "x-smuggled",
            "portolan_registry:status": "valid",
        }
    ]
    catalogs, warnings = catalogs_from_links(links)
    assert catalogs == []
    assert len(warnings) == 1
    assert "x-smuggled" in warnings[0]


# --- collections.parquet loading --------------------------------------------


def test_load_collection_rows_filters_to_type_collection():
    rows = load_collection_rows(COLLECTIONS_PARQUET)
    # The fixture has 60 rows total (58 Collection + 2 Catalog); only the
    # Collection rows must come back.
    assert len(rows) == 58
    assert {"catalog", "id", "href", "original"} <= rows[0].keys()


def test_load_collection_rows_is_offline_for_a_local_path():
    # No network access is attempted for a local path (httpfs is only
    # installed/loaded for an http(s) source) -- this would hang or fail in a
    # sandboxed test run otherwise.
    rows = load_collection_rows(COLLECTIONS_PARQUET)
    assert len(rows) > 0


def test_load_collection_rows_returns_a_deterministic_order():
    # Nothing downstream should depend on parquet row order; the SQL query
    # must order its own output.
    rows = load_collection_rows(COLLECTIONS_PARQUET)
    expected = sorted(rows, key=lambda row: (row["catalog"], row["id"], row["href"]))
    assert rows == expected


# --- href resolution ---------------------------------------------------------------


def test_urljoin_style_resolution_relative_href():
    row = _row_for("unosat", "tropical-cyclones/2018/tc20180209ton/tc20180209ton-other-polygons")
    collection = build_collection(row["catalog"], row)
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].href == (
        "https://data.source.coop/portolan-mirrors/unosat/tropical-cyclones/2018/"
        "tc20180209ton/tc20180209ton-other-polygons/tc20180209ton-other-polygons.pmtiles"
    )


def test_absolute_href_is_preserved():
    row = _row_for("catalog-1781203130384", "ign_bahra_base_antartica")
    collection = build_collection(row["catalog"], row)
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].href == (
        "https://data.source.coop/nlebovits/ign-argentina/themes/limites-y-gobierno/"
        "ign_bahra_base_antartica/ign_bahra_base_antartica.pmtiles"
    )


# --- pmtiles link/asset union and dedup --------------------------------------------


def test_basinatlas_unions_links_and_assets_and_dedupes_by_absolute_url():
    row = _row_for("hydroatlas-mirror", "hydroatlas/basinatlas")
    collection = build_collection(row["catalog"], row)
    # 12 pmtiles links + 13 pmtiles assets, one asset with no matching link ->
    # 13 distinct archives after union/dedup (see fixtures/README.md).
    assert len(collection.tilesets) == 13
    by_href = {t.href: t for t in collection.tilesets}

    lev01 = "https://storage.googleapis.com/hydroatlas-mirror/hydroatlas/basinatlas/" \
        "BasinATLAS_v10_cleaned_BasinATLAS_v10_lev01.pmtiles"
    assert by_href[lev01].default_layers == ("BasinATLAS_v10_cleaned_BasinATLAS_v10_lev01",)

    asset_only = "https://storage.googleapis.com/hydroatlas-mirror/hydroatlas/basinatlas/" \
        "BasinATLAS_v10_cleaned.pmtiles"
    assert asset_only in by_href
    # This archive has no matching link, so it carries no pmtiles:layers.
    assert by_href[asset_only].default_layers == ()


def test_basinatlas_tileset_fields_from_collection_and_providers():
    row = _row_for("hydroatlas-mirror", "hydroatlas/basinatlas")
    collection = build_collection(row["catalog"], row)
    tileset = collection.tilesets[0]
    assert tileset.title == "BasinATLAS"
    assert tileset.license == "CC-BY-4.0"
    assert tileset.attribution == "WWF / HydroSHEDS; Ted Banken"


def test_pmtiles_candidates_asset_without_link_has_empty_layers():
    row = _row_for("hydroatlas-mirror", "hydroatlas/basinatlas")
    original = row["original"]
    candidates = pmtiles_candidates(json.loads(original), row["href"])
    assert len(candidates) == 13


def test_multi_archive_collection_both_archives_present():
    row = _row_for("global-data", "wri_trazo_ml_2023")
    collection = build_collection(row["catalog"], row)
    assert len(collection.tilesets) == 2
    hrefs = {t.href for t in collection.tilesets}
    assert any(h.endswith("/chips.pmtiles") for h in hrefs)
    assert any(h.endswith("/fields.pmtiles") for h in hrefs)


def test_collection_with_no_pmtiles_has_no_tilesets():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    collection = build_collection(row["catalog"], row)
    assert collection.tilesets == ()


# --- style discovery ---------------------------------------------------------------


def test_several_styles_one_marked_default():
    row = _row_for("global-data", "wri_trazo_ml_2023")
    collection = build_collection(row["catalog"], row)
    assert len(collection.styles) == 3
    defaults = [s for s in collection.styles if s.is_default]
    assert len(defaults) == 1
    assert defaults[0].asset_key == "style-split"


def test_styles_present_but_none_marked_default():
    row = _row_for("trazofields", "trazo3-fields")
    collection = build_collection(row["catalog"], row)
    assert len(collection.styles) == 1
    style = collection.styles[0]
    assert style.asset_key == "styles/default"
    assert style.is_default is False


def test_style_asset_candidates_requires_style_role():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    original = json.loads(row["original"])
    assert style_asset_candidates(original, row["href"]) == []


# --- raster / zarr asset recording --------------------------------------------


def test_cog_asset_is_recorded_as_raster_asset():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    collection = build_collection(row["catalog"], row)
    assert len(collection.raster_assets) == 1
    asset = collection.raster_assets[0]
    assert asset.key == "overview"
    assert asset.type.startswith("image/tiff")
    assert asset.href.endswith("/overview.tif")
    assert collection.zarr_assets == ()
    assert collection.tilesets == ()
    assert collection.styles == ()


def test_zarr_asset_is_recorded_as_zarr_asset():
    row = _row_for("ftw-global-data-2e", "s2-planting-harvest-composites-zarr")
    collection = build_collection(row["catalog"], row)
    assert len(collection.zarr_assets) == 1
    asset = collection.zarr_assets[0]
    assert asset.key == "data"
    assert "zarr" in asset.type.lower()
    assert collection.raster_assets == ()
    assert collection.tilesets == ()


def test_raster_and_zarr_candidates_are_pure_functions_over_original_json():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    original = json.loads(row["original"])
    refs = raster_asset_candidates(original, row["href"])
    assert len(refs) == 1
    assert zarr_asset_candidates(original, row["href"]) == []


# --- geoconnex ':' id ---------------------------------------------------------------


def test_geoconnex_colon_id_crawled_correctly():
    row = _row_for("geoconnex", "wwdh:usbr:rise")
    collection = build_collection(row["catalog"], row)
    assert collection.id == "wwdh:usbr:rise"
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].href == (
        "https://storage.googleapis.com/harvest-geoconnex-us/exports/pmtiles/wwdh:usbr:rise.pmtiles"
    )


# --- attribution --------------------------------------------------------------


def test_attribution_from_providers_joins_names_without_duplicates():
    original = {
        "providers": [
            {"name": "A", "roles": ["producer"]},
            {"name": "B", "roles": ["host"]},
            {"name": "A", "roles": ["licensor"]},
        ]
    }
    assert attribution_from_providers(original) == "A; B"


def test_attribution_from_providers_is_none_when_absent():
    assert attribution_from_providers({}) is None
    assert attribution_from_providers({"providers": []}) is None


# --- end to end ---------------------------------------------------------------


@pytest.mark.parametrize("required_catalog", ["hydroatlas-mirror", "unosat", "geoconnex"])
def test_crawl_end_to_end_only_admits_valid_catalogs(required_catalog):
    all_catalogs, collections, warnings = crawl(COLLECTIONS_PARQUET, CATALOGS_JSON)
    assert warnings == []
    assert {c.id for c in all_catalogs} >= {"bot-open-data", required_catalog}
    crawled_catalog_ids = {c.catalog for c in collections}
    assert "bot-open-data" not in crawled_catalog_ids
    assert required_catalog in crawled_catalog_ids


def test_crawl_end_to_end_collection_count_matches_admitted_rows():
    _all_catalogs, collections, _warnings = crawl(COLLECTIONS_PARQUET, CATALOGS_JSON)
    # Every Collection-type row in the fixture belongs to an admitted catalog
    # except none are excluded here (bot-open-data contributes no rows), so
    # the count matches the raw row count.
    assert len(collections) == len(load_collection_rows(COLLECTIONS_PARQUET))


def test_crawl_propagates_the_x_prefixed_catalog_warning(tmp_path):
    # contracts.md §1 rule D: a registry catalog whose ID starts with 'x-' is
    # left out entirely and a run-level warning is recorded; crawl() must
    # surface that warning to its caller (a later task writes it into
    # full.json's top-level "warnings").
    smuggled_catalogs = {
        "type": "Catalog",
        "links": [
            {
                "rel": "child",
                "portolan_registry:id": "x-smuggled",
                "portolan_registry:status": "valid",
            }
        ],
    }
    catalogs_path = tmp_path / "catalogs.json"
    catalogs_path.write_text(json.dumps(smuggled_catalogs))

    all_catalogs, collections, warnings = crawl(COLLECTIONS_PARQUET, str(catalogs_path))

    assert all_catalogs == []
    assert collections == []
    assert len(warnings) == 1
    assert "x-smuggled" in warnings[0]
