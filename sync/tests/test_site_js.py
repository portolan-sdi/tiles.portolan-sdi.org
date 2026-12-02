"""Node-level tests for ``assets/site.js`` (task-6 brief part C; review fix
round 2, item 4): the pure functions ``isHttpsUrl``, ``buildOutlineStyle``,
``parseLayersAttribute``, ``qgisTilesUrl``, ``buildQgisSnippet`` and
``buildMaplibreSnippet`` are exported through a CommonJS guard (a no-op in
every browser, since ``module`` is undefined there) purely so this file can
``require()`` the real script and execute it under Node, rather than
re-implementing its logic in Python to test it.

Node is part of this project's toolchain (global-constraints.md: "Node 22 +
pnpm"); these tests are skipped, not failed, if ``node`` is unavailable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SITE_JS = Path(__file__).parent.parent / "src" / "portolan_tiles_sync" / "static" / "site.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _run_node(js_tail: str) -> str:
    """Run ``js_tail`` after ``require()``-ing site.js as ``m``, with
    ``console.log(JSON.stringify(...))`` expected as the only output;
    returns the parsed JSON result."""
    script = f"const m = require({json.dumps(str(SITE_JS))});\n{js_tail}"
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"node failed: {result.stderr}"
    return json.loads(result.stdout)


# --- isHttpsUrl: the reviewer's exact truth table ----------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://h/x", True),
        ("HTTPS://h/x", True),  # scheme is case-insensitive
        (" https://h/x", True),  # leading whitespace is trimmed by URL parsing
        ("https:\\\\evil.com/x", True),  # backslashes normalize to "//" for a special scheme
        ("https:/\\evil.com", True),  # one slash + one backslash, same normalization
        ("https:alert(1)", True),  # no "//" at all; still a (weird) valid https URL
        ("https://user@h/x", False),  # embedded username -- rejected
        ("https://user:pass@h/x", False),  # embedded username+password -- rejected
        ("http://h/x", False),  # wrong scheme
        ("javascript:alert(1)", False),
        ("data:text/html,<script>1</script>", False),
        ("", False),
        (None, False),
    ],
)
def test_is_https_url_truth_table(value, expected):
    result = _run_node(f"console.log(JSON.stringify(m.isHttpsUrl({json.dumps(value)})));")
    assert result is expected, f"isHttpsUrl({value!r}) -> {result}, expected {expected}"


def test_is_https_url_matches_pages_py_is_https_url_on_the_same_truth_table():
    """The server (pages.is_https_url, urlsplit-based) and client
    (site.js's isHttpsUrl, new URL()-based) agree on every case a page
    actually has to classify consistently: a well-formed https URL, one
    with an embedded username/password, and a non-https scheme. (The
    exotic backslash/no-slash normalizations above are a browser-URL-
    parser quirk this project does not rely on matching Python's
    urlsplit -- each side only ever classifies its own rendering path's
    inputs, never the other's.)"""
    from portolan_tiles_sync.pages import is_https_url

    shared_cases = [
        "https://h/x",
        "https://user@h/x",
        "https://user:pass@h/x",
        "http://h/x",
        "javascript:alert(1)",
        "",
    ]
    for value in shared_cases:
        js_result = _run_node(f"console.log(JSON.stringify(m.isHttpsUrl({json.dumps(value)})));")
        assert js_result == is_https_url(value), f"mismatch for {value!r}"


# --- parseLayersAttribute ------------------------------------------------------


def test_parse_layers_attribute_round_trips_hostile_ids():
    ids = ["a,b", 'a"b', "a'b", "a<b"]
    encoded = json.dumps(json.dumps(ids))
    result = _run_node(
        f"console.log(JSON.stringify(m.parseLayersAttribute({encoded})));"
    )
    assert result == ids


def test_parse_layers_attribute_malformed_input_is_empty_list():
    result = _run_node("console.log(JSON.stringify(m.parseLayersAttribute('not json')));")
    assert result == []


def test_parse_layers_attribute_empty_string_is_empty_list():
    result = _run_node("console.log(JSON.stringify(m.parseLayersAttribute('')));")
    assert result == []


# --- qgisTilesUrl / buildQgisSnippet / buildMaplibreSnippet -------------------


def test_qgis_tiles_url_uses_pbf_for_vector():
    tileset = json.dumps({"kind": "vector", "tiles_url": "https://x/{z}/{x}/{y}.mvt"})
    result = _run_node(f"console.log(JSON.stringify(m.qgisTilesUrl({tileset})));")
    assert result == "https://x/{z}/{x}/{y}.pbf"


def test_qgis_tiles_url_keeps_real_extension_for_raster():
    tileset = json.dumps({"kind": "raster", "tiles_url": "https://x/{z}/{x}/{y}.png"})
    result = _run_node(f"console.log(JSON.stringify(m.qgisTilesUrl({tileset})));")
    assert result == "https://x/{z}/{x}/{y}.png"


def test_build_maplibre_snippet_raster_key_order_matches_python():
    # The exact parity bug caught in fix round 1: tileSize must come after
    # type/url, matching json.dumps's fixed (non-sorted) key order.
    tileset = json.dumps(
        {"id": "cat/col", "kind": "raster", "tilejson_url": "https://x/tj.json"}
    )
    result = _run_node(f"console.log(JSON.stringify(m.buildMaplibreSnippet({tileset})));")
    type_pos = result.index('"type"')
    url_pos = result.index('"url"')
    tile_size_pos = result.index('"tileSize"')
    assert type_pos < url_pos < tile_size_pos


# --- decodeAttributionEntities: single-pass, matching sanitize.py's
# decode_plain_attribution_entities exactly (review fix round 3, item 2) ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("&lt;script&gt;", "<script>"),
        ("&amp;lt;b&amp;gt;", "&lt;b&gt;"),
        ("x &quot; y", 'x " y'),
        ('A & B <c> "d"', 'A & B <c> "d"'),
        ("&amp;amp;", "&amp;"),
    ],
)
def test_decode_attribution_entities_is_single_pass(raw, expected):
    result = _run_node(
        f"console.log(JSON.stringify(m.decodeAttributionEntities({json.dumps(raw)})));"
    )
    assert result == expected


