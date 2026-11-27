"""Task-13 group C: the bounds the task reviews left open, and the
ceilings they have to deliver (contracts.md §8 "Bounds" and the three
bullets after it).

C1 at most 20 styles per collection are processed; C2 a catalog-index
tileset entry's ``styles`` list and displayed ``collection_id`` are
bounded with true counts; C3 the catalog-level ``styles`` list is bounded
with a true ``style_count``; C4 one byte budget covers a page's style
links and its rejected-styles list, and the first section is not kept
unconditionally; C5 a catalog index is ALWAYS written; C6 a record that
still does not fit says so and by how much, and gains no empty
``vector_layers``; C7 the measured ceilings.
"""

from __future__ import annotations

import asyncio
import json
import os
from functools import cache

import httpx
import pytest
from _worst_case import (
    ASCII,
    NON_BMP,
    worst_collection_id,
    worst_full,
    worst_text,
)

from portolan_tiles_sync import crawl, documents, manifest, pages, sanitize, siteio, styles
from portolan_tiles_sync.models import Collection, StyleCandidate, TilesetCandidate
from portolan_tiles_sync.probe import Limiter

ALPHABETS = [("ascii", ASCII), ("non-bmp", NON_BMP)]


# ---------------------------------------------------------------------------
# C1: at most 20 styles per collection, before any fetch
# ---------------------------------------------------------------------------


def _collection_with_styles(count: int) -> Collection:
    return Collection(
        catalog="c",
        id="col",
        href="https://pub.example.com/c.json",
        title=None,
        description=None,
        license=None,
        tilesets=(
            TilesetCandidate(
                catalog="c",
                collection_id="col",
                collection_href="https://pub.example.com/c.json",
                href="https://pub.example.com/a.pmtiles",
                default_layers=(),
                title=None,
                description=None,
                license=None,
                attribution=None,
            ),
        ),
        styles=tuple(
            StyleCandidate(
                catalog="c",
                collection_id="col",
                collection_href="https://pub.example.com/c.json",
                asset_key=f"styles/{index:04d}.json",
                href=f"https://pub.example.com/s{index:04d}.json",
                title=None,
                is_default=False,
            )
            for index in range(count)
        ),
        raster_assets=(),
        zarr_assets=(),
    )


def _run_build_styles(collection: Collection) -> tuple[dict, list[str]]:
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(404)

    full = {
        "schema": 1,
        "generated": "2026-11-25T04:31:07Z",
        "tilesets": {},
        "styles": {},
        "warnings": [],
    }

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await styles.build_styles(
                collections=[collection],
                full=full,
                previous_full=None,
                client=client,
                limiter=Limiter(),
            )

    asyncio.run(run())
    return full, fetched


def test_at_most_twenty_styles_per_collection_are_processed():
    full, fetched = _run_build_styles(_collection_with_styles(600))
    assert len(full["styles"]) == styles.MAX_STYLES_PER_COLLECTION == 20
    # "Applies before any fetch": the other 580 are never requested.
    assert len(fetched) == 20


def test_the_twenty_processed_styles_are_the_first_by_asset_key():
    full, _fetched = _run_build_styles(_collection_with_styles(600))
    assert sorted(full["styles"]) == [f"c/col/{index:04d}.json" for index in range(20)]


def test_skipping_styles_adds_one_warning_per_collection_naming_the_count():
    full, _fetched = _run_build_styles(_collection_with_styles(600))
    skipped = [w for w in full["warnings"] if "styles" in w and "skipped" in w]
    assert len(skipped) == 1
    assert "580" in skipped[0]
    assert "'c'/'col'" in skipped[0] or "c/col" in skipped[0]


def test_a_collection_at_the_cap_warns_about_nothing():
    full, _fetched = _run_build_styles(_collection_with_styles(20))
    assert full["warnings"] == []


# ---------------------------------------------------------------------------
# C2: the catalog-index tileset entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "alphabet"), ALPHABETS)
def test_catalog_index_entry_bounds_its_styles_list_with_a_true_count(name, alphabet):
    full = worst_full(alphabet, tilesets=1, styles_per_tileset=500)
    doc = documents.build_catalog_index("c", full)
    entry = doc["tilesets"][0]
    assert len(entry["styles"]) <= documents.MAX_STYLES_IN_INDEX_ENTRY == 50
    assert len(json.dumps(entry["styles"])) <= documents.MAX_STYLES_BYTES_IN_INDEX_ENTRY
    assert entry["style_count"] == 500


