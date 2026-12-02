"""Identifier and URL bounds that keep every site-bucket key writable
(docs/contracts.md §1 and §8).

I8: ``MAX_COLLECTION_ID_LENGTH = 1000`` and ``siteio``'s 1,024-character
key limit were never reconciled -- five 200-character segments made a
legal collection id whose TileJSON key was 1,029 characters, and the write
raised. §1 now caps the sanitized path at 600 characters, at intake, for
registry and admin sources alike.

I9: ``bounded_url`` counted characters, not written bytes, so a 2,048
non-BMP-character URL stored 24,578 bytes and pushed a catalog-index entry
to 70,198 B against a 64,000 B ceiling. §8 now refuses a URL over 2,048
written bytes.

I11: catalog IDs, tileset IDs and style keys read from a PREVIOUS manifest
were re-admitted unchecked, so one bad entry written by an older build
aborted every later run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from portolan_tiles_sync import crawl, ids, manifest, sanitize, siteio, sources, styles

NOW = datetime(2026, 11, 25, 4, 31, 7, tzinfo=UTC)
NOW_Z = "2026-11-25T04:31:07Z"

MAX_PATH = 600
MAX_KEY = 1024


# ---------------------------------------------------------------------------
# I8: the 600-character collection path
# ---------------------------------------------------------------------------


def _row(collection_id: str) -> dict:
    return {
        "id": collection_id,
        "href": "https://pub.example.com/c.json",
        "original": json.dumps(
            {
                "type": "Collection",
                "links": [{"rel": "pmtiles", "href": "https://pub.example.com/a.pmtiles"}],
            }
        ),
    }


def test_a_collection_path_at_the_cap_is_admitted():
    collection_id = "/".join(["a" * 199] * 3)  # 599 characters once sanitized
    assert len(ids.collection_path(collection_id)) <= MAX_PATH
    collection, warnings = crawl.build_collection("cat", _row(collection_id))
    assert collection is not None
    assert warnings == []


def test_a_collection_path_over_the_cap_is_left_out_with_a_warning():
    # 799 characters raw -- inside the 1,000-character id cap, so it is the
    # 600-character PATH rule that has to catch it.
    collection_id = "/".join(["a" * 199] * 4)
    assert len(ids.collection_path(collection_id)) > MAX_PATH
    collection, warnings = crawl.build_collection("cat", _row(collection_id))
    assert collection is None
    assert len(warnings) == 1
    assert "600" in warnings[0]
    # The raw id is never echoed.
    assert collection_id not in warnings[0]


def test_the_reviewers_five_segment_id_is_now_left_out_instead_of_aborting():
    """The reviewer's exact repro: five 200-character segments."""
    collection_id = "/".join(["x" * 200] * 5)
    collection, warnings = crawl.build_collection("cat", _row(collection_id))
    assert collection is None
    assert warnings


def test_an_admin_tilesets_source_is_already_inside_the_cap(tmp_path):
    """An admin ``kind: tilesets`` id needs no second check: its own schema
    caps it at 200 characters, a third of the 600-character path limit. The
    assertion is on that, so the two cannot drift apart silently."""
    schema_path = Path(sources.__file__).parents[3] / "schema" / "sources-extra.schema.json"
    document = json.loads(schema_path.read_text())
    tileset_id = document["$defs"]["tileset"]["properties"]["id"]
    assert tileset_id["maxLength"] <= crawl.MAX_COLLECTION_PATH_LENGTH

    path = tmp_path / "coolmaps.yaml"
    long_id = "a" * 201
    path.write_text(
        "kind: tilesets\n"
        "title: Cool Maps\n"
        "catalog_url: https://example.com/coolmaps/catalog.json\n"
        "added_by: alice\n"
        'added: "2026-11-20"\n'
        'reason: "An admin source with one over-long collection id, to prove the '
        'admin path is bounded before it can produce an unwritable key."\n'
        "tilesets:\n"
        "  - id: roads\n"
        "    kind: vector\n"
        "    href: https://example.com/coolmaps/roads.pmtiles\n"
        f"  - id: {long_id}\n"
        "    kind: vector\n"
        "    href: https://example.com/coolmaps/long.pmtiles\n"
    )
    result = sources.load_extra_file(path)
    assert result.source is None
    assert any("too long" in error for error in result.schema_errors)


def test_an_admin_catalog_source_is_bounded_by_the_crawl_rule():
    """An admin ``kind: catalog`` source is STAC-walked, and every
    collection it finds goes through ``crawl.build_collection`` -- so the
    600-character path rule applies to it unchanged."""
    collection, warnings = crawl.build_collection(
        "x-admin", _row("/".join(["a" * 199] * 4))
    )
    assert collection is None
    assert any("600" in warning for warning in warnings)


