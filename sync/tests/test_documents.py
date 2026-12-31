"""Unit tests for ``documents.py``: TileJSON, ``lookup.json``, ``index.json``,
``catalogs/{catalog}/index.json`` and ``errors/404.json`` (contracts.md §8).

Shape tests run against the hand-built fixture in ``_manifest_fixtures.py``
(see its module docstring for why), which covers a vector and a raster
tileset, every tileset status, every style result, and a catalog flagged
``stac_valid: false``.
"""

from __future__ import annotations

import json

import pytest
from _manifest_fixtures import NOW_ISO, PUBLIC_BASE, _tileset, build_full_and_gateway

from portolan_tiles_sync import documents, manifest, ogcapi, siteio, wmts

# --- raster_mosaic_url (final review, C3) -------------------------------------


def test_raster_mosaic_url_is_a_relative_site_bucket_key_not_a_public_url():
    # mosaic.json stays non-public at the edge (final review, C3) --
    # raster-data reads it over S3, by key, exactly like
    # mosaics.documents_for's own dict key for the same document. A
    # PUBLIC_BASE-prefixed URL here would be unreachable AND would leak
    # the (deliberately closed) idea that this document is ever fetched
    # over HTTP at all.
    key = documents.raster_mosaic_url("synthcat/grid/mosaic/dem")
    assert key == "raster/synthcat/grid/mosaic/dem/mosaic.json"
    assert not key.startswith("http")
    assert not key.startswith(PUBLIC_BASE)


# --- build_tilejson -----------------------------------------------------------


def test_build_tilejson_vector_shape():
    full, _gateway = build_full_and_gateway()
    record = full["tilesets"]["trimet/roads"]
    doc = documents.build_tilejson("trimet/roads", record)

    assert doc["tilejson"] == "3.0.0"
    assert doc["name"] == "A Tileset"
    assert doc["description"] == "A tileset description."
    assert doc["scheme"] == "xyz"
    # issue #18: tiles[] is the VERSIONED template -- the tile route the
    # gateway can serve with an immutable cache policy -- not the plain
    # unversioned route (which still exists for direct XYZ clients).
    assert doc["tiles"] == [
        f"{PUBLIC_BASE}/vector/trimet/roads/{record['version']}/{{z}}/{{x}}/{{y}}.mvt"
    ]
    assert doc["minzoom"] == 0
    assert doc["maxzoom"] == 12
    assert doc["bounds"] == [-122.9, 45.3, -122.4, 45.65]
    assert doc["center"] == [-122.65, 45.47, 6]
    assert doc["vector_layers"] == [
        {"id": "roads", "fields": {"name": "String"}, "minzoom": 0, "maxzoom": 12}
    ]
    assert doc["portolan:source"] == record["href"]
    assert doc["portolan:version"] == record["version"]
    assert "generated" not in doc


def test_build_tilejson_raster_tile_extension_follows_tile_type():
    full, _gateway = build_full_and_gateway()
    record = full["tilesets"]["unosat/imagery"]
    doc = documents.build_tilejson("unosat/imagery", record)
    assert doc["tiles"] == [
        f"{PUBLIC_BASE}/vector/unosat/imagery/{record['version']}/{{z}}/{{x}}/{{y}}.png"
    ]


def test_build_tilejson_raster_omits_vector_layers():
    # review fix round 1, item 5: a raster TileJSON has no vector_layers
    # key at all, not an empty list.
    full, _gateway = build_full_and_gateway()
    record = full["tilesets"]["unosat/imagery"]
    doc = documents.build_tilejson("unosat/imagery", record)
    assert "vector_layers" not in doc


def test_build_tilejson_vector_with_no_known_layers_keeps_empty_list():
    full, _gateway = build_full_and_gateway()
    record = dict(full["tilesets"]["trimet/roads"])
    record["vector_layers"] = []
    doc = documents.build_tilejson("trimet/roads", record)
    assert doc["vector_layers"] == []


def test_build_tilejson_unknown_tile_type_raises():
    full, _gateway = build_full_and_gateway()
    record = dict(full["tilesets"]["trimet/roads"])
    record["header"] = {**record["header"], "tile_type": "mlt"}
    try:
        documents.build_tilejson("trimet/roads", record)
    except ValueError as exc:
        assert "unknown tile type" in str(exc)
    else:
        raise AssertionError("expected ValueError for an unknown tile type")


def test_build_tilejson_attribution_is_plain_text_tags_removed_and_escaped():
    # sanitize.plain_attribution strips the <b> tag entirely, then escapes
    # the remaining "&" (contracts.md §8, last bullet).
    full, _gateway = build_full_and_gateway()
    record = full["tilesets"]["trimet/roads"]
    doc = documents.build_tilejson("trimet/roads", record)
    assert doc["attribution"] == "Some Publisher &amp; Co."


def test_build_tilejson_falls_back_to_tileset_id_and_empty_strings():
    full, _gateway = build_full_and_gateway()
    record = full["tilesets"]["unosat/imagery"]
    doc = documents.build_tilejson("unosat/imagery", record)
    assert doc["name"] == "unosat/imagery"
    assert doc["description"] == ""
    assert doc["attribution"] == ""


# --- build_lookup ---------------------------------------------------------------


def test_build_lookup_shape_and_both_maps():
    full, gateway = build_full_and_gateway()
    doc = documents.build_lookup(full, gateway, NOW_ISO)

    assert doc["schema"] == 1
    assert doc["generated"] == NOW_ISO
    assert doc["by_href"]["https://trimet.example.org/data/roads.pmtiles"] == ["trimet/roads"]
    assert doc["by_collection"]["trimet|roads"] == ["trimet/roads"]
    # every tileset present in gateway.json appears, regardless of status.
    assert set(gateway["vector"]) <= {
        tid for ids in doc["by_href"].values() for tid in ids
    }


def test_build_lookup_raster_branch_is_an_empty_map_when_there_are_no_rasters():
    # issue #41: the key is always present, so a client never has to tell
    # "no raster matched" apart from "this service has no raster branch".
    # (The branch's own content is tested in test_documents_raster.py,
    # next to the raster record fixtures it needs.)
    full, gateway = build_full_and_gateway()
    assert "rasters" not in full
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    assert doc["by_raster_href"] == {}


def test_build_lookup_includes_retired_and_unavailable_tilesets():
    full, gateway = build_full_and_gateway()
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    all_ids = {tid for ids in doc["by_href"].values() for tid in ids}
    assert "trimet/old-routes" in all_ids
    assert "trimet/retired-layer" in all_ids


def test_build_lookup_lists_are_sorted():
    full, gateway = build_full_and_gateway()
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    for ids in {**doc["by_href"], **doc["by_collection"]}.values():
        assert ids == sorted(ids)


# --- build_lookup_shards / href_shard_prefix (contracts.md §8, issue #3) -------


def test_href_shard_prefix_matches_known_sha256():
    # Known-answer check, computed independently of the function under test.
    import hashlib

    href = "https://trimet.example.org/data/roads.pmtiles"
    assert hashlib.sha256(href.encode("utf-8")).hexdigest()[:2] == "7b"
    assert documents.href_shard_prefix(href) == "7b"


def test_build_lookup_shards_has_all_256_prefixes_every_build():
    full, gateway = build_full_and_gateway()
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    assert set(shards) == {f"{i:02x}" for i in range(256)}


def test_build_lookup_shards_empty_shard_has_the_full_document_shape():
    full, gateway = build_full_and_gateway()
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    # No fixture href hashes to "00" (confirmed by the union/no-duplicates
    # test below covering every href); it is still a real document, never
    # missing or null. Both href maps are always present, even empty
    # (issue #41) -- a client must never have to tell "no raster hashed
    # here" apart from "this build has no raster branch at all".
    assert shards["00"] == {
        "schema": 1,
        "generated": NOW_ISO,
        "by_href": {},
        "by_raster_href": {},
    }


def test_build_lookup_shards_union_equals_by_href_with_no_duplicates():
    full, gateway = build_full_and_gateway()
    lookup = documents.build_lookup(full, gateway, NOW_ISO)
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    seen: dict[str, list[str]] = {}
    for shard in shards.values():
        for href, ids in shard["by_href"].items():
            assert href not in seen, f"{href!r} duplicated across shards"
            seen[href] = ids
    assert seen == lookup["by_href"]


def test_build_lookup_shards_a_sample_href_resolves_through_its_own_shard():
    full, gateway = build_full_and_gateway()
    href = "https://trimet.example.org/data/roads.pmtiles"
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    prefix = documents.href_shard_prefix(href)
    assert prefix == "7b"
    assert shards[prefix]["by_href"][href] == ["trimet/roads"]


