"""Task-13 group A: no publisher input may abort the build.

A1 -- lone surrogates (U+D800-U+DFFF) are stripped wherever control
characters are, and ``siteio`` encodes text with any that survive replaced
by U+FFFD instead of raising ``UnicodeEncodeError`` mid-build.

A2 -- one sweep that drives deliberately awful input through the REAL
``crawl.build_collection`` -> manifest record assembly -> style record
assembly -> ``documents.write_documents`` -> ``pages.write_pages`` chain
and asserts no exception, every written file inside its contract size
limit, and valid JSON / parseable HTML throughout.
"""

from __future__ import annotations

import html.parser
import json
from pathlib import Path
from xml.etree import ElementTree

import pytest
from _hostile_fixtures import (
    LONE_LOW_SURROGATE,
    LONE_SURROGATE,
    SURROGATE_RE,
    build_hostile_site,
    hostile_metadata,
    lone_surrogates_in,
)

from portolan_tiles_sync import crawl, documents, manifest, pages, sanitize, siteio, styles


def _all_strings(node):
    """Every string in a parsed structure -- object keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _all_strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _all_strings(item)


# ---------------------------------------------------------------------------
# A1: lone surrogates stripped at every intake
# ---------------------------------------------------------------------------


def test_sanitize_display_text_strips_lone_surrogates():
    assert sanitize.display_text(f"a{LONE_SURROGATE}b", 100) == "ab"
    assert sanitize.display_text(f"a{LONE_LOW_SURROGATE}b", 100, preserve_newlines=True) == "ab"


def test_sanitize_plain_attribution_strips_lone_surrogates():
    assert sanitize.plain_attribution(f"Pub{LONE_SURROGATE}lisher") == "Publisher"


def test_sanitize_bounded_layer_ids_strips_lone_surrogates():
    assert sanitize.bounded_layer_ids([f"ro{LONE_SURROGATE}ads"]) == ["roads"]


def test_sanitize_bounded_vector_layers_strips_lone_surrogates():
    layers, _dropped = sanitize.bounded_vector_layers(
        [
            {
                "id": f"ro{LONE_SURROGATE}ads",
                "description": f"d{LONE_SURROGATE}",
                "fields": {f"k{LONE_SURROGATE}": f"v{LONE_SURROGATE}"},
            }
        ]
    )
    assert layers == [{"id": "roads", "description": "d", "fields": {"k": "v"}}]


def test_sanitize_bounded_url_refuses_a_lone_surrogate():
    assert sanitize.bounded_url(f"https://e.example.com/{LONE_SURROGATE}") is None


def test_crawl_build_collection_strips_lone_surrogates_everywhere():
    row = {
        "id": f"road{LONE_SURROGATE}s",
        "href": "https://pub.example.com/c.json",
        "original": {
            "title": f"T{LONE_SURROGATE}",
            "description": f"D{LONE_SURROGATE}",
            "license": f"L{LONE_SURROGATE}",
            "providers": [{"name": f"P{LONE_SURROGATE}"}],
            "assets": {
                "styles/a.json": {
                    "href": "https://pub.example.com/s.json",
                    "roles": ["style"],
                    "title": f"S{LONE_SURROGATE}",
                }
            },
        },
    }
    collection, _warnings = crawl.build_collection("cat", row)
    assert collection is not None
    assert not SURROGATE_RE.search(collection.id)
    assert collection.title == "T"
    assert collection.description == "D"
    assert collection.license == "L"
    assert collection.tilesets == ()
    assert collection.styles[0].title == "S"


def test_probe_metadata_intake_strips_lone_surrogates():
    """The probe's own ``vector_layers`` boundary, on the same hostile
    metadata the A2 sweep uses."""
    layers, dropped = sanitize.bounded_vector_layers(hostile_metadata()["vector_layers"])
    assert dropped > 0
    assert not SURROGATE_RE.search(json.dumps(layers, ensure_ascii=False))


def test_styles_rewrite_strips_a_lone_surrogate_from_the_style_name():
    result = styles.rewrite_style(
        {
            "version": 8,
            "name": f"N{LONE_SURROGATE}ame",
            "sources": {},
            "layers": [{"id": "bg", "type": "background"}],
        },
        style_url="https://pub.example.com/s.json",
        fallback_archive=None,
        catalog_archives={},
        tilesets={},
    )
    # No source resolved, so the style is rejected -- but the name it would
    # have carried is already surrogate-free.
    assert result.rejected
    document = styles._copy_top_level({"version": 8, "name": f"N{LONE_SURROGATE}ame"}, [])
    assert document["name"] == "Name"


def test_styles_reject_a_lone_surrogate_anywhere_in_the_rebuilt_document():
    """A paint/layout value is copied wholesale from the publisher
    (contracts.md §8's layer allowlist), so a lone surrogate there rejects
    the one style rather than reaching a published file."""
    body, reason = styles._serialize_style(
        {"version": 8, "layers": [{"id": "l", "paint": {"line-color": LONE_SURROGATE}}]}
    )
    assert body is None
    assert reason == "lone surrogate in style text"


def test_siteio_write_site_file_replaces_a_surviving_lone_surrogate():
    """The last line of defence (A1): a lone surrogate that reached the
    writer is written as U+FFFD, never raised as ``UnicodeEncodeError``
    part-way through a nightly build."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = siteio.write_site_file(Path(tmp), "a.html", f"<p>x{LONE_SURROGATE}y</p>")
        assert path.read_bytes() == "<p>x�y</p>".encode()


def test_lone_surrogates_never_reach_a_written_document_or_page(tmp_path):
    """A1's end-to-end assertion: a lone surrogate in each of title,
    description, licence, attribution, keywords, a layer id, a field key, a
    field value, a style name/note, a collection id and a catalog title ->
    ``write_documents`` and ``write_pages`` both complete and nothing
    written carries a lone surrogate (as a character or as a JSON escape)."""
    full, gateway, written, rendered = build_hostile_site(tmp_path)
    assert written.keys
    assert rendered.keys
    # fix round 1: the sweep must not pass vacuously.
    assert full["tilesets"], "the hostile build produced no tileset at all"
    assert any(key.startswith("vector/") for key in written.keys)
    files = [path for path in sorted(tmp_path.rglob("*")) if path.is_file()]
    # I4: every file the build writes, the two manifests included.
    assert (tmp_path / "manifest/full.json") in files
    assert (tmp_path / "manifest/gateway.json") in files
    for path in files:
        assert lone_surrogates_in(path) == [], path

    # I4: and the RECORDS themselves, not only the bytes. ``json_body``
    # replaces an unpaired escape with U+FFFD on the way out, so a file-level
    # check alone cannot see a lone surrogate that an intake function failed
    # to strip -- which is how one sat in three tileset records' attribution.
    for label, document in (("full", full), ("gateway", gateway)):
        for value in _all_strings(document):
            assert not SURROGATE_RE.search(value), (label, repr(value[:80]))


def test_the_lone_surrogate_detector_passes_a_legitimate_non_bmp_character(tmp_path):
    """The detector must not confuse a lone surrogate with the halves of a
    legitimate surrogate pair: real registry titles contain emoji, and a
    byte grep for ``\\udXXX`` calls every one of those a failure."""
    emoji = "\U0001f916"  # a robot face: "🤖" in JSON
    siteio.write_json(tmp_path, "a.json", {"title": emoji})
    siteio.write_site_file(tmp_path, "a.html", f"<p>{emoji}</p>")
    assert lone_surrogates_in(tmp_path / "a.json") == []
    assert lone_surrogates_in(tmp_path / "a.html") == []
    # An UNPAIRED escape in a JSON document is still caught.
    (tmp_path / "lone.json").write_bytes(b'{"title": "a\\ud800b"}')
    assert lone_surrogates_in(tmp_path / "lone.json") == ["a\ud800b"]


# ---------------------------------------------------------------------------
# A2: the hostile-input sweep
# ---------------------------------------------------------------------------


class _Parser(html.parser.HTMLParser):
    """Strict enough to prove a page is parseable HTML."""

    def error(self, message: str) -> None:  # pragma: no cover - py<3.10 API
        raise AssertionError(message)


def test_hostile_inputs_never_raise_and_stay_within_every_limit(tmp_path):
    full, _gateway, written, rendered = build_hostile_site(tmp_path)

    # Every record budget (contracts.md §6).
    for tileset_id, record in full["tilesets"].items():
        assert manifest.record_json_bytes(record) <= manifest.MAX_TILESET_RECORD_BYTES, tileset_id
    for style_key, record in full["styles"].items():
        assert manifest.record_json_bytes(record) <= manifest.MAX_STYLE_RECORD_BYTES, style_key
    for catalog_id, record in full["catalogs"].items():
        assert manifest.record_json_bytes(record) <= manifest.MAX_CATALOG_RECORD_BYTES, catalog_id

    for key in written.keys:
        body = (tmp_path / key).read_bytes()
        # task-15: the one non-JSON document family -- WMTS capabilities,
        # contracts.md §15 -- is XML; every other written key is JSON.
        if key.endswith(".xml"):
            ElementTree.fromstring(body)
        else:
            json.loads(body)
        if key in ("lookup.json", "index.json"):
            assert len(body) <= documents.MAX_CRITICAL_DOCUMENT_BYTES, key
        else:
            assert len(body) <= documents.MAX_DOCUMENT_BYTES, key

    for key in rendered.keys:
        body = (tmp_path / key).read_bytes()
        if key.endswith(".html"):
            assert len(body) <= pages.MAX_PAGE_BYTES, key
            _Parser().feed(body.decode("utf-8"))


def test_hostile_inputs_still_produce_the_documents_a_client_needs(tmp_path):
    _full, _gateway, written, rendered = build_hostile_site(tmp_path)
    assert "lookup.json" in written.keys
    assert "index.json" in written.keys
    assert any(key.startswith("catalogs/") for key in written.keys)
    assert "index.html" in rendered.keys


@pytest.mark.parametrize(
    "collection_id",
    ["..", ".", "a/../b", f"x{LONE_SURROGATE}", "", "/" * 10],
)
def test_hostile_collection_ids_write_only_inside_the_output_directory(tmp_path, collection_id):
    _full, _gateway, _written, _rendered = build_hostile_site(
        tmp_path, collection_ids=[collection_id]
    )
    resolved_root = tmp_path.resolve()
    for path in tmp_path.rglob("*"):
        assert path.resolve().is_relative_to(resolved_root)
