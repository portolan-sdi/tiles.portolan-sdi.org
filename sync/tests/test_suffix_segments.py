"""A collision suffix never breaks the segment rule
(docs/contracts.md §1 "Suffixes and reserved IDs": "A collision suffix
(`-2`, `-3`, …) is added to the last segment and the result is passed
through the segment rule again, so a suffixed segment never exceeds 200
characters").

Appending ``-2`` to a segment already at the 200-character cap produced a
202-character segment -- an ID this job's own rule says cannot exist, and
one ``siteio``'s 240-byte-per-segment limit would eventually refuse.
"""

from __future__ import annotations

import pytest

from portolan_tiles_sync import ids, styles
from portolan_tiles_sync.models import Collection, StyleCandidate, TilesetCandidate

MAX_SEGMENT = 200


def _candidate(collection_id: str, href: str, *, catalog: str = "cat") -> TilesetCandidate:
    return TilesetCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href="https://pub.example.com/c.json",
        href=href,
        default_layers=(),
        title=None,
        description=None,
        license=None,
        attribution=None,
    )


def _collection(collection_id: str, *, catalog: str = "cat") -> Collection:
    href = f"https://pub.example.com/{abs(hash(collection_id)) % 10**6}.pmtiles"
    return Collection(
        catalog=catalog,
        id=collection_id,
        href="https://pub.example.com/c.json",
        title=None,
        description=None,
        license=None,
        tilesets=(_candidate(collection_id, href, catalog=catalog),),
        styles=(
            StyleCandidate(
                catalog=catalog,
                collection_id=collection_id,
                collection_href="https://pub.example.com/c.json",
                asset_key="styles/default.json",
                href="https://pub.example.com/s.json",
                title=None,
                is_default=True,
            ),
        ),
        raster_assets=(),
        zarr_assets=(),
    )


# ---------------------------------------------------------------------------
# tileset IDs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [2, 3, 10, 99, 1000])
def test_bumping_a_maximal_segment_keeps_it_within_the_segment_rule(n):
    at_the_cap = "a" * MAX_SEGMENT
    bumped = ids._bump(f"cat/{at_the_cap}", n)
    last = bumped.rsplit("/", 1)[-1]
    assert len(last) <= MAX_SEGMENT, len(last)
    # And it is still the segment rule's own output for itself.
    assert ids.sanitize_segment(last) == last


def test_bumping_is_deterministic_and_distinct_per_suffix():
    at_the_cap = "a" * MAX_SEGMENT
    bumps = [ids._bump(f"cat/{at_the_cap}", n) for n in range(2, 12)]
    assert bumps == [ids._bump(f"cat/{at_the_cap}", n) for n in range(2, 12)]
    assert len(set(bumps)) == len(bumps)


def test_a_real_collision_on_maximal_segments_yields_legal_distinct_ids():
    """Two collections whose sanitized paths collide at the 200-character
    cap: the loser's ID must still obey §1."""
    # Two DIFFERENT raw ids that sanitize to the same 200-character
    # segment: " " and "+" are both outside the allowed class and both
    # become "-", so each id sanitizes to ("a" * 199) + "-".
    body = "a" * (MAX_SEGMENT - 1)
    first = _candidate(body + " ", "https://pub.example.com/aaa.pmtiles")
    second = _candidate(body + "+", "https://pub.example.com/zzz.pmtiles")
    assert ids.collection_path(body + " ") == ids.collection_path(body + "+")
    assigned, warnings = ids.assign_tileset_ids([first, second])
    values = sorted(assigned.values())
    assert len(set(values)) == 2
    assert any("collision" in warning for warning in warnings)
    for tileset_id in values:
        for segment in tileset_id.split("/"):
            assert 0 < len(segment) <= MAX_SEGMENT
            assert ids.sanitize_segment(segment) == segment
            assert ".." not in segment


def test_avoiding_a_numeric_triplet_keeps_the_segment_rule():
    at_the_cap = "9" * MAX_SEGMENT
    tileset_id = ids._avoid_numeric_triplet(f"1/2/{at_the_cap}")
    last = tileset_id.rsplit("/", 1)[-1]
    assert len(last) <= MAX_SEGMENT
    assert ids.sanitize_segment(last) == last
    # The rule it exists for still holds: never three all-digit segments.
    assert not all(segment.isdigit() for segment in tileset_id.split("/")[-3:])


# ---------------------------------------------------------------------------
# style collection paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [2, 3, 10, 99])
def test_bumping_a_maximal_collection_path_segment_stays_legal(n):
    at_the_cap = "a" * MAX_SEGMENT
    bumped = styles._bump_last_segment(f"prefix/{at_the_cap}", n)
    last = bumped.rsplit("/", 1)[-1]
    assert len(last) <= MAX_SEGMENT
    assert ids.sanitize_segment(last) == last


def test_a_real_style_path_collision_on_maximal_segments_stays_legal():
    body = "a" * (MAX_SEGMENT - 1)
    assert ids.collection_path(body + " ") == ids.collection_path(body + "+")
    assigned, warnings = styles.assign_collection_paths(
        [_collection(body + " "), _collection(body + "+")]
    )
    paths = sorted(assigned.values())
    assert len(set(paths)) == 2
    assert any("collision" in warning for warning in warnings)
    for path in paths:
        for segment in path.split("/"):
            assert 0 < len(segment) <= MAX_SEGMENT
            assert ids.sanitize_segment(segment) == segment
            assert ".." not in segment
