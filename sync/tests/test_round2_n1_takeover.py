"""Fix round 2, N1 (contracts.md §1 "An ID follows its collection's
archive when the file moves or is renamed").

The reviewer measured: "a publisher who replaces roads-2024.pmtiles with
roads-2025.pmtiles under the same collection is a new natural key, finds
cat/roads reserved ... and gets cat/roads-2 -- permanently, and -3 the
year after. That is wrong for a tile service." The ruling implements
contracts.md §1's takeover rules exactly:

(a) *moved* -- same (catalog, collection id), same archive file name,
    exactly one unmatched previous record and one unmatched current key
    with that name;
(b) *replaced* -- the collection has exactly one archive this run and
    exactly one unmatched previous record (live or retired).

The taken-over record keeps its ID, ``first_seen`` and history;
``href``/``read_url`` update; the takeover is gated on a SUCCESSFUL probe
of the new URL -- until one succeeds, the old record stays exactly as it
was (old href included) and the takeover is not performed, with a
warning. The same two rules give an ID back from ``retired_ids``.

``test_reserved_ids.py`` already covers the retired_ids case (R1 x N1
interaction); this file covers the rest of the matrix, through the real
``manifest.assemble_manifests``.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

from _pmtiles_fixtures import build_archive

from portolan_tiles_sync import manifest, pmtiles
from portolan_tiles_sync.models import Catalog, TilesetCandidate
from portolan_tiles_sync.probe import ProbeOutcome

DAY_ONE = datetime(2026, 1, 1, tzinfo=UTC)
CATALOG = Catalog(
    id="cat", title="C", href=None, status="valid", deprecated=False, stac_valid=True
)

_HEADER = pmtiles.parse_header(build_archive())


def _iso(moment: datetime) -> str:
    return manifest.iso_z(moment)


def _candidate(collection_id: str, href: str, *, catalog: str = "cat") -> TilesetCandidate:
    return TilesetCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href="https://pub.example.com/c.json",
        href=href,
        default_layers=(),
        title="T",
        description=None,
        license=None,
        attribution=None,
    )


def _ok(href: str) -> ProbeOutcome:
    return ProbeOutcome(
        href=href,
        read_url=href,
        ok=True,
        status_code=206,
        accept_ranges=True,
        etag='"e"',
        last_modified=None,
        size=1,
        header=_HEADER,
        version="abcdef012345",
        vector_layers=[{"id": "l"}],
        fail_reason=None,
    )


def _fail(href: str) -> ProbeOutcome:
    return ProbeOutcome(
        href=href,
        read_url=href,
        ok=False,
        status_code=None,
        accept_ranges=None,
        etag=None,
        last_modified=None,
        size=None,
        header=None,
        version=None,
        vector_layers=None,
        fail_reason="connection refused",
    )


def _run(candidates, previous_full, moment, *, outcomes=None, catalogs=(CATALOG,)):
    if outcomes is None:
        outcomes = {c.href: _ok(c.href) for c in candidates}
    return manifest.assemble_manifests(
        all_catalogs=list(catalogs),
        candidates=candidates,
        previous_full=previous_full,
        outcomes=outcomes,
        relevant_catalog_ids=None,
        now=moment,
        now_iso=_iso(moment),
        crawl_warnings=[],
        registry_generated=None,
    )


# ---------------------------------------------------------------------------
# (a) moved: host move with the same file name, multi-archive collection
# ---------------------------------------------------------------------------


def test_host_move_with_the_same_file_name_in_a_multi_archive_collection():
    old_a = "https://old-host.example.com/roads.pmtiles"
    old_b = "https://old-host.example.com/trails.pmtiles"
    first = _run(
        [_candidate("hiking", old_a), _candidate("hiking", old_b)], None, DAY_ONE
    )
    assert set(first.full["tilesets"]) == {"cat/hiking/roads", "cat/hiking/trails"}

    # "roads" moves host; "trails" is untouched.
    new_a = "https://new-host.example.com/roads.pmtiles"
    second = _run(
        [_candidate("hiking", new_a), _candidate("hiking", old_b)],
        first.full,
        DAY_ONE + timedelta(days=1),
    )
    assert set(second.full["tilesets"]) == {"cat/hiking/roads", "cat/hiking/trails"}
    assert second.full["tilesets"]["cat/hiking/roads"]["href"] == new_a
    assert second.full["tilesets"]["cat/hiking/trails"]["href"] == old_b
    assert any("takeover" in w for w in second.full["warnings"])
    # first_seen (history) survives the takeover.
    assert (
        second.full["tilesets"]["cat/hiking/roads"]["first_seen"]
        == first.full["tilesets"]["cat/hiking/roads"]["first_seen"]
    )


def test_two_files_renamed_at_once_in_a_multi_archive_collection_is_no_takeover():
    old_a = "https://pub.example.com/roads.pmtiles"
    old_b = "https://pub.example.com/trails.pmtiles"
    first = _run(
        [_candidate("hiking", old_a), _candidate("hiking", old_b)], None, DAY_ONE
    )
    old_ids = set(first.full["tilesets"])

    new_a = "https://pub.example.com/paths.pmtiles"
    new_b = "https://pub.example.com/tracks.pmtiles"
    second = _run(
        [_candidate("hiking", new_a), _candidate("hiking", new_b)],
        first.full,
        DAY_ONE + timedelta(days=1),
    )
    new_ids = {
        tid for tid, rec in second.full["tilesets"].items() if rec["status"] != "retired"
    }
    # Fresh keys, not a continuation of the old ones.
    assert new_ids.isdisjoint(old_ids)
    assert not any("takeover" in w for w in second.full["warnings"])
    # The old ones are retired, not gone (30-day grace).
    for old_id in old_ids:
        assert second.full["tilesets"][old_id]["status"] == "retired"


# ---------------------------------------------------------------------------
# collection archive count changing shape
# ---------------------------------------------------------------------------


def test_one_archive_collection_becoming_two_keeps_the_originals_plain_id():
    href_a = "https://pub.example.com/a.pmtiles"
    first = _run([_candidate("roads", href_a)], None, DAY_ONE)
    assert list(first.full["tilesets"]) == ["cat/roads"]

    href_b = "https://pub.example.com/b.pmtiles"
    second = _run(
        [_candidate("roads", href_a), _candidate("roads", href_b)],
        first.full,
        DAY_ONE + timedelta(days=1),
    )
    assert set(second.full["tilesets"]) == {"cat/roads", "cat/roads/b"}
    assert second.full["tilesets"]["cat/roads"]["href"] == href_a
    assert not any("takeover" in w for w in second.full["warnings"])


def test_two_archives_becoming_one_keeps_the_survivors_own_id():
    href_a = "https://pub.example.com/a.pmtiles"
    href_b = "https://pub.example.com/b.pmtiles"
    first = _run(
        [_candidate("roads", href_a), _candidate("roads", href_b)], None, DAY_ONE
    )
    assert set(first.full["tilesets"]) == {"cat/roads/a", "cat/roads/b"}

    # Only "a" survives, unchanged -- an exact match, not a takeover.
    second = _run([_candidate("roads", href_a)], first.full, DAY_ONE + timedelta(days=1))
    assert second.full["tilesets"]["cat/roads/a"]["status"] == "ok"
    assert second.full["tilesets"]["cat/roads/b"]["status"] == "retired"
    assert not any("takeover" in w for w in second.full["warnings"])


# ---------------------------------------------------------------------------
# probe-gating
# ---------------------------------------------------------------------------


def test_takeover_is_not_performed_while_the_new_urls_probe_fails():
    old_href = "https://pub.example.com/roads-2024.pmtiles"
    first = _run([_candidate("roads", old_href)], None, DAY_ONE)
    old_record = first.full["tilesets"]["cat/roads"]

    new_href = "https://pub.example.com/roads-2025.pmtiles"
    new_candidate = _candidate("roads", new_href)
    second = _run(
        [new_candidate],
        first.full,
        DAY_ONE + timedelta(days=1),
        outcomes={new_href: _fail(new_href)},
    )
    # The old record stays EXACTLY as it was -- old href included.
    assert second.full["tilesets"]["cat/roads"] == old_record
    assert any(
        "takeover not performed" in w and "has not yet succeeded" in w
        for w in second.full["warnings"]
    )
    # The new candidate itself never succeeded, so it is not written.
    assert len(second.full["tilesets"]) == 1

    # Once the probe succeeds, the takeover completes.
    third = _run(
        [new_candidate],
        second.full,
        DAY_ONE + timedelta(days=2),
        outcomes={new_href: _ok(new_href)},
    )
    assert list(third.full["tilesets"]) == ["cat/roads"]
    assert third.full["tilesets"]["cat/roads"]["href"] == new_href
    assert third.full["tilesets"]["cat/roads"]["first_seen"] == old_record["first_seen"]


def test_a_pending_takeovers_old_record_is_never_retired_while_waiting():
    old_href = "https://pub.example.com/roads-2024.pmtiles"
    first = _run([_candidate("roads", old_href)], None, DAY_ONE)

    new_href = "https://pub.example.com/roads-2025.pmtiles"
    # Even 40 days later (past the ordinary 30-day retirement window), a
    # record with a pending takeover must not retire: it is not "gone",
    # it is waiting for its new URL to probe successfully.
    later = _run(
        [_candidate("roads", new_href)],
        first.full,
        DAY_ONE + timedelta(days=40),
        outcomes={new_href: _fail(new_href)},
    )
    assert later.full["tilesets"]["cat/roads"]["status"] == "ok"
    assert later.full["tilesets"]["cat/roads"]["href"] == old_href


# ---------------------------------------------------------------------------
# a rename that makes the DESIRED id differ -- the id itself stays
# ---------------------------------------------------------------------------


def test_a_rename_that_changes_the_desired_id_does_not_change_the_actual_id():
    """A multi-archive-style id ("cat/roads/orig", from when this
    collection had a sibling archive long since gone) is kept by takeover
    even though a FRESH assignment for the single remaining archive today
    would desire the single-archive form ("cat/roads") instead -- the
    desired id differs from the kept one, and the kept one wins."""
    old_href = "https://pub.example.com/orig.pmtiles"
    previous = {
        "schema": 1,
        "generated": _iso(DAY_ONE),
        "registry_generated": None,
        "catalogs": {},
        "tilesets": {
            "cat/roads/orig": {
                "catalog": "cat",
                "collection_id": "roads",
                "collection_href": "https://pub.example.com/c.json",
                "title": "T",
                "description": None,
                "kind": "vector",
                "href": old_href,
                "read_url": old_href,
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
                "first_seen": _iso(DAY_ONE),
                "last_ok": _iso(DAY_ONE),
                "last_probed": _iso(DAY_ONE),
                "fail_count": 0,
                "fail_reason": None,
                "retired_since": None,
                "styles": [],
            }
        },
        "styles": {},
        "retired_ids": {},
        "warnings": [],
    }

    renamed_href = "https://pub.example.com/zzz-renamed.pmtiles"
    result = _run(
        [_candidate("roads", renamed_href)], previous, DAY_ONE + timedelta(days=1)
    )
    # A fresh assignment for this one archive would desire "cat/roads"
    # (single-archive form) -- takeover keeps "cat/roads/orig" instead.
    assert list(result.full["tilesets"]) == ["cat/roads/orig"]
    assert result.full["tilesets"]["cat/roads/orig"]["href"] == renamed_href
    assert any("takeover" in w for w in result.full["warnings"])


# ---------------------------------------------------------------------------
# determinism
# ---------------------------------------------------------------------------


def test_takeover_resolution_is_order_independent_across_thirty_shuffles():
    """Six INDEPENDENT single-archive collections, each replaced by a
    renamed file in the same run -- six simultaneous takeovers. Shuffling
    the order of ``candidates`` (and of the previous manifest's own
    ``tilesets`` dict) must never change which ID survives for which."""
    old_hrefs = [f"https://pub.example.com/archive-{i}.pmtiles" for i in range(6)]
    first = _run(
        [_candidate(f"roads-{i}", old_hrefs[i]) for i in range(6)], None, DAY_ONE
    )
    assert len(first.full["tilesets"]) == 6

    new_hrefs = [f"https://pub.example.com/renamed-{i}.pmtiles" for i in range(6)]
    rng = random.Random(42)
    baseline = None
    for _ in range(30):
        order = list(range(6))
        rng.shuffle(order)
        shuffled_candidates = [_candidate(f"roads-{i}", new_hrefs[i]) for i in order]
        shuffled_previous = {
            **first.full,
            "tilesets": dict(
                sorted(first.full["tilesets"].items(), key=lambda _: rng.random())
            ),
        }
        result = _run(shuffled_candidates, shuffled_previous, DAY_ONE + timedelta(days=1))
        if baseline is None:
            baseline = result.full["tilesets"]
        else:
            assert result.full["tilesets"] == baseline, order
        # Every archive took over its own old id (same index).
        for i in range(6):
            assert result.full["tilesets"][f"cat/roads-{i}"]["href"] == new_hrefs[i]


def test_the_published_id_never_changes_across_rename_rename_move_disappear_reappear():
    href_1 = "https://host-a.example.com/roads-2023.pmtiles"
    run1 = _run([_candidate("roads", href_1)], None, DAY_ONE)
    assert list(run1.full["tilesets"]) == ["cat/roads"]

    # rename
    href_2 = "https://host-a.example.com/roads-2024.pmtiles"
    run2 = _run([_candidate("roads", href_2)], run1.full, DAY_ONE + timedelta(days=1))
    assert list(run2.full["tilesets"]) == ["cat/roads"]

    # rename again
    href_3 = "https://host-a.example.com/roads-2025.pmtiles"
    run3 = _run([_candidate("roads", href_3)], run2.full, DAY_ONE + timedelta(days=2))
    assert list(run3.full["tilesets"]) == ["cat/roads"]

    # move host, same file name
    href_4 = "https://host-b.example.com/roads-2025.pmtiles"
    run4 = _run([_candidate("roads", href_4)], run3.full, DAY_ONE + timedelta(days=3))
    assert list(run4.full["tilesets"]) == ["cat/roads"]

    # disappear
    run5 = _run([], run4.full, DAY_ONE + timedelta(days=4))
    assert run5.full["tilesets"]["cat/roads"]["status"] == "retired"

    # reappear (same natural key as run4 -- exact match, not a takeover)
    run6 = _run([_candidate("roads", href_4)], run5.full, DAY_ONE + timedelta(days=5))
    assert list(run6.full["tilesets"]) == ["cat/roads"]
    assert run6.full["tilesets"]["cat/roads"]["status"] == "ok"
    original_first_seen = run1.full["tilesets"]["cat/roads"]["first_seen"]
    assert run6.full["tilesets"]["cat/roads"]["first_seen"] == original_first_seen