@pytest.mark.parametrize(("name", "alphabet"), ALPHABETS)
def test_catalog_index_entry_cuts_the_displayed_collection_id(name, alphabet):
    full = worst_full(alphabet, tilesets=1)
    doc = documents.build_catalog_index("c", full)
    entry = doc["tilesets"][0]
    assert sanitize.json_len(entry["collection_id"]) <= sanitize.MAX_TITLE_JSON_BYTES == 800
    # The manifest record keeps the original id -- it is a lookup key.
    record = next(iter(full["tilesets"].values()))
    assert sanitize.json_len(record["collection_id"]) > 800


def test_intake_refuses_a_collection_id_over_one_thousand_characters():
    row = {
        "id": "x" * 1001,
        "href": "https://pub.example.com/c.json",
        "original": {"type": "Collection"},
    }
    collection, warnings = crawl.build_collection("c", row)
    assert collection is None
    assert any("1000 characters" in warning for warning in warnings)


def test_intake_refuses_a_collection_id_over_four_thousand_written_bytes():
    row = {
        "id": NON_BMP * 1000,
        "href": "https://pub.example.com/c.json",
        "original": {"type": "Collection"},
    }
    collection, warnings = crawl.build_collection("c", row)
    assert collection is None
    assert any("written bytes" in warning for warning in warnings)


def test_the_worst_admitted_collection_id_is_within_both_intake_bounds():
    for alphabet in (ASCII, NON_BMP):
        collection_id = worst_collection_id(alphabet)
        assert len(collection_id) <= 1000 + 10  # the "/" separators
        assert sanitize.json_len(collection_id) <= 4000 + 10


# ---------------------------------------------------------------------------
# C3: the catalog-level styles list
# ---------------------------------------------------------------------------


def test_catalog_index_caps_its_styles_list_at_five_hundred_with_a_true_count():
    full = worst_full(ASCII, tilesets=1, catalog_styles=800)
    doc = documents.build_catalog_index("c", full)
    assert len(doc["styles"]) == documents.MAX_STYLES_IN_CATALOG_INDEX == 500
    assert doc["style_count"] == 800


def test_the_page_says_and_n_more_for_a_capped_catalog_styles_list():
    full = worst_full(ASCII, tilesets=1, catalog_styles=800, rejected_styles=800)
    doc = documents.build_catalog_index("c", full)
    notice = pages.styles_notice(doc)
    assert "800" in notice
    assert "500" in notice


def test_a_complete_catalog_styles_list_gets_no_notice():
    full = worst_full(ASCII, tilesets=1, catalog_styles=3)
    doc = documents.build_catalog_index("c", full)
    assert pages.styles_notice(doc) == ""


# ---------------------------------------------------------------------------
# C4: one page budget covers style links AND the rejected-styles list
# ---------------------------------------------------------------------------


def test_zero_sections_are_rendered_when_the_first_alone_blows_the_budget(tmp_path):
    full = worst_full(NON_BMP, tilesets=3, styles_per_tileset=500)
    context = pages._catalog_detail_context("c", full, env=pages._environment())
    assert context["sections"] == []
    assert context["paginate"] is True
    assert context["shown"] == 0
    assert context["total"] == 3


def test_the_rejected_styles_list_gets_what_the_section_budget_leaves():
    """One budget, shared: worst-case sections eat it, so the rejected
    list gets nothing but still says how many it did not show."""
    full = worst_full(ASCII, tilesets=60, catalog_styles=400, rejected_styles=400)
    context = pages._catalog_detail_context("c", full, env=pages._environment())
    assert context["sections"]  # some sections did render
    assert context["rejected_styles"] == []
    assert context["rejected_styles_remaining"] == 400


def test_the_rejected_styles_list_gets_the_whole_budget_when_no_section_uses_it():
    full = worst_full(ASCII, tilesets=0, catalog_styles=400, rejected_styles=400)
    context = pages._catalog_detail_context("c", full, env=pages._environment())
    rendered = len(context["rejected_styles"])
    assert 0 < rendered <= pages.MAX_INLINE_REJECTED_STYLES
    assert context["rejected_styles_remaining"] == 400 - rendered


