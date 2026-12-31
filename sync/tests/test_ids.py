"""Unit tests for every identifier rule in docs/contracts.md §1."""

from __future__ import annotations

import hashlib
import itertools

import pytest

from portolan_tiles_sync.ids import (
    archive_stem,
    assign_tileset_ids,
    collapse_dot_runs,
    collection_path,
    is_valid_catalog_id,
    is_valid_segment,
    natural_key,
    sanitize_segment,
    style_id,
)
from portolan_tiles_sync.models import TilesetCandidate


def make_candidate(
    catalog: str = "cat",
    collection_id: str = "col",
    href: str = "https://example.com/a.pmtiles",
    collection_href: str = "https://example.com/collection.json",
) -> TilesetCandidate:
    return TilesetCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href=collection_href,
        href=href,
        default_layers=(),
        title=None,
        description=None,
        license=None,
        attribution=None,
    )


# --- sanitize_segment --------------------------------------------------------


def test_sanitize_segment_keeps_allowed_characters():
    assert sanitize_segment("abc.XYZ_09~:-") == "abc.XYZ_09~:-"


def test_sanitize_segment_replaces_other_characters():
    assert sanitize_segment("a b/c!d") == "a-b-c-d"


def test_sanitize_segment_keeps_colon_for_geoconnex_style_ids():
    # 38 geoconnex collection IDs contain ':' today; it is an allowed character.
    assert sanitize_segment("wwdh:usbr:rise") == "wwdh:usbr:rise"


# --- sanitize_segment: length bound (contracts.md §1 rule A) ------------------------


def test_sanitize_segment_leaves_a_200_char_segment_unchanged():
    segment = "a" * 200
    assert sanitize_segment(segment) == segment


def test_sanitize_segment_truncates_a_250_char_segment_to_200():
    segment = "a" * 250
    result = sanitize_segment(segment)
    assert len(result) == 200
    digest = hashlib.sha256(segment.encode("utf-8")).hexdigest()[:8]
    assert result == f"{segment[:191]}-{digest}"


def test_sanitize_segment_truncation_is_sensitive_to_characters_past_the_cut():
    # Two 250-char segments that share the same first 191 characters must not
    # collide: the hash covers the *full* sanitized segment, not just the
    # truncated prefix.
    shared_prefix = "a" * 191
    segment_a = shared_prefix + "b" * 59
    segment_b = shared_prefix + "c" * 59
    result_a = sanitize_segment(segment_a)
    result_b = sanitize_segment(segment_b)
    assert result_a != result_b
    assert result_a.startswith(shared_prefix + "-")
    assert result_b.startswith(shared_prefix + "-")


def test_sanitize_segment_hashes_the_sanitized_form_not_the_raw_input():
    # A 250-char segment containing characters that get replaced: the hash
    # must be computed over the *sanitized* (post-replacement) string.
    raw = "a!" * 125  # 250 chars, sanitizes to "a-" * 125
    expected_sanitized = "a-" * 125  # already only allowed characters
    digest = hashlib.sha256(expected_sanitized.encode("utf-8")).hexdigest()[:8]
    result = sanitize_segment(raw)
    assert len(result) == 200
    assert result == f"{expected_sanitized[:191]}-{digest}"


# --- sanitize_segment: dot-only segments (contracts.md §1 new sentence) -----


def test_sanitize_segment_single_dot_becomes_underscore():
    assert sanitize_segment(".") == "_"


def test_sanitize_segment_double_dot_becomes_double_underscore():
    assert sanitize_segment("..") == "__"


def test_sanitize_segment_triple_dot_becomes_triple_underscore():
    assert sanitize_segment("...") == "___"


def test_sanitize_segment_empty_input_stays_empty():
    # Empty is handled by the "no usable segment" fallback at the call
    # sites (collection_path, archive_stem, style_id), not here.
    assert sanitize_segment("") == ""


