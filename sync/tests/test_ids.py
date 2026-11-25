"""Unit tests for every identifier rule in docs/contracts.md §1."""

from __future__ import annotations

from portolan_tiles_sync.ids import (
    archive_stem,
    assign_tileset_ids,
    collection_path,
    is_valid_catalog_id,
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


# --- archive_stem --------------------------------------------------------------


def test_archive_stem_strips_suffix_and_directory():
    assert archive_stem("https://host/dir/sub/My_Archive.pmtiles") == "My_Archive"


def test_archive_stem_handles_relative_path():
    assert archive_stem("./chips.pmtiles") == "chips"


def test_archive_stem_sanitizes_invalid_characters():
    assert archive_stem("https://host/a b.pmtiles") == "a-b"


# --- style_id --------------------------------------------------------------


def test_style_id_strips_leading_styles_prefix():
    assert style_id("styles/default") == "default"


def test_style_id_without_prefix_is_kept():
    assert style_id("style") == "style"
    assert style_id("style_default") == "style_default"


def test_style_id_is_one_segment_internal_slash_becomes_dash():
    assert style_id("styles/sub/default") == "sub-default"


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


def test_sticky_id_wins_collision_over_a_fresh_candidate():
    # "x" already owns "cat/col" from a previous run; a brand-new, unrelated
    # collection that would also sanitize to "cat/col" must be bumped instead.
    x = make_candidate(catalog="cat", collection_id="col/", href="https://host/x.pmtiles")
    y = make_candidate(catalog="cat", collection_id="col", href="https://host/y.pmtiles")
    previous = {natural_key(x): "cat/col"}
    assigned, warnings = assign_tileset_ids([x, y], previous=previous)
    assert assigned[natural_key(x)] == "cat/col"
    assert assigned[natural_key(y)] == "cat/col-2"
    assert len(warnings) == 1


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
