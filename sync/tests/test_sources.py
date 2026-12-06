"""Unit tests for the admin allowlist (``sources.py``, task-7 brief).

Run offline against in-memory YAML/JSON and ``httpx.MockTransport`` -- no
real network access (global-constraints.md).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from _pmtiles_fixtures import build_archive
from test_probe import make_client, make_range_server

from portolan_tiles_sync import pmtiles as pmtiles_mod
from portolan_tiles_sync import sources as sources_mod
from portolan_tiles_sync.models import Catalog, Collection, StyleCandidate, TilesetCandidate
from portolan_tiles_sync.sources import (
    EMPTY_DENY_RULES,
    DenyRules,
    ExtraCatalogSource,
    ExtraStyleEntry,
    ExtraTilesetEntry,
    ExtraTilesetsSource,
    OverrideEntry,
    Overrides,
    SourceFileError,
    SourcesDir,
    apply_deny,
    apply_overrides,
    catalog_from_extra_source,
    collect_probe_urls,
    collections_from_tilesets_source,
    is_valid_stem,
    load_deny_file,
    load_extra_file,
    load_overrides_file,
    load_sources_dir,
    load_yaml_mapping,
    merge_sources,
    probe_url_for_report,
    render_probe_report,
    unsafe_url_reasons,
    walk_stac_catalog,
)

REASON = "a reason that is at least twenty characters long"

# --- load_yaml_mapping: safe YAML loading -----------------------------------------


def test_load_yaml_mapping_reads_a_simple_mapping(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_text("title: Hello\nadded: 2026-11-25\n")
    assert load_yaml_mapping(path) == {"title": "Hello", "added": "2026-11-25"}


def test_load_yaml_mapping_rejects_a_non_mapping_document(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_text("- a\n- b\n")
    with pytest.raises(SourceFileError, match="mapping"):
        load_yaml_mapping(path)


def test_load_yaml_mapping_rejects_a_file_over_256kb(tmp_path: Path):
    path = tmp_path / "x.yaml"
    # A single huge scalar value keeps this a valid mapping, just oversized.
    path.write_text("title: " + ("a" * (260 * 1024)) + "\n")
    with pytest.raises(SourceFileError, match="256"):
        load_yaml_mapping(path)


@pytest.mark.parametrize(
    "write_bad_file",
    [
        lambda path: path.write_text("title: " + ("a" * (260 * 1024)) + "\n"),
        lambda path: path.write_bytes(b"\xff\xfe not valid utf-8\n"),
        lambda path: path.write_text("title: [unterminated\n"),
        lambda path: path.write_text("a: " + "[" * 20000 + "]" * 20000 + "\n"),
        lambda path: path.write_text("- a\n- b\n"),
    ],
)
def test_load_yaml_mapping_error_messages_never_contain_the_absolute_directory(
    tmp_path: Path, write_bad_file
):
    # Fix round 2, item: these messages end up in full.json and in
    # pull-request summaries -- never the build environment's own path.
    path = tmp_path / "x.yaml"
    write_bad_file(path)
    with pytest.raises(SourceFileError) as excinfo:
        load_yaml_mapping(path)
    message = str(excinfo.value)
    assert str(tmp_path) not in message
    assert "x.yaml" in message


def test_load_yaml_mapping_rejects_invalid_yaml_syntax(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_text("title: [unterminated\n")
    with pytest.raises(SourceFileError, match="YAML"):
        load_yaml_mapping(path)


def test_load_yaml_mapping_allows_an_ordinary_small_alias(tmp_path: Path):
    # A single anchor/alias pair used once is nowhere near the expansion cap
    # and must load normally -- the guard is for a "billion laughs" shape,
    # not for ordinary reuse.
    path = tmp_path / "x.yaml"
    path.write_text("a: &shared hello\nb: *shared\n")
    assert load_yaml_mapping(path) == {"a": "hello", "b": "hello"}


def test_load_yaml_mapping_rejects_a_duplicate_mapping_key(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_text("title: First\ntitle: Second\n")
    with pytest.raises(SourceFileError, match="duplicate"):
        load_yaml_mapping(path)


def test_load_yaml_mapping_rejects_a_duplicate_nested_mapping_key(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_text("tilesets:\n  cat/col:\n    title: First\n    title: Second\n")
    with pytest.raises(SourceFileError, match="duplicate"):
        load_yaml_mapping(path)


def test_load_yaml_mapping_rejects_an_unhashable_mapping_key(tmp_path: Path):
    # A sequence used as a mapping key: PyYAML's default construct_mapping
    # raises a clean ConstructorError for this; the override must not
    # regress to a bare, unmapped TypeError from "key in mapping".
    path = tmp_path / "x.yaml"
    path.write_text("? [a, b]\n: value\n")
    with pytest.raises(SourceFileError):
        load_yaml_mapping(path)


def test_load_yaml_mapping_does_not_support_merge_keys(tmp_path: Path):
    # Documented, intentional behaviour (fix round 2, item 3): this
    # loader never calls PyYAML's flatten_mapping, so "<<" is never
    # treated as a YAML merge key -- PyYAML's resolver still recognizes
    # the tag, and with no merge handling in the constructor this is
    # simply a clean load error, exactly like any other unsupported tag.
    path = tmp_path / "x.yaml"
    path.write_text("base: &base\n  a: 1\nmerged:\n  <<: *base\n  b: 2\n")
    with pytest.raises(SourceFileError):
        load_yaml_mapping(path)


def test_load_yaml_mapping_rejects_a_billion_laughs_style_expansion(tmp_path: Path):
    # Each layer aliases the previous one 50 times; nine layers of that is
    # astronomically larger than 256 KB once "expanded" by traversal, even
    # though the file on disk is tiny.
    lines = ["a0: &a0 " + "x" * 50]
    for i in range(1, 12):
        items = ", ".join(f"*a{i - 1}" for _ in range(50))
        lines.append(f"a{i}: &a{i} [{items}]")
    lines.append("bomb: *a11")
    path = tmp_path / "x.yaml"
    path.write_text("\n".join(lines) + "\n")
    assert path.stat().st_size < 256 * 1024
    with pytest.raises(SourceFileError, match="expand"):
        load_yaml_mapping(path)


def test_load_yaml_mapping_rejects_a_cyclic_alias(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_text("a: &a\n  b: *a\n")
    with pytest.raises(SourceFileError):
        load_yaml_mapping(path)


# --- fix round 1, finding 2: malformed files must error, never crash ---------------


def test_load_yaml_mapping_rejects_non_utf8_bytes(tmp_path: Path):
    path = tmp_path / "x.yaml"
    path.write_bytes(b"title: \xff\xfe not valid utf-8\n")
    with pytest.raises(SourceFileError):
        load_yaml_mapping(path)


def test_load_yaml_mapping_rejects_deeply_nested_flow_sequences(tmp_path: Path):
    # Would otherwise raise a bare RecursionError from inside PyYAML's
    # parser, well under the 256 KB file-size cap.
    path = tmp_path / "x.yaml"
    depth = 20000
    path.write_text("a: " + "[" * depth + "]" * depth + "\n")
    assert path.stat().st_size < 256 * 1024
    with pytest.raises(SourceFileError):
        load_yaml_mapping(path)


def test_load_sources_dir_never_raises_for_a_non_utf8_extra_file(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    (sources_dir / "extra" / "coolmaps.yaml").write_bytes(b"\xff\xfe not valid utf-8\n")
    result = load_sources_dir(sources_dir)  # must not raise
    assert result.extra_catalogs == ()
    assert result.schema_errors != () or result.id_errors != ()


def test_load_sources_dir_never_raises_on_an_unexpected_exception(monkeypatch, tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(sources_dir / "extra", "coolmaps.yaml", "kind: catalog\n")

    def boom(_path):
        raise MemoryError("simulated catastrophic failure")

    monkeypatch.setattr(sources_mod, "load_extra_file", boom)

    result = load_sources_dir(sources_dir)  # must not raise

    assert any("MemoryError" in e for e in result.id_errors)
    # the exception's own message is never echoed back (type name only).
    assert not any("simulated catastrophic failure" in e for e in result.id_errors)


# --- unsafe_url_reasons: URL safety rule -------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/catalog.json",
        "https://sub.example.com/a/b/c.pmtiles",
    ],
)
def test_unsafe_url_reasons_empty_for_safe_https_urls(url: str):
    assert unsafe_url_reasons(url) == []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/catalog.json",
        "https://user:pass@example.com/catalog.json",
        # fix round 1: explicit port rejected, even the https default.
        "https://example.com:443/x/catalog.json",
        "https://127.0.0.1/catalog.json",
        "https://[::1]/catalog.json",
        "https://localhost/catalog.json",
        "https://localhost:8080/catalog.json",
        "https://internal/catalog.json",
        "ftp://example.com/catalog.json",
        "not a url",
    ],
)
def test_unsafe_url_reasons_flags_unsafe_urls(url: str):
    assert unsafe_url_reasons(url) != []


# --- is_valid_stem -----------------------------------------------------------------


@pytest.mark.parametrize("stem", ["foo", "foo-bar", "foo-bar-2", "a1", "a1b2c3"])
def test_is_valid_stem_accepts_lowercase_hyphenated_stems(stem: str):
    assert is_valid_stem(stem) is True


@pytest.mark.parametrize(
    "stem",
    ["Foo", "foo_bar", "-foo", "foo-", "foo--bar", "", "x-foo", "x-", "foo.bar"],
)
def test_is_valid_stem_rejects_bad_stems(stem: str):
    assert is_valid_stem(stem) is False


# --- load_extra_file: kind: catalog -------------------------------------------------


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_load_extra_file_accepts_a_minimal_catalog_entry(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    result = load_extra_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert isinstance(result.source, ExtraCatalogSource)
    assert result.source.catalog_id == "x-coolmaps"
    assert result.source.catalog_url == "https://example.com/coolmaps/catalog.json"


def test_load_extra_file_rejects_a_bad_stem(tmp_path: Path):
    path = _write(
        tmp_path,
        "x-coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert any("x-" in e for e in result.id_errors)


def test_load_extra_file_rejects_reason_too_short(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        """
        kind: catalog
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "too short"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_catalog_url_not_ending_in_catalog_json(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/index.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_unsafe_catalog_url(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: http://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert any("https" in e for e in result.id_errors)


# --- load_extra_file: kind: tilesets -----------------------------------------------


def test_load_extra_file_accepts_tilesets_entry_with_styles(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        attribution: Cool Co
        license: CC-BY-4.0
        tilesets:
          - id: roads
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
            styles:
              - id: default
                href: https://example.com/coolmaps/roads-style.json
                default: true
        """,
    )
    result = load_extra_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert isinstance(result.source, ExtraTilesetsSource)
    assert result.source.catalog_id == "x-coolmaps"
    assert result.source.attribution == "Cool Co"
    assert len(result.source.tilesets) == 1
    tileset = result.source.tilesets[0]
    assert tileset.id == "roads"
    assert tileset.href == "https://example.com/coolmaps/roads.pmtiles"
    assert len(tileset.styles) == 1
    assert tileset.styles[0].default is True


def test_load_extra_file_rejects_tileset_kind_other_than_vector(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: raster
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_unsafe_tileset_href(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: https://127.0.0.1/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert any("public domain name" in e for e in result.id_errors)


def test_load_extra_file_rejects_empty_tilesets_list(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets: []
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


# --- fix round 2, M5: admin sources/ URLs are length-bounded ----------------------
#
# ``unsafe_url_reasons`` never checked length at all, and the sources/
# schemas had no ``maxLength`` on any URL field -- the reviewer measured a
# 20,030-character tileset ``href`` admitted whole. Two independent layers
# now bound every admin URL (``catalog_url``, ``tilesets[].href``,
# ``styles[].href``): the JSON Schema's ``maxLength: 2048`` (character
# count), and ``sanitize.bounded_url`` in the Python loader (which also
# bounds the *written JSON bytes* -- a URL short in characters but built
# from non-BMP characters can still blow the escaped-JSON-byte cap, which
# no character-counting ``maxLength`` can see).

_ASTRAL = "\U0001d54f"  # MATHEMATICAL DOUBLE-STRUCK CAPITAL X: 12 JSON bytes each


def test_schema_rejects_an_over_long_catalog_url(tmp_path: Path):
    long_url = "https://example.com/" + "a" * 2100 + "/catalog.json"
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: {long_url}
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_a_catalog_url_whose_written_bytes_exceed_the_cap(
    tmp_path: Path,
):
    """Short in characters (well under the schema's 2,048-character
    ``maxLength``), but each non-BMP character costs 12 escaped JSON
    bytes -- 400 of them is 4,800 bytes, over ``sanitize.MAX_URL_JSON_BYTES``."""
    url = "https://example.com/" + _ASTRAL * 400 + "/catalog.json"
    assert len(url) < 2048
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: "{url}"
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors == ()
    assert any("catalog_url" in e for e in result.id_errors)


def test_schema_rejects_an_over_long_tileset_href(tmp_path: Path):
    long_href = "https://example.com/" + "a" * 2100 + ".pmtiles"
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: {long_href}
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_a_tileset_href_whose_written_bytes_exceed_the_cap(
    tmp_path: Path,
):
    href = "https://example.com/" + _ASTRAL * 400 + ".pmtiles"
    assert len(href) < 2048
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: "{href}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors == ()
    assert any("tilesets[0].href" in e for e in result.id_errors)


def test_schema_rejects_an_over_long_style_href(tmp_path: Path):
    long_href = "https://example.com/" + "a" * 2100 + "-style.json"
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
            styles:
              - id: default
                href: {long_href}
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_a_style_href_whose_written_bytes_exceed_the_cap(
    tmp_path: Path,
):
    href = "https://example.com/" + _ASTRAL * 400 + "-style.json"
    assert len(href) < 2048
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
            styles:
              - id: default
                href: "{href}"
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors == ()
    assert any("tilesets[0].styles[0].href" in e for e in result.id_errors)


# --- fix round 1, finding 4: tileset/style id path-traversal hardening -----------


def test_load_extra_file_rejects_a_tileset_id_containing_path_traversal(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: ../../etc/passwd
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != () or result.id_errors != ()


def test_load_extra_file_rejects_a_tileset_id_with_a_lone_dot_segment(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads/./extra
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert result.source is None


def test_load_extra_file_rejects_a_tileset_id_ending_in_three_numeric_segments(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads/1/2/3
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert any("numeric" in e or "digit" in e for e in result.id_errors)


def test_load_extra_file_rejects_a_tileset_id_over_200_characters(tmp_path: Path):
    long_id = "a" * 201
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: {long_id}
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


def test_load_extra_file_accepts_a_well_formed_tileset_id(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads/main-2024
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )
    result = load_extra_file(path)
    assert isinstance(result.source, ExtraTilesetsSource)
    assert result.schema_errors == ()
    assert result.id_errors == ()


def test_load_extra_file_rejects_a_style_id_containing_a_slash(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
            styles:
              - id: a/b
                href: https://example.com/coolmaps/roads-style.json
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


# --- load_deny_file -----------------------------------------------------------------


def test_load_deny_file_accepts_an_empty_mapping(tmp_path: Path):
    path = _write(tmp_path, "deny.yaml", "{}\n")
    result = load_deny_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert result.rules.catalogs == {}
    assert result.rules.collections == ()
    assert result.rules.tilesets == {}
    assert result.rules.hosts == {}


def test_load_deny_file_accepts_every_granularity(tmp_path: Path):
    path = _write(
        tmp_path,
        "deny.yaml",
        """
        catalogs:
          - id: spammy-catalog
            reason: low quality
            added: "2026-11-01"
        collections:
          - catalog: good-catalog
            collection: bad/collection
            reason: wrong projection
        tilesets:
          - id: good-catalog/some/tileset
            reason: broken archive
        hosts:
          - host: Sketchy.Example.com
            reason: unreliable host
        """,
    )
    result = load_deny_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert result.rules.catalogs == {"spammy-catalog": "low quality"}
    assert result.rules.collections == (
        ("good-catalog", "bad/collection", "wrong projection"),
    )
    assert result.rules.tilesets == {"good-catalog/some/tileset": "broken archive"}
    # hosts are matched case-insensitively, so they're normalized to lowercase.
    assert result.rules.hosts == {"sketchy.example.com": "unreliable host"}


def test_load_deny_file_rejects_unknown_top_level_field(tmp_path: Path):
    path = _write(tmp_path, "deny.yaml", "surprise: field\n")
    result = load_deny_file(path)
    assert result.rules is None
    assert result.schema_errors != ()


def test_load_deny_file_rejects_catalog_entry_missing_added(tmp_path: Path):
    path = _write(
        tmp_path,
        "deny.yaml",
        """
        catalogs:
          - id: spammy-catalog
            reason: low quality
        """,
    )
    result = load_deny_file(path)
    assert result.rules is None
    assert result.schema_errors != ()


# --- load_overrides_file ------------------------------------------------------------


def test_load_overrides_file_accepts_an_empty_mapping(tmp_path: Path):
    path = _write(tmp_path, "overrides.yaml", "{}\n")
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert result.overrides.tilesets == {}


def test_load_overrides_file_accepts_title_attribution_and_read_url(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        tilesets:
          some-catalog/some/tileset:
            title: Nicer Title
            attribution: Nicer Co
            read_url: https://example.com/better/archive.pmtiles
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    override = result.overrides.tilesets["some-catalog/some/tileset"]
    assert override.title == "Nicer Title"
    assert override.attribution == "Nicer Co"
    assert override.read_url == "https://example.com/better/archive.pmtiles"


def test_load_overrides_file_rejects_unsafe_read_url(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        tilesets:
          some-catalog/some/tileset:
            read_url: http://example.com/archive.pmtiles
        """,
    )
    result = load_overrides_file(path)
    assert result.overrides is None
    assert any("https" in e for e in result.id_errors)


def test_load_overrides_file_rejects_an_empty_override_entry(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        tilesets:
          some-catalog/some/tileset: {}
        """,
    )
    result = load_overrides_file(path)
    assert result.overrides is None
    assert result.schema_errors != ()


def test_load_extra_file_rejects_unknown_top_level_field(tmp_path: Path):
    path = _write(
        tmp_path,
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        surprise: field
        """,
    )
    result = load_extra_file(path)
    assert result.source is None
    assert result.schema_errors != ()


# --- load_sources_dir ----------------------------------------------------------------


def test_load_sources_dir_missing_directory_is_treated_as_empty(tmp_path: Path):
    result = load_sources_dir(tmp_path / "does-not-exist")
    assert result.extra_catalogs == ()
    assert result.extra_tilesets_sources == ()
    assert result.deny.catalogs == {}
    assert result.overrides.tilesets == {}
    assert result.schema_errors == ()
    assert result.id_errors == ()


def test_load_sources_dir_reads_deny_overrides_and_extra(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(
        sources_dir,
        "deny.yaml",
        'catalogs:\n  - id: spammy\n    reason: x\n    added: "2026-01-01"\n',
    )
    _write(
        sources_dir,
        "overrides.yaml",
        "tilesets:\n  cat/col:\n    title: Nicer\n",
    )
    _write(
        sources_dir / "extra",
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    (sources_dir / "extra" / ".gitkeep").write_text("")

    result = load_sources_dir(sources_dir)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert result.deny.catalogs == {"spammy": "x"}
    assert result.overrides.tilesets["cat/col"].title == "Nicer"
    assert len(result.extra_catalogs) == 1
    assert result.extra_catalogs[0].catalog_id == "x-coolmaps"


def test_load_sources_dir_ignores_basemaps_yaml_and_readme(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    _write(sources_dir, "basemaps.yaml", "sets: {}\n")
    _write(sources_dir, "README.md", "# how to use sources/\n")
    result = load_sources_dir(sources_dir)
    assert result.schema_errors == ()
    assert result.id_errors == ()


def test_load_sources_dir_rejects_an_unexpected_top_level_file(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    _write(sources_dir, "mystery.txt", "???\n")
    result = load_sources_dir(sources_dir)
    assert any("mystery.txt" in e for e in result.id_errors)


def test_load_sources_dir_rejects_an_unexpected_file_in_extra(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(sources_dir / "extra", "notes.txt", "???\n")
    result = load_sources_dir(sources_dir)
    assert any("notes.txt" in e for e in result.id_errors)


# --- fix round 1, finding 3: .yaml only, no duplicate catalog IDs -----------------


def test_load_sources_dir_rejects_a_yml_extension_file(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(sources_dir / "extra", "coolmaps.yml", "kind: catalog\n")
    result = load_sources_dir(sources_dir)
    assert any("coolmaps.yml" in e for e in result.id_errors)
    assert result.extra_catalogs == ()


def test_load_sources_dir_detects_case_insensitive_duplicate_catalog_ids(
    monkeypatch, tmp_path: Path
):
    # Defensive: the stem rule alone should already make this unreachable
    # (a valid stem is already lowercase, so two distinct valid stems can
    # never be case-insensitively equal), and two files whose *names*
    # differ only by case can't even coexist on a case-insensitive
    # filesystem to set this scenario up for real. Fake the per-file
    # loader directly so the backstop itself is exercised regardless.
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(sources_dir / "extra", "a.yaml", "kind: catalog\n")
    _write(sources_dir / "extra", "b.yaml", "kind: catalog\n")

    def fake_loader(path: Path) -> sources_mod.ExtraFileResult:
        stem = "coolmaps" if path.name == "a.yaml" else "COOLMAPS"
        source = ExtraCatalogSource(
            stem=stem,
            catalog_id=f"x-{stem}",
            title="X",
            catalog_url="https://example.com/x/catalog.json",
            added_by="a",
            added="2026-01-01",
            reason=REASON,
            attribution=None,
            license=None,
        )
        return sources_mod.ExtraFileResult(source=source, schema_errors=(), id_errors=())

    monkeypatch.setattr(sources_mod, "load_extra_file", fake_loader)

    result = load_sources_dir(sources_dir)
    assert any("already claimed" in e for e in result.id_errors)


# --- walk_stac_catalog ---------------------------------------------------------------


def _json_server(documents: dict[str, dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url not in documents:
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, content=json.dumps(documents[url]).encode("utf-8"))

    return handler


def _client(documents: dict[str, dict]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(_json_server(documents)))


ROOT = "https://example.com/coolmaps/catalog.json"
SUB = "https://example.com/coolmaps/sub/catalog.json"
COLLECTION_A = "https://example.com/coolmaps/roads/collection.json"
COLLECTION_B = "https://example.com/coolmaps/sub/more/collection.json"
ITEM = "https://example.com/coolmaps/roads/some-item.json"


def _collection_doc(collection_id: str) -> dict:
    return {
        "type": "Collection",
        "id": collection_id,
        "title": collection_id,
        "links": [],
        "assets": {
            "archive": {"href": f"{collection_id}.pmtiles", "type": "application/vnd.pmtiles"}
        },
    }


def test_walk_stac_catalog_follows_child_links_and_builds_collections():
    documents = {
        ROOT: {
            "type": "Catalog",
            "links": [
                {"rel": "child", "href": SUB},
                {"rel": "child", "href": COLLECTION_A},
                {"rel": "item", "href": ITEM},
            ],
        },
        SUB: {
            "type": "Catalog",
            "links": [{"rel": "child", "href": COLLECTION_B}],
        },
        COLLECTION_A: _collection_doc("roads"),
        COLLECTION_B: _collection_doc("more"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert result.warnings == ()
    ids = {c.id for c in result.collections}
    assert ids == {"roads", "more"}
    assert all(c.catalog == "x-coolmaps" for c in result.collections)
    # rel: item must never be followed as if it were a child document.
    assert ITEM not in {c.href for c in result.collections}


def test_walk_stac_catalog_ignores_rel_item_links():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "item", "href": ITEM}]},
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert result.collections == ()
    assert result.warnings == ()


def test_walk_stac_catalog_detects_cycles_by_visited_url():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": ROOT}]},
    }
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=json.dumps(documents[str(request.url)]).encode())

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert calls["n"] == 1
    assert result.collections == ()


def test_walk_stac_catalog_resolves_relative_child_links_against_document_url():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": "roads/collection.json"}]},
        COLLECTION_A: _collection_doc("roads"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert {c.id for c in result.collections} == {"roads"}


def test_walk_stac_catalog_respects_the_depth_cap():
    # A chain of 5 catalogs, each one level deeper, ending in a collection.
    chain = [f"https://example.com/coolmaps/d{i}/catalog.json" for i in range(5)]
    final_collection = "https://example.com/coolmaps/final/collection.json"
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": chain[0]}]},
    }
    for i, url in enumerate(chain):
        next_url = chain[i + 1] if i + 1 < len(chain) else final_collection
        documents[url] = {"type": "Catalog", "links": [{"rel": "child", "href": next_url}]}
    documents[final_collection] = _collection_doc("final")

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT, depth_cap=2)

    result = asyncio.run(run())
    # depth 0 = ROOT, 1 = d0, 2 = d1: children of a depth-2 document are
    # never enqueued, so d2/d3/d4/final are never reached.
    assert result.collections == ()


def test_walk_stac_catalog_stops_at_the_document_cap():
    documents = {
        ROOT: {
            "type": "Catalog",
            "links": [
                {"rel": "child", "href": COLLECTION_A},
                {"rel": "child", "href": COLLECTION_B},
            ],
        },
        COLLECTION_A: _collection_doc("roads"),
        COLLECTION_B: _collection_doc("more"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT, document_cap=1)

    result = asyncio.run(run())
    assert len(result.collections) == 0  # only ROOT itself was fetched
    assert any("document cap" in w for w in result.warnings)


def test_walk_stac_catalog_stops_at_the_wall_clock_cap():
    documents = {COLLECTION_A: _collection_doc("roads")}
    documents[ROOT] = {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]}

    clock_calls = {"n": 0}

    def fake_clock() -> float:
        clock_calls["n"] += 1
        # First call establishes the deadline; every later call reports it
        # as already passed.
        return 0.0 if clock_calls["n"] == 1 else 1000.0

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(
                client, "x-coolmaps", ROOT, wall_clock_seconds=1.0, clock=fake_clock
            )

    result = asyncio.run(run())
    assert result.collections == ()
    assert any("wall-clock" in w or "wall clock" in w for w in result.warnings)


def test_walk_stac_catalog_refuses_an_unsafe_child_link():
    documents = {
        ROOT: {
            "type": "Catalog",
            "links": [{"rel": "child", "href": "http://example.com/insecure/catalog.json"}],
        },
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert result.collections == ()
    assert any("https" in w for w in result.warnings)


def test_walk_stac_catalog_warns_and_continues_on_a_fetch_error():
    documents = {
        ROOT: {
            "type": "Catalog",
            "links": [
                {"rel": "child", "href": "https://example.com/missing/catalog.json"},
                {"rel": "child", "href": COLLECTION_A},
            ],
        },
        COLLECTION_A: _collection_doc("roads"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert {c.id for c in result.collections} == {"roads"}
    assert any("missing" in w for w in result.warnings)


# --- fix round 2, finding 4: STAC-walked collection id hardening ------------------


def test_walk_stac_catalog_skips_a_collection_with_a_path_traversal_id():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
        COLLECTION_A: _collection_doc("../../etc/passwd"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-foo", ROOT)

    result = asyncio.run(run())
    assert result.collections == ()
    assert any("x-foo" in w for w in result.warnings)
    # the raw id must never be echoed back into a warning.
    assert not any("../../etc/passwd" in w for w in result.warnings)


def test_walk_stac_catalog_skips_a_collection_with_a_lone_dot_segment_id():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
        COLLECTION_A: _collection_doc("a/./b"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-foo", ROOT)

    result = asyncio.run(run())
    assert result.collections == ()


def test_walk_stac_catalog_skips_a_collection_with_an_empty_segment_id():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
        COLLECTION_A: _collection_doc("a//b"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-foo", ROOT)

    result = asyncio.run(run())
    assert result.collections == ()


def test_walk_stac_catalog_skips_a_collection_with_a_non_string_id():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
        COLLECTION_A: {**_collection_doc("placeholder"), "id": 12345},
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-foo", ROOT)

    result = asyncio.run(run())
    assert result.collections == ()


def test_walk_stac_catalog_still_accepts_a_normal_nested_collection_id():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
        COLLECTION_A: _collection_doc("tropical-cyclones/2018/tc20180209ton"),
    }

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-foo", ROOT)

    result = asyncio.run(run())
    assert {c.id for c in result.collections} == {"tropical-cyclones/2018/tc20180209ton"}


# --- fix round 1: _fetch_json_document hardening --------------------------------


def test_fetch_json_document_pins_no_redirects_even_if_the_client_allows_them():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/end"})
        return httpx.Response(200, content=b'{"type": "Catalog"}')

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as client:
            return await sources_mod._fetch_json_document(client, "https://example.com/start")

    with pytest.raises(ValueError, match="302"):
        asyncio.run(run())


def test_fetch_json_document_aborts_past_its_own_per_document_budget():
    async def slow_body():
        yield b'{"type": "Cat'
        yield b'alog"}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_AsyncIterStream(slow_body()))

    times = iter([0.0, 1.0, 40.0])  # the third clock() call is past the 30s budget

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources_mod._fetch_json_document(
                client, "https://example.com/x", clock=lambda: next(times)
            )

    with pytest.raises(ValueError, match="budget"):
        asyncio.run(run())


def test_fetch_json_document_aborts_past_the_overall_walk_deadline():
    async def slow_body():
        yield b'{"type": "Cat'
        yield b'alog"}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_AsyncIterStream(slow_body()))

    times = iter([0.0, 1.0, 2.0])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources_mod._fetch_json_document(
                client,
                "https://example.com/x",
                clock=lambda: next(times),
                overall_deadline_at=1.5,
            )

    with pytest.raises(ValueError, match="budget"):
        asyncio.run(run())


class _AsyncIterStream(httpx.AsyncByteStream):
    def __init__(self, source) -> None:
        self._source = source

    async def __aiter__(self):
        async for chunk in self._source:
            yield chunk

    async def aclose(self) -> None:
        pass


# --- fix round 1: STAC walk BFS bounds -------------------------------------------


def test_walk_stac_catalog_truncates_a_document_with_too_many_child_links():
    many_links = [
        {"rel": "child", "href": f"https://example.com/d/{i}/catalog.json"}
        for i in range(sources_mod.STAC_MAX_CHILD_LINKS_PER_DOCUMENT + 5)
    ]
    documents = {ROOT: {"type": "Catalog", "links": many_links}}

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT)

    result = asyncio.run(run())
    assert any("child link" in w for w in result.warnings)


def test_walk_stac_catalog_caps_the_pending_queue_size(monkeypatch):
    # Raise the per-document link cap out of the way so this test exercises
    # the *queue* cap specifically, with numbers small enough to construct
    # directly: one document fans out to more links than the (lowered)
    # queue cap allows.
    monkeypatch.setattr(sources_mod, "STAC_MAX_CHILD_LINKS_PER_DOCUMENT", 1000)
    monkeypatch.setattr(sources_mod, "STAC_MAX_QUEUE_SIZE", 3)
    many_links = [
        {"rel": "child", "href": f"https://example.com/d/{i}/catalog.json"} for i in range(10)
    ]
    documents = {ROOT: {"type": "Catalog", "links": many_links}}

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(client, "x-coolmaps", ROOT, document_cap=100)

    result = asyncio.run(run())
    queue_warnings = [w for w in result.warnings if "pending queue" in w]
    assert len(queue_warnings) == 1  # one warning per walk, not one per dropped link
    # 10 links offered, 3 fit (the queue cap), 7 dropped -- the count, not
    # just the cap value, must be in the message.
    assert "7" in queue_warnings[0]


def test_walk_stac_catalog_refuses_a_link_that_resolves_to_a_private_address():
    documents = {
        ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
        COLLECTION_A: _collection_doc("roads"),
    }

    async def private_resolver(_hostname: str) -> list[str]:
        return ["10.0.0.5"]

    async def run():
        async with _client(documents) as client:
            return await walk_stac_catalog(
                client, "x-coolmaps", ROOT, resolver=private_resolver
            )

    result = asyncio.run(run())
    assert result.collections == ()
    assert any("resolve" in w or "routable" in w for w in result.warnings)


# --- catalog_from_extra_source / collections_from_tilesets_source --------------------


def test_catalog_from_extra_source_is_always_admitted_with_source_extra():
    source = ExtraCatalogSource(
        stem="coolmaps",
        catalog_id="x-coolmaps",
        title="Cool Maps",
        catalog_url="https://example.com/coolmaps/catalog.json",
        added_by="alice",
        added="2026-11-20",
        reason=REASON,
        attribution=None,
        license=None,
    )
    catalog = catalog_from_extra_source(source)
    assert catalog.id == "x-coolmaps"
    assert catalog.source == "extra"
    assert catalog.status == "valid"
    assert catalog.deprecated is False


def test_collections_from_tilesets_source_one_collection_per_tileset():
    source = ExtraTilesetsSource(
        stem="coolmaps",
        catalog_id="x-coolmaps",
        title="Cool Maps",
        catalog_url="https://example.com/coolmaps/catalog.json",
        added_by="alice",
        added="2026-11-20",
        reason=REASON,
        attribution="Cool Co",
        license="CC-BY-4.0",
        tilesets=(
            ExtraTilesetEntry(
                id="roads",
                href="https://example.com/coolmaps/roads.pmtiles",
                styles=(
                    ExtraStyleEntry(
                        id="default",
                        href="https://example.com/coolmaps/roads-style.json",
                        default=True,
                    ),
                ),
            ),
            ExtraTilesetEntry(
                id="rivers", href="https://example.com/coolmaps/rivers.pmtiles", styles=()
            ),
        ),
    )
    collections = collections_from_tilesets_source(source)
    assert {c.id for c in collections} == {"roads", "rivers"}
    roads = next(c for c in collections if c.id == "roads")
    assert len(roads.tilesets) == 1
    assert roads.tilesets[0].href == "https://example.com/coolmaps/roads.pmtiles"
    assert roads.tilesets[0].attribution == "Cool Co"
    assert roads.tilesets[0].license == "CC-BY-4.0"
    assert len(roads.styles) == 1
    assert roads.styles[0].is_default is True
    rivers = next(c for c in collections if c.id == "rivers")
    assert rivers.styles == ()


# --- apply_overrides -------------------------------------------------------------


def _full_with_tileset(tileset_id: str, *, version: str, read_url: str) -> dict:
    return {
        "schema": 1,
        "generated": "2026-11-25T00:00:00+00:00",
        "registry_generated": None,
        "catalogs": {},
        "tilesets": {
            tileset_id: {
                "catalog": "cat",
                "collection_id": "col",
                "title": "Original Title",
                "attribution": "Original Co",
                "href": read_url,
                "read_url": read_url,
                "version": version,
                "kind": "vector",
                "status": "ok",
            }
        },
        "styles": {},
        "basemaps": {},
        "warnings": [],
    }


def _gateway_with_tileset(tileset_id: str, *, version: str, read_url: str) -> dict:
    return {
        "schema": 1,
        "generated": "2026-11-25T00:00:00+00:00",
        "vector": {tileset_id: {"u": read_url, "v": version, "t": "mvt", "z": [0, 5]}},
        "basemaps": {},
    }


def test_apply_overrides_replaces_title_and_attribution_without_probing():
    full = _full_with_tileset("cat/col", version="abc123", read_url="https://example.com/a.pmtiles")
    gateway = _gateway_with_tileset(
        "cat/col", version="abc123", read_url="https://example.com/a.pmtiles"
    )
    overrides = Overrides(
        tilesets={"cat/col": OverrideEntry(read_url=None, title="New Title", attribution="New Co")}
    )

    def _unexpected_fetch(request):
        raise AssertionError(f"unexpected fetch: {request.url}")

    async def run():
        # No client call is ever made when read_url is absent -- a client
        # that would fail any request proves that.
        client = make_client(_unexpected_fetch)
        return await apply_overrides(full, gateway, overrides, client=client)

    new_full, new_gateway, warnings = asyncio.run(run())
    assert warnings == []
    record = new_full["tilesets"]["cat/col"]
    assert record["title"] == "New Title"
    assert record["attribution"] == "New Co"
    assert record["read_url"] == "https://example.com/a.pmtiles"
    assert new_gateway["vector"]["cat/col"]["u"] == "https://example.com/a.pmtiles"
    # the inputs are never mutated
    assert full["tilesets"]["cat/col"]["title"] == "Original Title"


def test_apply_overrides_warns_when_tileset_id_matches_nothing():
    full = _full_with_tileset("cat/col", version="abc123", read_url="https://example.com/a.pmtiles")
    gateway = _gateway_with_tileset(
        "cat/col", version="abc123", read_url="https://example.com/a.pmtiles"
    )
    overrides = Overrides(
        tilesets={"cat/missing": OverrideEntry(read_url=None, title="X", attribution=None)}
    )

    def _unexpected_fetch(request):
        raise AssertionError(f"unexpected fetch: {request.url}")

    async def run():
        client = make_client(_unexpected_fetch)
        return await apply_overrides(full, gateway, overrides, client=client)

    _new_full, _new_gateway, warnings = asyncio.run(run())
    assert len(warnings) == 1
    assert "cat/missing" in warnings[0]


def test_apply_overrides_applies_read_url_when_version_matches():
    archive = build_archive(metadata={"vector_layers": []})
    version = pmtiles_mod.version_token(archive)
    client = make_client(make_range_server(archive))

    full = _full_with_tileset("cat/col", version=version, read_url="https://publisher.example.com/a.pmtiles")
    gateway = _gateway_with_tileset(
        "cat/col", version=version, read_url="https://publisher.example.com/a.pmtiles"
    )
    overrides = Overrides(
        tilesets={
            "cat/col": OverrideEntry(
                read_url="https://mirror.example.com/a.pmtiles", title=None, attribution=None
            )
        }
    )

    async def run():
        async with client:
            return await apply_overrides(full, gateway, overrides, client=client)

    new_full, new_gateway, warnings = asyncio.run(run())
    assert warnings == []
    assert new_full["tilesets"]["cat/col"]["read_url"] == "https://mirror.example.com/a.pmtiles"
    assert new_gateway["vector"]["cat/col"]["u"] == "https://mirror.example.com/a.pmtiles"


class _FakeMirrorLookup:
    """A ``sourcecoop.SourceCoopLookup``-shaped fake: ``candidates(href)``
    returns a fixed, caller-given list, no network at all."""

    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self._mapping = mapping

    async def candidates(self, href: str) -> list[str]:
        return self._mapping.get(href, [])


def test_apply_overrides_passes_mirror_lookup_through_to_probe_tileset():
    # Review round 1, item 4: an overridden Source Cooperative read_url
    # must also be able to leave the proxy via the API lookup -- otherwise
    # it is probed through the legacy-guess-only path every build, forever,
    # with no way to ever pick up a real direct URL.
    archive = build_archive(metadata={"vector_layers": []})
    version = pmtiles_mod.version_token(archive)
    override_href = "https://data.source.coop/someone/thing/a.pmtiles"
    api_url = "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/a.pmtiles"

    def handler(request: httpx.Request) -> httpx.Response:
        return make_range_server(archive)(request)

    client = make_client(handler)
    mirror_lookup = _FakeMirrorLookup({override_href: [api_url]})

    full = _full_with_tileset("cat/col", version=version, read_url="https://publisher.example.com/a.pmtiles")
    gateway = _gateway_with_tileset(
        "cat/col", version=version, read_url="https://publisher.example.com/a.pmtiles"
    )
    overrides = Overrides(
        tilesets={"cat/col": OverrideEntry(read_url=override_href, title=None, attribution=None)}
    )

    async def run():
        async with client:
            return await apply_overrides(
                full, gateway, overrides, client=client, mirror_lookup=mirror_lookup
            )

    new_full, new_gateway, warnings = asyncio.run(run())
    assert warnings == []
    assert new_full["tilesets"]["cat/col"]["read_url"] == api_url
    assert new_gateway["vector"]["cat/col"]["u"] == api_url


def test_apply_overrides_ignores_read_url_when_version_mismatches():
    archive = build_archive(metadata={"vector_layers": []})
    actual_version = pmtiles_mod.version_token(archive)
    client = make_client(make_range_server(archive))

    full = _full_with_tileset(
        "cat/col", version="doesnotmatch0", read_url="https://publisher.example.com/a.pmtiles"
    )
    gateway = _gateway_with_tileset(
        "cat/col", version="doesnotmatch0", read_url="https://publisher.example.com/a.pmtiles"
    )
    overrides = Overrides(
        tilesets={
            "cat/col": OverrideEntry(
                read_url="https://mirror.example.com/a.pmtiles", title=None, attribution=None
            )
        }
    )

    async def run():
        async with client:
            return await apply_overrides(full, gateway, overrides, client=client)

    new_full, new_gateway, warnings = asyncio.run(run())
    assert len(warnings) == 1
    assert new_full["tilesets"]["cat/col"]["read_url"] == "https://publisher.example.com/a.pmtiles"
    assert new_gateway["vector"]["cat/col"]["u"] == "https://publisher.example.com/a.pmtiles"
    assert new_full["tilesets"]["cat/col"]["version"] == "doesnotmatch0"
    assert actual_version != "doesnotmatch0"


def test_apply_overrides_blocks_a_read_url_on_a_denied_host_without_probing_it():
    # Fix round 1, finding 7: a deny.yaml hosts entry must also block an
    # override read_url on that host -- it's poison everywhere, including
    # as a mirror an admin trusts via overrides.yaml.
    full = _full_with_tileset("cat/col", version="abc123", read_url="https://example.com/a.pmtiles")
    gateway = _gateway_with_tileset(
        "cat/col", version="abc123", read_url="https://example.com/a.pmtiles"
    )
    overrides = Overrides(
        tilesets={
            "cat/col": OverrideEntry(
                read_url="https://sketchy.example.com/a.pmtiles", title=None, attribution=None
            )
        }
    )

    def _unexpected_fetch(request):
        raise AssertionError(f"unexpected fetch: {request.url}")

    async def run():
        client = make_client(_unexpected_fetch)
        return await apply_overrides(
            full,
            gateway,
            overrides,
            client=client,
            denied_hosts=frozenset({"sketchy.example.com"}),
        )

    new_full, new_gateway, warnings = asyncio.run(run())
    assert len(warnings) == 1
    assert "denied host" in warnings[0] or "sketchy" in warnings[0]
    assert new_full["tilesets"]["cat/col"]["read_url"] == "https://example.com/a.pmtiles"
    assert new_gateway["vector"]["cat/col"]["u"] == "https://example.com/a.pmtiles"


# --- merge_sources (orchestrator) -----------------------------------------------


def test_merge_sources_with_missing_directory_passes_registry_data_through(tmp_path: Path):
    registry_catalogs = [_catalog("good")]
    registry_collections = [_collection("good", "col", ["https://example.com/a.pmtiles"])]

    async def run():
        client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no fetch")))
        return await merge_sources(
            tmp_path / "does-not-exist",
            registry_catalogs,
            registry_collections,
            client=client,
            previous_map={},
        )

    result = asyncio.run(run())
    assert result.all_catalogs == registry_catalogs
    assert result.collections == registry_collections
    assert result.overrides.tilesets == {}
    assert result.warnings == []


def test_merge_sources_walks_a_kind_catalog_extra_entry(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(
        sources_dir / "extra",
        "coolmaps.yaml",
        f"""
        kind: catalog
        title: Cool Maps
        catalog_url: {ROOT}
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        """,
    )
    documents = {ROOT: {"type": "Catalog", "links": [{"rel": "child", "href": COLLECTION_A}]},
                 COLLECTION_A: _collection_doc("roads")}

    async def run():
        async with _client(documents) as client:
            return await merge_sources(sources_dir, [], [], client=client, previous_map={})

    result = asyncio.run(run())
    assert result.warnings == []
    assert {c.id for c in result.all_catalogs} == {"x-coolmaps"}
    assert result.all_catalogs[0].source == "extra"
    assert {c.id for c in result.collections} == {"roads"}
    assert result.collections[0].catalog == "x-coolmaps"


def test_merge_sources_adds_a_kind_tilesets_extra_entry(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(
        sources_dir / "extra",
        "coolmaps.yaml",
        f"""
        kind: tilesets
        title: Cool Maps
        catalog_url: https://example.com/coolmaps/catalog.json
        added_by: alice
        added: "2026-11-20"
        reason: "{REASON}"
        tilesets:
          - id: roads
            kind: vector
            href: https://example.com/coolmaps/roads.pmtiles
        """,
    )

    async def run():
        client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no fetch")))
        return await merge_sources(sources_dir, [], [], client=client, previous_map={})

    result = asyncio.run(run())
    assert result.warnings == []
    assert {c.id for c in result.all_catalogs} == {"x-coolmaps"}
    assert {c.id for c in result.collections} == {"roads"}


def test_merge_sources_applies_deny_to_the_merged_set(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    _write(
        sources_dir,
        "deny.yaml",
        'catalogs:\n  - id: good\n    reason: gone\n    added: "2026-01-01"\n',
    )
    registry_catalogs = [_catalog("good")]
    registry_collections = [_collection("good", "col", ["https://example.com/a.pmtiles"])]

    async def run():
        client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no fetch")))
        return await merge_sources(
            sources_dir, registry_catalogs, registry_collections, client=client, previous_map={}
        )

    result = asyncio.run(run())
    assert result.all_catalogs == []
    assert result.collections == []
    assert result.warnings == []  # the deny entry matched -- no "matches nothing" warning


def test_merge_sources_surfaces_a_malformed_extra_file_as_a_warning(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    _write(sources_dir / "extra", "broken.yaml", "kind: catalog\ntitle: Oops\n")

    async def run():
        client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no fetch")))
        return await merge_sources(sources_dir, [], [], client=client, previous_map={})

    result = asyncio.run(run())
    assert result.all_catalogs == []
    assert result.collections == []
    assert any("broken.yaml" in w for w in result.warnings)


def test_merge_sources_passes_overrides_through(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    _write(sources_dir, "overrides.yaml", "tilesets:\n  cat/col:\n    title: Nicer\n")

    async def run():
        client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no fetch")))
        return await merge_sources(sources_dir, [], [], client=client, previous_map={})

    result = asyncio.run(run())
    assert result.overrides.tilesets["cat/col"].title == "Nicer"


def test_merge_sources_exposes_denied_hosts(tmp_path: Path):
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    _write(sources_dir, "deny.yaml", 'hosts:\n  - host: Sketchy.example.com\n    reason: x\n')

    async def run():
        client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no fetch")))
        return await merge_sources(sources_dir, [], [], client=client, previous_map={})

    result = asyncio.run(run())
    assert result.denied_hosts == frozenset({"sketchy.example.com"})


# --- validate-sources --probe: reachability report --------------------------------


def test_probe_url_for_report_reads_status_and_named_headers_only():
    archive = build_archive(metadata={"vector_layers": []})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206,
            content=archive[:16384],
            headers={
                "Accept-Ranges": "bytes",
                "Access-Control-Allow-Origin": "*",
                "Content-Range": f"bytes 0-16383/{len(archive)}",
                "ETag": '"should-never-be-read"',
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_url_for_report(client, "https://example.com/a.pmtiles")

    row = asyncio.run(run())
    assert row.status == 206
    assert row.accept_ranges == "bytes"
    assert row.access_control_allow_origin == "*"
    assert row.pmtiles_readable is True


def test_probe_url_for_report_marks_a_non_pmtiles_document_unreadable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"type": "Catalog"}')

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_url_for_report(client, "https://example.com/catalog.json")

    row = asyncio.run(run())
    assert row.status == 200
    assert row.pmtiles_readable is False


def test_probe_url_for_report_handles_a_request_error_without_raising():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_url_for_report(client, "https://example.com/a.pmtiles")

    row = asyncio.run(run())
    assert row.pmtiles_readable is False
    assert row.accept_ranges == ""


def test_probe_url_for_report_refuses_a_syntactically_unsafe_url_without_any_request():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never be called for an unsafe URL")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_url_for_report(client, "http://example.com/a.pmtiles")

    row = asyncio.run(run())
    assert row.pmtiles_readable is False
    assert "unsafe" in str(row.status).lower() or "https" in str(row.status).lower()


def test_probe_url_for_report_refuses_a_url_that_resolves_to_a_private_address():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never be called once resolution fails")

    async def private_resolver(_hostname: str) -> list[str]:
        return ["10.0.0.5"]

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe_url_for_report(
                client, "https://example.com/a.pmtiles", resolver=private_resolver
            )

    row = asyncio.run(run())
    assert row.pmtiles_readable is False


class _ProbeRow:
    def __init__(self, url, status, accept_ranges, pmtiles_readable, acao):
        self.url = url
        self.status = status
        self.accept_ranges = accept_ranges
        self.pmtiles_readable = pmtiles_readable
        self.access_control_allow_origin = acao


def test_render_probe_report_escapes_pipes_backticks_and_newlines():
    row = _ProbeRow("https://example.com/a|b`c\nd.pmtiles", 200, "bytes", True, "*")
    report = render_probe_report([row])
    # The one-row table is exactly [header, separator, body]; select the
    # body by position rather than matching a substring of the URL.
    body_line = report.splitlines()[2]
    assert "\\|" in body_line
    assert "\\`" in body_line
    assert "\n" not in body_line
    assert "d.pmtiles" in body_line  # the embedded newline was flattened, not dropped


def test_render_probe_report_escapes_markdown_formatting_characters():
    # Fix round 1, item 7: [ ] ( ) < > * _ are also Markdown-active and
    # must not be allowed to alter the job summary's rendering.
    row = _ProbeRow("https://example.com/[a](b)<c>*d*_e_.pmtiles", 200, "bytes", True, "*")
    report = render_probe_report([row])
    # The one-row table is exactly [header, separator, body]; select the
    # body by position rather than matching a substring of the URL.
    body_line = report.splitlines()[2]
    for char in "[](  )<>*_".replace(" ", ""):
        assert f"\\{char}" in body_line, f"{char!r} was not escaped in {body_line!r}"


def test_render_probe_report_produces_a_github_markdown_table():
    report = render_probe_report(
        [_ProbeRow("https://example.com/a.pmtiles", 206, "bytes", True, "*")]
    )
    lines = report.splitlines()
    assert lines[0].startswith("| URL |")
    assert lines[1].startswith("|---")
    assert "https://example.com/a.pmtiles" in lines[2]


def test_collect_probe_urls_gathers_catalog_url_hrefs_and_override_read_urls():
    loaded = load_sources_dir_from(
        extra_catalogs=(
            ExtraCatalogSource(
                stem="a", catalog_id="x-a", title="A",
                catalog_url="https://example.com/a/catalog.json",
                added_by="x", added="2026-01-01", reason=REASON,
                attribution=None, license=None,
            ),
        ),
        extra_tilesets_sources=(
            ExtraTilesetsSource(
                stem="b", catalog_id="x-b", title="B",
                catalog_url="https://example.com/b/catalog.json",
                added_by="x", added="2026-01-01", reason=REASON,
                attribution=None, license=None,
                tilesets=(
                    ExtraTilesetEntry(
                        id="t",
                        href="https://example.com/b/t.pmtiles",
                        styles=(
                            ExtraStyleEntry(
                                id="s", href="https://example.com/b/s.json", default=True
                            ),
                        ),
                    ),
                ),
            ),
        ),
        overrides=Overrides(
            tilesets={
                "x/y": OverrideEntry(
                    read_url="https://example.com/mirror/t.pmtiles", title=None, attribution=None
                )
            }
        ),
        deny=EMPTY_DENY_RULES,
    )
    urls = collect_probe_urls(loaded)
    assert set(urls) == {
        "https://example.com/a/catalog.json",
        "https://example.com/b/catalog.json",
        "https://example.com/b/t.pmtiles",
        "https://example.com/b/s.json",
        "https://example.com/mirror/t.pmtiles",
    }


def load_sources_dir_from(*, extra_catalogs, extra_tilesets_sources, overrides, deny):
    return SourcesDir(
        extra_catalogs=extra_catalogs,
        extra_tilesets_sources=extra_tilesets_sources,
        deny=deny,
        overrides=overrides,
        schema_errors=(),
        id_errors=(),
    )


# --- apply_deny ------------------------------------------------------------------


def _catalog(catalog_id: str, *, source: str = "registry") -> Catalog:
    return Catalog(
        id=catalog_id, title=catalog_id, href=None, status="valid", deprecated=False,
        stac_valid=None, source=source,
    )


def _tileset(catalog: str, collection_id: str, href: str) -> TilesetCandidate:
    return TilesetCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href=f"https://example.com/{collection_id}.json",
        href=href,
        default_layers=(),
        title=None,
        description=None,
        license=None,
        attribution=None,
    )


def _style(
    catalog: str, collection_id: str, href: str, *, key: str = "styles/default"
) -> StyleCandidate:
    return StyleCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href=f"https://example.com/{collection_id}.json",
        asset_key=key,
        href=href,
        title=None,
        is_default=True,
    )


def _collection(
    catalog: str, collection_id: str, hrefs: list[str], *, style_hrefs: list[str] | None = None
) -> Collection:
    tilesets = tuple(_tileset(catalog, collection_id, href) for href in hrefs)
    styles = tuple(_style(catalog, collection_id, href) for href in (style_hrefs or []))
    return Collection(
        catalog=catalog,
        id=collection_id,
        href=f"https://example.com/{collection_id}.json",
        title=None,
        description=None,
        license=None,
        tilesets=tilesets,
        styles=styles,
        raster_assets=(),
        zarr_assets=(),
    )


def test_apply_deny_removes_a_whole_catalog():
    catalogs = [_catalog("good"), _catalog("spammy")]
    collections = [
        _collection("good", "col", ["https://example.com/good/a.pmtiles"]),
        _collection("spammy", "col", ["https://example.com/spammy/a.pmtiles"]),
    ]
    deny = DenyRules(
        catalogs={"spammy": "low quality"}, collections=(), tilesets={}, hosts={}
    )
    kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert {c.id for c in kept_catalogs} == {"good"}
    assert {c.catalog for c in kept_collections} == {"good"}
    assert warnings == []


def test_apply_deny_removes_one_collection():
    catalogs = [_catalog("good")]
    collections = [
        _collection("good", "keep", ["https://example.com/good/a.pmtiles"]),
        _collection("good", "drop", ["https://example.com/good/b.pmtiles"]),
    ]
    deny = DenyRules(
        catalogs={}, collections=(("good", "drop", "bad data"),), tilesets={}, hosts={}
    )
    kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert {c.id for c in kept_catalogs} == {"good"}
    assert {c.id for c in kept_collections} == {"keep"}
    assert warnings == []


def test_apply_deny_removes_tilesets_by_host_case_insensitively():
    catalogs = [_catalog("good")]
    collections = [
        _collection(
            "good",
            "col",
            [
                "https://Sketchy.Example.com/a.pmtiles",
                "https://fine.example.com/b.pmtiles",
            ],
        )
    ]
    deny = DenyRules(
        catalogs={}, collections=(), tilesets={}, hosts={"sketchy.example.com": "unreliable"}
    )
    _kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    [collection] = kept_collections
    assert [t.href for t in collection.tilesets] == ["https://fine.example.com/b.pmtiles"]
    assert warnings == []


def test_apply_deny_host_deny_is_not_a_suffix_match():
    catalogs = [_catalog("good")]
    collections = [
        _collection("good", "col", ["https://notsketchy.example.com/a.pmtiles"])
    ]
    deny = DenyRules(catalogs={}, collections=(), tilesets={}, hosts={"example.com": "x"})
    _kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    [collection] = kept_collections
    assert len(collection.tilesets) == 1  # the suffix match never applies
    # The exact host never matched, so it's reported as unused -- assert the
    # exact warning text rather than substring-matching the host in it.
    assert warnings == ["deny.yaml hosts: 'example.com' matches no tileset (reason: x)"]


def test_apply_deny_removes_tileset_by_sticky_previous_id():
    catalogs = [_catalog("good")]
    collections = [_collection("good", "col", ["https://example.com/a.pmtiles"])]
    previous_map = {("good", "col", "https://example.com/a.pmtiles"): "good/col"}
    deny = DenyRules(catalogs={}, collections=(), tilesets={"good/col": "broken"}, hosts={})
    _kept_catalogs, kept_collections, warnings = apply_deny(
        catalogs, collections, deny, previous_map
    )
    assert kept_collections[0].tilesets == ()
    assert warnings == []


def test_apply_deny_removes_tileset_by_desired_id_when_never_assigned_before():
    catalogs = [_catalog("good")]
    collections = [_collection("good", "col", ["https://example.com/a.pmtiles"])]
    # No previous_map entry: the candidate is brand new, so it must be
    # matched by its deterministic desired ID ("good/col" here, a
    # single-archive collection).
    deny = DenyRules(catalogs={}, collections=(), tilesets={"good/col": "broken"}, hosts={})
    _kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert kept_collections[0].tilesets == ()
    assert warnings == []


def test_apply_deny_warns_on_unmatched_entries_at_every_granularity():
    deny = DenyRules(
        catalogs={"nope": "x"},
        collections=(("nope", "nope", "x"),),
        tilesets={"nope/nope": "x"},
        hosts={"nope.example.com": "x"},
    )
    _kept_catalogs, _kept_collections, warnings = apply_deny([], [], deny, {})
    assert len(warnings) == 4


# --- fix round 1, finding 7: each deny rule matched against the ORIGINAL input ----


def test_apply_deny_collections_rule_matched_even_when_its_catalog_is_also_denied():
    # A whole-catalog deny must not make a collections-deny rule inside
    # that same catalog look like it "matched nothing".
    catalogs = [_catalog("good")]
    collections = [_collection("good", "col", ["https://example.com/a.pmtiles"])]
    deny = DenyRules(
        catalogs={"good": "gone"},
        collections=(("good", "col", "also gone"),),
        tilesets={},
        hosts={},
    )
    _kept_catalogs, _kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert warnings == []


def test_apply_deny_host_rule_matched_even_when_its_catalog_is_also_denied():
    catalogs = [_catalog("good")]
    collections = [_collection("good", "col", ["https://sketchy.example.com/a.pmtiles"])]
    deny = DenyRules(
        catalogs={"good": "gone"}, collections=(), tilesets={}, hosts={"sketchy.example.com": "x"}
    )
    _kept_catalogs, _kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert warnings == []


def test_apply_deny_tileset_rule_matched_even_when_its_host_is_also_denied():
    # The tileset-id deny must still be considered "matched" even though
    # the host-deny already removed the same candidate first.
    catalogs = [_catalog("good")]
    collections = [_collection("good", "col", ["https://sketchy.example.com/a.pmtiles"])]
    deny = DenyRules(
        catalogs={},
        collections=(),
        tilesets={"good/col": "also gone"},
        hosts={"sketchy.example.com": "x"},
    )
    _kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert kept_collections[0].tilesets == ()
    assert warnings == []


def test_apply_deny_host_also_removes_style_candidates_on_that_host():
    catalogs = [_catalog("good")]
    collections = [
        _collection(
            "good",
            "col",
            ["https://fine.example.com/a.pmtiles"],
            style_hrefs=["https://sketchy.example.com/style.json"],
        )
    ]
    deny = DenyRules(catalogs={}, collections=(), tilesets={}, hosts={"sketchy.example.com": "x"})
    _kept_catalogs, kept_collections, warnings = apply_deny(catalogs, collections, deny, {})
    assert kept_collections[0].styles == ()
    assert len(kept_collections[0].tilesets) == 1  # the tileset's own host survives
    assert warnings == []