def test_sanitize_segment_mixed_dots_and_other_chars_is_not_dot_only():
    # "a." is not "made only of dots" -- only the disallowed-character
    # substitution applies.
    assert sanitize_segment("a.") == "a."


def test_sanitize_segment_adjacent_dots_in_the_middle_become_underscores():
    # contracts.md §1: the substring ".." never survives sanitization,
    # wherever in the segment it falls -- a publisher's own depth-band
    # naming (openlandmap-ecodatacube's "b0cm..20cm") is real-world data
    # for this, not a contrived case.
    assert sanitize_segment("roads..2024") == "roads__2024"
    assert sanitize_segment("b0cm..20cm") == "b0cm__20cm"


# --- collapse_dot_runs (the single home of the "no substring .." rule) -------


def test_collapse_dot_runs_leaves_lone_dots_alone():
    assert collapse_dot_runs("a.b.c") == "a.b.c"


def test_collapse_dot_runs_collapses_a_run_to_the_same_length():
    assert collapse_dot_runs("a..b") == "a__b"
    assert collapse_dot_runs("a...b") == "a___b"


def test_collapse_dot_runs_handles_dot_only_strings():
    assert collapse_dot_runs(".") == "_"
    assert collapse_dot_runs("..") == "__"


def test_collapse_dot_runs_never_leaves_the_substring_dotdot():
    for raw in (".", "..", "...", "a.", "a..b", "b0cm..20cm", ".a.", "..a..", ""):
        assert ".." not in collapse_dot_runs(raw)


# --- collection_path ----------------------------------------------------------


def test_collection_path_keeps_slashes():
    assert collection_path("a/b/c") == "a/b/c"


def test_collection_path_sanitizes_each_segment_independently():
    assert collection_path("a b/c!d/e") == "a-b/c-d/e"


def test_collection_path_drops_empty_segments():
    assert collection_path("/a//b/") == "a/b"


def test_collection_path_four_level_unosat_id_unchanged():
    four_level = "tropical-cyclones/2018/tc20180209ton/tc20180209ton-other-polygons"
    assert collection_path(four_level) == four_level


def test_collection_path_geoconnex_colon_id_unchanged():
    assert collection_path("wwdh:usbr:rise") == "wwdh:usbr:rise"


def test_collection_path_dot_only_segment_has_dots_replaced():
    assert collection_path("a/../b") == "a/__/b"


def test_collection_path_no_usable_segment_becomes_underscore():
    assert collection_path("") == "_"
    assert collection_path("///") == "_"


# --- archive_stem --------------------------------------------------------------


def test_archive_stem_strips_suffix_and_directory():
    assert archive_stem("https://host/dir/sub/My_Archive.pmtiles") == "My_Archive"


def test_archive_stem_handles_relative_path():
    assert archive_stem("./chips.pmtiles") == "chips"


def test_archive_stem_sanitizes_invalid_characters():
    assert archive_stem("https://host/a b.pmtiles") == "a-b"


def test_archive_stem_truncates_a_long_name():
    long_name = "a" * 250
    result = archive_stem(f"https://host/{long_name}.pmtiles")
    assert len(result) == 200
    digest = hashlib.sha256(long_name.encode("utf-8")).hexdigest()[:8]
    assert result == f"{long_name[:191]}-{digest}"


def test_archive_stem_dot_only_name_has_dots_replaced():
    # ".....pmtiles": the ".pmtiles" suffix strip consumes one of the five
    # dots, leaving a dot-only name of four dots.
    assert archive_stem("https://host/.....pmtiles") == "____"


def test_archive_stem_empty_name_becomes_underscore():
    assert archive_stem("https://host/dir/") == "_"


# --- style_id --------------------------------------------------------------


def test_style_id_strips_leading_styles_prefix():
    assert style_id("styles/default") == "default"


def test_style_id_without_prefix_is_kept():
    assert style_id("style") == "style"
    assert style_id("style_default") == "style_default"


def test_style_id_is_one_segment_internal_slash_becomes_dash():
    assert style_id("styles/sub/default") == "sub-default"


