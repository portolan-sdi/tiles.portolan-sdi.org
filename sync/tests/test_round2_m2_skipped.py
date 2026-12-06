"""Fix round 2, M2 (contracts.md §6 "Files the run could not write..."):

* ``full["skipped"]`` (>=1000 keys -> capped, with the true total in
  ``skipped_count``) names every site-bucket key the run INTENDED to write
  and could not -- distinct from an item dropped at intake, which never
  had a key to write at all.
* every guard warning from the write steps reaches ``full["warnings"]``,
  bounded at 200 entries per warning kind plus one "... and N more" line.
* ``publish --delete`` never removes a key listed in ``skipped``.
* more than 50 skipped keys, or more than 1% of the keys the run set out
  to write, is exit 5 with the manifests not written.

This file covers the mechanism (``guard.py``) directly; ``test_cli.py``-
and ``test_build_output_discipline.py``-style end-to-end coverage of the
exit-5 threshold lives alongside the CLI tests.
"""

from __future__ import annotations

import json

from _manifest_fixtures import build_full_and_gateway

from portolan_tiles_sync import documents, guard, manifest, ogcapi
from portolan_tiles_sync.publish import (
    incomplete_compat_catalog_prefixes_of,
    plan_deletions,
    skipped_keys_of,
)

# ---------------------------------------------------------------------------
# guard.item_guard: skipped / key
# ---------------------------------------------------------------------------


def test_item_guard_records_the_key_on_failure_when_skipped_is_given():
    warnings: list[str] = []
    skipped: list[str] = []
    with guard.item_guard(
        "tileset TileJSON", "cat/x", warnings, skipped=skipped, key="vector/cat/x/tilejson.json"
    ):
        raise KeyError("header")
    assert skipped == ["vector/cat/x/tilejson.json"]
    assert len(warnings) == 1


def test_item_guard_falls_back_to_item_id_when_no_key_is_given():
    warnings: list[str] = []
    skipped: list[str] = []
    with guard.item_guard("style file", "styles/cat/x/default.json", warnings, skipped=skipped):
        raise ValueError("boom")
    assert skipped == ["styles/cat/x/default.json"]


def test_item_guard_never_touches_skipped_on_success():
    warnings: list[str] = []
    skipped: list[str] = []
    with guard.item_guard("tileset TileJSON", "cat/x", warnings, skipped=skipped, key="k"):
        pass
    assert skipped == []
    assert warnings == []


def test_item_guard_skipped_defaults_to_none_and_is_never_required():
    """Every existing intake-level call site (no ``skipped=``) must keep
    working unchanged -- a mutation that made ``skipped`` required would
    break them all."""
    warnings: list[str] = []
    with guard.item_guard("collection", "x", warnings):
        raise ValueError("boom")
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# guard.item_guard / finish_counts: bounding warnings per kind
# ---------------------------------------------------------------------------


def test_a_per_kind_warning_list_is_capped_at_two_hundred_with_a_summary_line():
    warnings: list[str] = []
    counts: dict[str, int] = {}
    for i in range(5000):
        with guard.item_guard("tileset TileJSON", f"cat/{i}", warnings, counts=counts):
            raise KeyError("header")
    guard.finish_counts(counts, warnings)
    assert len(warnings) == 201
    assert warnings[-1] == "... and 4800 more 'tileset TileJSON' warnings of this kind"
    assert counts == {"tileset TileJSON": 5000}


def test_finish_counts_adds_nothing_when_nothing_overflowed():
    warnings: list[str] = []
    counts: dict[str, int] = {}
    for i in range(5):
        with guard.item_guard("catalog page", f"cat/{i}", warnings, counts=counts):
            raise KeyError("x")
    guard.finish_counts(counts, warnings)
    assert len(warnings) == 5


def test_two_different_kinds_are_capped_independently():
    warnings: list[str] = []
    counts: dict[str, int] = {}
    for i in range(250):
        with guard.item_guard("tileset TileJSON", f"a/{i}", warnings, counts=counts):
            raise KeyError("x")
    for i in range(10):
        with guard.item_guard("catalog index", f"b/{i}", warnings, counts=counts):
            raise KeyError("x")
    guard.finish_counts(counts, warnings)
    # 200 kept + 1 summary line for the first kind, 10 kept for the second.
    assert len(warnings) == 200 + 1 + 10
    assert any("tileset TileJSON" in w and "and 50 more" in w for w in warnings)