def test_build_lookup_shards_every_href_is_keyed_by_its_own_prefix():
    full, gateway = build_full_and_gateway()
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    for prefix, shard in shards.items():
        for href in shard["by_href"]:
            assert documents.href_shard_prefix(href) == prefix


def test_build_lookup_shards_is_deterministic():
    full, gateway = build_full_and_gateway()
    first = documents.build_lookup_shards(full, gateway, NOW_ISO)
    second = documents.build_lookup_shards(full, gateway, NOW_ISO)
    assert first == second


# --- build_index ------------------------------------------------------------


def test_build_index_shape():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_index(full, NOW_ISO)

    assert doc["schema"] == 1
    assert doc["service"] == "tiles.portolan-sdi.org"
    assert doc["generated"] == NOW_ISO
    assert isinstance(doc["counts"], dict)
    assert isinstance(doc["endpoints"], dict)
    catalog_ids = {c["id"] for c in doc["catalogs"]}
    assert catalog_ids == {"trimet", "unosat", "bad-catalog"}


def test_build_index_counts_only_ok_and_degraded_tilesets():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_index(full, NOW_ISO)
    by_id = {c["id"]: c for c in doc["catalogs"]}
    # trimet has one "ok" and one "degraded" tileset (counted), plus
    # "unavailable" and "retired" ones (not counted).
    assert by_id["trimet"]["tilesets"] == 2
    assert doc["counts"]["tilesets"] == 4  # 2 trimet + 1 unosat + 1 bad-catalog


def test_build_index_catalog_entries_have_urls():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_index(full, NOW_ISO)
    entry = next(c for c in doc["catalogs"] if c["id"] == "trimet")
    assert entry["index"] == f"{PUBLIC_BASE}/catalogs/trimet/index.json"
    assert entry["title"] == "TriMet"


def test_build_index_endpoints_includes_href_lookup_shard_template():
    # issue #3: a client discovers the shard route the same way it
    # discovers every other route, through index.json's endpoints block.
    full, _gateway = build_full_and_gateway()
    doc = documents.build_index(full, NOW_ISO)
    assert doc["endpoints"]["href_lookup_shard"] == f"{PUBLIC_BASE}/lookup/{{prefix}}.json"


def test_build_index_endpoints_names_the_two_index_pages_and_the_llms_txt_guide():
    # basemaps-docs brief: an agent landing on /index.json alone (never
    # having read README.md or /llms.txt first) should still be able to
    # find the human catalogs/basemaps indexes and this service's own
    # agent guide, the same way it already finds catalog_page/style/etc.
    full, _gateway = build_full_and_gateway()
    doc = documents.build_index(full, NOW_ISO)
    assert doc["endpoints"]["catalogs_index"] == f"{PUBLIC_BASE}/catalogs/"
    assert doc["endpoints"]["basemaps_index"] == f"{PUBLIC_BASE}/basemaps/"
    assert doc["endpoints"]["basemap_page"] == f"{PUBLIC_BASE}/basemaps/{{name}}/"
    assert doc["endpoints"]["llms_txt"] == f"{PUBLIC_BASE}/llms.txt"


def test_build_index_truncates_a_long_catalog_title():
    # review fix round 2, item 1: display caps weren't applied to catalog
    # titles in index.json ("documents.py:164" in the reviewer's finding).
    full, _gateway = build_full_and_gateway()
    full["catalogs"]["trimet"]["title"] = "T" * 50_000
    doc = documents.build_index(full, NOW_ISO)
    entry = next(c for c in doc["catalogs"] if c["id"] == "trimet")
    assert len(entry["title"]) == 201
    assert entry["title"].endswith("…")


# --- build_catalog_index --------------------------------------------------------


def test_build_catalog_index_only_includes_ok_and_degraded_tilesets():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    ids = {t["id"] for t in doc["tilesets"]}
    assert ids == {"trimet/roads", "trimet/stops"}


def test_build_catalog_index_tileset_has_ready_to_paste_urls_and_source():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["tilejson_url"] == f"{PUBLIC_BASE}/vector/trimet/roads/tilejson.json"
    # PR #19 review, design ruling B: a human-paste surface -- the catalog
    # index's own ready-to-paste tiles_url, and the "Use in MapLibre"/"Use
    # in OpenLayers"/QGIS snippets built from it -- must outlive a resync,
    # so it is the UNVERSIONED template. Only TileJSON's tiles[] (refetched
    # mechanically by clients) gets the versioned one.
    assert entry["tiles_url"] == f"{PUBLIC_BASE}/vector/trimet/roads/{{z}}/{{x}}/{{y}}.mvt"
    assert entry["source_url"] == "https://trimet.example.org/data/roads.pmtiles"
    # review fix round 2, item 3: looked up by full style key (via each
    # style's own tileset_ids), not the manifest's per-tileset bare-id
    # list -- which correctly surfaces both styles the fixture ties to
    # this tileset, "default" and "muted".
    assert entry["styles"] == ["trimet/roads/default", "trimet/roads/muted"]


def test_build_catalog_index_tileset_carries_the_full_layer_list():
    # review fix round 1, item 2: "layers" is the full vector_layers id
    # list in archive order, distinct from "default_layers".
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["layers"] == ["roads"]
    assert entry["default_layers"] == ["roads"]


def test_build_catalog_index_raster_tileset_has_empty_layer_list():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("unosat", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "unosat/imagery")
    assert entry["layers"] == []


def test_build_catalog_index_truncates_a_long_title_with_an_ellipsis():
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["title"] = "T" * 250
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(entry["title"]) == 201
    assert entry["title"].endswith("…")
    assert entry["title"].startswith("T" * 200)


def test_build_catalog_index_truncates_a_long_description_with_an_ellipsis():
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["description"] = "D" * 1500
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(entry["description"]) == 1001
    assert entry["description"].endswith("…")


def test_build_catalog_index_does_not_truncate_a_short_title_or_description():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["title"] == "A Tileset"
    assert entry["description"] == "A tileset description."


def test_build_catalog_index_description_preserves_newlines():
    # review fix round 3 (found while verifying byte-identical live
    # output): a multi-paragraph markdown description must not have its
    # blank-line paragraph breaks deleted by the display cap.
    full, _gateway = build_full_and_gateway()
    description = "Para one.\n\nPara two.\n\nPara three."
    full["tilesets"]["trimet/roads"]["description"] = description
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["description"] == description


def test_build_catalog_index_includes_every_style_result():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    results = {s["id"]: s["result"] for s in doc["styles"]}
    assert results == {"default": "ok", "muted": "ok_with_notes", "broken": "rejected"}


def test_build_catalog_index_rejected_style_has_notes_and_no_url():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    broken = next(s for s in doc["styles"] if s["id"] == "broken")
    assert broken["notes"] == ["no layers left"]
    assert "url" not in broken


def test_build_catalog_index_ok_style_has_url():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    default = next(s for s in doc["styles"] if s["id"] == "default")
    assert default["url"] == f"{PUBLIC_BASE}/styles/trimet/roads/default.json"


def test_build_catalog_index_style_entry_has_full_key():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    default = next(s for s in doc["styles"] if s["id"] == "default")
    assert default["key"] == "trimet/roads/default"


def test_build_catalog_index_two_collections_with_colliding_bare_style_id():
    # review fix round 2, item 3: two collections in one catalog each
    # publish a style with the bare id "default" (the common case --
    # nearly every collection does). Each tileset's section must show
    # its own style's URL, never the other one's, which bare-id lookup
    # cannot tell apart.
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/signals"] = dict(full["tilesets"]["trimet/roads"])
    full["tilesets"]["trimet/signals"]["collection_id"] = "signals"
    full["tilesets"]["trimet/signals"]["href"] = "https://trimet.example.org/data/signals.pmtiles"
    full["styles"]["trimet/signals/default"] = {
        "tileset_ids": ["trimet/signals"],
        "source_href": "https://trimet.example.org/styles/signals-default.json",
        "title": "Default",
        "is_default": True,
        "result": "ok",
        "notes": [],
    }

    doc = documents.build_catalog_index("trimet", full)
    roads = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    signals = next(t for t in doc["tilesets"] if t["id"] == "trimet/signals")
    assert "trimet/roads/default" in roads["styles"]
    assert "trimet/signals/default" not in roads["styles"]
    assert "trimet/signals/default" in signals["styles"]
    assert "trimet/roads/default" not in signals["styles"]

    styles_by_key = {s["key"]: s for s in doc["styles"]}
    assert (
        styles_by_key["trimet/roads/default"]["url"]
        == f"{PUBLIC_BASE}/styles/trimet/roads/default.json"
    )
    assert (
        styles_by_key["trimet/signals/default"]["url"]
        == f"{PUBLIC_BASE}/styles/trimet/signals/default.json"
    )


