"""No identifier ever contains the substring ``..`` (docs/contracts.md §1:
"inside any segment every `.` that is adjacent to another `.` is replaced
by `_` (`roads..2024` → `roads__2024`)").

The edge function answers 404 for *any* URI containing ``..`` -- it is a
substring test, not a segment test (`edge/viewer-request.js`) -- so an
identifier that is legal under §1's old wording but holds `..` somewhere
inside a segment produced a published document at a URL the edge refuses
to route. Applies to collection paths, archive stems, style ids and admin
ids, all of which go through ``ids.sanitize_segment``.
"""

from __future__ import annotations

import pytest

from portolan_tiles_sync import ids

#: ``(raw, expected sanitized)`` -- the dots cases §1 now fixes.
DOT_CASES = [
    ("roads..2024", "roads__2024"),
    ("a..b..c", "a__b__c"),
    ("...", "___"),
    ("..", "__"),
    (".", "_"),
    ("a...b", "a___b"),
    ("....", "____"),
    ("a..", "a__"),
    ("..a", "__a"),
    ("a.b", "a.b"),  # a lone dot between characters is still legal
    ("v1.2.3", "v1.2.3"),
    ("roads.2024", "roads.2024"),
]


@pytest.mark.parametrize(("raw", "expected"), DOT_CASES)
def test_sanitize_segment_applies_the_dots_rule(raw, expected):
    assert ids.sanitize_segment(raw) == expected


@pytest.mark.parametrize(("raw", "_expected"), DOT_CASES)
def test_no_sanitized_segment_ever_contains_a_double_dot(raw, _expected):
    assert ".." not in ids.sanitize_segment(raw)


@pytest.mark.parametrize(
    "collection_id",
    [
        "roads..2024",
        "a/b..c/d",
        "../../../x",
        "a/../b",
        "..",
        "a..b/c..d",
        "x/./y",
        "....../deep",
    ],
)
def test_no_collection_path_ever_contains_a_double_dot(collection_id):
    path = ids.collection_path(collection_id)
    assert ".." not in path
    for segment in path.split("/"):
        assert segment not in ("", ".", "..")


def test_no_archive_stem_or_style_id_ever_contains_a_double_dot():
    assert ".." not in ids.archive_stem("https://e.example.com/roads..2024.pmtiles")
    assert ids.archive_stem("https://e.example.com/roads..2024.pmtiles") == "roads__2024"
    assert ".." not in ids.style_id("styles/dark..v2.json")
    assert ids.style_id("styles/dark..v2.json") == "dark__v2.json"
    assert ".." not in ids.style_id("..%2f..")


def test_the_dots_rule_keeps_identifiers_distinct():
    """Replacing dots must not merge two different ids into one: the rule
    is applied character by character, so ``a..b`` and ``a__b`` do collide
    -- which is exactly what the collision resolver is for -- but
    ``a..b`` and ``a..c`` stay distinct."""
    assert ids.sanitize_segment("a..b") == ids.sanitize_segment("a__b")
    assert ids.sanitize_segment("a..b") != ids.sanitize_segment("a..c")


def test_a_long_segment_with_dots_is_still_cut_to_two_hundred_characters():
    segment = ids.sanitize_segment("a.." * 100)
    assert len(segment) <= 200
    assert ".." not in segment