def test_mutation_without_counts_never_caps_and_never_summarizes():
    """The mutation that makes the capping test fail: drop ``counts=`` from
    the call. Pinned here so a regression is a clear, separate failure."""
    warnings: list[str] = []
    for i in range(300):
        with guard.item_guard("tileset TileJSON", f"cat/{i}", warnings):
            raise KeyError("header")
    assert len(warnings) == 300  # uncapped: this is the behaviour being bounded


# ---------------------------------------------------------------------------
# publish.py: --delete never removes a key listed in "skipped"
# ---------------------------------------------------------------------------


def test_plan_deletions_protects_a_key_listed_as_skipped():
    local_keys = {"vector/cat/a/tilejson.json": "h1"}
    previous_keys = {"vector/cat/a/tilejson.json", "vector/cat/b/tilejson.json"}
    # Without the skipped-keys protection, "vector/cat/b/tilejson.json" --
    # previously published, absent locally because this run's write of it
    # failed transiently -- looks exactly like a publisher's removal.
    deletions = plan_deletions(
        local_keys, previous_keys, skipped_keys=["vector/cat/b/tilejson.json"]
    )
    assert deletions == []


def test_plan_deletions_still_deletes_a_key_that_is_not_skipped():
    local_keys = {"vector/cat/a/tilejson.json": "h1"}
    previous_keys = {"vector/cat/a/tilejson.json", "vector/cat/gone/tilejson.json"}
    deletions = plan_deletions(
        local_keys, previous_keys, skipped_keys=["vector/cat/b/tilejson.json"]
    )
    assert deletions == ["vector/cat/gone/tilejson.json"]


def test_plan_deletions_default_skipped_keys_is_empty():
    local_keys: dict[str, str] = {}
    previous_keys = {"vector/cat/a/tilejson.json"}
    assert plan_deletions(local_keys, previous_keys) == ["vector/cat/a/tilejson.json"]


def test_skipped_keys_of_reads_the_manifest(tmp_path):
    (tmp_path / "manifest").mkdir()
    (tmp_path / "manifest" / "full.json").write_text(
        '{"schema": 1, "skipped": ["vector/cat/a/tilejson.json"], "skipped_count": 1}'
    )
    assert skipped_keys_of(tmp_path) == ["vector/cat/a/tilejson.json"]


def test_skipped_keys_of_is_empty_when_the_manifest_is_missing(tmp_path):
    assert skipped_keys_of(tmp_path) == []


def test_skipped_keys_of_is_empty_for_an_unparseable_manifest(tmp_path):
    (tmp_path / "manifest").mkdir()
    (tmp_path / "manifest" / "full.json").write_text("not json")
    assert skipped_keys_of(tmp_path) == []


# ---------------------------------------------------------------------------
# task-15 review round 2, F2: a catalog-level compat BUILD failure has no
# exact previously-written key list for ``skipped`` -- protect its whole
# wmts/ogc key prefix from deletion instead.
# ---------------------------------------------------------------------------


def test_plan_deletions_protects_a_failed_catalogs_compat_keys_but_not_others():
    # The failed catalog's previously published wmts/ogc keys must not be
    # deletion candidates; a genuinely stale OTHER catalog's still are.
    local_keys: set[str] = set()
    previous_keys = {
        "wmts/foo/1.0.0/WMTSCapabilities.xml",
        "ogc/foo/index.json",
        "wmts/bar/1.0.0/WMTSCapabilities.xml",
        "ogc/bar/index.json",
    }
    deletions = plan_deletions(
        local_keys,
        previous_keys,
        incomplete_compat_prefixes=["wmts/foo/", "ogc/foo/"],
    )
    assert deletions == sorted(
        {"wmts/bar/1.0.0/WMTSCapabilities.xml", "ogc/bar/index.json"}
    )


def test_plan_deletions_default_incomplete_compat_prefixes_is_empty():
    local_keys: set[str] = set()
    previous_keys = {"wmts/foo/1.0.0/WMTSCapabilities.xml"}
    assert plan_deletions(local_keys, previous_keys) == [
        "wmts/foo/1.0.0/WMTSCapabilities.xml"
    ]