def test_build_catalog_index_reports_stac_valid_false():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("bad-catalog", full)
    assert doc["stac_valid"] is False


def test_tileset_styles_list_excludes_a_rejected_style_tied_to_it():
    # review fix round 3, item 3: a tileset's "styles" array in the
    # catalog index lists only published styles (ok/ok_with_notes); a
    # rejected style whose tileset_ids happens to still name it (e.g. it
    # resolved to a tileset that has since become unavailable) must not
    # appear there.
    full, _gateway = build_full_and_gateway()
    full["styles"]["trimet/roads/broken-too"] = {
        "tileset_ids": ["trimet/roads"],
        "source_href": "https://trimet.example.org/styles/broken-too.json",
        "title": "Broken too",
        "is_default": False,
        "result": "rejected",
        "notes": ["no layers left"],
    }
    doc = documents.build_catalog_index("trimet", full)
    roads = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert "trimet/roads/broken-too" not in roads["styles"]
    assert "trimet/roads/default" in roads["styles"]  # the ok one stays


def test_tileset_style_index_is_built_once_not_rescanned_per_tileset(monkeypatch):
    # review fix round 3, item 3: the per-tileset rescan of every style
    # made build_catalog_index O(tilesets * styles), measured by the
    # reviewer at 3.4s for 5,000 tilesets x 5,000 styles. Spying on
    # dict.items() calls against the styles mapping during one
    # build_catalog_index run would be fragile, so this instead asserts
    # the structural fix directly: _build_tileset_style_index is called
    # exactly once per build_catalog_index call, not once per tileset.
    full, _gateway = build_full_and_gateway()
    calls = []
    real = documents._build_tileset_style_index

    def spy(catalog_id, styles):
        calls.append(catalog_id)
        return real(catalog_id, styles)

    monkeypatch.setattr(documents, "_build_tileset_style_index", spy)
    documents.build_catalog_index("trimet", full)
    assert calls == ["trimet"]


def test_build_catalog_index_truncates_its_own_catalog_title():
    # review fix round 2, item 1 ("documents.py:282" in the reviewer's
    # finding): build_catalog_index's own top-level "title" was uncapped.
    full, _gateway = build_full_and_gateway()
    full["catalogs"]["trimet"]["title"] = "T" * 50_000
    doc = documents.build_catalog_index("trimet", full)
    assert len(doc["title"]) == 201
    assert doc["title"].endswith("…")


def test_build_catalog_index_truncates_a_long_style_title():
    # review fix round 2, item 1 ("documents.py:235" in the reviewer's
    # finding): style titles were uncapped.
    full, _gateway = build_full_and_gateway()
    full["styles"]["trimet/roads/default"]["title"] = "T" * 50_000
    doc = documents.build_catalog_index("trimet", full)
    default = next(s for s in doc["styles"] if s["id"] == "default")
    assert len(default["title"]) == 201
    assert default["title"].endswith("…")


def test_build_catalog_index_caps_a_long_style_note_and_the_note_count():
    # review fix round 2, item 1 ("documents.py:238" in the reviewer's
    # finding): style notes were uncapped, both in length and in count.
    full, _gateway = build_full_and_gateway()
    full["styles"]["trimet/stops/broken"]["notes"] = ["N" * 50_000] + [
        f"note {i}" for i in range(25)
    ]
    doc = documents.build_catalog_index("trimet", full)
    broken = next(s for s in doc["styles"] if s["id"] == "broken")
    assert len(broken["notes"][0]) == 301
    assert broken["notes"][0].endswith("…")
    assert len(broken["notes"]) == 21  # 20 notes + the "+N more" marker
    assert broken["notes"][-1].startswith("+")


def test_build_catalog_index_caps_the_layer_list_to_100_ids_and_counts_the_rest(tmp_path):
    # review fix round 4, item 1c: a catalog-index entry carries at most
    # 100 layer ids (the full list lives in that tileset's TileJSON) plus
    # the true total as an integer, so a page can still say "+N more"
    # without the index document carrying N ids.
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": f"layer-{i}", "fields": {}, "minzoom": 0, "maxzoom": 12} for i in range(1500)
    ]
    full["tilesets"]["trimet/roads"]["default_layers"] = [f"layer-{i}" for i in range(1500)]
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(entry["layers"]) == 100
    assert entry["layers"][0] == "layer-0"
    assert entry["layer_count"] == 1500
    assert len(entry["default_layers"]) == 100
    assert entry["default_layer_count"] == 1500


def test_build_catalog_index_layer_counts_are_the_full_list_lengths():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["layer_count"] == len(entry["layers"]) == 1
    assert entry["default_layer_count"] == len(entry["default_layers"]) == 1


def test_build_catalog_index_caps_a_long_layer_id():
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": "L" * 50_000, "fields": {}, "minzoom": 0, "maxzoom": 12}
    ]
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(entry["layers"][0]) == 201
    assert entry["layers"][0].endswith("…")


def test_build_catalog_index_caps_a_long_license():
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["license"] = "L" * 50_000
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(entry["license"]) == 101
    assert entry["license"].endswith("…")


def test_catalog_style_entry_raises_rather_than_build_a_nonexistent_route():
    # review fix round 1, item 5 (documents.py:214-215): a style key with
    # no collection-path segment has no real /styles/{catalog}/{style}.json
    # route to point to; the old code built one anyway, silently. Since
    # ids.collection_path (fix round 1 of the prior review) never returns
    # "" any more, this is unreachable through build_catalog_index itself
    # -- so this test calls the private helper directly to pin the raise.
    style_record = {"result": "ok", "title": "x", "source_href": "https://x", "tileset_ids": []}
    try:
        documents._catalog_style_entry("cat/style-id", "cat", style_record)
    except ValueError as exc:
        assert "collection path" in str(exc)
    else:
        raise AssertionError("expected ValueError for a style key with no collection path")


def test_build_catalog_index_has_no_generated_field():
    # task-6 decisions: a "generated" timestamp appears only in index.json,
    # lookup.json and the manifests, or every catalog's document would
    # re-upload every night even when the catalog itself hasn't changed.
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    assert "generated" not in doc


# --- errors/404.json ------------------------------------------------------------


def test_errors_404_shape():
    assert documents.errors_404() == {"error": "not found"}


# --- write_documents: orchestration ---------------------------------------------


def test_write_documents_writes_tilejson_for_every_gateway_tileset(tmp_path):
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    for tileset_id in gateway["vector"]:
        path = tmp_path / "vector" / tileset_id / "tilejson.json"
        assert path.exists(), tileset_id


def test_write_documents_writes_lookup_index_and_catalog_indexes(tmp_path):
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    assert (tmp_path / "lookup.json").exists()
    assert (tmp_path / "index.json").exists()
    for catalog_id in full["catalogs"]:
        assert (tmp_path / "catalogs" / catalog_id / "index.json").exists()
    assert (tmp_path / "errors" / "404.json").exists()


def test_write_documents_writes_all_256_lookup_shards(tmp_path):
    # issue #3: every shard file exists every build, even an empty one.
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    for i in range(256):
        prefix = f"{i:02x}"
        path = tmp_path / "lookup" / f"{prefix}.json"
        assert path.exists(), prefix
        doc = json.loads(path.read_text())
        assert doc["schema"] == 1
        assert "by_href" in doc


def test_write_documents_lookup_shard_contains_the_sample_hrefs_own_entry(tmp_path):
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    href = "https://trimet.example.org/data/roads.pmtiles"
    prefix = documents.href_shard_prefix(href)
    doc = json.loads((tmp_path / "lookup" / f"{prefix}.json").read_text())
    assert doc["by_href"][href] == ["trimet/roads"]


