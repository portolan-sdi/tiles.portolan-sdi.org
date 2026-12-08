"""Unit tests for crawl.py, run offline against the committed fixtures.

See fixtures/README.md for exactly how the fixtures were cut from the live
registry.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from portolan_tiles_sync import sanitize
from portolan_tiles_sync.crawl import (
    _resolve,
    admitted_catalogs,
    attribution_from_providers,
    build_collection,
    catalogs_from_links,
    crawl,
    fetch_catalogs_document,
    load_catalog_links,
    load_collection_rows,
    metadata_asset_candidates,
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


def _build(catalog: str, row: dict):
    """``build_collection`` now returns ``(collection, warnings)`` (review
    fix round 3, item 1b); every real fixture collection here is
    well-formed, so it must never be dropped."""
    collection, warnings = build_collection(catalog, row)
    assert collection is not None, warnings
    assert warnings == []
    return collection


# --- catalogs.json / catalog admission --------------------------------------------


def test_fetch_catalogs_document_reads_the_live_fixture():
    document = fetch_catalogs_document(CATALOGS_JSON)
    assert document["id"] == json.loads(Path(CATALOGS_JSON).read_text())["id"]


def test_load_catalog_links_returns_only_child_links():
    links = load_catalog_links(fetch_catalogs_document(CATALOGS_JSON))
    assert len(links) == 13
    assert all(link.get("rel") == "child" for link in links)


def test_catalogs_from_links_records_stac_valid_without_filtering():
    links = load_catalog_links(fetch_catalogs_document(CATALOGS_JSON))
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
    links = load_catalog_links(fetch_catalogs_document(CATALOGS_JSON))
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
    """``x-`` is reserved for admin sources (contracts.md §1). Note that
    ``x-smuggled`` matches the registry's entry-schema pattern perfectly
    well, so this is its own rule rather than a consequence of the
    pattern. The amended §1's other refusals, and the requirement that the
    warning never echo a raw ID, are covered in ``test_catalog_ids.py``."""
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
    assert "x-" in warnings[0]
    assert "excluded entirely" in warnings[0]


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
    collection = _build(row["catalog"], row)
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].href == (
        "https://data.source.coop/portolan-mirrors/unosat/tropical-cyclones/2018/"
        "tc20180209ton/tc20180209ton-other-polygons/tc20180209ton-other-polygons.pmtiles"
    )


def test_absolute_href_is_preserved():
    row = _row_for("catalog-1781203130384", "ign_bahra_base_antartica")
    collection = _build(row["catalog"], row)
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].href == (
        "https://data.source.coop/nlebovits/ign-argentina/themes/limites-y-gobierno/"
        "ign_bahra_base_antartica/ign_bahra_base_antartica.pmtiles"
    )


# --- pmtiles link/asset union and dedup --------------------------------------------


def test_basinatlas_unions_links_and_assets_and_dedupes_by_absolute_url():
    row = _row_for("hydroatlas-mirror", "hydroatlas/basinatlas")
    collection = _build(row["catalog"], row)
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
    collection = _build(row["catalog"], row)
    tileset = collection.tilesets[0]
    assert tileset.title == "BasinATLAS"
    assert tileset.license == "CC-BY-4.0"
    assert tileset.attribution == "WWF / HydroSHEDS; Ted Banken"


def test_pmtiles_candidates_asset_without_link_has_empty_layers():
    row = _row_for("hydroatlas-mirror", "hydroatlas/basinatlas")
    original = row["original"]
    candidates, warnings = pmtiles_candidates(json.loads(original), row["href"])
    assert warnings == []
    assert len(candidates) == 13


def test_multi_archive_collection_both_archives_present():
    row = _row_for("global-data", "wri_trazo_ml_2023")
    collection = _build(row["catalog"], row)
    assert len(collection.tilesets) == 2
    hrefs = {t.href for t in collection.tilesets}
    assert any(h.endswith("/chips.pmtiles") for h in hrefs)
    assert any(h.endswith("/fields.pmtiles") for h in hrefs)


def test_collection_with_no_pmtiles_has_no_tilesets():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    collection = _build(row["catalog"], row)
    assert collection.tilesets == ()


# --- style discovery ---------------------------------------------------------------


def test_several_styles_one_marked_default():
    row = _row_for("global-data", "wri_trazo_ml_2023")
    collection = _build(row["catalog"], row)
    assert len(collection.styles) == 3
    defaults = [s for s in collection.styles if s.is_default]
    assert len(defaults) == 1
    assert defaults[0].asset_key == "style-split"


def test_styles_present_but_none_marked_default():
    row = _row_for("trazofields", "trazo3-fields")
    collection = _build(row["catalog"], row)
    assert len(collection.styles) == 1
    style = collection.styles[0]
    assert style.asset_key == "styles/default"
    assert style.is_default is False


def test_style_asset_candidates_requires_style_role():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    original = json.loads(row["original"])
    candidates, warnings = style_asset_candidates(original, row["href"])
    assert candidates == []
    assert warnings == []


# --- raster / zarr asset recording --------------------------------------------


def test_cog_asset_is_recorded_as_raster_asset():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    collection = _build(row["catalog"], row)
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
    collection = _build(row["catalog"], row)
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


# --- classes-sidecar asset recording (task 3 controller ruling) --------------


def test_metadata_asset_candidates_requires_both_role_and_suffix():
    collection_href = "https://example.com/col"
    original = {
        "assets": {
            "classes": {
                "href": "x.classes.parquet",
                "roles": ["metadata"],
                "type": "application/x-parquet",
            },
            "other_metadata": {
                "href": "y.json",
                "roles": ["metadata"],
            },
            "classes_without_role": {
                "href": "z.classes.parquet",
                "roles": ["data"],
            },
        }
    }
    refs = metadata_asset_candidates(original, collection_href)
    assert len(refs) == 1
    assert refs[0].key == "classes"
    assert refs[0].href == "https://example.com/x.classes.parquet"


def test_no_sidecar_in_the_committed_fixtures_today():
    row = _row_for("pergamino-ide", "imagenes/ortofotos_10cm_2022")
    collection = _build(row["catalog"], row)
    assert collection.metadata_assets == ()


# --- geoconnex ':' id ---------------------------------------------------------------


def test_geoconnex_colon_id_crawled_correctly():
    row = _row_for("geoconnex", "wwdh:usbr:rise")
    collection = _build(row["catalog"], row)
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


# --- input-boundary bounding (review fix round 3, item 1b) ------------------


def test_catalogs_from_links_drops_a_catalog_with_a_hostile_href():
    links = [
        {
            "rel": "child",
            "portolan_registry:id": "hostile",
            "portolan_registry:status": "valid",
            "href": "https://example.org/\x00bad",
        }
    ]
    catalogs, warnings = catalogs_from_links(links)
    assert catalogs == []
    assert len(warnings) == 1
    assert "hostile" in warnings[0]
    assert "\x00" not in warnings[0]


def test_catalogs_from_links_caps_title_at_intake():
    links = [
        {
            "rel": "child",
            "portolan_registry:id": "cat",
            "portolan_registry:status": "valid",
            "title": "T" * 2000,
        }
    ]
    catalogs, warnings = catalogs_from_links(links)
    assert warnings == []
    # review fix round 5, ruling 1: the byte cap (800 bytes of escaped JSON)
    # is what holds, and for ASCII it bites before the 1,000-character cap.
    assert sanitize.json_len(catalogs[0].title) <= sanitize.MAX_TITLE_JSON_BYTES
    assert catalogs[0].title.endswith("…")


def test_catalogs_from_links_keeps_a_well_formed_catalog():
    links = [
        {
            "rel": "child",
            "portolan_registry:id": "cat",
            "portolan_registry:status": "valid",
            "href": "https://registry.example.org/catalogs/cat.json",
            "title": "A Catalog",
        }
    ]
    catalogs, warnings = catalogs_from_links(links)
    assert warnings == []
    assert len(catalogs) == 1
    assert catalogs[0].href == "https://registry.example.org/catalogs/cat.json"
    assert catalogs[0].title == "A Catalog"


def _hostile_row(catalog: str, collection_id: str, *, href: str, original: dict) -> dict:
    return {"catalog": catalog, "id": collection_id, "href": href, "original": original}


def test_build_collection_skips_an_over_long_id_with_no_raw_echo():
    row = _hostile_row(
        "cat", "x" * 2000, href="https://example.org/col.json", original={"title": "t"}
    )
    collection, warnings = build_collection("cat", row)
    assert collection is None
    assert len(warnings) == 1
    assert "x" * 2000 not in warnings[0]
    assert "1000" in warnings[0]


def test_build_collection_drops_a_collection_with_a_hostile_own_href():
    row = _hostile_row(
        "cat", "col", href="https://example.org/\x00col.json", original={"title": "t"}
    )
    collection, warnings = build_collection("cat", row)
    assert collection is None
    assert len(warnings) == 1
    assert "col" in warnings[0]


def test_build_collection_caps_title_description_license_at_intake():
    row = _hostile_row(
        "cat",
        "col",
        href="https://example.org/col.json",
        original={
            "title": "T" * 2000,
            "description": "D" * 10_000,
            "license": "L" * 500,
        },
    )
    collection, warnings = build_collection("cat", row)
    assert warnings == []
    # review fix round 5, ruling 1: byte caps, which for ASCII bite before
    # the character caps (1,000/5,000/200) they sit beside.
    assert sanitize.json_len(collection.title) <= sanitize.MAX_TITLE_JSON_BYTES
    assert sanitize.json_len(collection.description) <= sanitize.MAX_DESCRIPTION_JSON_BYTES
    assert sanitize.json_len(collection.license) <= sanitize.MAX_LICENSE_JSON_BYTES
    assert len(collection.title) < 1001
    assert len(collection.description) < 5001


def test_build_collection_description_preserves_newlines():
    # review fix round 3 (found while verifying byte-identical live
    # output): a real STAC collection's description is markdown with
    # blank-line paragraph breaks; intake bounding must not silently
    # delete them and run every paragraph into one blob.
    description = "Para one.\n\nPara two.\n\nPara three."
    row = _hostile_row(
        "cat", "col", href="https://example.org/col.json", original={"description": description}
    )
    collection, warnings = build_collection("cat", row)
    assert warnings == []
    assert collection.description == description


def test_build_collection_drops_an_archive_with_a_hostile_href():
    row = _hostile_row(
        "cat",
        "col",
        href="https://example.org/col.json",
        original={
            "assets": {
                "archive": {"href": "https://example.org/\x00bad.pmtiles"},
                "good": {"href": "ok.pmtiles"},
            }
        },
    )
    collection, warnings = build_collection("cat", row)
    assert collection is not None
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].href == "https://example.org/ok.pmtiles"
    assert len(warnings) == 1


def test_build_collection_bounds_pmtiles_layers_from_links():
    row = _hostile_row(
        "cat",
        "col",
        href="https://example.org/col.json",
        original={
            "links": [
                {
                    "rel": "pmtiles",
                    "href": "a.pmtiles",
                    "pmtiles:layers": [("x" * 600), 42, "roads"],
                }
            ]
        },
    )
    collection, warnings = build_collection("cat", row)
    assert warnings == []
    assert len(collection.tilesets) == 1
    assert collection.tilesets[0].default_layers == ("x" * 500, "roads")


def test_build_collection_drops_a_style_with_a_hostile_href():
    row = _hostile_row(
        "cat",
        "col",
        href="https://example.org/col.json",
        original={
            "assets": {
                "style1": {"href": "https://example.org/\x00bad.json", "roles": ["style"]},
                "style2": {"href": "ok.json", "roles": ["style", "default"]},
            }
        },
    )
    collection, warnings = build_collection("cat", row)
    assert collection is not None
    assert len(collection.styles) == 1
    assert collection.styles[0].href == "https://example.org/ok.json"
    assert len(warnings) == 1


# --- intake byte caps (review fix round 5, ruling 1) ----------------------
#
# Intake capped characters, so 50,000 non-BMP characters came through as
# 600,000 bytes of escaped JSON in the stored record -- the dominant term in
# the reviewer's 996,373-byte manifest record. attribution had no intake cap
# at all.

NON_BMP = "\U0001d54f"


def _collection_row_with_hostile_text():
    return _hostile_row(
        "cat",
        "hostile",
        href="https://example.org/collections/hostile.json",
        original={
            "title": NON_BMP * 50_000,
            "description": NON_BMP * 50_000,
            "license": NON_BMP * 50_000,
            "providers": [{"name": NON_BMP * 50_000}, {"name": NON_BMP * 50_000}],
            "links": [
                {"rel": "pmtiles", "href": "https://example.org/data/hostile.pmtiles"}
            ],
        },
    )


def test_intake_caps_collection_text_in_escaped_json_bytes():
    collection, _warnings = build_collection("cat", _collection_row_with_hostile_text())
    assert collection is not None
    assert sanitize.json_len(collection.title) <= sanitize.MAX_TITLE_JSON_BYTES
    assert sanitize.json_len(collection.description) <= sanitize.MAX_DESCRIPTION_JSON_BYTES
    assert sanitize.json_len(collection.license) <= sanitize.MAX_LICENSE_JSON_BYTES


def test_intake_caps_attribution_in_escaped_json_bytes():
    row = _collection_row_with_hostile_text()
    collection, _warnings = build_collection("cat", row)
    assert collection is not None
    tileset = collection.tilesets[0]
    assert sanitize.json_len(tileset.attribution) <= sanitize.MAX_ATTRIBUTION_JSON_BYTES
    # the same cap applies to what the provider join produces directly.
    joined = attribution_from_providers(row["original"])
    assert sanitize.json_len(joined) <= sanitize.MAX_ATTRIBUTION_JSON_BYTES


def test_intake_caps_a_style_title_in_escaped_json_bytes():
    row = _collection_row_with_hostile_text()
    row["original"]["assets"] = {
        "style": {
            "href": "https://example.org/styles/default.json",
            "type": "application/json",
            "title": NON_BMP * 50_000,
            "roles": ["style"],
        }
    }
    collection, _warnings = build_collection("cat", row)
    assert collection is not None
    assert collection.styles
    for style in collection.styles:
        assert sanitize.json_len(style.title) <= sanitize.MAX_TITLE_JSON_BYTES


def test_intake_leaves_well_behaved_ascii_text_untouched():
    row = _collection_row_with_hostile_text()
    row["original"]["title"] = "Roads"
    row["original"]["description"] = "Road centrelines for the district."
    row["original"]["license"] = "CC-BY-4.0"
    row["original"]["providers"] = [{"name": "TriMet"}]
    collection, _warnings = build_collection("cat", row)
    assert collection.title == "Roads"
    assert collection.description == "Road centrelines for the district."
    assert collection.license == "CC-BY-4.0"
    assert collection.tilesets[0].attribution == "TriMet"


# --- _resolve's silent urljoin normalization (contracts.md §8, issue #3 ----
#
# documents.build_lookup/build_lookup_shards key by_href on this function's
# output verbatim. A reviewer flagged contracts.md's original "no
# normalization at all" claim as false: urljoin silently applies
# transformations, measured here directly against CPython's own
# urllib.parse behaviour -- but WHICH transformations is itself
# Python-version-dependent (an earlier round of this pinned it against
# 3.11, then CI resolved an unpinned 3.14 and one of the four flipped).
# sync/.python-version pins CPython 3.14 for exactly this reason:
# contracts.md §8 states its normalization semantics are those of that
# pinned line, and changing the pin requires re-running this whole
# battery and re-verifying §8 against whatever the new version does,
# never assuming it still holds.
#
# The guard below makes a silently-ignored pin loud: if it ever fails,
# every test in this section is being measured against the wrong
# interpreter and its failures mean nothing until the pin is fixed.

_COLLECTION_HREF = "https://registry.example.com/collection.json"


def test_the_pinned_python_version_is_in_effect():
    assert sys.version_info[:2] == (3, 14), (
        f"running under {sys.version_info[:2]}, not the (3, 14) sync/.python-version "
        "pins -- every _resolve normalization test below is measuring the wrong "
        "interpreter and contracts.md §8 must be re-verified against whichever "
        "version actually ran"
    )


def test_resolve_lowercases_only_the_scheme():
    # (a): HTTPS:// -> https://, but the host's own case is untouched.
    # Confirmed unchanged between CPython 3.11 and the pinned 3.14.
    resolved = _resolve(_COLLECTION_HREF, "HTTPS://Example.ORG/data/a.pmtiles")
    assert resolved == "https://Example.ORG/data/a.pmtiles"


def test_resolve_keeps_an_empty_trailing_query_or_fragment_delimiter():
    # (b): CHANGED from CPython 3.11 (which dropped it) -- the pinned 3.14
    # preserves a bare trailing "?" or "#" with nothing after it.
    assert _resolve(_COLLECTION_HREF, "https://example.org/data/a.pmtiles?") == (
        "https://example.org/data/a.pmtiles?"
    )
    assert _resolve(_COLLECTION_HREF, "https://example.org/data/a.pmtiles#") == (
        "https://example.org/data/a.pmtiles#"
    )


def test_resolve_removes_every_tab_cr_lf_anywhere_in_the_string():
    # (c): removed wherever they occur, not just at the ends -- which is
    # why sanitize.bounded_url's own whitespace check never sees or
    # rejects one of these: urljoin has already deleted it.
    hostile = "https://exa\tmple.org/da\r\nta/a.pmtiles"
    assert _resolve(_COLLECTION_HREF, hostile) == "https://example.org/data/a.pmtiles"


def test_resolve_strips_leading_but_not_trailing_c0_control_or_space():
    # (d): CPython's urlsplit only ever lstrips ("some applications rely
    # on preserving trailing space") -- a trailing control character or
    # space survives _resolve and reaches bounded_url, which rejects it.
    assert _resolve(_COLLECTION_HREF, "\x00 https://example.org/data/a.pmtiles") == (
        "https://example.org/data/a.pmtiles"
    )
    trailing = _resolve(_COLLECTION_HREF, "https://example.org/data/a.pmtiles\x00")
    assert trailing == "https://example.org/data/a.pmtiles\x00"
    assert sanitize.bounded_url(trailing) is None


def test_resolve_does_not_case_fold_the_host_or_path():
    # Explicitly NOT one of the four: only the scheme is case-folded.
    resolved = _resolve(_COLLECTION_HREF, "https://Example.ORG/Data/A.pmtiles")
    assert resolved == "https://Example.ORG/Data/A.pmtiles"


def test_resolve_does_not_percent_decode():
    # Explicitly NOT one of the four: percent-encoding is left alone.
    resolved = _resolve(_COLLECTION_HREF, "https://example.org/data/a%20b.pmtiles")
    assert resolved == "https://example.org/data/a%20b.pmtiles"