def test_style_id_truncates_a_long_key():
    long_key = "a" * 250
    result = style_id(f"styles/{long_key}")
    assert len(result) == 200
    digest = hashlib.sha256(long_key.encode("utf-8")).hexdigest()[:8]
    assert result == f"{long_key[:191]}-{digest}"


def test_style_id_dot_only_key_has_dots_replaced():
    assert style_id("styles/..") == "__"


def test_style_id_empty_key_becomes_underscore():
    assert style_id("styles/") == "_"
    assert style_id("") == "_"


# --- is_valid_catalog_id --------------------------------------------------------


def test_is_valid_catalog_id_rejects_x_prefix():
    assert is_valid_catalog_id("x-my-source") is False


def test_is_valid_catalog_id_accepts_normal_id():
    assert is_valid_catalog_id("hydroatlas-mirror") is True


# --- assign_tileset_ids: base shape --------------------------------------------


def test_single_archive_collection_gets_catalog_slash_collection_path():
    candidate = make_candidate(catalog="geoconnex", collection_id="wwdh:usbr:rise")
    assigned, warnings = assign_tileset_ids([candidate])
    assert assigned[natural_key(candidate)] == "geoconnex/wwdh:usbr:rise"
    assert warnings == []


def test_multi_archive_collection_appends_archive_stem():
    a = make_candidate(
        catalog="global-data",
        collection_id="wri_trazo_ml_2023",
        href="https://host/chips.pmtiles",
    )
    b = make_candidate(
        catalog="global-data",
        collection_id="wri_trazo_ml_2023",
        href="https://host/fields.pmtiles",
    )
    assigned, warnings = assign_tileset_ids([a, b])
    assert assigned[natural_key(a)] == "global-data/wri_trazo_ml_2023/chips"
    assert assigned[natural_key(b)] == "global-data/wri_trazo_ml_2023/fields"
    assert warnings == []


def test_hydroatlas_basinatlas_twelve_plus_archives_each_get_their_own_id():
    candidates = [
        make_candidate(
            catalog="hydroatlas-mirror",
            collection_id="hydroatlas/basinatlas",
            href=f"https://host/lev{n:02d}.pmtiles",
        )
        for n in range(1, 13)
    ]
    assigned, warnings = assign_tileset_ids(candidates)
    ids = {assigned[natural_key(c)] for c in candidates}
    assert len(ids) == 12
    assert all(i.startswith("hydroatlas-mirror/hydroatlas/basinatlas/lev") for i in ids)
    assert warnings == []


def test_same_archive_url_from_two_collections_gets_distinct_ids():
    shared_href = "https://host/shared.pmtiles"
    a = make_candidate(catalog="cat", collection_id="col-a", href=shared_href)
    b = make_candidate(catalog="cat", collection_id="col-b", href=shared_href)
    assigned, _warnings = assign_tileset_ids([a, b])
    assert assigned[natural_key(a)] == "cat/col-a"
    assert assigned[natural_key(b)] == "cat/col-b"
    assert assigned[natural_key(a)] != assigned[natural_key(b)]


# --- assign_tileset_ids: stickiness --------------------------------------------


def test_sticky_id_is_reused_from_previous_manifest():
    candidate = make_candidate(catalog="cat", collection_id="col", href="https://host/a.pmtiles")
    previous = {natural_key(candidate): "cat/col/legacy-name"}
    assigned, warnings = assign_tileset_ids([candidate], previous=previous)
    assert assigned[natural_key(candidate)] == "cat/col/legacy-name"
    assert warnings == []


def test_sticky_id_is_kept_even_when_archive_count_changed():
    # Previously this collection had one archive; now it has two. The archive
    # that was already in the manifest keeps its old (shorter) ID.
    old = make_candidate(catalog="cat", collection_id="col", href="https://host/old.pmtiles")
    new = make_candidate(catalog="cat", collection_id="col", href="https://host/new.pmtiles")
    previous = {natural_key(old): "cat/col"}
    assigned, warnings = assign_tileset_ids([old, new], previous=previous)
    assert assigned[natural_key(old)] == "cat/col"
    assert assigned[natural_key(new)] == "cat/col/new"
    assert warnings == []