def test_a_small_catalog_still_renders_its_sections_and_rejected_styles():
    full = {
        "schema": 1,
        "generated": "2026-11-25T04:31:07Z",
        "catalogs": {
            "c": {
                "title": "C",
                "source": "registry",
                "catalog_url": "https://pub.example.com/c.json",
                "stac_valid": True,
                "tileset_count": 1,
                "warnings": [],
            }
        },
        "tilesets": {
            "c/col": {
                "catalog": "c",
                "collection_id": "col",
                "collection_href": "https://pub.example.com/c.json",
                "title": "T",
                "description": "D",
                "kind": "vector",
                "href": "https://pub.example.com/a.pmtiles",
                "read_url": "https://pub.example.com/a.pmtiles",
                "version": "abcdef012345",
                "size": 1,
                "etag": '"e"',
                "last_modified": None,
                "header": {
                    "tile_type": "mvt",
                    "tile_compression": "gzip",
                    "minzoom": 0,
                    "maxzoom": 5,
                    "bounds": [-1.0, -1.0, 1.0, 1.0],
                    "center": [0.0, 0.0, 2],
                },
                "vector_layers": [{"id": "roads"}],
                "default_layers": [],
                "attribution": None,
                "license": None,
                "status": "ok",
                "first_seen": "2026-11-01T00:00:00Z",
                "last_ok": "2026-11-25T04:31:07Z",
                "last_probed": "2026-11-25T04:31:07Z",
                "fail_count": 0,
                "fail_reason": None,
                "retired_since": None,
                "styles": [],
            }
        },
        "styles": {
            "c/col/broken": {
                "tileset_ids": [],
                "source_href": "https://pub.example.com/s.json",
                "title": "Broken",
                "is_default": False,
                "result": "rejected",
                "notes": ["no layers left"],
            }
        },
        "basemaps": {},
        "partial": False,
        "warnings": [],
    }
    context = pages._catalog_detail_context("c", full, env=pages._environment())
    assert context["shown"] == 1
    assert len(context["rejected_styles"]) == 1
    assert context["rejected_styles_remaining"] == 0


# ---------------------------------------------------------------------------
# C5: the catalog index is always written
# ---------------------------------------------------------------------------


def test_catalog_index_is_written_with_zero_entries_when_nothing_fits(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 2048)
    full = worst_full(ASCII, tilesets=3, catalog_styles=3)
    gateway = {"schema": 1, "vector": {}, "basemaps": {}}
    written = documents.write_documents(out_dir=tmp_path, full=full, gateway=gateway)
    assert "catalogs/c/index.json" in written.keys
    doc = json.loads((tmp_path / "catalogs/c/index.json").read_text())
    assert doc["truncated"] is True
    assert doc["tilesets"] == []
    assert doc["tileset_count"] == 3
    assert doc["style_count"] == 3
    assert any("catalogs/c/index.json" in warning for warning in written.warnings)


def test_catalog_index_is_written_even_when_its_base_exceeds_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 10)
    full = worst_full(ASCII, tilesets=1)
    gateway = {"schema": 1, "vector": {}, "basemaps": {}}
    written = documents.write_documents(out_dir=tmp_path, full=full, gateway=gateway)
    assert "catalogs/c/index.json" in written.keys
    doc = json.loads((tmp_path / "catalogs/c/index.json").read_text())
    assert doc["truncated"] is True
    assert doc["tilesets"] == []
    assert doc["styles"] == []


# ---------------------------------------------------------------------------
# C6: an honest warning when a record still does not fit
# ---------------------------------------------------------------------------


def test_bound_tileset_record_says_by_how_much_it_still_overflows():
    record = {"catalog": "c", "title": "x" * 5000}
    bounded, warning = manifest.bound_tileset_record("c/x", record, limit=100)
    assert "STILL" in warning
    assert "budget by" in warning
    over = manifest.record_json_bytes(bounded) - 100
    assert str(over) in warning


def test_bound_tileset_record_adds_no_empty_vector_layers_key():
    record = {"catalog": "c", "title": "x" * 5000}
    bounded, _warning = manifest.bound_tileset_record("c/x", record, limit=100)
    assert "vector_layers" not in bounded


def test_bound_tileset_record_that_fits_after_shrinking_says_so():
    record = {
        "catalog": "c",
        "vector_layers": [{"id": "a", "fields": {"k": "v" * 400}}, {"id": "b"}],
    }
    bounded, warning = manifest.bound_tileset_record("c/x", record, limit=200)
    assert "shrunk to fit" in warning
    assert "STILL" not in warning
    assert manifest.record_json_bytes(bounded) <= 200


def test_bound_style_record_says_by_how_much_it_still_overflows():
    record = {"result": "ok", "source_href": "https://e.example.com/" + "a" * 2000, "notes": []}
    _bounded, warning = manifest.bound_style_record("c/x/y", record, limit=100)
    assert "STILL" in warning
    assert "budget by" in warning


def test_bound_catalog_record_says_by_how_much_it_still_overflows():
    record = {"catalog_url": "https://e.example.com/" + "a" * 2000, "warnings": []}
    _bounded, warning = manifest.bound_catalog_record("c", record, limit=50)
    assert "STILL" in warning
    assert "budget by" in warning


# ---------------------------------------------------------------------------
# C7: the measured ceilings
# ---------------------------------------------------------------------------