def test_incomplete_compat_catalog_prefixes_of_reads_the_manifest(tmp_path):
    (tmp_path / "manifest").mkdir()
    (tmp_path / "manifest" / "full.json").write_text(
        '{"schema": 1, "incomplete_compat_catalogs": '
        '{"wmts": ["foo"], "ogc": ["foo", "baz"]}}'
    )
    assert sorted(incomplete_compat_catalog_prefixes_of(tmp_path)) == [
        "ogc/baz/",
        "ogc/foo/",
        "wmts/foo/",
    ]


def test_incomplete_compat_catalog_prefixes_of_is_empty_when_the_manifest_is_missing(
    tmp_path,
):
    assert incomplete_compat_catalog_prefixes_of(tmp_path) == []


def test_incomplete_compat_catalog_prefixes_of_is_empty_for_an_unparseable_manifest(
    tmp_path,
):
    (tmp_path / "manifest").mkdir()
    (tmp_path / "manifest" / "full.json").write_text("not json")
    assert incomplete_compat_catalog_prefixes_of(tmp_path) == []


def test_a_catalogs_failed_compat_build_protects_its_keys_from_deletion_end_to_end(
    tmp_path, monkeypatch
):
    # The test that matters (task-15 review round 2, F2): simulate a real
    # catalog whose OGC build raises, run it through write_documents, carry
    # the result into manifest/full.json the way cli.py does, then run the
    # actual publish-side deletion-candidate computation -- that catalog's
    # wmts/ogc keys must not be candidates, while another, genuinely stale
    # catalog's still are.
    full, gateway = build_full_and_gateway()
    real_landing_document = ogcapi.landing_document

    def flaky_landing_document(full_arg, catalog):
        if catalog == "unosat":
            raise RuntimeError("boom")
        return real_landing_document(full_arg, catalog)

    monkeypatch.setattr(ogcapi, "landing_document", flaky_landing_document)
    result = documents.write_documents(tmp_path, full, gateway)
    assert result.incomplete_compat_catalogs["ogc"] == ["unosat"]

    manifest.set_incomplete_compat_catalogs(full, result.incomplete_compat_catalogs)
    (tmp_path / "manifest").mkdir(exist_ok=True)
    (tmp_path / "manifest" / "full.json").write_text(json.dumps(full))

    previous_keys = {
        "ogc/unosat/index.json",  # the failed catalog's stale PREVIOUS copy.
        "ogc/retired-catalog-not-in-this-run/index.json",  # genuinely stale.
    }
    local_keys: set[str] = set()
    deletions = plan_deletions(
        local_keys,
        previous_keys,
        skipped_keys=skipped_keys_of(tmp_path),
        incomplete_compat_prefixes=incomplete_compat_catalog_prefixes_of(tmp_path),
    )
    assert deletions == ["ogc/retired-catalog-not-in-this-run/index.json"]


def test_a_failed_ogc_root_build_protects_its_three_keys_from_deletion_end_to_end(
    tmp_path, monkeypatch
):
    # task-15 review round 3: the 3 OGC root documents (ogc/index.json,
    # ogc/tileMatrixSets/index.json, ogc/tileMatrixSets/WebMercatorQuad/
    # index.json) are catalog-INDEPENDENT -- incomplete_compat_catalogs
    # (keyed by catalog) cannot protect them. They must land directly in
    # `skipped` instead, the same real pipeline as the F2 test above:
    # write_documents -> manifest.set_skipped -> a real full.json on disk
    # -> publish.plan_deletions.
    full, gateway = build_full_and_gateway()

    def flaky_root_document(full_arg):
        raise RuntimeError("boom")

    monkeypatch.setattr(ogcapi, "root_document", flaky_root_document)
    result = documents.write_documents(tmp_path, full, gateway)
    assert set(ogcapi.ROOT_DOCUMENT_KEYS) <= set(result.skipped)

    manifest.set_skipped(full, result.skipped)
    (tmp_path / "manifest").mkdir(exist_ok=True)
    (tmp_path / "manifest" / "full.json").write_text(json.dumps(full))

    previous_keys = {
        *ogcapi.ROOT_DOCUMENT_KEYS,  # the failed build's stale PREVIOUS copies.
        "ogc/retired-catalog-not-in-this-run/index.json",  # genuinely stale.
    }
    local_keys: set[str] = set()
    deletions = plan_deletions(
        local_keys,
        previous_keys,
        skipped_keys=skipped_keys_of(tmp_path),
        incomplete_compat_prefixes=incomplete_compat_catalog_prefixes_of(tmp_path),
    )
    assert deletions == ["ogc/retired-catalog-not-in-this-run/index.json"]