def _full_and_gateway_with_one_oversized_shard(count: int) -> tuple[dict, dict]:
    """``full``/``gateway`` with ``count`` tilesets whose hrefs all hash to
    shard prefix ``"00"`` -- enough (measured independently with hashlib
    and gzip: 600 crosses documents.MAX_SHARD_GZIPPED_BYTES with headroom
    to spare) to push that one shard's gzipped size over the guideline."""
    tilesets: dict[str, dict] = {}
    i = 0
    found = 0
    while found < count:
        href = (
            f"https://publisher-{i}.example.org/data/"
            f"archive-{i}-very-long-unique-path-segment.pmtiles"
        )
        i += 1
        if documents.href_shard_prefix(href) != "00":
            continue
        tileset_id = f"huge/tileset-{found:06d}"
        tilesets[tileset_id] = _tileset(
            catalog="huge", collection_id=f"tileset-{found:06d}", href=href
        )
        found += 1
    full = {"generated": NOW_ISO, "tilesets": tilesets, "catalogs": {}, "styles": {}}
    gateway_vector = {
        tid: {
            "u": record["read_url"],
            "v": record["version"],
            "t": record["header"]["tile_type"],
            "z": [record["header"]["minzoom"], record["header"]["maxzoom"]],
        }
        for tid, record in tilesets.items()
    }
    gateway = {"generated": NOW_ISO, "vector": gateway_vector, "basemaps": {}}
    return full, gateway


def test_write_documents_warns_when_a_shard_exceeds_the_gzip_guideline(tmp_path):
    # issue #3's own measurement: real shards stay well under 4 KB
    # gzipped, with ~2.1x headroom -- but that is not enforced anywhere,
    # so an operator needs a warning before a client's "one small shard"
    # premise quietly breaks down. This never changes what gets written.
    full, gateway = _full_and_gateway_with_one_oversized_shard(600)
    result = documents.write_documents(tmp_path, full, gateway)
    assert (tmp_path / "lookup" / "00.json").exists()
    assert any(
        "lookup/00.json" in warning and "gzipped" in warning for warning in result.warnings
    ), result.warnings


def test_write_documents_does_not_warn_for_an_ordinary_small_shard(tmp_path):
    full, gateway = build_full_and_gateway()
    result = documents.write_documents(tmp_path, full, gateway)
    assert not any("gzipped" in warning for warning in result.warnings), result.warnings


def test_write_documents_output_is_valid_json_with_trailing_newline(tmp_path):
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    path = tmp_path / "index.json"
    text = path.read_text()
    assert text.endswith("\n")
    json.loads(text)  # does not raise


def test_write_documents_is_deterministic_across_two_runs(tmp_path):
    full, gateway = build_full_and_gateway()
    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"
    documents.write_documents(out1, full, gateway)
    documents.write_documents(out2, full, gateway)
    for path1 in sorted(out1.rglob("*.json")):
        path2 = out2 / path1.relative_to(out1)
        assert path1.read_text() == path2.read_text()


# --- per-document safety net (review fix round 4) ------------------------------
#
# Every bound above is on an input; this is the last line of defence on the
# output side: whatever happens upstream (a bug here, a manifest written by
# an older build, a shape nobody anticipated), the run must never write a
# public document over MAX_DOCUMENT_BYTES, and must not fail either.


def _record_with_huge_vector_layers(full, tileset_id, *, layer_count, id_length):
    # Deliberately bypasses sanitize.bounded_vector_layers: a synthetic
    # manifest, as if written by an earlier build or a bug, is exactly the
    # case this net exists for.
    full["tilesets"][tileset_id]["vector_layers"] = [
        {"id": f"{i:07d}" + "L" * id_length} for i in range(layer_count)
    ]


def test_write_documents_refuses_to_write_a_document_over_the_limit(tmp_path):
    full, gateway = build_full_and_gateway()
    _record_with_huge_vector_layers(full, "trimet/roads", layer_count=20_000, id_length=500)
    result = documents.write_documents(tmp_path, full, gateway)

    assert not (tmp_path / "vector" / "trimet" / "roads" / "tilejson.json").exists()
    assert "vector/trimet/roads/tilejson.json" not in result.keys
    assert any(
        "vector/trimet/roads/tilejson.json" in warning and str(documents.MAX_DOCUMENT_BYTES)
        in warning
        for warning in result.warnings
    ), result.warnings
    # the run goes on: every other document is still written.
    assert (tmp_path / "vector" / "trimet" / "stops" / "tilejson.json").exists()
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "lookup.json").exists()
    assert (tmp_path / "errors" / "404.json").exists()


def test_write_documents_never_writes_a_document_over_the_limit(tmp_path):
    full, gateway = build_full_and_gateway()
    for tileset_id in list(full["tilesets"]):
        _record_with_huge_vector_layers(full, tileset_id, layer_count=20_000, id_length=500)
    documents.write_documents(tmp_path, full, gateway)
    for path in tmp_path.rglob("*.json"):
        assert path.stat().st_size <= documents.MAX_DOCUMENT_BYTES, path


def test_write_documents_truncates_an_oversized_catalog_index(tmp_path):
    full, gateway = _full_with_oversized_catalog_index()
    result = documents.write_documents(tmp_path, full, gateway)

    path = tmp_path / "catalogs" / "trimet" / "index.json"
    assert path.stat().st_size <= documents.MAX_DOCUMENT_BYTES
    doc = json.loads(path.read_text())
    assert doc["truncated"] is True
    assert doc["catalog"] == "trimet"
    # the true totals are kept even though the lists are cut.
    eligible = sum(
        1
        for record in full["tilesets"].values()
        if record["catalog"] == "trimet" and record["status"] in documents.ELIGIBLE_TILESET_STATUSES
    )
    assert doc["tileset_count"] == eligible
    assert 0 < len(doc["tilesets"]) < eligible
    assert doc["style_count"] == len(
        [key for key in full["styles"] if key.startswith("trimet/")]
    )
    assert any("catalogs/trimet/index.json" in warning for warning in result.warnings)
    assert "catalogs/trimet/index.json" in result.keys


def test_write_documents_catalog_index_keeps_no_truncated_flag_when_it_fits(tmp_path):
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    doc = json.loads((tmp_path / "catalogs" / "trimet" / "index.json").read_text())
    assert "truncated" not in doc
    assert "tileset_count" not in doc
    # task-13 brief C3: style_count is always present (the styles list is
    # capped at 500 entries whether or not the document was truncated).
    assert doc["style_count"] == len(doc["styles"]) == 3


def _full_with_oversized_catalog_index():
    """A synthetic manifest whose trimet catalog index would be ~15MB: 400
    tilesets, each with the most layer ids a catalog entry can carry."""
    from copy import deepcopy

    full, gateway = build_full_and_gateway()
    template = full["tilesets"]["trimet/roads"]
    for index in range(400):
        tileset_id = f"trimet/generated-{index}"
        record = deepcopy(template)
        record["collection_id"] = f"generated-{index}"
        record["href"] = f"https://trimet.example.org/data/generated-{index}.pmtiles"
        record["version"] = f"{index:012x}"
        record["vector_layers"] = [
            {"id": f"{i:03d}" + "L" * 500} for i in range(documents.MAX_LAYERS_IN_INDEX_ENTRY)
        ]
        record["default_layers"] = [layer["id"] for layer in record["vector_layers"]]
        full["tilesets"][tileset_id] = record
        header = record["header"]
        gateway["vector"][tileset_id] = {
            "u": record["href"],
            "v": record["version"],
            "t": header["tile_type"],
            "z": [header["minzoom"], header["maxzoom"]],
        }
    return full, gateway


# --- entry layer lists bounded in bytes (review fix round 5, ruling 2) ----

NON_BMP = "\U0001d54f"


def test_catalog_index_entry_layer_lists_are_bounded_in_bytes():
    full, _gateway = build_full_and_gateway()
    ids = [f"{i:03d}" + NON_BMP * 60 for i in range(100)]
    full["tilesets"]["trimet/roads"]["vector_layers"] = [{"id": i} for i in ids]
    full["tilesets"]["trimet/roads"]["default_layers"] = list(ids)
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(json.dumps(entry["layers"])) <= documents.MAX_LAYERS_BYTES_IN_INDEX_ENTRY
    assert len(json.dumps(entry["default_layers"])) <= documents.MAX_LAYERS_BYTES_IN_INDEX_ENTRY
    # fewer ids than the 100-id cap would allow, and the counts stay true.
    assert 0 < len(entry["layers"]) < 100
    assert entry["layer_count"] == 100
    assert entry["default_layer_count"] == 100


def test_catalog_index_entry_keeps_100_short_ids_within_the_byte_bound():
    full, _gateway = build_full_and_gateway()
    ids = [f"layer-{i}" for i in range(150)]
    full["tilesets"]["trimet/roads"]["vector_layers"] = [{"id": i} for i in ids]
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert len(entry["layers"]) == 100
    assert entry["layer_count"] == 150