def test_previous_manifest_with_duplicate_ids_raises_value_error():
    # A corrupt (e.g. hand-edited) previous manifest where two distinct
    # natural keys were given the same tileset ID must not be silently
    # guessed at; it must fail loudly, whether or not either key is among
    # this run's candidates.
    key_a = ("cat", "col-a", "https://host/a.pmtiles")
    key_b = ("cat", "col-b", "https://host/b.pmtiles")
    previous = {key_a: "cat/dup", key_b: "cat/dup"}
    with pytest.raises(ValueError) as exc_info:
        assign_tileset_ids([], previous=previous)
    message = str(exc_info.value)
    assert "cat/dup" in message
    assert repr(key_a) in message
    assert repr(key_b) in message


def test_previous_manifest_without_duplicates_still_works():
    key_a = ("cat", "col-a", "https://host/a.pmtiles")
    key_b = ("cat", "col-b", "https://host/b.pmtiles")
    previous = {key_a: "cat/col-a", key_b: "cat/col-b"}
    a = make_candidate(catalog="cat", collection_id="col-a", href="https://host/a.pmtiles")
    assigned, warnings = assign_tileset_ids([a], previous=previous)
    assert assigned[natural_key(a)] == "cat/col-a"
    assert warnings == []


# --- assign_tileset_ids: collision resolution --------------------------------------------


def test_collision_resolved_by_ordering_contenders_by_archive_url():
    # "col" and "col/" both sanitize to the collection path "col" (a trailing
    # slash splits into an empty segment, which is dropped) -> a genuine
    # collision between two distinct collection IDs on the same tileset ID.
    a = make_candidate(catalog="cat", collection_id="col", href="https://host/b.pmtiles")
    b = make_candidate(catalog="cat", collection_id="col/", href="https://host/a.pmtiles")
    assigned, warnings = assign_tileset_ids([a, b])
    # "a.pmtiles" sorts first, so collection "col/" (href a.pmtiles) keeps
    # "cat/col" and collection "col" (href b.pmtiles) is bumped to "cat/col-2".
    assert assigned[natural_key(b)] == "cat/col"
    assert assigned[natural_key(a)] == "cat/col-2"
    assert len(warnings) == 1
    assert "cat/col" in warnings[0]


def test_collision_resolution_assigns_sequential_suffixes_for_three_way_collision():
    a = make_candidate(catalog="cat", collection_id="col", href="https://host/1.pmtiles")
    b = make_candidate(catalog="cat", collection_id="col/", href="https://host/2.pmtiles")
    c = make_candidate(catalog="cat", collection_id="col//", href="https://host/3.pmtiles")
    assigned, warnings = assign_tileset_ids([a, b, c])
    assert assigned[natural_key(a)] == "cat/col"
    assert assigned[natural_key(b)] == "cat/col-2"
    assert assigned[natural_key(c)] == "cat/col-3"
    assert len(warnings) == 2


def test_sticky_id_wins_collision_even_when_fresh_candidates_href_sorts_first():
    # Reviewer finding 1: "x" already owns "cat/col" from a previous run. Its
    # href ('.../z.pmtiles') sorts *after* the fresh collection "y"'s href
    # ('.../a.pmtiles'). Sorting contenders by href alone (with no priority
    # for the sticky owner) would let "y" steal "cat/col" and bump "x" to
    # "cat/col-2" -- that is backwards. Stickiness must win unconditionally.
    x = make_candidate(catalog="cat", collection_id="col/", href="https://host/z.pmtiles")
    y = make_candidate(catalog="cat", collection_id="col", href="https://host/a.pmtiles")
    previous = {natural_key(x): "cat/col"}
    assigned, warnings = assign_tileset_ids([x, y], previous=previous)
    assert assigned[natural_key(x)] == "cat/col"
    assert assigned[natural_key(y)] == "cat/col-2"
    assert len(warnings) == 1
    key_y = natural_key(y)
    assert repr(key_y) in warnings[0]
    assert "cat/col" in warnings[0]
    assert "cat/col-2" in warnings[0]