def test_every_key_template_fits_in_a_site_bucket_key(tmp_path):
    """The point of the 600-character cap: with the longest catalog id
    (100), collection path (600), archive stem (200) and style id (200)
    every key template in contracts.md §2 stays within ``siteio``'s
    1,024-character limit."""
    catalog = "c" * 100
    path = "/".join(["p" * 199] * 3)
    stem = "s" * 200
    style_id = "y" * 200
    assert len(catalog) == 100
    assert len(path) <= MAX_PATH
    keys = [
        f"vector/{catalog}/{path}/tilejson.json",
        f"vector/{catalog}/{path}/{stem}/tilejson.json",
        f"styles/{catalog}/{path}/{style_id}.json",
        f"catalogs/{catalog}/index.json",
        f"catalogs/{catalog}/index.html",
    ]
    for key in keys:
        assert len(key) <= MAX_KEY, (len(key), key[:60])
        # And siteio actually accepts it, segment limits included.
        siteio.site_path(tmp_path, key)


def test_the_longest_admitted_identifiers_are_what_the_cap_promises():
    assert ids.MAX_CATALOG_ID_LENGTH == 100
    assert crawl.MAX_COLLECTION_PATH_LENGTH == MAX_PATH


# ---------------------------------------------------------------------------
# I9: a URL is bounded in written bytes
# ---------------------------------------------------------------------------


def test_an_ascii_url_at_the_byte_cap_is_admitted():
    url = "https://e.example.com/" + "a" * (2048 - len("https://e.example.com/"))
    assert sanitize.json_len(url) - 2 == 2048
    assert sanitize.bounded_url(url) == url


def test_a_non_bmp_url_over_the_byte_cap_is_refused():
    """2,048 non-BMP characters is 24,576 written bytes -- the reviewer's
    case, which the character cap admitted."""
    url = "https://e.example.com/" + "\U0001d54f" * 2000
    assert len(url) < 2048 + 100
    assert sanitize.json_len(url) - 2 > 2048
    assert sanitize.bounded_url(url) is None


def test_a_url_just_over_the_byte_cap_is_refused():
    url = "https://e.example.com/" + "a" * (2049 - len("https://e.example.com/"))
    assert sanitize.json_len(url) - 2 == 2049
    assert sanitize.bounded_url(url) is None


def test_a_bounded_url_keeps_a_catalog_index_entry_inside_its_ceiling():
    """What the byte cap is for (contracts.md §8 / task-13 C7)."""
    from _worst_case import NON_BMP, worst_full

    from portolan_tiles_sync import documents

    full = worst_full(NON_BMP, tilesets=1, styles_per_tileset=500)
    entry = documents.build_catalog_index("c", full)["tilesets"][0]
    assert len(json.dumps(entry)) <= 64_000


# ---------------------------------------------------------------------------
# I11: a previous manifest's own identifiers are re-checked
# ---------------------------------------------------------------------------


def _previous(**sections) -> dict:
    document = {
        "schema": 1,
        "generated": NOW_Z,
        "catalogs": {},
        "tilesets": {},
        "styles": {},
        "retired_ids": {},
    }
    document.update(sections)
    return document


def _previous_record(catalog: str, collection_id: str) -> dict:
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://pub.example.com/c.json",
        "title": "T",
        "description": None,
        "kind": "vector",
        "href": f"https://pub.example.com/{collection_id}.pmtiles",
        "read_url": f"https://pub.example.com/{collection_id}.pmtiles",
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


def _previous_catalog_record(title: str = "ok") -> dict:
    """A fully-shaped catalog record (contracts.md §6, fix round 2 F1):
    the bare ``{"title": ...}`` fixtures used before F1 are no longer a
    valid previous catalog entry on their own."""
    return {
        "title": title,
        "source": "registry",
        "catalog_url": "https://pub.example.com/catalog.json",
        "stac_valid": True,
        "tileset_count": 0,
        "warnings": [],
    }


def _previous_style_record(collection_id: str = "col") -> dict:
    """A fully-shaped style record (contracts.md §6, fix round 2 F1)."""
    return {
        "collection_id": collection_id,
        "tileset_ids": [],
        "source_href": "https://pub.example.com/style.json",
        "title": "Default",
        "is_default": True,
        "result": "ok",
        "notes": [],
    }


BAD_CATALOG_IDS = ["Bad Catalog", "has/slash", "..", "", "trimet\n", "x" * 101]
BAD_TILESET_IDS = [
    "cat/../escape",
    "cat/roads..2024",
    "Bad Catalog/roads",
    "cat//roads",
    "cat/roads\n",
    "noslash",
]
BAD_STYLE_KEYS = ["cat/../escape/default", "Bad Catalog/col/default", "cat/col/..", "cat"]