# --- lookup.json and index.json are always written (ruling 6) -------------


def _full_with_a_huge_lookup(count=5002):
    """The reviewer's case: enough tilesets with 2,048-character hrefs that
    lookup.json alone is 15MB -- over the 8 MiB per-document net, which
    would have removed it from the site bucket."""
    from copy import deepcopy

    full, gateway = build_full_and_gateway()
    template = full["tilesets"]["trimet/roads"]
    for index in range(count):
        tileset_id = f"trimet/generated-{index}"
        record = deepcopy(template)
        record["collection_id"] = f"generated-{index}"
        record["href"] = (
            "https://trimet.example.org/data/" + f"{index:06d}" + "a" * 1990 + ".pmtiles"
        )
        record["version"] = f"{index:012x}"
        record["vector_layers"] = [{"id": "roads"}]
        full["tilesets"][tileset_id] = record
        header = record["header"]
        gateway["vector"][tileset_id] = {
            "u": record["href"],
            "v": record["version"],
            "t": header["tile_type"],
            "z": [header["minzoom"], header["maxzoom"]],
        }
    return full, gateway


def test_write_documents_always_writes_lookup_json_even_over_the_per_document_net():
    import tempfile
    from pathlib import Path as _Path

    full, gateway = _full_with_a_huge_lookup()
    out_dir = _Path(tempfile.mkdtemp())
    result = documents.write_documents(out_dir, full, gateway)
    lookup = out_dir / "lookup.json"
    assert lookup.exists()
    assert lookup.stat().st_size > documents.MAX_DOCUMENT_BYTES
    assert "lookup.json" in result.keys
    assert (out_dir / "index.json").exists()
    assert not any("lookup.json not written" in warning for warning in result.warnings)


def test_write_documents_raises_and_writes_nothing_when_lookup_json_is_impossibly_large(
    tmp_path, monkeypatch
):
    full, gateway = _full_with_a_huge_lookup(count=50)
    monkeypatch.setattr(documents, "MAX_CRITICAL_DOCUMENT_BYTES", 1024)
    with pytest.raises(documents.DocumentTooLargeError, match="lookup.json") as excinfo:
        documents.write_documents(tmp_path, full, gateway)
    # a partial site must not be publishable: nothing at all was written.
    assert list(tmp_path.rglob("*")) == []
    # review D2: the exception's own message says so too, not just cli.py's
    # print statements -- a direct caller (not going through the CLI) must
    # see this without reading cli.py's source.
    assert "incomplete" in str(excinfo.value)
    assert "must not be published" in str(excinfo.value)


# --- browser_url: Portolan Browser deep link (phase-1 pages brief, part 2) ---
#
# portolan-browser's own toBrowserPath getter (~/repos/portolan-browser
# src/store/index.js:491-503, read-only reference): for an https URL it
# omits the protocol segment (https is the router's default) and builds
# "/external/{authority}/{path}" + "?{query}" when there is one, with the
# URL's own fragment dropped (it is never reassembled). documents.browser_url
# mirrors exactly that, for the https-only case this field is gated to.


def test_browser_url_builds_the_external_deep_link_for_an_https_href():
    url = documents.browser_url("https://registry.example.com/catalogs/trimet.json")
    assert url == (
        f"{documents.PORTOLAN_BROWSER_ORIGIN}/#/external/"
        "registry.example.com/catalogs/trimet.json"
    )
    assert url.startswith(f"{documents.PORTOLAN_BROWSER_ORIGIN}/")


def test_browser_url_keeps_a_query_string():
    url = documents.browser_url("https://registry.example.com/collection.json?a=1&b=2")
    assert url == (
        f"{documents.PORTOLAN_BROWSER_ORIGIN}/#/external/"
        "registry.example.com/collection.json?a=1&b=2"
    )


def test_browser_url_drops_the_hrefs_own_fragment():
    # urlsplit already separates the fragment out; browser_url never
    # reassembles it, the same way portolan-browser's own getter (built
    # from query() alone, never a fragment) does not either.
    url = documents.browser_url("https://registry.example.com/x#ignored")
    assert url == f"{documents.PORTOLAN_BROWSER_ORIGIN}/#/external/registry.example.com/x"
    assert "ignored" not in url


@pytest.mark.parametrize(
    "href",
    [
        None,
        "",
        "javascript:alert(1)",
        "http://registry.example.com/x",  # not https
        "https://user:pass@registry.example.com/x",  # userinfo -- unsafe_url_reasons rejects
        "https://localhost/x",  # reserved top-level label
        "https://registry.example.com:8443/x",  # explicit port -- rejected
        "not a url at all",
        "https://registry.example.com/has space",  # whitespace anywhere -- rejected
        42,
    ],
)
def test_browser_url_is_none_when_urlsafety_rejects_the_href(href):
    assert documents.browser_url(href) is None


def test_browser_url_never_breaks_out_of_its_origin_or_fragment_for_a_hostile_href():
    # The exact hostile shapes the brief calls out: an embedded '#', an
    # embedded '?', and quotes. None may change the string's origin
    # prefix or introduce a second '#'. (A very-long href is its own case
    # below -- fix round 1, F4 rejects it outright past 2,048 characters.)
    hostile_hrefs = [
        'https://registry.example.com/x"><script>alert(1)</script>',
        "https://registry.example.com/x'y",
        "https://registry.example.com/a#b?c=1",  # '#' starts the fragment; dropped entirely
    ]
    for href in hostile_hrefs:
        url = documents.browser_url(href)
        assert url is not None, href
        assert url.startswith(f"{documents.PORTOLAN_BROWSER_ORIGIN}/"), href
        # exactly one '#', immediately after the origin's trailing slash.
        assert url.count("#") == 1, href
        assert url.index("#") == len(documents.PORTOLAN_BROWSER_ORIGIN) + 1, href


def test_build_catalog_index_tileset_entry_has_browser_url_from_collection_href():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["browser_url"] == documents.browser_url(
        full["tilesets"]["trimet/roads"]["collection_href"]
    )


def test_build_catalog_index_tileset_entry_omits_browser_url_when_collection_href_is_unsafe():
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["collection_href"] = "javascript:alert(1)"
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert "browser_url" not in entry


def test_build_catalog_index_has_browser_url_from_catalog_url():
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)
    assert doc["browser_url"] == documents.browser_url(full["catalogs"]["trimet"]["catalog_url"])


def test_build_catalog_index_omits_browser_url_when_catalog_url_is_unsafe():
    full, _gateway = build_full_and_gateway()
    full["catalogs"]["trimet"]["catalog_url"] = "javascript:alert(1)"
    doc = documents.build_catalog_index("trimet", full)
    assert "browser_url" not in doc


# --- fix round 1 ------------------------------------------------------------
#
# F3: toBrowserPath (~/repos/portolan-browser src/store/index.js:497) strips
# only ONE leading slash from the path (``.replace(/^\//, '')``);
# ``str.lstrip('/')`` stripped all of them, losing a "//" artifact a hostile
# or malformed href's path can carry.


def test_browser_url_strips_only_one_leading_slash_from_the_path():
    url = documents.browser_url("https://registry.example.com//evil.com/path")
    assert url == (
        f"{documents.PORTOLAN_BROWSER_ORIGIN}/#/external/"
        "registry.example.com//evil.com/path"
    )


# F4: unsafe_url_reasons only rejects a backslash inside the authority, so
# "https://registry.example.com/a\\evil.com/b" passed through unchanged and
# landed verbatim in the fragment. browser_url is conservative on top of it
# (optional field): a backslash, any ASCII control character, or whitespace
# anywhere in href, or an href over 2,048 characters, all omit the link --
# without changing urlsafety's own shared behaviour for its other callers.


@pytest.mark.parametrize(
    "href",
    [
        "https://registry.example.com/a\\evil.com/b",
        "https://registry.example.com/a\x07b",
        "https://registry.example.com/a\tb",
        "https://registry.example.com/a\nb",
    ],
)
def test_browser_url_omits_the_link_for_a_backslash_control_char_or_whitespace(href):
    assert documents.browser_url(href) is None


def test_unsafe_url_reasons_itself_is_unchanged_by_the_backslash_case():
    # browser_url's extra conservatism must not leak into urlsafety's
    # shared behaviour for its other callers.
    from portolan_tiles_sync import urlsafety

    assert urlsafety.unsafe_url_reasons("https://registry.example.com/a\\evil.com/b") == []


