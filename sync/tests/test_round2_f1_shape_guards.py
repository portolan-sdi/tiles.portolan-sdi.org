"""Fix round 2, F1 (C3 NOT ADDRESSED -- Important):

``checked_previous_full`` re-checked every KEY read from a previous
manifest against contracts.md §1, but admitted every VALUE unchanged. A
previous tileset record whose ``header`` is ``{}``, a list, ``None`` or a
string; a record whose ``href`` is a dict (unhashable); a previous catalog
entry that is a string, list, int or ``None``; a previous record missing
``status``/``last_probed`` -- every one of these had a legal key and an
illegal value, and crashed the first per-item loop downstream that trusted
it to be well-shaped (``previous_ids_mapping``, ``documents.build_lookup``'s
``by_href``, the ``catalogs_out`` carry-forward's ``dict(entry)``, the
``gateway["vector"]`` comprehension's ``gateway_entry``).

The fix is layered:

(a) At the source, ``checked_previous_full`` now shape-checks every
    tileset, style, catalog and ``retired_ids`` entry against
    ``schema/manifest-full.schema.json``'s ``$defs`` (``manifest.
    record_shape_errors``), dropping a mis-shaped VALUE exactly as it
    already dropped a mis-shaped KEY -- one warning naming the section and
    a sanitized key, never the value. A basemap entry is not re-validated
    here: ``basemaps.normalize_previous_entry`` already is the single
    boundary for that record kind (confirmed by
    ``test_basemaps_shared.py``'s existing coverage of it; not retested
    here).

(b) Structurally, every per-item loop/comprehension downstream either runs
    under ``guard.item_guard`` or now operates ONLY on records (a) has
    already proven well-shaped:

    - ``previous_ids_mapping`` / ``retired_ids_mapping``: read straight off
      ``previous_full["tilesets"]``/``["retired_ids"]`` AFTER (a) ran (both
      ``prepare_manifests`` and ``assemble_manifests`` call
      ``checked_previous_full`` before either); ``retired_ids_mapping`` is
      additionally defensive on its own (isinstance checks).
    - the ``catalogs_out`` carry-forward's ``dict(entry)``: ``entry`` is a
      checked catalog record (a).
    - the ``gateway["vector"]`` comprehension (``gateway_entry``,
      ``tileset_belongs_in_gateway``): every record in ``new_tilesets``
      comes either from ``build_tileset_record`` (built entirely from the
      ``TilesetCandidate``/``ProbeOutcome`` dataclasses on a probe
      success, which are always well-typed -- the only PREVIOUS fields it
      reads, ``first_seen``/``styles``, are safe once (a) has run) or from
      ``_carry_or_retire`` (``dict(previous_record)`` plus overridden
      fields, starting from an already-checked record that still has
      every required member afterwards).
    - ``documents.build_lookup``: reads THIS run's ``full["tilesets"]``,
      which is ``new_tilesets`` above -- well-shaped by the same argument.
    - ``documents``' catalog-index/page builders and the index/catalog
      counts: read this run's ``full["catalogs"]``/``["tilesets"]``, both
      well-shaped by the same argument; the per-catalog page/index loops
      are additionally guarded (``guard.item_guard``, round 1).
    - ``ids.assign_tileset_ids`` / the circuit breaker: operate on
      ``TilesetCandidate`` dataclasses and the now-checked previous/new
      tileset maps.
    - ``bound_tileset_record``/``bound_style_record``/``bound_catalog_record``:
      already written defensively with ``.get()`` and ``isinstance``
      checks (pre-existing), so they were never at risk either way.

This file tests (a) directly -- the single place the rule is enforced --
plus two end-to-end repros through the real ``assemble_manifests`` proving
(b) holds for the tileset/catalog loops a damaged record used to reach.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest

from portolan_tiles_sync import manifest

NOW = datetime(2026, 11, 25, 4, 31, 7, tzinfo=UTC)
NOW_Z = manifest.iso_z(NOW)

# ---------------------------------------------------------------------------
# Fully-shaped "good" records, two of each kind, for the property test.
# ---------------------------------------------------------------------------


def _good_tileset(collection_id: str, href: str) -> dict:
    return {
        "catalog": "cat",
        "collection_id": collection_id,
        "collection_href": "https://pub.example.com/c.json",
        "title": "T",
        "description": None,
        "kind": "vector",
        "href": href,
        "read_url": href,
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
        "vector_layers": [{"id": "l"}],
        "default_layers": [],
        "attribution": None,
        "license": None,
        "status": "ok",
        "first_seen": NOW_Z,
        "last_ok": NOW_Z,
        "last_probed": NOW_Z,
        "fail_count": 0,
        "fail_reason": None,
        "retired_since": None,
        "styles": [],
    }


def _good_style(collection_id: str) -> dict:
    return {
        "collection_id": collection_id,
        "tileset_ids": [],
        "source_href": "https://pub.example.com/style.json",
        "title": "Default",
        "is_default": True,
        "result": "ok",
        "notes": [],
    }


def _good_catalog(title: str) -> dict:
    return {
        "title": title,
        "source": "registry",
        "catalog_url": "https://pub.example.com/catalog.json",
        "stac_valid": True,
        "tileset_count": 1,
        "warnings": [],
    }


def _good_retired(collection_id: str, href: str) -> dict:
    return {
        "catalog": "cat",
        "collection_id": collection_id,
        "href": href,
        "removed": NOW_Z,
    }


def _good_previous_full() -> dict:
    return {
        "schema": 1,
        "generated": NOW_Z,
        "registry_generated": NOW_Z,
        "catalogs": {
            "cat": _good_catalog("Cat"),
            "other": _good_catalog("Other"),
        },
        "tilesets": {
            "cat/roads": _good_tileset("roads", "https://pub.example.com/roads.pmtiles"),
            "cat/trails": _good_tileset("trails", "https://pub.example.com/trails.pmtiles"),
        },
        "styles": {
            "cat/roads/default": _good_style("roads"),
            "cat/trails/default": _good_style("trails"),
        },
        "retired_ids": {
            "cat/old-a": _good_retired("old-a", "https://pub.example.com/old-a.pmtiles"),
            "cat/old-b": _good_retired("old-b", "https://pub.example.com/old-b.pmtiles"),
        },
        "warnings": [],
    }


#: (section, kind for record_shape_errors, damaged key, surviving sibling key)
KINDS = [
    ("catalogs", "catalog", "cat", "other"),
    ("tilesets", "tileset", "cat/roads", "cat/trails"),
    ("styles", "style", "cat/roads/default", "cat/trails/default"),
    ("retired_ids", "retired_id", "cat/old-a", "cat/old-b"),
]

def _hundred_deep_nested_list() -> list:
    nested: list = []
    cursor = nested
    for _ in range(100):
        cursor.append([])
        cursor = cursor[-1]
    return nested


#: A sentinel meaning "delete this member" rather than "set it to this
#: value" -- distinct from the real ``None`` the ruling also names.
_DELETE = object()

#: The eight poison values, plus the deletion case -- every shape the
#: ruling names, as (label, value) pairs.
POISON_VALUES: list[tuple[str, object]] = [
    ("none", None),
    ("empty-list", []),
    ("empty-dict", {}),
    ("empty-string", ""),
    ("zero", 0),
    ("true", True),
    ("1mb-string", "x" * (1024 * 1024)),
    ("100-deep-nested-list", _hundred_deep_nested_list()),
    ("deleted", _DELETE),
]


def _members_of(kind: str) -> list[str]:
    schema = manifest._full_manifest_schema()
    return list(schema["$defs"][kind]["required"])


@pytest.mark.parametrize(("section", "kind", "damaged_key", "sibling_key"), KINDS)
def test_every_member_poisoned_or_deleted_never_crashes_and_spares_the_sibling(
    section, kind, damaged_key, sibling_key
):
    baseline = _good_previous_full()
    without = copy.deepcopy(baseline)
    del without[section][damaged_key]
    checked_without, _ = manifest.checked_previous_full(without)

    for member in _members_of(kind):
        for poison_label, value in POISON_VALUES:
            poisoned = copy.deepcopy(baseline)
            if value is _DELETE:
                del poisoned[section][damaged_key][member]
            else:
                poisoned[section][damaged_key][member] = copy.deepcopy(value)
            label = f"{section}.{damaged_key}.{member} = {poison_label}"

            # The run completes: no exception from checked_previous_full.
            # ``record_shape_errors`` is the single source of truth for
            # whether THIS particular poisoned value is actually unsafe --
            # some (an empty string for a nullable title, "0" for an
            # already-zero fail_count) are legal values, not damage, and
            # the record rightly survives unchanged; the rest are dropped
            # with a warning. Either way nothing crashes and the sibling
            # is unaffected.
            expect_dropped = bool(
                manifest.record_shape_errors(kind, poisoned[section][damaged_key])
            )
            checked, warnings = manifest.checked_previous_full(poisoned)

            if expect_dropped:
                assert damaged_key not in checked[section], label
                assert warnings, label
            else:
                assert damaged_key in checked[section], label
                assert warnings == [], label
            assert checked[section][sibling_key] == checked_without[section][sibling_key], label
            # Every OTHER section is completely untouched by this one
            # record's damage.
            for other_section in ("catalogs", "tilesets", "styles", "retired_ids"):
                if other_section == section:
                    continue
                assert checked[other_section] == checked_without[other_section], (
                    label,
                    other_section,
                )


# ---------------------------------------------------------------------------
# Part A: the reviewer's own repro shapes, end to end through the REAL
# ``assemble_manifests`` -- proving layer (b) (the structural audit) holds:
# every one of these used to raise straight out of ``assemble_manifests``
# (KeyError/TypeError from ``gateway_entry`, ``previous_ids_mapping``, the
# ``catalogs_out`` carry-forward's ``dict(entry)``).
# ---------------------------------------------------------------------------

#: Seven previous tileset/catalog records, each broken exactly the way the
#: reviewer's repro broke it, alongside one good tileset and one good
#: catalog that must survive untouched.
_BAD_HEADERS = [
    pytest.param({}, id="header-empty-dict"),
    pytest.param({"tile_type": "mvt"}, id="header-partial-dict"),
    pytest.param([1, 2, 3], id="header-list"),
    pytest.param(None, id="header-none"),
    pytest.param("mvt", id="header-string"),
]


@pytest.mark.parametrize("bad_header", _BAD_HEADERS)
def test_a_previous_tileset_with_a_broken_header_does_not_abort_assemble_manifests(bad_header):
    previous = _good_previous_full()
    previous["tilesets"]["cat/roads"]["header"] = bad_header
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous,
        outcomes={},
        relevant_catalog_ids={"no-such-catalog"},  # every previous tileset: carried untouched
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat/roads" not in result.full["tilesets"]
    assert "cat/roads" not in result.gateway["vector"]
    assert "cat/trails" in result.full["tilesets"]
    assert "cat/trails" in result.gateway["vector"]
    assert any("invalid record shape" in w for w in result.warnings)


def test_a_previous_tileset_with_an_unhashable_href_does_not_abort_assemble_manifests():
    """``href`` a dict -- unhashable, so ``previous_ids_mapping`` and
    ``documents.build_lookup``'s ``by_href`` both raised ``TypeError``."""
    previous = _good_previous_full()
    previous["tilesets"]["cat/roads"]["href"] = {"nested": "dict"}
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous,
        outcomes={},
        relevant_catalog_ids={"no-such-catalog"},
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat/roads" not in result.full["tilesets"]
    assert "cat/trails" in result.full["tilesets"]
    from portolan_tiles_sync import documents

    lookup = documents.build_lookup(result.full, result.gateway, NOW_Z)
    assert all(isinstance(href, str) for href in lookup["by_href"])


