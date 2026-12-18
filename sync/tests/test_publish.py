"""Unit tests for the pure, I/O-free parts of ``publish.py``: content-type /
cache-control headers (contracts.md §9), hashing, upload/deletion planning,
the delete guard, invalidation-path collapsing, and the monthly counter.

Tests that need S3/CloudFront are in ``test_publish_run.py`` (moto) and
``test_cli_publish.py`` (CLI wiring).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from portolan_tiles_sync import publish

# ---------------------------------------------------------------------------
# content type / cache control (contracts.md §9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "content_type", "cache_control"),
    [
        ("index.json", "application/json", publish.JSON_CACHE_CONTROL),
        ("catalogs/acme/index.html", "text/html; charset=utf-8", publish.JSON_CACHE_CONTROL),
        (
            "basemaps/fonts/Noto Sans Regular/0-255.pbf",
            "application/protobuf",
            publish.IMMUTABLE_CACHE_CONTROL,
        ),
        ("basemaps/sprites/v4/light@2x.png", "image/png", publish.DAY_CACHE_CONTROL),
        ("assets/app.css", "text/css", publish.DAY_CACHE_CONTROL),
        ("assets/app.js", "text/javascript", publish.DAY_CACHE_CONTROL),
        ("sitemap.xml", "application/xml", publish.JSON_CACHE_CONTROL),
        ("robots.txt", "text/plain; charset=utf-8", publish.JSON_CACHE_CONTROL),
        # the site-root agent entry point (contracts.md §2/§9): the same
        # ordinary `.txt` row robots.txt uses, not an exact-key special
        # case (basemaps-docs brief, correction 1).
        ("llms.txt", "text/plain; charset=utf-8", publish.JSON_CACHE_CONTROL),
        ("favicon.ico", "image/x-icon", publish.JSON_CACHE_CONTROL),
        ("assets/logo.svg", "image/svg+xml", publish.JSON_CACHE_CONTROL),
        ("basemaps/sprites/v4/light@2x.webp", "image/webp", publish.JSON_CACHE_CONTROL),
        # usage-stats spec: stats/ gets the ordinary JSON cache control
        # (s-maxage 3600) -- no prefix override needed, since the plain
        # ".json" mapping already lands there.
        ("stats/summary.json", "application/json", publish.JSON_CACHE_CONTROL),
    ],
)
def test_headers_for_key_matches_contract(key, content_type, cache_control):
    assert publish.headers_for_key(key) == (content_type, cache_control)


def test_headers_for_key_manifest_prefix_is_always_no_store():
    content_type, cache_control = publish.headers_for_key("manifest/full.json")
    assert content_type == "application/json"
    assert cache_control == "no-store"


def test_headers_for_key_lookup_shard_prefix_gets_a_longer_s_maxage():
    # issue #3: a shard is immutable for a build's lifetime, so it can carry
    # a longer edge cache time than lookup.json's (reusing the same
    # prefix-override mechanism manifest/ already uses, never new
    # machinery).
    content_type, cache_control = publish.headers_for_key("lookup/ab.json")
    assert content_type == "application/json"
    assert cache_control == publish.SHARD_CACHE_CONTROL
    assert cache_control != publish.JSON_CACHE_CONTROL


def test_headers_for_key_tilejson_gets_a_shorter_s_maxage_and_no_swr():
    # issue #18: a stale CDN-cached tilejson.json now hands out a dead `v`
    # that the gateway 404s, rather than merely serving slightly-old tiles
    # -- so tilejson.json gets its own, tighter row (same max-age=300, but
    # s-maxage shrunk to 300 and stale-while-revalidate dropped entirely,
    # since SWR is exactly the broken case here).
    content_type, cache_control = publish.headers_for_key("vector/trimet/roads/tilejson.json")
    assert content_type == "application/json"
    assert cache_control == publish.TILEJSON_CACHE_CONTROL
    assert cache_control != publish.JSON_CACHE_CONTROL
    assert "stale-while-revalidate" not in cache_control
    assert "max-age=300" in cache_control
    assert "s-maxage=300" in cache_control


def test_headers_for_key_other_json_under_vector_is_unaffected():
    # Narrow match: only a key actually ending in "tilejson.json" gets the
    # override -- nothing else under vector/ is affected (there happens to
    # be no other json document under vector/ today, but the match must
    # stay keyed on the filename, not the prefix).
    content_type, cache_control = publish.headers_for_key("vector/trimet/roads/other.json")
    assert content_type == "application/json"
    assert cache_control == publish.JSON_CACHE_CONTROL


def test_headers_for_key_style_json_named_tilejson_is_not_mistaken_for_a_tile_tilejson():
    # PR #19 review, finding E1: a real TileJSON key always lives under
    # vector/ (vector/{tileset id}/tilejson.json) -- a style key that
    # happens to end in the literal filename "tilejson.json" (styles/ is a
    # different route entirely) must NOT get TILEJSON_CACHE_CONTROL.
    content_type, cache_control = publish.headers_for_key("styles/acme/coll/tilejson.json")
    assert content_type == "application/json"
    assert cache_control == publish.JSON_CACHE_CONTROL


def test_headers_for_key_requires_a_slash_immediately_before_tilejson_json():
    # The old `key.endswith("tilejson.json")` check also matched a
    # filename merely ENDING in that substring with no path-segment
    # boundary before it (e.g. "xtilejson.json") -- tightened to
    # `endswith("/tilejson.json")`.
    content_type, cache_control = publish.headers_for_key("vector/acme/coll/xtilejson.json")
    assert content_type == "application/json"
    assert cache_control == publish.JSON_CACHE_CONTROL


def test_headers_for_key_wmts_xml():
    # contracts.md §9: a wmts/ key is application/xml with the ordinary
    # generated-document cache-control row.
    content_type, cache_control = publish.headers_for_key(
        "wmts/acme/1.0.0/WMTSCapabilities.xml"
    )
    assert content_type == "application/xml"
    assert cache_control == publish.JSON_CACHE_CONTROL


def test_headers_for_key_ogc_json():
    # contracts.md §9: an ogc/ key is the ordinary .json row.
    content_type, cache_control = publish.headers_for_key("ogc/acme/index.json")
    assert content_type == "application/json"
    assert cache_control == publish.JSON_CACHE_CONTROL


def test_headers_for_key_unknown_suffix_raises():
    with pytest.raises(ValueError, match="unknown suffix"):
        publish.headers_for_key("basemaps/tiles/readme")


def test_headers_for_key_no_suffix_raises():
    with pytest.raises(ValueError, match="unknown suffix"):
        publish.headers_for_key("LICENSE")


# ---------------------------------------------------------------------------
# hashing / walking the local tree
# ---------------------------------------------------------------------------


def test_compute_local_hashes_walks_tree_and_hashes_bytes(tmp_path: Path):
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "manifest").mkdir()
    (tmp_path / "manifest" / "full.json").write_text("{}")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.css").write_text("body{}")

    hashes = publish.compute_local_hashes(tmp_path)

    assert set(hashes) == {"index.html", "manifest/full.json", "assets/app.css"}
    expected = hashlib.sha256(b"<html></html>").hexdigest()
    assert hashes["index.html"] == expected


def test_compute_local_hashes_empty_tree(tmp_path: Path):
    assert publish.compute_local_hashes(tmp_path) == {}


def test_compute_local_hashes_rejects_symlinked_file(tmp_path: Path):
    real = tmp_path / "real.json"
    real.write_text("{}")
    link = tmp_path / "link.json"
    link.symlink_to(real)

    with pytest.raises(ValueError, match="symlink"):
        publish.compute_local_hashes(tmp_path)


def test_compute_local_hashes_rejects_symlinked_directory(tmp_path: Path):
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    (real_dir / "a.json").write_text("{}")
    link_dir = tmp_path / "linked_dir"
    link_dir.symlink_to(real_dir, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        publish.compute_local_hashes(tmp_path)


# ---------------------------------------------------------------------------
# upload planning
# ---------------------------------------------------------------------------


def test_plan_uploads_no_index_uploads_everything():
    local = {"a.json": "h1", "b.json": "h2"}
    assert publish.plan_uploads(local, None) == ["a.json", "b.json"]


def test_plan_uploads_unchanged_tree_uploads_nothing():
    local = {"a.json": "h1", "b.json": "h2"}
    published = {"a.json": "h1", "b.json": "h2"}
    assert publish.plan_uploads(local, published) == []


def test_plan_uploads_changed_file_uploads_once():
    local = {"a.json": "h1-new", "b.json": "h2"}
    published = {"a.json": "h1-old", "b.json": "h2"}
    assert publish.plan_uploads(local, published) == ["a.json"]


def test_plan_uploads_new_file_not_in_index():
    local = {"a.json": "h1", "c.json": "h3"}
    published = {"a.json": "h1"}
    assert publish.plan_uploads(local, published) == ["c.json"]


# ---------------------------------------------------------------------------
# review I3: an unrecognized basemap asset suffix is skipped, not fatal
# ---------------------------------------------------------------------------


def test_partition_uploads_skips_an_unrecognized_basemap_fonts_suffix():
    keys = [
        "basemaps/fonts/Noto Sans Regular/0-255.pbf",
        "basemaps/fonts/Noto Sans Regular/README.md",
    ]
    uploadable, skipped = publish.partition_uploads_for_unknown_basemap_assets(keys)
    assert uploadable == ["basemaps/fonts/Noto Sans Regular/0-255.pbf"]
    assert skipped == ["basemaps/fonts/Noto Sans Regular/README.md"]


def test_partition_uploads_skips_an_unrecognized_basemap_sprites_suffix():
    keys = ["basemaps/sprites/v4/light.json", "basemaps/sprites/v4/light.woff2"]
    uploadable, skipped = publish.partition_uploads_for_unknown_basemap_assets(keys)
    assert uploadable == ["basemaps/sprites/v4/light.json"]
    assert skipped == ["basemaps/sprites/v4/light.woff2"]


def test_partition_uploads_leaves_an_unrecognized_suffix_elsewhere_fatal():
    # Everywhere else, an unknown suffix must stay in `uploadable` so it
    # still reaches headers_for_key inside upload_many and fails the
    # publish, exactly as before this fix.
    keys = ["index.json", "LICENSE", "catalogs/acme/README.md"]
    uploadable, skipped = publish.partition_uploads_for_unknown_basemap_assets(keys)
    assert uploadable == keys
    assert skipped == []


def test_partition_uploads_with_only_recognized_suffixes_is_unchanged():
    keys = ["basemaps/fonts/Noto Sans Regular/0-255.pbf", "basemaps/sprites/v4/light.png"]
    uploadable, skipped = publish.partition_uploads_for_unknown_basemap_assets(keys)
    assert uploadable == keys
    assert skipped == []


# ---------------------------------------------------------------------------
# deletion planning + guard
# ---------------------------------------------------------------------------


def test_plan_deletions_removes_only_keys_absent_locally():
    local = {"a.json", "b.json"}
    previous = {"a.json", "b.json", "stale.json"}
    assert publish.plan_deletions(local, previous) == ["stale.json"]


def test_plan_deletions_excludes_fonts_and_sprites():
    local: set[str] = set()
    previous = {
        "basemaps/fonts/Noto Sans Regular/0-255.pbf",
        "basemaps/sprites/v4/light.png",
        "other.json",
    }
    assert publish.plan_deletions(local, previous) == ["other.json"]


def test_plan_deletions_never_includes_runtime_manifests():
    local: set[str] = set()
    previous = {publish.PUBLISHED_INDEX_KEY, publish.INVALIDATIONS_KEY, "other.json"}
    assert publish.plan_deletions(local, previous) == ["other.json"]


def test_plan_deletions_never_deletes_stats_documents():
    # Review ruling (usage-stats, follow-up fix): reversed from the
    # earlier assumption that stats/ documents were ordinary and
    # replaceable. stats/*.json are written straight to S3 by the
    # separate `stats` subcommand, never into the local build tree, so
    # in FALLBACK mode (test_publish_run.py's
    # test_run_publish_fallback_never_deletes_stats_documents) a full
    # bucket listing would otherwise mark them stale and delete them --
    # they are outside the published tree entirely (contracts.md §13),
    # same as a lookup/ shard or a basemap font.
    assert "stats/" in publish.NEVER_DELETE_PREFIXES
    local: set[str] = set()
    previous = {"stats/summary.json"}
    assert publish.plan_deletions(local, previous) == []


# ---------------------------------------------------------------------------
# review D4: can --delete remove a catalogs/{c}/index.json the current
# build did not write? (contracts.md §8: "always written")
#
# A catalog PRESENT in this run's full.json always gets its index.json
# either written (documents._write_catalog_index never skips for size) or,
# on an unexpected per-catalog failure, added to `skipped` -- and
# plan_deletions excludes skipped_keys from its candidate set, same as any
# other guarded write. Either way it can never be a deletion candidate.
#
# A catalog ABSENT from this run's full.json entirely (its registry entry
# is gone) is a different case contracts.md §8's promise does not cover --
# catalogs have no retirement/grace status the way tilesets do (§7), so
# cleaning up its orphaned page under --delete is this system's only
# mechanism for that, not a violation of "always written" (which concerns
# catalogs the run actually has).
# ---------------------------------------------------------------------------


def test_plan_deletions_never_deletes_a_catalog_index_the_run_skipped():
    # The guarded write failed for some unexpected reason this run (the
    # catalog IS in full.json, but its index.json was never produced
    # locally) -- skipped_keys is exactly how that is protected.
    local_keys: set[str] = set()
    previous_keys = {"catalogs/acme/index.json"}
    deletions = publish.plan_deletions(
        local_keys, previous_keys, skipped_keys=["catalogs/acme/index.json"]
    )
    assert deletions == []


def test_wmts_and_ogc_keys_are_ordinary_deletion_candidates():
    # task-15 brief: unlike lookup/ and stats/, wmts/ and ogc/ documents are
    # ordinary deletion candidates -- a catalog removed from the registry
    # must not leave its stale WMTS/OGC documents behind forever.
    assert not "wmts/acme/1.0.0/WMTSCapabilities.xml".startswith(publish.NEVER_DELETE_PREFIXES)
    assert not "ogc/acme/index.json".startswith(publish.NEVER_DELETE_PREFIXES)
    local_keys: set[str] = set()
    previous_keys = {"wmts/acme/1.0.0/WMTSCapabilities.xml", "ogc/acme/index.json"}
    deletions = publish.plan_deletions(local_keys, previous_keys)
    assert deletions == sorted(previous_keys)


def test_plan_deletions_removes_a_catalog_index_for_a_catalog_no_longer_in_this_run():
    # A catalog genuinely removed from the registry: not written, not
    # skipped (the per-catalog loop never even considers it, since it
    # iterates full["catalogs"]) -- an ordinary stale-key removal, which
    # is this system's only cleanup path for a retired catalog's page.
    local_keys: set[str] = set()
    previous_keys = {"catalogs/retired-catalog/index.json"}
    deletions = publish.plan_deletions(local_keys, previous_keys)
    assert deletions == ["catalogs/retired-catalog/index.json"]


def test_check_delete_guard_allows_under_ten_percent():
    assert publish.check_delete_guard(["a", "b"], index_size=100, force=False) is True


def test_check_delete_guard_refuses_over_ten_percent():
    assert publish.check_delete_guard(["a", "b", "c"], index_size=20, force=False) is False


def test_check_delete_guard_force_overrides():
    assert publish.check_delete_guard(["a"] * 50, index_size=20, force=True) is True


def test_check_delete_guard_boundary_exactly_ten_percent_allowed():
    assert publish.check_delete_guard(["a", "b"], index_size=20, force=False) is True


# ---------------------------------------------------------------------------
# invalidation path collapsing (task-9 brief + decisions)
# ---------------------------------------------------------------------------


def test_invalidation_root_index_html_also_invalidates_root():
    paths = publish.compute_invalidation_paths({"index.html"})
    assert paths == ["/", "/index.html"]


def test_invalidation_catalog_index_html_collapses_to_catalog_wildcard():
    paths = publish.compute_invalidation_paths({"catalogs/acme/index.html"})
    assert paths == ["/catalogs/acme/*"]


def test_invalidation_vector_tilejson_is_an_exact_path_not_a_catalog_wildcard():
    # PR #19 review, finding 5: tilejson.json has its own short-TTL cache
    # row and the unversioned/mismatch tile route is mutable with a short
    # TTL + SWR, so collapsing to a whole-catalog wildcard is unnecessary --
    # it used to purge every immutable versioned tile entry for the catalog
    # on every sync. The only vector/ key a build ever changes is a
    # tileset's own tilejson.json, so this is now an exact path.
    paths = publish.compute_invalidation_paths({"vector/acme/some/collection/tilejson.json"})
    assert paths == ["/vector/acme/some/collection/tilejson.json"]


def test_invalidation_multiple_vector_tilejsons_each_get_their_own_exact_path():
    paths = publish.compute_invalidation_paths(
        {"vector/acme/a/tilejson.json", "vector/acme/b/tilejson.json"}
    )
    assert paths == ["/vector/acme/a/tilejson.json", "/vector/acme/b/tilejson.json"]


def test_invalidation_style_collapses_to_catalog_wildcard():
    paths = publish.compute_invalidation_paths({"styles/acme/coll/style-id.json"})
    assert paths == ["/styles/acme/*"]


def test_invalidation_basemap_tilejson_uses_shared_wildcard():
    paths = publish.compute_invalidation_paths({"basemaps/world.json", "basemaps/ocean.json"})
    assert paths == ["/basemaps/*.json"]


def test_invalidation_basemap_style_uses_shared_wildcard():
    paths = publish.compute_invalidation_paths(
        {"basemaps/styles/light.json", "basemaps/styles/dark.json"}
    )
    assert paths == ["/basemaps/styles/*"]


def test_invalidation_exact_path_for_plain_document():
    paths = publish.compute_invalidation_paths({"lookup.json"})
    assert paths == ["/lookup.json"]


def test_invalidation_lookup_shards_collapse_to_a_shared_wildcard():
    # issue #3: every build rewrites all 256 shards (same as lookup.json's
    # own "generated" field), so without a collapse rule this would blow
    # the 15-path cap and fall back to "/*" on every ordinary run.
    #
    # The path is "/lookup/*", not "/lookup/*.json": CloudFront only
    # treats "*" as a wildcard when it is the LAST character of an
    # invalidation path (AWS invalidation-specifying-objects docs) --
    # anywhere else it is a literal character. "/lookup/*.json" would
    # therefore invalidate nothing but a literal object of that exact
    # name, accepted by CreateInvalidation without error, leaving every
    # real shard stale at the edge for up to its s-maxage (86,400 s). The
    # "lookup/" prefix holds nothing but shard files (NEVER_DELETE_PREFIXES),
    # so a bare trailing wildcard is safe here.
    changed = {f"lookup/{i:02x}.json" for i in range(256)}
    paths = publish.compute_invalidation_paths(changed)
    assert paths == ["/lookup/*"]


def test_invalidation_stats_docs_collapse_to_a_shared_wildcard():
    # usage-stats spec: stats/ is rewritten whole every run its documents
    # change at all, same shape as the lookup/ shards above, and holds
    # nothing else -- a bare trailing wildcard is safe.
    changed = {"stats/summary.json", "stats/datasets.json", "stats/map.json", "stats/edges.json"}
    paths = publish.compute_invalidation_paths(changed)
    assert paths == ["/stats/*"]


def test_invalidation_wmts_docs_collapse_to_a_shared_wildcard():
    changed = {
        "wmts/acme/1.0.0/WMTSCapabilities.xml",
        "wmts/other/1.0.0/WMTSCapabilities.xml",
        "wmts/basemaps/1.0.0/WMTSCapabilities.xml",
    }
    paths = publish.compute_invalidation_paths(changed)
    assert paths == ["/wmts/*"]


def test_invalidation_ogc_docs_collapse_to_a_shared_wildcard():
    changed = {"ogc/acme/index.json", "ogc/acme/collections/acme/foo/index.json"}
    paths = publish.compute_invalidation_paths(changed)
    assert paths == ["/ogc/*"]


def test_invalidation_collapses_wmts_and_ogc_to_two_paths():
    changed = {
        "wmts/acme/1.0.0/WMTSCapabilities.xml",
        "ogc/acme/index.json",
    }
    paths = publish.compute_invalidation_paths(changed)
    assert paths == ["/ogc/*", "/wmts/*"]


def test_adding_20000_new_ogc_keys_does_not_exceed_max_invalidation_paths():
    changed = {f"ogc/acme/collections/acme/col-{i}/index.json" for i in range(20_000)}
    paths = publish.compute_invalidation_paths(changed)
    assert len(paths) <= publish.MAX_INVALIDATION_PATHS
    assert paths == ["/ogc/*"]


def test_invalidation_every_wildcard_path_has_the_star_as_its_final_character():
    # Pins the CloudFront rule itself (AWS invalidation-specifying-objects
    # docs: "*" wildcards only as the last character, else literal) across
    # every collapse rule this function currently gets right, so this bug
    # class -- a "*" buried mid-path that silently invalidates nothing --
    # cannot return for any of them.
    #
    # NOT covered here: the pre-existing "/basemaps/*.json" collapse
    # (triggered by two or more changed basemaps/*.json keys outside
    # basemaps/styles/) has the identical defect and is INTENTIONALLY left
    # unfixed this round -- see the comment at its call site for why no
    # safe bounded replacement exists without guessing.
    scenarios = [
        {"catalogs/acme/index.html"},
        {"catalogs/acme/index.json", "catalogs/other/index.json"},
        # vector/ no longer collapses to a catalog wildcard (review finding
        # 5); it is now an exact path, covered by its own tests.
        {"styles/acme/coll/style-id.json"},
        {"basemaps/styles/light.json", "basemaps/styles/dark.json"},
        {f"lookup/{i:02x}.json" for i in range(256)},
        {f"catalogs/catalog-{i}/index.json" for i in range(15)},
        {"stats/summary.json", "stats/datasets.json", "stats/map.json", "stats/edges.json"},
    ]
    for changed in scenarios:
        for path in publish.compute_invalidation_paths(changed):
            if "*" in path:
                assert path.endswith("*"), (changed, path)


def test_invalidation_multiple_catalogs_each_get_a_wildcard():
    paths = publish.compute_invalidation_paths(
        {"catalogs/acme/index.json", "catalogs/other/index.json"}
    )
    assert paths == ["/catalogs/acme/*", "/catalogs/other/*"]


def test_invalidation_over_fifteen_paths_collapses_to_wildcard_all():
    keys = {f"catalogs/catalog-{i}/index.json" for i in range(20)}
    assert publish.compute_invalidation_paths(keys) == ["/*"]


def test_invalidation_exactly_fifteen_paths_not_collapsed():
    keys = {f"catalogs/catalog-{i}/index.json" for i in range(15)}
    paths = publish.compute_invalidation_paths(keys)
    assert len(paths) == 15
    assert "/*" not in paths


def test_invalidation_empty_changes_gives_empty_paths():
    assert publish.compute_invalidation_paths(set()) == []


def test_invalidation_percent_encodes_spaces_in_font_paths():
    paths = publish.compute_invalidation_paths({"basemaps/fonts/Noto Sans Regular/0-255.pbf"})
    assert paths == ["/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf"]


def test_invalidation_does_not_encode_colon_in_catalog_wildcard():
    paths = publish.compute_invalidation_paths({"catalogs/acme:v2/index.json"})
    assert paths == ["/catalogs/acme:v2/*"]


def test_invalidation_wildcard_star_itself_is_never_encoded():
    paths = publish.compute_invalidation_paths({"styles/acme/coll/tilejson.json"})
    assert paths == ["/styles/acme/*"]
    assert "%2A" not in paths[0]
    assert "*" in paths[0]


def test_invalidation_over_cap_wildcard_all_is_not_encoded():
    keys = {f"catalogs/catalog-{i}/index.json" for i in range(20)}
    assert publish.compute_invalidation_paths(keys) == ["/*"]


# ---------------------------------------------------------------------------
# monthly invalidation counter (keyed by UTC calendar month, injectable clock)
# ---------------------------------------------------------------------------


def test_plan_invalidation_allows_when_under_cap_fresh_month():
    allowed, new_total, month = publish.plan_invalidation(
        ["/a", "/b"], None, now=datetime(2026, 11, 25, tzinfo=UTC)
    )
    assert allowed is True
    assert new_total == 2
    assert month == "2026-11"


def test_plan_invalidation_accumulates_within_same_month():
    counter = {"schema": 1, "month": "2026-11", "count": 790}
    allowed, new_total, month = publish.plan_invalidation(
        ["/a"] * 15, counter, now=datetime(2026, 11, 25, tzinfo=UTC)
    )
    assert allowed is False
    assert new_total == 805
    assert month == "2026-11"


def test_plan_invalidation_resets_on_new_month():
    counter = {"schema": 1, "month": "2026-10", "count": 799}
    allowed, new_total, month = publish.plan_invalidation(
        ["/a"] * 5, counter, now=datetime(2026, 11, 1, tzinfo=UTC)
    )
    assert allowed is True
    assert new_total == 5
    assert month == "2026-11"


def test_plan_invalidation_exactly_at_cap_is_allowed():
    counter = {"schema": 1, "month": "2026-11", "count": 798}
    allowed, new_total, month = publish.plan_invalidation(
        ["/a", "/b"], counter, now=datetime(2026, 11, 25, tzinfo=UTC)
    )
    assert allowed is True
    assert new_total == 800


def test_never_delete_keeps_the_documents_a_client_cannot_do_without():
    # review fix round 5, ruling 6: lookup.json and index.json are how a
    # client finds anything, and documents.py can now decline to rewrite a
    # document for its size -- so --delete must never be what removes one
    # of these from the bucket.
    published = [
        "lookup.json",
        "index.json",
        "errors/404.json",
        "robots.txt",
        "llms.txt",
        "vector/cat/col/tilejson.json",
    ]
    deletions = publish.plan_deletions(local_keys=[], previous_keys=published)
    assert deletions == ["vector/cat/col/tilejson.json"]


def test_never_delete_keeps_a_lookup_shard_too():
    # issue #3: every lookup/{prefix}.json shard is always written (like
    # lookup.json/index.json), so --delete must never remove one either --
    # same prefix-protection mechanism as basemaps/fonts/, basemaps/sprites/.
    deletions = publish.plan_deletions(local_keys=[], previous_keys=["lookup/ab.json"])
    assert deletions == []