def test_browser_url_links_an_href_of_exactly_2048_characters():
    prefix = "https://registry.example.com/"
    href = prefix + "a" * (2048 - len(prefix))
    assert len(href) == 2048
    assert documents.browser_url(href) is not None


def test_browser_url_omits_an_href_of_2049_characters():
    prefix = "https://registry.example.com/"
    href = prefix + "a" * (2049 - len(prefix))
    assert len(href) == 2049
    assert documents.browser_url(href) is None


# --- task-15: wiring wmts.py/ogcapi.py into write_documents ---------------


def test_write_documents_writes_the_wmts_and_ogc_documents(tmp_path):
    full, gateway = build_full_and_gateway()
    result = documents.write_documents(tmp_path, full, gateway)

    wmts_path = tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml"
    assert wmts_path.exists()
    assert "wmts/trimet/1.0.0/WMTSCapabilities.xml" in result.keys
    basemaps_wmts = tmp_path / "wmts" / "basemaps" / "1.0.0" / "WMTSCapabilities.xml"
    assert basemaps_wmts.exists()

    ogc_landing = tmp_path / "ogc" / "trimet" / "index.json"
    assert ogc_landing.exists()
    assert "ogc/trimet/index.json" in result.keys
    assert json.loads(ogc_landing.read_text())["title"] == "TriMet"

    root_ogc = tmp_path / "ogc" / "index.json"
    assert root_ogc.exists()
    tms_doc = tmp_path / "ogc" / "tileMatrixSets" / "index.json"
    assert tms_doc.exists()

    collection_doc = tmp_path / "ogc" / "trimet" / "collections" / "trimet%2Froads" / "index.json"
    # contracts.md §5 (fix round 1, C1): the site-bucket key uses the plain,
    # DECODED tileset id, never %2F.
    assert not collection_doc.exists()
    decoded_collection_doc = (
        tmp_path / "ogc" / "trimet" / "collections" / "trimet/roads" / "index.json"
    )
    assert decoded_collection_doc.exists()


def test_write_documents_wmts_xml_parses(tmp_path):
    import xml.etree.ElementTree as ET

    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    path = tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml"
    ET.parse(path)  # does not raise


def test_a_wmts_document_over_8mib_is_skipped_with_a_warning_not_raised(tmp_path, monkeypatch):
    # wmts.documents_for drops an oversized document silently (contracts.md
    # §15); write_documents must detect the drop by diffing the keys it
    # expected against the keys wmts.documents_for actually returned, and
    # turn it into a run warning rather than letting it vanish with no
    # trace -- never an exception (contracts.md §8: no single item aborts
    # the run).
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 1024)
    full, gateway = build_full_and_gateway()
    result = documents.write_documents(tmp_path, full, gateway)

    assert not (tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml").exists()
    assert any(
        "wmts/trimet/1.0.0/WMTSCapabilities.xml" in warning and "1024" in warning
        for warning in result.warnings
    ), result.warnings
    # the run goes on: other documents are still written.
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "lookup.json").exists()


def test_an_ogc_document_over_8mib_is_skipped_with_a_warning_not_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 1024)
    full, gateway = build_full_and_gateway()
    result = documents.write_documents(tmp_path, full, gateway)

    assert not (tmp_path / "ogc" / "trimet" / "index.json").exists()
    assert any(
        "ogc/trimet/index.json" in warning and "1024" in warning for warning in result.warnings
    ), result.warnings
    assert (tmp_path / "index.json").exists()


def test_one_bad_tileset_does_not_stop_the_wmts_or_ogc_step(tmp_path):
    # contracts.md §8: a malformed tileset record must cost only its own
    # layer/collection documents, never abort the whole wmts/ogc step.
    full, gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["header"] = "not a header"
    documents.write_documents(tmp_path, full, gateway)

    # the basemaps WMTS document and every other catalog's documents are
    # still written.
    assert (tmp_path / "wmts" / "basemaps" / "1.0.0" / "WMTSCapabilities.xml").exists()
    assert (tmp_path / "ogc" / "unosat" / "index.json").exists()
    assert (tmp_path / "index.json").exists()


def test_one_bad_catalog_does_not_stop_the_ogc_step_for_other_catalogs(tmp_path, monkeypatch):
    # task-15 review round 1, I1: a catalog-level OGC builder (landing/
    # conformance/api/collections) raising must cost only that catalog's
    # own OGC documents, never another catalog's, never the whole step
    # (contracts.md §8) -- unlike the per-key WRITE guard alone, which
    # never protected the BUILD call itself.
    full, gateway = build_full_and_gateway()
    real_landing_document = ogcapi.landing_document

    def flaky_landing_document(full_arg, catalog):
        if catalog == "unosat":
            raise RuntimeError("boom")
        return real_landing_document(full_arg, catalog)

    monkeypatch.setattr(ogcapi, "landing_document", flaky_landing_document)
    result = documents.write_documents(tmp_path, full, gateway)

    # the bad catalog's OGC documents are not written at all.
    assert not (tmp_path / "ogc" / "unosat").exists()
    # every OTHER catalog's OGC documents still get written.
    assert (tmp_path / "ogc" / "trimet" / "index.json").exists()
    assert (tmp_path / "ogc" / "bad-catalog" / "index.json").exists()
    # the sibling family (WMTS) for the SAME catalog is unaffected -- the
    # two families are guarded independently.
    assert (tmp_path / "wmts" / "unosat" / "1.0.0" / "WMTSCapabilities.xml").exists()
    # the run records the one failure and keeps going: index.json (and
    # every other document family) still gets written.
    assert any("unosat" in warning for warning in result.warnings), result.warnings
    assert (tmp_path / "index.json").exists()
    # task-15 review round 2, F2: named by catalog, for publish to protect
    # its previously-published keys from deletion.
    assert result.incomplete_compat_catalogs == {"wmts": [], "ogc": ["unosat"]}