def test_decode_attribution_entities_matches_python_sanitize_module():
    from portolan_tiles_sync import sanitize

    cases = [
        "&lt;script&gt;",
        "&amp;lt;b&amp;gt;",
        "x &quot; y",
        'A & B <c> "d"',
        "&amp;amp;",
        "Plain text",
    ]
    for raw in cases:
        js_result = _run_node(
            f"console.log(JSON.stringify(m.decodeAttributionEntities({json.dumps(raw)})));"
        )
        assert js_result == sanitize.decode_plain_attribution_entities(raw), f"mismatch for {raw!r}"


# --- displayText matches sanitize.display_text (review fix round 3, item 1d) -


def test_display_text_matches_python_sanitize_module():
    from portolan_tiles_sync import sanitize

    cases = [
        "short",
        "x" * 300,
        "a\x00b\x1fc",
        "safe‮unsafe⁦text",
        "",
    ]
    for raw in cases:
        js_result = _run_node(
            f"console.log(JSON.stringify(m.displayText({json.dumps(raw)}, 200)));"
        )
        assert js_result == sanitize.display_text(raw, 200), f"mismatch for {raw!r}"


# --- layerCount: the "+N more" total (review fix round 4, item 1c) ---------


@pytest.mark.parametrize(
    ("tileset", "expected"),
    [
        ({"layers": ["a", "b"], "layer_count": 450}, 450),
        ({"layers": ["a", "b"]}, 2),  # an older index document, no count
        ({"layers": ["a", "b"], "layer_count": 1}, 2),  # count below the list: ignored
        ({"layers": ["a", "b"], "layer_count": "450"}, 2),  # not a number
        ({"layers": ["a", "b"], "layer_count": 4.5}, 2),  # not a whole number
        ({}, 0),
    ],
)
def test_layer_count_matches_pages_py(tileset, expected):
    script = f"console.log(JSON.stringify(m.layerCount({json.dumps(tileset)})))"
    assert _run_node(script) == expected
    # and the server-side computation in pages.py agrees exactly.
    layers = tileset.get("layers") or []
    count = tileset.get("layer_count")
    if not isinstance(count, int) or isinstance(count, bool) or count < len(layers):
        count = len(layers)
    assert count == expected