#: Every C7 measurement, computed once and shared, so each assertion below
#: and the table-printing test all read the same numbers and none of them
#: depends on the order the others ran in.
@cache
def measured() -> dict[str, int]:
    rows: dict[str, int] = {}
    for name, alphabet in ALPHABETS:
        entry_doc = documents.build_catalog_index(
            "c", worst_full(alphabet, tilesets=1, styles_per_tileset=500)
        )
        rows[f"catalog-index entry ({name})"] = len(json.dumps(entry_doc["tilesets"][0]))

        index_doc, _warning = documents.catalog_index_document(
            "c",
            worst_full(
                alphabet,
                tilesets=62,
                styles_per_tileset=500,
                catalog_styles=50,
                rejected_styles=50,
            ),
        )
        rows[f"catalogs/c/index.json, 62 tilesets ({name})"] = len(
            siteio.json_body(index_doc).encode("utf-8")
        )

        for tilesets in (62, 200):
            full = worst_full(
                alphabet,
                tilesets=tilesets,
                styles_per_tileset=500,
                catalog_styles=50,
                rejected_styles=50,
            )
            env = pages._environment()
            context = pages._catalog_detail_context("c", full, env=env)
            html = env.get_template("catalog_detail.html").render(**context)
            rows[f"catalog page, {tilesets} tilesets ({name})"] = len(html.encode("utf-8"))
            if tilesets == 200:
                rows[f"manifest/full.json, 200 tilesets ({name})"] = (
                    manifest.manifest_json_bytes(full)
                )
    return rows


@pytest.mark.parametrize(("name", "alphabet"), ALPHABETS)
def test_c7_catalog_index_entry_stays_under_64000_bytes(name, alphabet):
    size = measured()[f"catalog-index entry ({name})"]
    assert size <= 64_000, size


@pytest.mark.parametrize(("name", "alphabet"), ALPHABETS)
def test_c7_catalog_index_for_62_tilesets_stays_within_the_contract_limit(name, alphabet):
    """The brief's C7 target for this document is 5 MB; what contracts.md
    §8 actually guarantees is 8 MiB with ``"truncated": true``, and the
    §8 caps the brief itself fixes cannot deliver 5 MB: 500 catalog-level
    style entries (§8) x 20 notes of 1,200 written bytes each (§8) is 12 MB
    of notes before a single tileset entry is counted. The contract wins
    (see the task report's "conflicts" section); the measured value is
    recorded either way."""
    full = worst_full(
        alphabet, tilesets=62, styles_per_tileset=500, catalog_styles=50, rejected_styles=50
    )
    doc, _warning = documents.catalog_index_document("c", full)
    size = measured()[f"catalogs/c/index.json, 62 tilesets ({name})"]
    assert size <= documents.MAX_DOCUMENT_BYTES, size
    # The true totals survive, whether or not the document was truncated.
    assert doc.get("tileset_count", len(doc["tilesets"])) == 62
    assert doc["style_count"] == 550


@pytest.mark.parametrize(("name", "alphabet"), ALPHABETS)
@pytest.mark.parametrize("tilesets", [62, 200])
def test_c7_catalog_page_stays_under_450000_bytes(name, alphabet, tilesets):
    size = measured()[f"catalog page, {tilesets} tilesets ({name})"]
    assert size <= 450_000, size


@pytest.mark.parametrize(("name", "alphabet"), ALPHABETS)
def test_c7_full_manifest_for_200_tilesets_is_measured(name, alphabet):
    """Fix round 2, F2: contracts.md §6 says the manifests "have no hard
    size limit" (I10) -- only the ``MANIFEST_ADVISORY_BYTES`` warning
    (``test_the_advisory_warning_fires_above_sixty_four_mib`` in
    ``test_round1_minors.py``). A ``size <= 100 MiB`` assertion here would
    fail a run that is correct per the contract, so this is a measurement
    only, recorded in the C7 table like the others, never a pass/fail gate."""
    size = measured()[f"manifest/full.json, 200 tilesets ({name})"]
    assert size > 0


def test_c7_report_the_measured_table(capsys):
    """Prints the C7 table for the task report. Independent of the order
    the tests run in: it computes the same cached measurements the
    assertions above read, rather than collecting what they happened to
    have recorded."""
    rows = measured()
    assert len(rows) == 10
    # The suite's default output stays pristine: the table is for the task
    # report, so it is printed only when asked for (fix round 1, minors).
    if not os.environ.get("PORTOLAN_PRINT_MEASUREMENTS"):
        return
    with capsys.disabled():
        print("\nC7 measured ceilings:")
        for label in sorted(rows):
            print(f"  {label}: {rows[label]:,} B")


def test_worst_text_builds_what_it_claims():
    assert sanitize.json_len(worst_text(ASCII, 800)) <= 800
    assert sanitize.json_len(worst_text(NON_BMP, 800)) <= 800
    assert sanitize.json_len(worst_text(NON_BMP, 800)) > 700