def test_one_bad_catalog_does_not_stop_the_wmts_step_for_other_catalogs(tmp_path, monkeypatch):
    # Same shape as the OGC test above, for WMTS's own per-catalog build
    # (wmts.documents_for_catalog -> layer_records), which today is well
    # protected at the per-TILESET level but -- before this fix -- had no
    # guard around the catalog-level call itself.
    full, gateway = build_full_and_gateway()
    real_layer_records = wmts.layer_records

    def flaky_layer_records(full_arg, catalog):
        if catalog == "unosat":
            raise RuntimeError("boom")
        return real_layer_records(full_arg, catalog)

    monkeypatch.setattr(wmts, "layer_records", flaky_layer_records)
    result = documents.write_documents(tmp_path, full, gateway)

    assert not (tmp_path / "wmts" / "unosat").exists()
    assert (tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml").exists()
    assert (tmp_path / "wmts" / "bad-catalog" / "1.0.0" / "WMTSCapabilities.xml").exists()
    assert (tmp_path / "wmts" / "basemaps" / "1.0.0" / "WMTSCapabilities.xml").exists()
    # the sibling family (OGC) for the SAME catalog is unaffected.
    assert (tmp_path / "ogc" / "unosat" / "index.json").exists()
    assert any("unosat" in warning for warning in result.warnings), result.warnings
    assert (tmp_path / "index.json").exists()
    assert result.incomplete_compat_catalogs == {"wmts": ["unosat"], "ogc": []}


def test_a_bad_ogc_root_document_build_does_not_crash_write_documents(tmp_path, monkeypatch):
    # task-15 review round 2, F1: ogcapi.root_documents(full) was being
    # built as part of the write loop's own `sorted(...)` header, OUTSIDE
    # any guard -- a build-time exception there (root_document iterates
    # every catalog) must cost only the 3 catalog-independent OGC
    # documents, never crash the whole step.
    full, gateway = build_full_and_gateway()

    def flaky_root_document(full_arg):
        raise RuntimeError("boom")

    monkeypatch.setattr(ogcapi, "root_document", flaky_root_document)
    result = documents.write_documents(tmp_path, full, gateway)

    assert not (tmp_path / "ogc" / "index.json").exists()
    # every catalog's own OGC/WMTS documents are still written.
    assert (tmp_path / "ogc" / "trimet" / "index.json").exists()
    assert (tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml").exists()
    assert any("ogc root document" in warning for warning in result.warnings), result.warnings
    assert (tmp_path / "index.json").exists()
    # task-15 review round 3: the 3 root keys are catalog-INDEPENDENT, so
    # incomplete_compat_catalogs (keyed by catalog) cannot protect them --
    # they must land in `skipped` directly, the same way the single
    # basemaps WMTS document already protects itself, or an unconditional
    # nightly `--delete` would remove all 3 global OGC entry points.
    assert set(ogcapi.ROOT_DOCUMENT_KEYS) <= set(result.skipped), result.skipped


def test_a_bad_basemaps_wmts_build_already_protects_its_one_key_from_deletion(
    tmp_path, monkeypatch
):
    # task-15 review round 3: checked whether the single basemaps WMTS
    # document has the same gap the 3 OGC root documents did. It does
    # not -- its own outer guard already passes skipped=/key= with the
    # one, statically-known key basemaps_documents always produces (it
    # never shards, unlike a real catalog over MAX_WMTS_LAYERS_PER_DOCUMENT),
    # so a build failure here was already correctly protected before this
    # round. Pinned directly so a future regression is caught.
    full, gateway = build_full_and_gateway()

    def flaky_basemap_layer_records(full_arg):
        raise RuntimeError("boom")

    monkeypatch.setattr(wmts, "basemap_layer_records", flaky_basemap_layer_records)
    result = documents.write_documents(tmp_path, full, gateway)

    basemaps_key = "wmts/basemaps/1.0.0/WMTSCapabilities.xml"
    assert not (tmp_path / "wmts" / "basemaps").exists()
    assert basemaps_key in result.skipped, result.skipped
    # every catalog's own documents are still written -- the whole step
    # survives, as it already did since round 1.
    assert (tmp_path / "ogc" / "trimet" / "index.json").exists()
    assert (tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml").exists()


def test_catalog_index_carries_rendered_urls_wmts_url_and_ogc_url(tmp_path):
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("trimet", full)

    assert doc["wmts_url"] == documents.ENDPOINTS["wmts_capabilities"].format(catalog="trimet")
    assert doc["ogc_url"] == documents.ENDPOINTS["ogc_landing"].format(catalog="trimet")

    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    assert set(entry["rendered_urls"]) == {"default", "muted"}
    assert entry["rendered_urls"]["default"] == (
        f"{documents.PUBLIC_BASE}/rendered/trimet/roads/default/{{z}}/{{x}}/{{y}}.png"
    )


def test_catalog_index_raster_tileset_has_no_rendered_urls(tmp_path):
    full, _gateway = build_full_and_gateway()
    doc = documents.build_catalog_index("unosat", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "unosat/imagery")
    # no published style record for this raster tileset -- nothing to
    # render through chiitiler (contracts.md §15: a raster tileset's own
    # route serves its real bytes directly, never /rendered/).
    assert entry["rendered_urls"] == {}


def test_index_json_endpoints_name_the_three_new_templates():
    assert documents.ENDPOINTS["wmts_capabilities"] == (
        f"{documents.PUBLIC_BASE}/wmts/{{catalog}}/1.0.0/WMTSCapabilities.xml"
    )
    assert documents.ENDPOINTS["ogc_landing"] == f"{documents.PUBLIC_BASE}/ogc/{{catalog}}/"
    assert documents.ENDPOINTS["rendered_tiles"] == (
        f"{documents.PUBLIC_BASE}/rendered/{{catalog}}/{{collection_path}}/"
        "{style_id}/{z}/{x}/{y}.png"
    )
    index_doc = documents.build_index({"catalogs": {}, "styles": {}}, NOW_ISO)
    assert "wmts_capabilities" in index_doc["endpoints"]
    assert "ogc_landing" in index_doc["endpoints"]
    assert "rendered_tiles" in index_doc["endpoints"]


def test_skipped_keys_are_reported_in_the_run_summary(tmp_path):
    # the existing "no single item may abort the run" machinery (guard.py)
    # must cover the new wmts/ogc per-item write loops the same way it
    # already covers tileset TileJSON and catalog indexes: a key the
    # writer itself refuses (here, siteio's 240-UTF-8-byte segment limit)
    # lands in result.skipped, named by its intended site-bucket key, and
    # the run continues for every other catalog.
    full, gateway = build_full_and_gateway()
    huge_catalog = "x" * 300
    full["catalogs"][huge_catalog] = {
        "title": "Huge",
        "source": "registry",
        "catalog_url": None,
        "stac_valid": True,
        "tileset_count": 0,
        "warnings": [],
    }
    result = documents.write_documents(tmp_path, full, gateway)

    wmts_key = f"wmts/{huge_catalog}/1.0.0/WMTSCapabilities.xml"
    ogc_key = f"ogc/{huge_catalog}/index.json"
    assert wmts_key in result.skipped, result.skipped
    assert ogc_key in result.skipped, result.skipped
    # the run goes on: other catalogs' documents are still written.
    assert (tmp_path / "wmts" / "trimet" / "1.0.0" / "WMTSCapabilities.xml").exists()
    assert (tmp_path / "ogc" / "trimet" / "index.json").exists()


def test_rendered_urls_byte_budget_is_measured_not_guessed():
    # task-15 brief: "inside the existing byte budget -- measure, don't
    # guess". Fifty very long style ids all published on one tileset must
    # never push catalogs/{catalog}/index.json's rendered_urls field past
    # MAX_STYLES_BYTES_IN_INDEX_ENTRY, whatever that costs in count.
    full, _gateway = build_full_and_gateway()
    long_ids = [f"style-{i:03d}-" + "x" * 150 for i in range(60)]
    full["styles"] = {
        f"trimet/roads/{style_id}": {
            "tileset_ids": ["trimet/roads"],
            "source_href": "https://trimet.example.org/styles/s.json",
            "title": style_id,
            "is_default": style_id == long_ids[0],
            "result": "ok",
            "notes": [],
        }
        for style_id in long_ids
    }
    full["tilesets"]["trimet/roads"]["styles"] = long_ids
    doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in doc["tilesets"] if t["id"] == "trimet/roads")
    encoded = json.dumps(entry["rendered_urls"])
    assert len(encoded) <= documents.MAX_RENDERED_URLS_BYTES_IN_INDEX_ENTRY
    # measured, not guessed: with URLs this long, far fewer than 50/60 fit.
    assert 0 < len(entry["rendered_urls"]) < len(long_ids)


# --- the mosaic payload never reaches manifest/full.json -------------------------
#
# The 2026-12-30 sync died in this step. ``manifest/full.json`` is written
# LAST (cli.py, contracts.md §6), so every ``record["mosaic"]`` payload the
# build accumulated was still live here and then serialized whole -- measured
# at 7.0 GB for one catalog's 1,000 mosaics, twice over, since
# ``oversized_manifest_warning`` re-serializes to size it. The payload is a
# build-time intermediate with exactly one reader (``mosaics.documents_for``);
# once its documents are bytes it is dead weight.


def _full_and_gateway_with_one_mosaic() -> tuple[dict, dict]:
    full, gateway = build_full_and_gateway()
    full["rasters"] = {
        "trimet/aerial/mosaic/image": {
            "kind": "cog-mosaic",
            "catalog": "trimet",
            "read_url": "raster/trimet/aerial/mosaic/image/mosaic.json",
            "items_url": "https://trimet.example.org/data/items.parquet",
            "minzoom": 8,
            "maxzoom": 16,
            "mosaic_minzoom": 8,
            "bounds": [-123.0, 45.0, -122.0, 46.0],
            "mosaic": {
                "quadkey_zoom": 8,
                "minzoom": 8,
                "maxzoom": 16,
                "bounds": [-123.0, 45.0, -122.0, 46.0],
                "items": [f"https://trimet.example.org/data/{n}.tif" for n in range(40)],
                "tiles": {"02103": list(range(40))},
                "item_count": 40,
            },
        }
    }
    return full, gateway


def test_write_documents_writes_the_mosaic_documents(tmp_path):
    full, gateway = _full_and_gateway_with_one_mosaic()
    documents.write_documents(tmp_path, full, gateway)
    assert (tmp_path / "raster/trimet/aerial/mosaic/image/mosaic.json").exists()


def test_write_documents_drops_the_mosaic_payload_from_the_record(tmp_path):
    """Once a record's mosaic documents are written, its payload is gone
    from ``full`` -- so the ``manifest/full.json`` written after this step
    never carries it, and the documents step stops holding the whole run's
    item indexes at once."""
    full, gateway = _full_and_gateway_with_one_mosaic()
    documents.write_documents(tmp_path, full, gateway)
    record = full["rasters"]["trimet/aerial/mosaic/image"]
    assert "mosaic" not in record, "the payload is still on the record"
    # The fields a client and the engine actually read are untouched.
    assert record["minzoom"] == 8
    assert record["maxzoom"] == 16
    assert record["read_url"] == "raster/trimet/aerial/mosaic/image/mosaic.json"


def test_dropping_the_payload_keeps_full_json_small(tmp_path):
    """The size check that matters: the manifest this step leaves behind
    must not grow with the mosaic's item count."""
    full, gateway = _full_and_gateway_with_one_mosaic()
    before = manifest.manifest_json_bytes(full)
    documents.write_documents(tmp_path, full, gateway)
    after = manifest.manifest_json_bytes(full)
    assert after < before, (
        f"the manifest did not shrink: {before} bytes before, {after} after"
    )
    assert "trimet.example.org/data/39.tif" not in siteio.json_body(full), (
        "an item href from the mosaic payload reached manifest/full.json"
    )


def _full_and_gateway_with_one_stepped_mosaic() -> tuple[dict, dict]:
    """The same record with a TIME AXIS: its payloads live per step
    (``step_mosaics``), and there are up to ``MAX_STEPS_PER_RASTER`` of
    them on this one record."""
    full, gateway = build_full_and_gateway()
    full["rasters"] = {
        "trimet/aerial/mosaic/image": {
            "kind": "cog-mosaic",
            "catalog": "trimet",
            "read_url": "raster/trimet/aerial/mosaic/image/2025.Q4/mosaic.json",
            "items_url": "https://trimet.example.org/data/items.parquet",
            "minzoom": 8,
            "maxzoom": 16,
            "mosaic_minzoom": 8,
            "bounds": [-123.0, 45.0, -122.0, 46.0],
            "steps": ["2025.Q3", "2025.Q4"],
            "default_step": "2025.Q4",
            "step_urls": None,
            "step_mosaics": {
                step: {
                    "quadkey_zoom": 8,
                    "minzoom": 8,
                    "maxzoom": 16,
                    "bounds": [-123.0, 45.0, -122.0, 46.0],
                    "items": [
                        f"https://trimet.example.org/data/{step}/{n}.tif" for n in range(40)
                    ],
                    "tiles": {"02103": list(range(40))},
                    "item_count": 40,
                }
                for step in ("2025.Q3", "2025.Q4")
            },
        }
    }
    return full, gateway


def test_write_documents_writes_one_mosaic_document_per_step(tmp_path):
    full, gateway = _full_and_gateway_with_one_stepped_mosaic()
    documents.write_documents(tmp_path, full, gateway)
    for step in ("2025.Q3", "2025.Q4"):
        assert (tmp_path / f"raster/trimet/aerial/mosaic/image/{step}/mosaic.json").exists()
    # ... and nothing at the bare root, which no record names.
    assert not (tmp_path / "raster/trimet/aerial/mosaic/image/mosaic.json").exists()


def test_write_documents_drops_every_steps_payload_from_the_record(tmp_path):
    """The same bound as the plain payload, and a sharper one: a stepped
    record holds up to ``MAX_STEPS_PER_RASTER`` whole spatial mosaics, so
    leaving ``step_mosaics`` behind would put ONE collection past the peak
    the drop exists to bound."""
    full, gateway = _full_and_gateway_with_one_stepped_mosaic()
    documents.write_documents(tmp_path, full, gateway)
    record = full["rasters"]["trimet/aerial/mosaic/image"]
    assert "step_mosaics" not in record, "the per-step payloads are still on the record"
    # The axis itself stays -- it is what the record SERVES, not a payload.
    assert record["steps"] == ["2025.Q3", "2025.Q4"]
    assert record["default_step"] == "2025.Q4"
    assert "trimet.example.org/data/2025.Q4/39.tif" not in siteio.json_body(full)


# --- task-9 brief: the end-to-end build proof ---------------------------------
#
# Every other test above exercises one module's own unit (mosaics.py's
# document shape, wmts.py's <Dimension>, ogcapi.py's {datetime} link) in
# isolation. This one drives the real site-building entry point --
# ``documents.write_documents``, the same function ``cli.py``'s ``build``
# subcommand calls -- against a temporal raster record that carries BOTH a
# time axis AND at least one preset (the earlier stepped-mosaic fixture
# above carries no preset, so it never reaches the WMTS/OGC/manifest code
# paths at all), and inspects the real OUTPUT TREE those four contracts
# promise: per-step mosaic documents, a TileJSON naming ``steps``/
# ``default_step``, a WMTS capabilities document carrying the ``TIME``
# ``<Dimension>``, and ``manifest/raster.json``'s compact ``"t"``. This is
# the reproducible stand-in for running the real CLI against the live
# registry (``scripts/e2e-local.sh``, which needs the network and is
# deliberately not run in CI).


def _full_and_gateway_with_one_renderable_stepped_mosaic() -> tuple[dict, dict]:
    full, gateway = _full_and_gateway_with_one_stepped_mosaic()
    record = full["rasters"]["trimet/aerial/mosaic/image"]
    record["presets"] = {"natural": {}}
    return full, gateway


def test_build_end_to_end_proves_the_temporal_raster_contract(tmp_path):
    full, gateway = _full_and_gateway_with_one_renderable_stepped_mosaic()

    result = documents.write_documents(tmp_path, full, gateway)
    assert not result.warnings, f"unexpected warnings: {result.warnings}"

    raster_id = "trimet/aerial/mosaic/image"

    # 1. A per-step mosaic document at raster/{id}/{step}/mosaic.json, one
    #    per declared step, oldest and newest alike -- and nothing at the
    #    bare root, which a stepped record never publishes (contracts.md §6).
    for step in ("2025.Q3", "2025.Q4"):
        step_path = tmp_path / f"raster/{raster_id}/{step}/mosaic.json"
        assert step_path.exists(), f"missing {step_path}"
        json.loads(step_path.read_bytes())  # must parse
    assert not (tmp_path / f"raster/{raster_id}/mosaic.json").exists()

    # 2. The preset's TileJSON carries steps/default_step, oldest-first,
    #    the same labels the record itself declares (contracts.md §8/§18).
    tilejson_path = tmp_path / f"raster/{raster_id}/natural/tilejson.json"
    assert tilejson_path.exists(), f"missing {tilejson_path}"
    tilejson_doc = json.loads(tilejson_path.read_bytes())
    assert tilejson_doc["steps"] == ["2025.Q3", "2025.Q4"]
    assert tilejson_doc["default_step"] == "2025.Q4"

    # 3. manifest/raster.json carries the compact time axis, "t": {"s":
    #    steps, "d": default_step} (contracts.md §18).
    raster_manifest_path = tmp_path / "manifest/raster.json"
    assert raster_manifest_path.exists()
    raster_manifest_doc = json.loads(raster_manifest_path.read_bytes())
    compact_record = raster_manifest_doc["rasters"][raster_id]
    assert compact_record["t"] == {"s": ["2025.Q3", "2025.Q4"], "d": "2025.Q4"}

    # 4. The catalog's WMTS capabilities document advertises the TIME
    #    dimension and a {TIME}-templated ResourceURL (contracts.md §15,
    #    Task 8).
    wmts_path = tmp_path / "wmts/trimet/1.0.0/WMTSCapabilities.xml"
    assert wmts_path.exists()
    wmts_xml = wmts_path.read_text()
    assert "<ows:Identifier>TIME</ows:Identifier>" in wmts_xml
    assert "<Default>2025.Q4</Default>" in wmts_xml
    assert "<Value>2025.Q3</Value>" in wmts_xml
    assert "<Value>2025.Q4</Value>" in wmts_xml
    assert f"/raster/{raster_id}/natural/{{TIME}}/{{TileMatrix}}" in wmts_xml

    # 5. The catalog's OGC API - Tiles collection deliberately carries NO
    #    extent.temporal (R13); its tileset document's templated item
    #    links carry a {datetime} placeholder in the step slot instead
    #    (contracts.md §16, Task 8).
    ogc_collection_path = tmp_path / f"ogc/trimet/collections/{raster_id}/index.json"
    assert ogc_collection_path.exists()
    ogc_collection_doc = json.loads(ogc_collection_path.read_bytes())
    assert "temporal" not in ogc_collection_doc["extent"]

    ogc_tileset_path = (
        tmp_path / f"ogc/trimet/collections/{raster_id}/tiles/WebMercatorQuad/index.json"
    )
    assert ogc_tileset_path.exists()
    ogc_tileset_doc = json.loads(ogc_tileset_path.read_bytes())
    item_hrefs = [link["href"] for link in ogc_tileset_doc["links"]]
    assert any("{datetime}" in href for href in item_hrefs), item_hrefs