def test_fresh_key_bumped_when_desired_id_reserved_by_absent_previous_owner():
    # Rule B: every ID in the previous manifest is reserved for its natural
    # key even if that key is absent from this run's candidates entirely (it
    # may be retired and still served).
    absent_owner_key = ("cat", "retired-collection", "https://host/retired.pmtiles")
    previous = {absent_owner_key: "cat/col"}
    y = make_candidate(catalog="cat", collection_id="col", href="https://host/y.pmtiles")
    assigned, warnings = assign_tileset_ids([y], previous=previous)
    assert assigned[natural_key(y)] == "cat/col-2"
    assert len(warnings) == 1
    assert "cat/col-2" in warnings[0]
    assert "cat/col" in warnings[0]


def test_cross_group_bump_collision_against_a_natural_desired_id_still_warns():
    # Reviewer finding 2: "b" bumps to "cat/col-2" to avoid colliding with
    # "a". A third, unrelated candidate "c" naturally wants "cat/col-2" by
    # sanitization alone (its collection ID already is "col-2"); it must be
    # bumped further AND a warning must be recorded for it too -- not just
    # for "b".
    a = make_candidate(catalog="cat", collection_id="col", href="https://host/1.pmtiles")
    b = make_candidate(catalog="cat", collection_id="col/", href="https://host/2.pmtiles")
    c = make_candidate(catalog="cat", collection_id="col-2", href="https://host/3.pmtiles")
    assigned, warnings = assign_tileset_ids([a, b, c])
    assert assigned[natural_key(a)] == "cat/col"
    assert assigned[natural_key(b)] == "cat/col-2"
    assert assigned[natural_key(c)] == "cat/col-2-2"
    assert len(warnings) == 2
    warning_for_c = next(w for w in warnings if repr(natural_key(c)) in w)
    assert "cat/col-2" in warning_for_c
    assert "cat/col-2-2" in warning_for_c


def test_sticky_assignment_is_independent_of_input_order():
    x = make_candidate(catalog="cat", collection_id="col/", href="https://host/z.pmtiles")
    y = make_candidate(catalog="cat", collection_id="col", href="https://host/a.pmtiles")
    previous = {natural_key(x): "cat/col"}
    results = []
    for ordering in itertools.permutations([x, y]):
        assigned, _warnings = assign_tileset_ids(list(ordering), previous=previous)
        results.append(assigned)
    assert all(r == results[0] for r in results)


def test_fresh_only_collision_assignment_is_independent_of_input_order():
    a = make_candidate(catalog="cat", collection_id="col", href="https://host/1.pmtiles")
    b = make_candidate(catalog="cat", collection_id="col/", href="https://host/2.pmtiles")
    c = make_candidate(catalog="cat", collection_id="col//", href="https://host/3.pmtiles")
    results = []
    for ordering in itertools.permutations([a, b, c]):
        assigned, _warnings = assign_tileset_ids(list(ordering))
        results.append(assigned)
    assert all(r == results[0] for r in results)


# --- assign_tileset_ids: three-numeric-segments rule --------------------------------------------