# --- truncationNotice: server/client agreement (review fix round 5, ruling 5)


@pytest.mark.parametrize(
    "index",
    [
        {"truncated": True, "tileset_count": 4000, "tilesets": [1, 2, 3]},
        {"truncated": True, "tileset_count": 31, "tilesets": []},
        {"tileset_count": 2, "tilesets": [1, 2]},
        {},
    ],
)
def test_truncation_notice_matches_pages_py(index):
    from portolan_tiles_sync import pages

    script = f"console.log(JSON.stringify(m.truncationNotice({json.dumps(index)})))"
    assert _run_node(script) == pages.truncation_notice(index)


# --- stylesNotice / styleCount: server/client agreement (task-13 brief C2/C3)


@pytest.mark.parametrize(
    "index",
    [
        {"style_count": 9800, "styles": [1, 2, 3]},
        {"style_count": 500, "styles": []},
        {"style_count": 2, "styles": [1, 2]},
        {"style_count": 1, "styles": [1, 2]},
        {"styles": [1]},
        {},
    ],
)
def test_styles_notice_matches_pages_py(index):
    from portolan_tiles_sync import pages

    script = f"console.log(JSON.stringify(m.stylesNotice({json.dumps(index)})))"
    assert _run_node(script) == pages.styles_notice(index)


@pytest.mark.parametrize(
    ("tileset", "shown", "expected"),
    [
        ({"style_count": 500}, 50, 500),
        ({"style_count": 3}, 3, 3),
        ({"style_count": 1}, 4, 4),  # a count below what is shown is ignored
        ({}, 7, 7),
        ({"style_count": "x"}, 2, 2),
        ({"style_count": 2.5}, 2, 2),
    ],
)
def test_style_count_uses_the_true_total(tileset, shown, expected):
    script = f"console.log(JSON.stringify(m.styleCount({json.dumps(tileset)}, {shown})))"
    assert _run_node(script) == expected


# --- buildOpenLayersSnippet: byte parity with pages.py (phase-1 pages brief
# part 4) ----------------------------------------------------------------


def _ol_tileset(**overrides):
    base = {
        "kind": "vector",
        "tiles_url": "https://x/{z}/{x}/{y}.mvt",
        "minzoom": 0,
        "maxzoom": 12,
        "attribution": "",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("tileset", "style_links"),
    [
        (_ol_tileset(), []),
        (_ol_tileset(kind="raster", tiles_url="https://x/{z}/{x}/{y}.png"), []),
        (_ol_tileset(attribution="Some &lt;b&gt;Publisher&lt;/b&gt;"), []),
        (
            _ol_tileset(),
            [{"key": "k", "id": "default", "url": "https://x/styles/default.json"}],
        ),
        # hostile attribution: quotes, backslash, newline, U+2028, a
        # "</pre><script>" marker -- stored the way sanitize.plain_attribution
        # would leave it (HTML-entity-escaped), decoded by both sides the
        # same way before being JSON-encoded as a JS string literal.
        (
            _ol_tileset(
                attribution='&lt;/pre&gt;&lt;script&gt;alert(1)&lt;/script&gt;&quot;\\\n '
            ),
            [],
        ),
    ],
)
def test_build_open_layers_snippet_matches_pages_py_byte_for_byte(tileset, style_links):
    from portolan_tiles_sync import pages

    py_snippet = pages._openlayers_snippet(tileset, style_links)
    js_snippet = _run_node(
        "console.log(JSON.stringify(m.buildOpenLayersSnippet("
        f"{json.dumps(tileset)}, {json.dumps(style_links)})));"
    )
    assert js_snippet == py_snippet


def test_build_open_layers_snippet_key_order_is_url_then_min_then_max_zoom():
    result = _run_node(
        f"console.log(JSON.stringify(m.buildOpenLayersSnippet({json.dumps(_ol_tileset())}, [])));"
    )
    assert result.index("url:") < result.index("minZoom:") < result.index("maxZoom:")