@pytest.mark.parametrize(
    "bad_catalog_entry",
    [
        pytest.param("not an object", id="string"),
        pytest.param(["not", "an", "object"], id="list"),
        pytest.param(7, id="int"),
        pytest.param(None, id="none"),
    ],
)
def test_a_previous_catalog_entry_that_is_not_an_object_does_not_abort_assemble_manifests(
    bad_catalog_entry,
):
    """``dict(entry)`` on a string/list/int/``None`` previous catalog entry
    raised ``ValueError``/``TypeError`` in the ``catalogs_out`` carry-forward."""
    previous = _good_previous_full()
    previous["catalogs"]["cat"] = bad_catalog_entry
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous,
        outcomes={},
        relevant_catalog_ids={"no-such-catalog"},
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat" not in result.full["catalogs"]
    assert "other" in result.full["catalogs"]


def test_a_previous_retired_tileset_with_a_naive_retired_since_does_not_abort_assemble_manifests():
    """Review I4's second named call site, ``manifest.retire_record:207``:
    ``datetime.fromisoformat(previous["retired_since"])`` subtracted from the
    aware ``now_dt`` would raise ``TypeError`` for a naive ``retired_since``.
    ``_parseable_timestamp`` requiring an aware timestamp means
    ``checked_previous_full`` drops this record before ``retire_record`` is
    ever called with it, so the run completes with a warning instead."""
    previous = _good_previous_full()
    previous["tilesets"]["cat/roads"]["status"] = "retired"
    previous["tilesets"]["cat/roads"]["retired_since"] = "2026-10-01T00:00:00"  # naive
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous,
        outcomes={},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat/roads" not in result.full["tilesets"]
    assert "cat/trails" in result.full["tilesets"]
    assert any("cat/roads" in w and "invalid record shape" in w for w in result.warnings)


def test_a_previous_tileset_missing_status_and_last_probed_does_not_abort_prepare_manifests():
    """A record missing ``status``/``last_probed`` raised ``KeyError`` from
    deep inside the build (``_status_for_fail_count``, ``needs_probe``)."""
    previous = _good_previous_full()
    del previous["tilesets"]["cat/roads"]["status"]
    del previous["tilesets"]["cat/roads"]["last_probed"]
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous,
        outcomes={},
        relevant_catalog_ids={"no-such-catalog"},
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat/roads" not in result.full["tilesets"]
    assert "cat/trails" in result.full["tilesets"]
