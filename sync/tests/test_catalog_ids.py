"""Registry catalog IDs (docs/contracts.md §1, as amended).

A registry ID is accepted only if it matches the registry's own entry
schema ``^[a-z0-9]+(-[a-z0-9]+)*$``, is at most 100 characters long and
does not start with ``x-``; otherwise the catalog is left out entirely --
no tilesets, styles, documents, pages, ``lookup.json`` or ``index.json``
entries -- with one run-level warning that does not echo the raw ID.

The ID becomes a URL path segment (``/catalogs/{catalog}/``) and a
site-bucket key, so an unchecked one with a ``/``, a ``..``, a control
character or a lone surrogate in it would reach ``siteio`` (or the
filesystem) and abort the nightly build.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from portolan_tiles_sync import crawl, documents, ids, manifest, pages, sources

#: Every shape the amended §1 rule has to refuse.
BAD_IDS = [
    pytest.param("has/slash", id="slash"),
    pytest.param("..", id="dot-dot"),
    pytest.param(".", id="dot"),
    pytest.param("Upper", id="uppercase"),
    pytest.param("has space", id="space"),
    pytest.param("ctrl\x00char", id="control-character"),
    pytest.param("sur\ud800rogate", id="lone-surrogate"),
    pytest.param("", id="empty"),
    pytest.param("a" * 101, id="101-characters"),
    pytest.param("-leading", id="leading-hyphen"),
    pytest.param("trailing-", id="trailing-hyphen"),
    pytest.param("double--hyphen", id="double-hyphen"),
    pytest.param("x-smuggled", id="reserved-x-prefix"),
    pytest.param("under_score", id="underscore"),
    pytest.param("dot.ted", id="dot-in-the-middle"),
    pytest.param(None, id="none"),
    pytest.param(17, id="integer"),
    pytest.param(["a"], id="list"),
]

#: Ten real registry IDs, sampled from the task-13 full-registry run.
GOOD_IDS = [
    "unosat",
    "berlin-geoportal",
    "catalog-1781203130384",
    "hydroatlas-mirror",
    "global-data",
    "geoconnex",
    "trazofields",
    "pergamino-ide",
    "ftw-global-data-2e",
    "madrid-datos-abiertos",
]


def _link(catalog_id: object) -> dict:
    link: dict = {
        "rel": "child",
        "href": "https://registry.example.com/c.json",
        "title": "A Catalog",
        "portolan_registry:status": "valid",
        "portolan_registry:stac_valid": True,
    }
    link["portolan_registry:id"] = catalog_id
    return link


# ---------------------------------------------------------------------------
# ids.is_valid_catalog_id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("catalog_id", BAD_IDS)
def test_is_valid_catalog_id_refuses(catalog_id):
    assert ids.is_valid_catalog_id(catalog_id) is False


@pytest.mark.parametrize("catalog_id", GOOD_IDS)
def test_is_valid_catalog_id_accepts_a_real_registry_id(catalog_id):
    assert ids.is_valid_catalog_id(catalog_id) is True


def test_a_hundred_character_id_is_the_limit():
    assert ids.is_valid_catalog_id("a" * 100) is True
    assert ids.is_valid_catalog_id("a" * 101) is False
    assert ids.MAX_CATALOG_ID_LENGTH == 100


# ---------------------------------------------------------------------------
# crawl.catalogs_from_links: one non-echoing warning, catalog excluded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("catalog_id", BAD_IDS)
def test_a_rejected_catalog_id_yields_exactly_one_warning_and_no_catalog(catalog_id):
    catalogs, warnings = crawl.catalogs_from_links([_link(catalog_id)])
    assert catalogs == []
    assert len(warnings) == 1


@pytest.mark.parametrize("catalog_id", BAD_IDS)
def test_the_warning_never_echoes_the_raw_catalog_id(catalog_id):
    _catalogs, warnings = crawl.catalogs_from_links([_link(catalog_id)])
    warning = warnings[0]
    # No control character and no lone surrogate reaches the warning.
    assert not re.search("[\x00-\x1f\x7f\ud800-\udfff]", warning)
    # A value that could not survive sanitizing is never quoted verbatim.
    if isinstance(catalog_id, str) and catalog_id and not re.fullmatch(
        r"[A-Za-z0-9._~:-]+", catalog_id
    ):
        assert catalog_id not in warning
    # An over-long one is described by its length, not shown.
    if isinstance(catalog_id, str) and len(catalog_id) > 40:
        assert catalog_id not in warning
        assert str(len(catalog_id)) in warning


def test_the_warning_states_the_length_of_a_string_id():
    _catalogs, warnings = crawl.catalogs_from_links([_link("a" * 101)])
    assert "101" in warnings[0]


def test_the_warning_says_so_for_a_non_string_id():
    _catalogs, warnings = crawl.catalogs_from_links([_link(17)])
    assert "not a string" in warnings[0]


def test_the_hint_is_capped_at_forty_characters():
    _catalogs, warnings = crawl.catalogs_from_links([_link("A" * 5000)])
    assert len(warnings[0]) < 400


@pytest.mark.parametrize("catalog_id", GOOD_IDS)
def test_a_real_registry_id_is_admitted_without_a_warning(catalog_id):
    catalogs, warnings = crawl.catalogs_from_links([_link(catalog_id)])
    assert [catalog.id for catalog in catalogs] == [catalog_id]
    assert warnings == []


def test_a_link_without_a_registry_id_key_is_not_a_catalog_and_warns_nothing():
    """``catalogs.json`` carries links that are not registry catalog
    entries at all; those are skipped silently, as they always were."""
    catalogs, warnings = crawl.catalogs_from_links(
        [{"rel": "child", "href": "https://registry.example.com/x.json"}]
    )
    assert catalogs == []
    assert warnings == []


# ---------------------------------------------------------------------------
# a rejected catalog takes its collections with it, and writes nothing
# ---------------------------------------------------------------------------


def test_collections_of_a_rejected_catalog_are_dropped(monkeypatch):
    rows = [
        {
            "catalog": "Bad Catalog",
            "id": "col",
            "href": "https://pub.example.com/c.json",
            "original": json.dumps(
                {
                    "type": "Collection",
                    "links": [{"rel": "pmtiles", "href": "https://pub.example.com/a.pmtiles"}],
                }
            ),
        },
        {
            "catalog": "good-catalog",
            "id": "col",
            "href": "https://pub.example.com/c.json",
            "original": json.dumps(
                {
                    "type": "Collection",
                    "links": [{"rel": "pmtiles", "href": "https://pub.example.com/b.pmtiles"}],
                }
            ),
        },
    ]
    monkeypatch.setattr(crawl, "load_collection_rows", lambda _s: rows)
    monkeypatch.setattr(crawl, "fetch_catalogs_document", lambda _s: {})
    monkeypatch.setattr(
        crawl, "load_catalog_links", lambda _d: [_link("Bad Catalog"), _link("good-catalog")]
    )
    catalogs, collections, warnings = crawl.crawl("x.parquet", "x.json")
    assert [catalog.id for catalog in catalogs] == ["good-catalog"]
    assert [collection.catalog for collection in collections] == ["good-catalog"]
    assert len(warnings) == 1


def test_collections_of_an_unknown_catalog_are_dropped(monkeypatch):
    rows = [
        {
            "catalog": "never-listed",
            "id": "col",
            "href": "https://pub.example.com/c.json",
            "original": json.dumps({"type": "Collection"}),
        }
    ]
    monkeypatch.setattr(crawl, "load_collection_rows", lambda _s: rows)
    monkeypatch.setattr(crawl, "fetch_catalogs_document", lambda _s: {})
    monkeypatch.setattr(crawl, "load_catalog_links", lambda _d: [_link("good-catalog")])
    _catalogs, collections, _warnings = crawl.crawl("x.parquet", "x.json")
    assert collections == []


def test_nothing_is_written_under_catalogs_for_a_rejected_catalog(tmp_path):
    """The whole point of the rule: the ID is a path segment, and an
    unchecked one would reach ``siteio`` (or the filesystem) and abort the
    build. A rejected catalog never reaches ``full.json``, so no document
    or page is written for it."""
    catalogs, warnings = crawl.catalogs_from_links([_link("has/slash"), _link("good-catalog")])
    assert warnings
    result = manifest.assemble_manifests(
        all_catalogs=catalogs,
        candidates=[],
        previous_full=None,
        outcomes={},
        relevant_catalog_ids=None,
        now=datetime(2026, 11, 25, tzinfo=UTC),
        now_iso="2026-11-25T04:31:07Z",
        crawl_warnings=warnings,
        registry_generated=None,
    )
    assert list(result.full["catalogs"]) == ["good-catalog"]
    documents.write_documents(out_dir=tmp_path, full=result.full, gateway=result.gateway)
    pages.write_pages(out_dir=tmp_path, full=result.full)
    written = {str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*") if path.is_file()}
    assert "catalogs/good-catalog/index.json" in written
    assert not any("slash" in key for key in written)
    index = json.loads((tmp_path / "index.json").read_text())
    assert [entry["id"] for entry in index["catalogs"]] == ["good-catalog"]


# ---------------------------------------------------------------------------
# admin (sources/extra) catalog IDs keep their own rule
# ---------------------------------------------------------------------------


def test_an_admin_stem_can_never_make_an_unsafe_catalog_id():
    """``sources/extra/{stem}.yaml`` becomes catalog ID ``x-{stem}``, and
    ``sources.is_valid_stem`` admits a stem only on the very pattern the
    registry rule uses -- so the ID it produces is always a single safe
    path segment, and is never changed by sanitizing."""
    assert sources.STEM_PATTERN.pattern == r"^[a-z0-9]+(-[a-z0-9]+)*$"
    for stem in ("coolmaps", "cool-maps", "a1", *GOOD_IDS):
        assert sources.is_valid_stem(stem) is True
        catalog_id = f"x-{stem}"
        assert ids.sanitize_segment(catalog_id) == catalog_id
        assert "/" not in catalog_id
        assert catalog_id not in (".", "..")
        # An admin ID is deliberately NOT a valid registry ID.
        assert ids.is_valid_catalog_id(catalog_id) is False
    for stem in ("x-nested", "Upper", "has space", "has/slash", "..", "", "a_b", "a.b"):
        assert sources.is_valid_stem(stem) is False


def test_a_long_admin_stem_is_still_a_safe_site_bucket_key():
    """``is_valid_stem`` has no length cap of its own -- a stem is a
    filename in this repository, which the filesystem caps at 255 bytes
    long before anything here could care. Whatever length it is, the ID it
    produces stays a single path segment ``siteio`` accepts."""
    from portolan_tiles_sync import siteio

    stem = "a" * 101
    assert sources.is_valid_stem(stem) is True
    catalog_id = f"x-{stem}"
    assert "/" not in catalog_id
    # siteio is the one writer, and it is what decides a key is acceptable.
    siteio.site_path(Path("/tmp"), f"catalogs/{catalog_id}/index.json")


def test_an_admin_catalog_id_is_a_writable_site_bucket_key(tmp_path):
    from portolan_tiles_sync import siteio

    path = siteio.write_json(tmp_path, "catalogs/x-coolmaps/index.json", {"schema": 1})
    assert path.is_relative_to(Path(tmp_path).resolve())