def test_id_ending_in_three_numeric_segments_gets_t_suffix():
    candidate = make_candidate(
        catalog="unosat", collection_id="2018/09/10", href="https://host/x.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([candidate])
    assert assigned[natural_key(candidate)] == "unosat/2018/09/10-t"


def test_id_with_only_two_numeric_segments_is_untouched():
    candidate = make_candidate(
        catalog="unosat", collection_id="tropical-cyclones/2018", href="https://host/x.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([candidate])
    assert assigned[natural_key(candidate)] == "unosat/tropical-cyclones/2018"


def test_three_numeric_segments_rule_applies_after_archive_stem_is_appended():
    # Multi-archive form: catalog/collection/archive-stem. If the archive stem
    # is itself numeric and the collection path ends in a numeric segment too,
    # the rule must still catch the resulting three-numeric-segment tail.
    a = make_candidate(
        catalog="cat", collection_id="2020/01", href="https://host/02.pmtiles"
    )
    b = make_candidate(
        catalog="cat", collection_id="2020/01", href="https://host/03.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([a, b])
    assert assigned[natural_key(a)] == "cat/2020/01/02-t"
    assert assigned[natural_key(b)] == "cat/2020/01/03-t"


# --- version-shaped final segment guard (PR #19 review, finding 2) ---------
#
# The gateway's versioned-route disambiguation (contracts.md §2) commits to
# the versioned interpretation whenever a candidate id (the path with its
# final version-shaped segment stripped) names a live tileset. That is only
# ever safe because no live tileset id's OWN final segment can look like a
# version token (``^[0-9a-f]{12}$``) -- otherwise two different URLs could
# both resolve to the SAME tileset, one of them wrongly immutable. These
# tests pin the sync-side half of that structural guarantee: a tileset id
# whose final segment would be exactly 12 lowercase hex characters always
# gets the same "-t" suffix treatment ``_avoid_numeric_triplet`` already
# gives a three-all-digit-segment tail.


def test_id_ending_in_a_version_shaped_segment_gets_t_suffix():
    candidate = make_candidate(
        catalog="trimet", collection_id="roads/aaaaaaaaaaaa", href="https://host/x.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([candidate])
    tileset_id = assigned[natural_key(candidate)]
    assert tileset_id == "trimet/roads/aaaaaaaaaaaa-t"
    assert is_valid_segment(tileset_id.rsplit("/", 1)[-1])


def test_id_ending_in_a_version_shaped_archive_stem_gets_t_suffix():
    # Multi-archive form: the archive stem itself happens to be a 12-char
    # lowercase hex string.
    a = make_candidate(
        catalog="cat", collection_id="coll", href="https://host/9c1b4f0a72de.pmtiles"
    )
    b = make_candidate(catalog="cat", collection_id="coll", href="https://host/other.pmtiles")
    assigned, _warnings = assign_tileset_ids([a, b])
    assert assigned[natural_key(a)] == "cat/coll/9c1b4f0a72de-t"


def test_id_with_wrong_length_hex_segment_is_untouched():
    # 11 and 13 hex characters are not the version-token shape.
    short = make_candidate(
        catalog="cat", collection_id="coll/aaaaaaaaaaa", href="https://host/x.pmtiles"
    )
    long_ = make_candidate(
        catalog="cat", collection_id="coll/aaaaaaaaaaaaa", href="https://host/y.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([short, long_])
    assert assigned[natural_key(short)] == "cat/coll/aaaaaaaaaaa"
    assert assigned[natural_key(long_)] == "cat/coll/aaaaaaaaaaaaa"


def test_id_with_uppercase_hex_final_segment_is_untouched():
    # The version-token shape is lowercase-only (pmtiles.version_token/
    # the gateway's is_version_token_shape); sanitize_segment never changes
    # case, so an uppercase-looking segment is simply a different shape.
    candidate = make_candidate(
        catalog="cat", collection_id="coll/AAAAAAAAAAAA", href="https://host/x.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([candidate])
    assert assigned[natural_key(candidate)] == "cat/coll/AAAAAAAAAAAA"


def test_id_with_non_hex_twelve_char_segment_is_untouched():
    candidate = make_candidate(
        catalog="cat", collection_id="coll/zzzzzzzzzzzz", href="https://host/x.pmtiles"
    )
    assigned, _warnings = assign_tileset_ids([candidate])
    assert assigned[natural_key(candidate)] == "cat/coll/zzzzzzzzzzzz"