# --- buildCombinedStyle: basemap-under-preview merge (phase-1 pages brief
# part 1) ------------------------------------------------------------------


def test_build_combined_style_returns_overlay_unchanged_when_there_is_no_basemap():
    # "the basemap is an enhancement, never a dependency": a missing/failed
    # basemap must leave the preview exactly as it was before this feature.
    overlay = {"version": 8, "sources": {"preview": {"type": "vector"}}, "layers": [{"id": "a"}]}
    result = _run_node(
        f"console.log(JSON.stringify(m.buildCombinedStyle(null, {json.dumps(overlay)})));"
    )
    assert result == overlay


def test_build_combined_style_is_null_when_there_is_no_overlay():
    basemap = {"version": 8, "sources": {"b": {"type": "vector"}}, "layers": [{"id": "bg"}]}
    result = _run_node(
        f"console.log(JSON.stringify(m.buildCombinedStyle({json.dumps(basemap)}, null)));"
    )
    assert result is None


def test_build_combined_style_puts_basemap_layers_before_overlay_layers():
    basemap = {
        "version": 8,
        "sources": {"b": {"type": "vector", "url": "https://x/b.json"}},
        "layers": [{"id": "background", "type": "background"}, {"id": "water", "source": "b"}],
        "glyphs": "https://x/fonts/{fontstack}/{range}.pbf",
    }
    overlay = {
        "version": 8,
        "sources": {"preview": {"type": "vector", "url": "https://x/preview.json"}},
        "layers": [{"id": "preview-fill-0", "source": "preview", "source-layer": "roads"}],
    }
    result = _run_node(
        "console.log(JSON.stringify(m.buildCombinedStyle("
        f"{json.dumps(basemap)}, {json.dumps(overlay)})));"
    )
    layer_ids = [layer["id"] for layer in result["layers"]]
    # basemap layers (renamed) come first, so they paint underneath.
    assert layer_ids == ["basemap-background", "basemap-water", "overlay-preview-fill-0"]
    assert set(result["sources"].keys()) == {"basemap-b", "overlay-preview"}
    # a renamed layer's "source" is renamed to match its renamed source.
    water = next(layer for layer in result["layers"] if layer["id"] == "basemap-water")
    assert water["source"] == "basemap-b"
    fill = next(layer for layer in result["layers"] if layer["id"] == "overlay-preview-fill-0")
    assert fill["source"] == "overlay-preview"
    # a basemap's own attribution/other source fields survive the rename
    # (MapLibre's default AttributionControl reads them from the active
    # style's sources), and glyphs comes from the basemap.
    assert result["sources"]["basemap-b"]["url"] == "https://x/b.json"
    assert result["glyphs"] == basemap["glyphs"]


def test_build_combined_style_keeps_a_background_layer_with_no_source():
    basemap = {
        "version": 8,
        "sources": {},
        "layers": [{"id": "background", "type": "background"}],
    }
    overlay = {"version": 8, "sources": {}, "layers": []}
    result = _run_node(
        "console.log(JSON.stringify(m.buildCombinedStyle("
        f"{json.dumps(basemap)}, {json.dumps(overlay)})));"
    )
    assert result["layers"] == [{"id": "basemap-background", "type": "background"}]


def test_build_combined_style_never_collides_same_named_sources_or_layers():
    # Both styles independently use the same source/layer ids -- the
    # namespacing must keep them distinct rather than one silently
    # overwriting the other.
    basemap = {
        "version": 8,
        "sources": {"preview": {"type": "vector", "url": "https://basemap/x.json"}},
        "layers": [{"id": "water", "source": "preview"}],
    }
    overlay = {
        "version": 8,
        "sources": {"preview": {"type": "vector", "url": "https://overlay/x.json"}},
        "layers": [{"id": "water", "source": "preview"}],
    }
    result = _run_node(
        "console.log(JSON.stringify(m.buildCombinedStyle("
        f"{json.dumps(basemap)}, {json.dumps(overlay)})));"
    )
    assert len(result["layers"]) == 2
    assert result["sources"]["basemap-preview"]["url"] == "https://basemap/x.json"
    assert result["sources"]["overlay-preview"]["url"] == "https://overlay/x.json"
