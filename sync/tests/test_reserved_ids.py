"""Suffixes and reserved IDs (docs/contracts.md §1 "Suffixes and reserved
IDs" and §6 ``retired_ids``).

R1: an ID that has ever been published stays reserved for ever. A retired
tileset kept its entry for 30 days and then vanished, taking its
reservation with it -- so a different archive could be handed the ID a
client had cached, and would serve the wrong data under it. Its ID now
moves to ``retired_ids`` with its natural key and removal time, seeds the
used set for ever, and is given back if the same natural key reappears.

R2: the tileset ID and the style collection path of the same collection
could take opposite sides of one collision (different sort orders), and a
slot was forgotten whenever a collection published no style that run.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from portolan_tiles_sync import ids, manifest, styles
from portolan_tiles_sync.models import Catalog, Collection, StyleCandidate, TilesetCandidate
from portolan_tiles_sync.probe import Limiter, ProbeOutcome

DAY_ONE = datetime(2026, 1, 1, tzinfo=UTC)
CATALOG = Catalog(
    id="cat", title="C", href=None, status="valid", deprecated=False, stac_valid=True
)


def _iso(moment: datetime) -> str:
    return manifest.iso_z(moment)


def _candidate(collection_id: str, href: str) -> TilesetCandidate:
    return TilesetCandidate(
        catalog="cat",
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
    from _pmtiles_fixtures import build_archive

    from portolan_tiles_sync import pmtiles

    return ProbeOutcome(
        href=href,
        read_url=href,
        ok=True,
        status_code=206,
        accept_ranges=True,
        etag='"e"',
        last_modified=None,
        size=1,
        header=pmtiles.parse_header(build_archive()),
        version="abcdef012345",
        vector_layers=[{"id": "l"}],
        fail_reason=None,
    )


def _run(candidates, previous_full, moment):
    return manifest.assemble_manifests(
        all_catalogs=[CATALOG],
        candidates=candidates,
        previous_full=previous_full,
        outcomes={candidate.href: _ok(candidate.href) for candidate in candidates},
        relevant_catalog_ids=None,
        now=moment,
        now_iso=_iso(moment),
        crawl_warnings=[],
        registry_generated=None,
    )


# ---------------------------------------------------------------------------
# R1: retired_ids
# ---------------------------------------------------------------------------

OLD_HREF = "https://pub.example.com/old.pmtiles"
NEW_HREF = "https://pub.example.com/new.pmtiles"


def test_a_removed_retired_id_moves_to_retired_ids():
    first = _run([_candidate("roads", OLD_HREF)], None, DAY_ONE)
    assert list(first.full["tilesets"]) == ["cat/roads"]
    assert first.full["retired_ids"] == {}

    # The archive disappears: retired, then removed after 30 days.
    retired = _run([], first.full, DAY_ONE + timedelta(days=1))
    assert retired.full["tilesets"]["cat/roads"]["status"] == "retired"
    assert retired.full["retired_ids"] == {}

    removed = _run([], retired.full, DAY_ONE + timedelta(days=40))
    assert removed.full["tilesets"] == {}
    assert list(removed.full["retired_ids"]) == ["cat/roads"]
    entry = removed.full["retired_ids"]["cat/roads"]
    assert entry["catalog"] == "cat"
    assert entry["collection_id"] == "roads"
    assert entry["href"] == OLD_HREF
    assert entry["removed"] == _iso(DAY_ONE + timedelta(days=40))


def test_a_retired_id_is_taken_over_when_its_sole_archive_is_replaced():
    """Superseded by contracts.md §1's takeover rule (fix round 2, N1): a
    publisher who replaces a single-archive collection's file is a new
    natural key, but the collection itself is the same -- the id-
    collision-bump behaviour this test asserted before N1 is exactly what
    the ruling calls "wrong for a tile service" (a permanently incrementing
    suffix for an ordinary re-tile). ``cat/roads`` is now taken over (rule
    (b), "replaced": one archive this run, one unmatched retired record),
    and the reservation is given back, not kept."""
    first = _run([_candidate("roads", OLD_HREF)], None, DAY_ONE)
    retired = _run([], first.full, DAY_ONE + timedelta(days=1))
    removed = _run([], retired.full, DAY_ONE + timedelta(days=40))

    # The SAME collection replaces its sole archive with a different file.
    later = _run(
        [_candidate("roads", NEW_HREF)], removed.full, DAY_ONE + timedelta(days=41)
    )
    assert list(later.full["tilesets"]) == ["cat/roads"]
    assert later.full["tilesets"]["cat/roads"]["href"] == NEW_HREF
    assert any("takeover" in warning for warning in later.full["warnings"])
    assert "cat/roads" not in later.full["retired_ids"]


def test_a_reservation_survives_many_runs_until_taken_over():
    full = _run([_candidate("roads", OLD_HREF)], None, DAY_ONE).full
    full = _run([], full, DAY_ONE + timedelta(days=1)).full
    full = _run([], full, DAY_ONE + timedelta(days=40)).full
    for day in range(41, 50):
        full = _run([], full, DAY_ONE + timedelta(days=day)).full
        assert list(full["retired_ids"]) == ["cat/roads"]
    later = _run([_candidate("roads", NEW_HREF)], full, DAY_ONE + timedelta(days=60))
    assert list(later.full["tilesets"]) == ["cat/roads"]


def test_a_retired_id_is_never_given_to_an_unrelated_archive():
    """The structural takeover rules require exactly one unmatched
    previous record and exactly one unmatched fresh key (or a true
    single-archive replacement) -- when a collection's archive count
    doesn't shrink to one, two retired reservations are never resolved by
    guessing which new archive is "the same" one; both stay reserved and
    both new archives get ordinary fresh (multi-archive) ids."""
    first = _run(
        [
            _candidate("roads", "https://pub.example.com/old-a.pmtiles"),
            _candidate("roads", "https://pub.example.com/old-b.pmtiles"),
        ],
        None,
        DAY_ONE,
    )
    assert set(first.full["tilesets"]) == {"cat/roads/old-a", "cat/roads/old-b"}
    retired = _run([], first.full, DAY_ONE + timedelta(days=1))
    removed = _run([], retired.full, DAY_ONE + timedelta(days=40))
    assert set(removed.full["retired_ids"]) == {"cat/roads/old-a", "cat/roads/old-b"}

    # Two BRAND NEW, differently-named archives for the same collection --
    # still two archives this run, so neither structural rule applies.
    later = _run(
        [
            _candidate("roads", "https://pub.example.com/new-a.pmtiles"),
            _candidate("roads", "https://pub.example.com/new-b.pmtiles"),
        ],
        removed.full,
        DAY_ONE + timedelta(days=41),
    )
    assert set(later.full["tilesets"]) == {"cat/roads/new-a", "cat/roads/new-b"}
    assert set(later.full["retired_ids"]) == {"cat/roads/old-a", "cat/roads/old-b"}
    assert not any("takeover" in w for w in later.full["warnings"])


def test_the_same_natural_key_gets_its_id_back_and_leaves_retired_ids():
    first = _run([_candidate("roads", OLD_HREF)], None, DAY_ONE)
    retired = _run([], first.full, DAY_ONE + timedelta(days=1))
    removed = _run([], retired.full, DAY_ONE + timedelta(days=40))
    assert list(removed.full["retired_ids"]) == ["cat/roads"]

    back = _run([_candidate("roads", OLD_HREF)], removed.full, DAY_ONE + timedelta(days=41))
    assert list(back.full["tilesets"]) == ["cat/roads"]
    assert back.full["retired_ids"] == {}
    assert not any("collision" in warning for warning in back.full["warnings"])


def test_retired_ids_are_carried_forward_untouched_when_nothing_changes():
    full = _run([_candidate("roads", OLD_HREF)], None, DAY_ONE).full
    full = _run([], full, DAY_ONE + timedelta(days=1)).full
    full = _run([], full, DAY_ONE + timedelta(days=40)).full
    carried = _run([_candidate("other", NEW_HREF)], full, DAY_ONE + timedelta(days=41))
    assert carried.full["retired_ids"] == full["retired_ids"]


def test_retired_ids_are_rechecked_like_every_other_previous_identifier():
    previous = {
        "schema": 1,
        "catalogs": {},
        "tilesets": {},
        "styles": {},
        "retired_ids": {
            "cat/../escape": {
                "catalog": "cat",
                "collection_id": "x",
                "href": "h",
                "removed": _iso(DAY_ONE),
            },
            "cat/good": {
                "catalog": "cat",
                "collection_id": "good",
                "href": OLD_HREF,
                "removed": _iso(DAY_ONE),
            },
        },
    }
    checked, warnings = manifest.checked_previous_full(previous)
    assert list(checked["retired_ids"]) == ["cat/good"]
    assert warnings


def test_a_contradictory_retired_ids_entry_does_not_survive_the_next_run():
    """M6 (fix round 2): a ``retired_ids`` entry whose ID collides with a
    LIVE tileset id is contradictory input (hand-edited, or produced by an
    older build) -- the old deletion check only dropped an entry whose own
    natural key reappeared EXACTLY, so a contradictory entry under a
    DIFFERENT natural key was carried forward forever, even though its ID
    was never actually reserved for it (``retired_map``'s own seeding
    already excludes an id that collides with a live one -- the carried
    ``retired_ids`` output must use the same filter)."""
    previous = {
        "schema": 1,
        "catalogs": {},
        "tilesets": {
            "cat/roads": {
                "catalog": "cat",
                "collection_id": "roads",
                "collection_href": "https://pub.example.com/c.json",
                "title": "T",
                "description": None,
                "kind": "vector",
                "href": NEW_HREF,
                "read_url": NEW_HREF,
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
            },
        },
        "styles": {},
        "retired_ids": {
            # Contradictory: "cat/roads" is simultaneously a live tileset
            # ID (above) and claimed here under a DIFFERENT natural key.
            "cat/roads": {
                "catalog": "cat",
                "collection_id": "old-roads",
                "href": OLD_HREF,
                "removed": _iso(DAY_ONE),
            }
        },
    }
    result = _run([_candidate("roads", NEW_HREF)], previous, DAY_ONE + timedelta(days=1))
    assert "cat/roads" in result.full["tilesets"]
    assert "cat/roads" not in result.full["retired_ids"]

    # And it stays gone on a later run that touches nothing else.
    again = _run([_candidate("roads", NEW_HREF)], result.full, DAY_ONE + timedelta(days=2))
    assert "cat/roads" not in again.full["retired_ids"]


def test_a_fresh_manifest_always_has_a_retired_ids_section():
    result = _run([], None, DAY_ONE)
    assert result.full["retired_ids"] == {}


# ---------------------------------------------------------------------------
# R2: style collection paths agree with tileset IDs, and are sticky
# ---------------------------------------------------------------------------


def _collection(collection_id: str, href: str) -> Collection:
    return Collection(
        catalog="cat",
        id=collection_id,
        href="https://pub.example.com/c.json",
        title=None,
        description=None,
        license=None,
        tilesets=(_candidate(collection_id, href),),
        styles=(
            StyleCandidate(
                catalog="cat",
                collection_id=collection_id,
                collection_href="https://pub.example.com/c.json",
                asset_key="styles/default.json",
                href=f"https://pub.example.com/{collection_id}-style.json",
                title=None,
                is_default=True,
            ),
        ),
        raster_assets=(),
        zarr_assets=(),
    )


A_SPACE = "a b"
A_HYPHEN = "a-b"
#: The reviewer's pair: both sanitize to ``a-b``. Their archive URLs decide
#: which wins, and tileset IDs and style slots must agree on that.
PAIR_HREFS = {A_SPACE: "https://pub.example.com/zzz.pmtiles",
              A_HYPHEN: "https://pub.example.com/aaa.pmtiles"}


def test_tiles_and_styles_land_under_the_same_path_for_the_reviewers_pair():
    assert ids.collection_path(A_SPACE) == ids.collection_path(A_HYPHEN)
    candidates = [_candidate(cid, href) for cid, href in PAIR_HREFS.items()]
    assigned, _warnings = ids.assign_tileset_ids(candidates)
    slots, _slot_warnings = styles.assign_collection_paths(
        [_collection(cid, href) for cid, href in PAIR_HREFS.items()]
    )
    for collection_id, href in PAIR_HREFS.items():
        tileset_id = assigned[("cat", collection_id, href)]
        # The tileset ID is "cat/" + the collection path it was given.
        assert tileset_id == f"cat/{slots[('cat', collection_id)]}", collection_id


@pytest.mark.parametrize("order", [0, 1])
def test_the_agreement_does_not_depend_on_input_order(order):
    items = list(PAIR_HREFS.items())
    if order:
        items.reverse()
    assigned, _ = ids.assign_tileset_ids([_candidate(cid, href) for cid, href in items])
    slots, _ = styles.assign_collection_paths([_collection(cid, href) for cid, href in items])
    for collection_id, href in items:
        assert assigned[("cat", collection_id, href)] == f"cat/{slots[('cat', collection_id)]}"


def _build_styles(collections, previous_full=None, carry_styles=None):
    full = {
        "schema": 1,
        "generated": _iso(DAY_ONE),
        "tilesets": {},
        "styles": {},
        "warnings": [],
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await styles.build_styles(
                collections=collections,
                full=full,
                previous_full=previous_full,
                client=client,
                limiter=Limiter(),
                carry_styles=carry_styles or {},
            )

    asyncio.run(run())
    return full


def test_every_style_record_carries_its_collection_id():
    full = _build_styles([_collection("roads", OLD_HREF)])
    record = full["styles"]["cat/roads/default.json"]
    assert record["collection_id"] == "roads"
    # Even a rejected one (this fetch 404s).
    assert record["result"] == "rejected"


def test_a_previous_slot_is_recovered_from_the_style_records_collection_id():
    """Not through ``tileset_ids``: a rejected style has none, and the slot
    was forgotten whenever a collection published no style that run."""
    previous = {
        "tilesets": {},
        "styles": {
            "cat/a-b-2/default.json": {
                "result": "rejected",
                "notes": [],
                "tileset_ids": [],
                "collection_id": A_SPACE,
            }
        },
    }
    assert styles.previous_collection_paths(previous) == {("cat", A_SPACE): "a-b-2"}
    slots, _warnings = styles.assign_collection_paths(
        [_collection(A_SPACE, PAIR_HREFS[A_SPACE])],
        styles.previous_collection_paths(previous),
    )
    assert slots[("cat", A_SPACE)] == "a-b-2"


def test_previous_collection_paths_never_yields_a_path_keyed_spurious_entry():
    """Fix round 2, M7: ``previous_collection_paths`` used to
    ``setdefault`` a ``(catalog, path)`` key with an empty string before
    setting the real ``(catalog, collection_id)`` entry -- a dead line,
    since the empty-valued entries are filtered out at the end, but worth
    pinning so a future change cannot resurrect a spurious
    ``(catalog, "a-b-2")`` entry (the sanitized PATH, not a real collection
    id) alongside the real one."""
    previous = {
        "tilesets": {},
        "styles": {
            "cat/a-b-2/default.json": {
                "result": "rejected",
                "notes": [],
                "tileset_ids": [],
                "collection_id": A_SPACE,
            }
        },
    }
    result = styles.previous_collection_paths(previous)
    assert result == {("cat", A_SPACE): "a-b-2"}
    assert ("cat", "a-b-2") not in result


def test_a_slot_is_remembered_even_when_the_collection_published_no_style():
    previous = {
        "tilesets": {},
        "styles": {
            "cat/a-b-2/default.json": {
                "result": "rejected",
                "notes": [],
                "tileset_ids": [],
                "collection_id": A_SPACE,
            }
        },
    }
    full = _build_styles([_collection(A_SPACE, PAIR_HREFS[A_SPACE])], previous_full=previous)
    assert list(full["styles"]) == ["cat/a-b-2/default.json"]


# ---------------------------------------------------------------------------
# R2: a limited run carries forward the style records it did not process
# ---------------------------------------------------------------------------


def test_build_styles_carries_forward_the_records_it_was_given():
    carried = {
        "other/col/default.json": {
            "result": "ok",
            "notes": [],
            "tileset_ids": [],
            "collection_id": "col",
            "source_href": "https://pub.example.com/s.json",
            "title": None,
            "is_default": True,
        }
    }
    full = _build_styles([_collection("roads", OLD_HREF)], carry_styles=carried)
    assert sorted(full["styles"]) == ["cat/roads/default.json", "other/col/default.json"]
    assert full["styles"]["other/col/default.json"]["result"] == "ok"


def test_a_processed_record_overrides_a_carried_one():
    carried = {
        "cat/roads/default.json": {
            "result": "ok",
            "notes": ["stale"],
            "tileset_ids": [],
            "collection_id": "roads",
            "source_href": "https://pub.example.com/s.json",
            "title": None,
            "is_default": True,
        }
    }
    full = _build_styles([_collection("roads", OLD_HREF)], carry_styles=carried)
    assert full["styles"]["cat/roads/default.json"]["result"] == "rejected"


def test_previous_styles_outside_a_catalog_filter():
    previous = {
        "styles": {
            "wanted/col/default": {"result": "ok", "collection_id": "col"},
            "other/col/default": {"result": "ok", "collection_id": "col"},
            "third/col/default": {"result": "ok", "collection_id": "col"},
        }
    }
    outside = manifest.previous_styles_outside(previous, {"wanted"})
    assert sorted(outside) == ["other/col/default", "third/col/default"]
    assert manifest.previous_styles_outside(previous, None) == {}
    assert manifest.previous_styles_outside(None, {"wanted"}) == {}


def test_previous_styles_for_a_skipped_styles_run():
    previous = {"styles": {"cat/col/default": {"result": "ok", "collection_id": "col"}}}
    assert manifest.all_previous_styles(previous) == previous["styles"]
    assert manifest.all_previous_styles(None) == {}