@pytest.mark.parametrize("catalog_id", BAD_CATALOG_IDS)
def test_a_bad_previous_catalog_id_is_dropped(catalog_id):
    previous = _previous(
        catalogs={
            catalog_id: _previous_catalog_record("x"),
            "good": _previous_catalog_record("ok"),
        }
    )
    checked, warnings = manifest.checked_previous_full(previous)
    assert list(checked["catalogs"]) == ["good"]
    assert len(warnings) == 1


def test_an_admin_previous_catalog_id_is_kept():
    previous = _previous(catalogs={"x-coolmaps": _previous_catalog_record("x")})
    checked, warnings = manifest.checked_previous_full(previous)
    assert list(checked["catalogs"]) == ["x-coolmaps"]
    assert warnings == []


@pytest.mark.parametrize("tileset_id", BAD_TILESET_IDS)
def test_a_bad_previous_tileset_id_is_dropped(tileset_id):
    previous = _previous(
        tilesets={
            tileset_id: _previous_record("cat", "bad"),
            "cat/good": _previous_record("cat", "good"),
        }
    )
    checked, warnings = manifest.checked_previous_full(previous)
    assert list(checked["tilesets"]) == ["cat/good"]
    assert len(warnings) == 1


@pytest.mark.parametrize("style_key", BAD_STYLE_KEYS)
def test_a_bad_previous_style_key_is_dropped(style_key):
    previous = _previous(
        styles={
            style_key: _previous_style_record(),
            "cat/col/default": _previous_style_record(),
        }
    )
    checked, warnings = manifest.checked_previous_full(previous)
    assert list(checked["styles"]) == ["cat/col/default"]
    assert len(warnings) == 1


def test_checked_previous_full_is_idempotent():
    previous = _previous(
        catalogs={
            "good": _previous_catalog_record("ok"),
            "Bad": _previous_catalog_record("x"),
        },
        tilesets={"cat/good": _previous_record("cat", "good")},
    )
    once, first_warnings = manifest.checked_previous_full(previous)
    twice, second_warnings = manifest.checked_previous_full(once)
    assert once == twice
    assert first_warnings
    assert second_warnings == []


def test_checked_previous_full_handles_a_missing_or_malformed_manifest():
    assert manifest.checked_previous_full(None) == (None, [])
    checked, warnings = manifest.checked_previous_full({"catalogs": "not a dict"})
    assert checked["catalogs"] == {}
    assert warnings


def test_a_bad_previous_catalog_id_no_longer_aborts_the_build(tmp_path):
    """The reviewer's consequence: an unchecked carried-forward ID reached
    ``siteio`` as a path segment and aborted the run."""
    previous = _previous(
        catalogs={"has/slash": {"title": "x"}, "good": {"title": "ok"}},
        tilesets={"cat/good": _previous_record("cat", "good")},
    )
    checked, _warnings = manifest.checked_previous_full(previous)
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=checked,
        outcomes={},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "has/slash" not in result.full["catalogs"]
    from portolan_tiles_sync import documents

    documents.write_documents(out_dir=tmp_path, full=result.full, gateway=result.gateway)
    assert not any("slash" in str(path) for path in tmp_path.rglob("*"))


def test_assemble_manifests_rechecks_a_previous_manifest_itself():
    """A direct caller must get the same protection."""
    previous = _previous(catalogs={"has/slash": {"title": "x"}})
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
    assert "has/slash" not in result.full["catalogs"]
    assert any("previous manifest" in warning for warning in result.full["warnings"])


def test_styles_ignores_a_previous_style_record_with_a_bad_key():
    previous = _previous(
        tilesets={"cat/col": _previous_record("cat", "col")},
        styles={
            "cat/../escape/default": {
                "result": "ok",
                "notes": [],
                "tileset_ids": ["cat/col"],
                "collection_id": "col",
            }
        },
    )
    checked, _warnings = manifest.checked_previous_full(previous)
    assert styles.previous_collection_paths(checked) == {}


def test_id_segment_validation_accepts_what_sanitize_segment_produces():
    for raw in ("roads", "roads..2024", "a b", "a/b", "..", ".", "ümlaut", "a" * 300):
        segment = ids.sanitize_segment(raw)
        assert ids.is_valid_segment(segment) is True, raw
    for bad in ("", ".", "..", "a/b", "a\n", "roads..2024", "a" * 201):
        assert ids.is_valid_segment(bad) is False, bad
