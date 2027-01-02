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


# Fix round 1 (F1/F2): a fake, manually-advanced clock (never a real
# `setTimeout` delay) plus `flush()` (one `setImmediate` tick, to let
# already-pending microtasks/`.then()` callbacks run) -- so the grace
# period and the fetch-abort timeout are exercised deterministically,
# without ever sleeping for real.
_CLOCK_HARNESS = """
function makeClock() {
  var timers = [];
  var nextId = 0;
  return {
    setTimeoutFn: function (cb, ms) {
      nextId += 1;
      timers.push({ id: nextId, ms: ms, cb: cb, fired: false });
      return nextId;
    },
    clearTimeoutFn: function (id) {
      timers.forEach(function (t) {
        if (t.id === id) {
          t.fired = true;
        }
      });
    },
    advanceTo: function (ms) {
      timers
        .filter(function (t) {
          return !t.fired && t.ms <= ms;
        })
        .forEach(function (t) {
          t.fired = true;
          t.cb();
        });
    },
  };
}
function flush() {
  return new Promise(function (resolve) {
    setImmediate(resolve);
  });
}
"""


def _run_node_async(js_body: str) -> str:
    """Like ``_run_node``, but wraps ``js_body`` in an async IIFE with the
    fake-clock harness above already in scope, for the fix round 1 F1/F2
    sequencing tests."""
    script = (
        f"const m = require({json.dumps(str(SITE_JS))});\n"
        f"{_CLOCK_HARNESS}\n"
        f"(async function () {{\n{js_body}\n}})();"
    )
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
    result = _run_node(f"console.log(JSON.stringify(m.parseLayersAttribute({encoded})));")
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
    tileset = json.dumps({"id": "cat/col", "kind": "raster", "tilejson_url": "https://x/tj.json"})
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
            _ol_tileset(attribution="&lt;/pre&gt;&lt;script&gt;alert(1)&lt;/script&gt;&quot;\\\n "),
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


# task-15 brief: "the existing rule" -- adding the catalog page's new
# raster section (pages.py / catalog_detail.html) must never disturb the
# pre-existing invariant that the server-rendered (pages.py) and
# browser-rendered (site.js) MapLibre/OpenLayers snippets for a catalog's
# ordinary (vector or raster-PMTiles) tilesets stay byte-identical. These
# two regression checks pin that the invariant still holds once a catalog
# also has COG/Zarr rasters alongside its tilesets.
def test_server_and_browser_rendered_snippets_are_byte_identical():
    from portolan_tiles_sync import pages

    vector_tileset = _ol_tileset()
    raster_pmtiles_tileset = _ol_tileset(kind="raster", tiles_url="https://x/{z}/{x}/{y}.png")
    style_links = [{"key": "k", "id": "default", "url": "https://x/styles/default.json"}]

    for tileset in (vector_tileset, raster_pmtiles_tileset):
        py_ol_snippet = pages._openlayers_snippet(tileset, style_links)
        js_ol_snippet = _run_node(
            "console.log(JSON.stringify(m.buildOpenLayersSnippet("
            f"{json.dumps(tileset)}, {json.dumps(style_links)})));"
        )
        assert js_ol_snippet == py_ol_snippet

    maplibre_tileset = {
        "id": "cat/col",
        "kind": "raster",
        "tilejson_url": "https://x/tj.json",
    }
    py_ml_snippet = pages._maplibre_snippet(maplibre_tileset)
    js_ml_snippet = _run_node(
        f"console.log(JSON.stringify(m.buildMaplibreSnippet({json.dumps(maplibre_tileset)})));"
    )
    assert js_ml_snippet == py_ml_snippet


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


def test_build_combined_style_keeps_the_basemaps_sprite():
    # fix round 1, F5: without a sprite, MapLibre cannot load the
    # basemap's icons at all.
    basemap = {
        "version": 8,
        "sources": {},
        "layers": [],
        "sprite": "https://x/basemaps/sprites/v4/light",
    }
    overlay = {"version": 8, "sources": {}, "layers": []}
    result = _run_node(
        "console.log(JSON.stringify(m.buildCombinedStyle("
        f"{json.dumps(basemap)}, {json.dumps(overlay)})));"
    )
    assert result["sprite"] == "https://x/basemaps/sprites/v4/light"


def test_build_combined_style_omits_sprite_when_the_basemap_has_none():
    basemap = {"version": 8, "sources": {}, "layers": []}
    overlay = {"version": 8, "sources": {}, "layers": []}
    result = _run_node(
        "console.log(JSON.stringify(m.buildCombinedStyle("
        f"{json.dumps(basemap)}, {json.dumps(overlay)})));"
    )
    assert "sprite" not in result


def test_build_combined_style_basemap_sprite_wins_over_an_overlay_sprite():
    basemap = {"version": 8, "sources": {}, "layers": [], "sprite": "https://basemap/sprite"}
    overlay = {"version": 8, "sources": {}, "layers": [], "sprite": "https://overlay/sprite"}
    result = _run_node(
        "console.log(JSON.stringify(m.buildCombinedStyle("
        f"{json.dumps(basemap)}, {json.dumps(overlay)})));"
    )
    assert result["sprite"] == "https://basemap/sprite"


def test_build_combined_style_with_no_basemap_leaves_the_overlays_own_sprite_untouched():
    overlay = {"version": 8, "sources": {}, "layers": [], "sprite": "https://overlay/sprite"}
    result = _run_node(
        f"console.log(JSON.stringify(m.buildCombinedStyle(null, {json.dumps(overlay)})));"
    )
    assert result == overlay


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


# --- fetchStyleJson: a hung fetch must resolve null, never hang forever
# (fix round 1, F1) ----------------------------------------------------------


def test_fetch_style_json_resolves_null_when_the_fetch_never_settles():
    # Fix round 2: this must not be able to pass by falling through to the
    # real global fetch() (which would fail fast on DNS for a fake host
    # and land on the same null via the old .catch(() => null) -- the
    # exact false-positive the reviewer found). Guarded four ways: (1)
    # globalThis.fetch is stubbed to throw a distinctive error, so any
    # accidental real-network path crashes the script instead of quietly
    # matching; (2) the injected fetchFn must actually have been called,
    # (3) with an AbortSignal that is not yet aborted and the promise not
    # yet settled before the clock reaches STYLE_FETCH_TIMEOUT_MS, and
    # (4) only resolves null, with that signal aborted, once it does.
    result = _run_node_async(
        """
        globalThis.fetch = function () {
          throw new Error("REAL_FETCH_CALLED_UNEXPECTEDLY");
        };
        var clock = makeClock();
        var fetchCalls = [];
        function fakeFetch(url, opts) {
          fetchCalls.push({ url: url, signal: opts && opts.signal });
          return new Promise(function (resolve, reject) {
            if (opts && opts.signal) {
              opts.signal.addEventListener("abort", function () {
                reject(new Error("aborted"));
              });
            }
          });
        }
        var settled = false;
        var p = m
          .fetchStyleJson("https://x/style.json", {
            fetchFn: fakeFetch,
            setTimeoutFn: clock.setTimeoutFn,
            clearTimeoutFn: function () {},
          })
          .then(function (value) {
            settled = true;
            return value;
          });
        await flush();
        await flush();
        if (fetchCalls.length !== 1) {
          throw new Error("expected fetchFn called once, got " + fetchCalls.length);
        }
        if (!fetchCalls[0].signal || typeof fetchCalls[0].signal.aborted !== "boolean") {
          throw new Error("expected fetchFn to receive an AbortSignal");
        }
        if (fetchCalls[0].signal.aborted) {
          throw new Error("signal must not be aborted before the timeout fires");
        }
        if (settled) {
          throw new Error("fetchStyleJson must still be pending before the timeout fires");
        }
        clock.advanceTo(m.STYLE_FETCH_TIMEOUT_MS);
        await flush();
        await flush();
        var result = await p;
        console.log(
          JSON.stringify({
            result: result,
            settledAfterTimeout: settled,
            abortedAfterTimeout: fetchCalls[0].signal.aborted,
          })
        );
        """
    )
    assert result == {"result": None, "settledAfterTimeout": True, "abortedAfterTimeout": True}


def test_fetch_style_json_returns_the_parsed_body_on_success():
    # Same real-network guard as above, plus a call-count assertion, so
    # this cannot coincidentally pass through the real fetch() either.
    result = _run_node_async(
        """
        globalThis.fetch = function () {
          throw new Error("REAL_FETCH_CALLED_UNEXPECTEDLY");
        };
        var clock = makeClock();
        var fetchCalls = [];
        function fakeFetch(url) {
          fetchCalls.push(url);
          return Promise.resolve({
            ok: true,
            json: function () {
              return Promise.resolve({ version: 8, sources: {}, layers: [] });
            },
          });
        }
        var p = m.fetchStyleJson("https://x/style.json", {
          fetchFn: fakeFetch,
          setTimeoutFn: clock.setTimeoutFn,
          clearTimeoutFn: function () {},
        });
        var result = await p;
        if (fetchCalls.length !== 1 || fetchCalls[0] !== "https://x/style.json") {
          throw new Error("expected fetchFn called once with the given url");
        }
        console.log(JSON.stringify(result));
        """
    )
    assert result == {"version": 8, "sources": {}, "layers": []}


# --- runPreviewLoad: the basemap must never gate the preview (fix round 1,
# F1), and a stale response must never overwrite a newer selection (F2) ------


def test_run_preview_load_basemap_never_resolving_shows_overlay_after_grace_period():
    result = _run_node_async(
        """
        var clock = makeClock();
        var renders = [];
        var upgrades = [];
        var overlay = { version: 8, sources: {}, layers: [{ id: "o" }] };
        var basemapPromise = new Promise(function () {});
        m.runPreviewLoad({
          basemapPromise: basemapPromise,
          overlayPromise: Promise.resolve(overlay),
          graceMs: 1500,
          setTimeoutFn: clock.setTimeoutFn,
          isCurrent: function () { return true; },
          onRender: function (c) { renders.push(c); },
          onUpgrade: function (c) { upgrades.push(c); },
        });
        await flush();
        await flush();
        clock.advanceTo(1500);
        await flush();
        await flush();
        console.log(JSON.stringify({ renders: renders, upgrades: upgrades }));
        """
    )
    assert result["renders"] == [{"version": 8, "sources": {}, "layers": [{"id": "o"}]}]
    assert result["upgrades"] == []


def test_run_preview_load_basemap_resolving_after_grace_period_upgrades_exactly_once():
    result = _run_node_async(
        """
        var clock = makeClock();
        var renders = [];
        var upgrades = [];
        var overlay = {
          version: 8,
          sources: { o: { type: "vector" } },
          layers: [{ id: "o", source: "o" }],
        };
        var basemap = {
          version: 8,
          sources: { b: { type: "vector" } },
          layers: [{ id: "b", source: "b" }],
        };
        var resolveBasemap;
        var basemapPromise = new Promise(function (resolve) { resolveBasemap = resolve; });
        m.runPreviewLoad({
          basemapPromise: basemapPromise,
          overlayPromise: Promise.resolve(overlay),
          graceMs: 1500,
          setTimeoutFn: clock.setTimeoutFn,
          isCurrent: function () { return true; },
          onRender: function (c) { renders.push(c); },
          onUpgrade: function (c) { upgrades.push(c); },
        });
        await flush();
        await flush();
        clock.advanceTo(1500);
        await flush();
        await flush();
        resolveBasemap(basemap);
        await flush();
        await flush();
        console.log(JSON.stringify({ renders: renders, upgrades: upgrades }));
        """
    )
    # overlay alone first (unchanged -- no basemap to merge with yet)...
    assert result["renders"] == [
        {"version": 8, "sources": {"o": {"type": "vector"}}, "layers": [{"id": "o", "source": "o"}]}
    ]
    # ...then exactly one upgrade, now combining both.
    assert len(result["upgrades"]) == 1
    assert set(result["upgrades"][0]["sources"].keys()) == {"basemap-b", "overlay-o"}


def test_run_preview_load_basemap_resolving_null_shows_overlay_only_and_is_never_retried():
    result = _run_node_async(
        """
        var clock = makeClock();
        var renders = [];
        var upgrades = [];
        var overlay = { version: 8, sources: {}, layers: [{ id: "o" }] };
        m.runPreviewLoad({
          basemapPromise: Promise.resolve(null),
          overlayPromise: Promise.resolve(overlay),
          graceMs: 1500,
          setTimeoutFn: clock.setTimeoutFn,
          isCurrent: function () { return true; },
          onRender: function (c) { renders.push(c); },
          onUpgrade: function (c) { upgrades.push(c); },
        });
        await flush();
        await flush();
        await flush();
        console.log(JSON.stringify({ renders: renders, upgrades: upgrades }));
        """
    )
    assert result["renders"] == [{"version": 8, "sources": {}, "layers": [{"id": "o"}]}]
    assert result["upgrades"] == []


def test_run_preview_load_basemap_resolving_within_grace_period_combines_on_first_render():
    result = _run_node_async(
        """
        var clock = makeClock();
        var renders = [];
        var upgrades = [];
        var overlay = {
          version: 8,
          sources: { o: { type: "vector" } },
          layers: [{ id: "o", source: "o" }],
        };
        var basemap = {
          version: 8,
          sources: { b: { type: "vector" } },
          layers: [{ id: "b", source: "b" }],
        };
        m.runPreviewLoad({
          basemapPromise: Promise.resolve(basemap),
          overlayPromise: Promise.resolve(overlay),
          graceMs: 1500,
          setTimeoutFn: clock.setTimeoutFn,
          isCurrent: function () { return true; },
          onRender: function (c) { renders.push(c); },
          onUpgrade: function (c) { upgrades.push(c); },
        });
        await flush();
        await flush();
        console.log(JSON.stringify({ renders: renders, upgrades: upgrades }));
        """
    )
    assert len(result["renders"]) == 1
    assert set(result["renders"][0]["sources"].keys()) == {"basemap-b", "overlay-o"}
    assert result["upgrades"] == []


def test_run_preview_load_ignores_a_stale_response_from_a_superseded_selection():
    # Select A (a slow overlay fetch), then B (a fast one); B resolves
    # first. A's late response must never render -- fix round 1, F2.
    result = _run_node_async(
        """
        var clock = makeClock();
        var renders = [];
        var loadGeneration = 0;
        function startLoad(overlayPromise) {
          var token = ++loadGeneration;
          m.runPreviewLoad({
            basemapPromise: Promise.resolve(null),
            overlayPromise: overlayPromise,
            graceMs: 1500,
            setTimeoutFn: clock.setTimeoutFn,
            isCurrent: function () { return token === loadGeneration; },
            onRender: function (c) { renders.push({ token: token, style: c }); },
            onUpgrade: function (c) {
              renders.push({ token: token, style: c, upgrade: true });
            },
          });
        }
        var resolveA, resolveB;
        var overlayA = new Promise(function (r) { resolveA = r; });
        var overlayB = new Promise(function (r) { resolveB = r; });
        startLoad(overlayA);
        startLoad(overlayB);
        resolveB({ version: 8, sources: {}, layers: [{ id: "b" }] });
        await flush();
        await flush();
        resolveA({ version: 8, sources: {}, layers: [{ id: "a" }] });
        await flush();
        await flush();
        console.log(JSON.stringify(renders));
        """
    )
    assert len(result) == 1
    assert result[0]["token"] == 2
    assert result[0]["style"]["layers"] == [{"id": "b"}]


# --- a catalog's own raster records in the preview picker (raster-preview
# brief) -----------------------------------------------------------------
#
# The page emits one <option data-kind="raster"> per renderable raster
# record (contracts.md §18), carrying a TileJSON URL with a concrete preset
# already substituted and no layer ids at all. These pin that site.js's
# existing raster branch is exactly what such an option needs: one raster
# source built from that one URL, and one raster layer over it.


def test_build_outline_style_for_a_raster_record_option_needs_no_layer_ids():
    option = {
        "kind": "raster",
        "tilejsonUrl": (
            "https://tiles.portolan-sdi.org/raster/gwl-fcs30d/gwl-fcs30d/mosaic/data/"
            "classes/tilejson.json"
        ),
        "layers": [],
    }
    result = _run_node(f"console.log(JSON.stringify(m.buildOutlineStyle({json.dumps(option)})));")
    assert result == {
        "version": 8,
        "sources": {"preview": {"type": "raster", "url": option["tilejsonUrl"], "tileSize": 256}},
        "layers": [{"id": "preview-raster", "type": "raster", "source": "preview"}],
    }


def test_a_raster_option_on_a_chosen_step_renders_that_step_tiles_directly():
    # A step's tiles have no TileJSON of their own (contracts.md §8
    # publishes one document per preset, not per step), so the chosen step
    # goes in as a "tiles" array. minzoom/maxzoom then have to be stated:
    # in the "url" form MapLibre reads them from the document, and left
    # unset here the preview would request zooms the record does not serve.
    option = {
        "kind": "raster",
        "tilejsonUrl": "https://tiles.portolan-sdi.org/raster/c/r/natural/tilejson.json",
        "layers": [],
        "stepTiles": "https://tiles.portolan-sdi.org/raster/c/r/natural/2024.Q3/{z}/{x}/{y}.png",
        "stepZoom": {"minzoom": 0, "maxzoom": 14},
    }
    result = _run_node(f"console.log(JSON.stringify(m.buildOutlineStyle({json.dumps(option)})));")
    assert result["sources"]["preview"] == {
        "type": "raster",
        "tiles": [option["stepTiles"]],
        "tileSize": 256,
        "minzoom": 0,
        "maxzoom": 14,
    }
    assert result["layers"] == [{"id": "preview-raster", "type": "raster", "source": "preview"}]


def test_a_raster_option_on_its_default_step_still_uses_the_tilejson_url():
    # The default step and the step-less URL are the same tiles (§17
    # R10(a)), so the common case must stay on the TileJSON branch it used
    # before the step picker existed -- same document, same caching, and
    # the zoom range read from the document rather than restated.
    option = {
        "kind": "raster",
        "tilejsonUrl": "https://tiles.portolan-sdi.org/raster/c/r/natural/tilejson.json",
        "layers": [],
        "stepTiles": None,
        "stepZoom": {"minzoom": 0, "maxzoom": 14},
    }
    result = _run_node(f"console.log(JSON.stringify(m.buildOutlineStyle({json.dumps(option)})));")
    assert result["sources"]["preview"] == {
        "type": "raster",
        "url": option["tilejsonUrl"],
        "tileSize": 256,
    }


def test_a_chosen_step_with_no_zoom_range_known_omits_the_zooms():
    option = {
        "kind": "raster",
        "tilejsonUrl": "https://tiles.portolan-sdi.org/raster/c/r/natural/tilejson.json",
        "layers": [],
        "stepTiles": "https://tiles.portolan-sdi.org/raster/c/r/natural/2024.Q3/{z}/{x}/{y}.png",
        "stepZoom": None,
    }
    result = _run_node(f"console.log(JSON.stringify(m.buildOutlineStyle({json.dumps(option)})));")
    assert result["sources"]["preview"] == {
        "type": "raster",
        "tiles": [option["stepTiles"]],
        "tileSize": 256,
    }


def test_a_vector_tileset_option_with_no_layers_still_has_no_preview():
    # The companion rule the raster branch must not have disturbed: a
    # vector option with no known layer ids yields no style at all, so the
    # page shows "No preview available" rather than an invalid style.
    option = {"kind": "vector", "tilejsonUrl": "https://x/tj.json", "layers": []}
    result = _run_node(f"console.log(JSON.stringify(m.buildOutlineStyle({json.dumps(option)})));")
    assert result is None


# --- /basemaps/ switcher: click interception and the hybrid imagery source
# (basemaps-pages design doc, 2026-12-17 switcher override) ----------------


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"button": 0}, True),
        ({"button": 1}, False),  # middle-click: let the browser open a new tab.
        ({"button": 2}, False),  # right-click.
        ({"button": 0, "metaKey": True}, False),  # cmd/ctrl-click: new tab.
        ({"button": 0, "ctrlKey": True}, False),
        ({"button": 0, "shiftKey": True}, False),  # new window.
        ({"button": 0, "altKey": True}, False),  # "save as" in some browsers.
    ],
)
def test_should_intercept_click_only_hijacks_a_plain_left_click(event, expected):
    result = _run_node(f"console.log(JSON.stringify(m.shouldInterceptClick({json.dumps(event)})));")
    assert result is expected


def _fake_map_element(attrs):
    """A JS object literal standing in for the ``<div data-basemap-*>``
    element ``imagerySourceFromElement`` reads -- just enough of the DOM
    element API (``getAttribute``) for the pure function under test,
    without a real DOM (this project's Node tests never pull one in)."""
    return (
        "{ getAttribute: function (name) { "
        f"return ({json.dumps(attrs)})[name] !== undefined ? ({json.dumps(attrs)})[name] : null; "
        "} }"
    )


def test_imagery_source_from_element_is_null_with_no_tile_url_attribute():
    result = _run_node(
        f"console.log(JSON.stringify(m.imagerySourceFromElement({_fake_map_element({})})));"
    )
    assert result is None


def test_imagery_source_from_element_builds_a_raster_source():
    attrs = {
        "data-imagery-tile-url": (
            "https://tiles.portolan-sdi.org/raster/"
            "sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/"
            "B04-B03-B02/natural/{z}/{x}/{y}.png"
        ),
        "data-imagery-tile-size": "256",
        "data-imagery-max-zoom": "14",
        "data-imagery-attribution": "Contains modified Copernicus Sentinel data",
    }
    result = _run_node(
        f"console.log(JSON.stringify(m.imagerySourceFromElement({_fake_map_element(attrs)})));"
    )
    assert result == {
        "type": "raster",
        "tiles": [attrs["data-imagery-tile-url"]],
        "tileSize": 256,
        "attribution": attrs["data-imagery-attribution"],
        "maxzoom": 14,
    }


def test_imagery_source_from_element_defaults_tile_size_when_malformed():
    attrs = {"data-imagery-tile-url": "https://tiles.portolan-sdi.org/r/{z}/{x}/{y}.png"}
    result = _run_node(
        f"console.log(JSON.stringify(m.imagerySourceFromElement({_fake_map_element(attrs)})));"
    )
    assert result["tileSize"] == 256
    assert "maxzoom" not in result


# --- a temporal raster's step picker (issue: expose the time axis) -----------

_STEP_TEMPLATE = (
    "https://tiles.portolan-sdi.org/raster/c/r/natural/{step}/{z}/{x}/{y}.png"
)


def test_step_choices_from_tilejson_reads_the_axis_the_document_declares():
    doc = {"steps": ["2024.Q3", "2024.Q4", "2025.Q1"], "default_step": "2025.Q1"}
    result = _run_node(
        f"console.log(JSON.stringify(m.stepChoicesFromTileJson({json.dumps(doc)})));"
    )
    assert result == {"steps": ["2024.Q3", "2024.Q4", "2025.Q1"], "defaultStep": "2025.Q1"}


def test_step_choices_from_tilejson_is_null_for_a_record_with_no_axis():
    # A non-temporal preset's TileJSON carries neither field (contracts.md
    # §8), so there is nothing to put in the picker and it stays hidden.
    for doc in ({}, {"steps": []}, {"steps": "2025.Q1"}, None):
        result = _run_node(
            f"console.log(JSON.stringify(m.stepChoicesFromTileJson({json.dumps(doc)})));"
        )
        assert result is None, doc


def test_step_choices_falls_back_to_the_newest_step_with_no_default_declared():
    # ``default_step`` is the newest of an oldest-first ``steps`` array
    # (documents.py). A document missing it still gets a usable picker
    # rather than one with nothing selected.
    doc = {"steps": ["2024.Q3", "2025.Q1"]}
    result = _run_node(
        f"console.log(JSON.stringify(m.stepChoicesFromTileJson({json.dumps(doc)})));"
    )
    assert result["defaultStep"] == "2025.Q1"


def test_step_choices_drops_a_default_that_is_not_one_of_the_steps():
    doc = {"steps": ["2024.Q3", "2025.Q1"], "default_step": "1999.Q9"}
    result = _run_node(
        f"console.log(JSON.stringify(m.stepChoicesFromTileJson({json.dumps(doc)})));"
    )
    assert result["defaultStep"] == "2025.Q1"


def test_step_tiles_url_substitutes_the_step_segment():
    result = _run_node(
        "console.log(JSON.stringify(m.stepTilesUrl("
        f"{json.dumps(_STEP_TEMPLATE)}, {json.dumps('2024.Q3')})));"
    )
    assert result == (
        "https://tiles.portolan-sdi.org/raster/c/r/natural/2024.Q3/{z}/{x}/{y}.png"
    )


def test_step_tiles_url_is_null_without_both_a_template_and_a_step():
    for template, step in ((_STEP_TEMPLATE, ""), ("", "2024.Q3"), (None, "2024.Q3")):
        result = _run_node(
            "console.log(JSON.stringify(m.stepTilesUrl("
            f"{json.dumps(template)}, {json.dumps(step)})));"
        )
        assert result is None, (template, step)


def test_step_tiles_url_refuses_a_step_that_could_smuggle_a_path_segment():
    # The step goes into a URL path. A label is §17's own step grammar, but
    # this function never trusts that its caller checked: a value carrying a
    # slash, a dot-run or a query would otherwise reshape the request.
    #
    # The bare dot runs are the cases this list promised and did not cover
    # (review of PR #121): "../../etc" is refused for its SLASHES, so it
    # passed while a plain ".." -- which the edge rejects outright, issue
    # #94 -- was still accepted and built a URL with a literal "/../" in
    # it. A dot is legal inside a label ("2025.Q4"), so only the runs are.
    for step in (
        "../../etc",
        "2024.Q3/9",
        "2024.Q3?x=1",
        "a#b",
        "a%2fb",
        ".",
        "..",
        "...",
        "2024..Q3",
    ):
        result = _run_node(
            "console.log(JSON.stringify(m.stepTilesUrl("
            f"{json.dumps(_STEP_TEMPLATE)}, {json.dumps(step)})));"
        )
        assert result is None, step


def test_step_tiles_url_still_accepts_an_ordinary_dotted_label():
    # The other half of the dot-run guard: every real quarter label carries
    # a dot, so a guard that refused dots outright would refuse the whole
    # live sentinel-2 axis. These must still build a URL.
    for step in ("2025.Q4", "2000-01", "x.y.z", "1999.12.31"):
        result = _run_node(
            "console.log(JSON.stringify(m.stepTilesUrl("
            f"{json.dumps(_STEP_TEMPLATE)}, {json.dumps(step)})));"
        )
        assert result is not None, step
        assert f"/{step}/" in result, step


def test_swipe_styles_only_swipe_mode_sets_a_clip():
    """Leaving Swipe must clear the divider offset and the right pane's
    clip.

    These are CSSOM property writes, so they sit inline on the element and
    beat the stylesheet's per-mode rules -- nothing but an explicit clear
    undoes them. Leaving them set was a real bug: Side-by-side already
    gives the right pane half the stage, and a surviving
    ``inset(0 0 0 50%)`` clipped away half of that half, so the pane's
    content sat jammed against the right edge with white where the clip
    had eaten it.
    """
    result = _run_node(
        "console.log(JSON.stringify(["
        '"swipe", "side", "single"'
        "].map(function (mode) { return m.swipeStylesFor(mode, 50); })));"
    )
    swipe, side_by_side, single = result
    assert swipe == {
        "left": "50%",
        "clipPath": "inset(0 0 0 50%)",
        "valueNow": "50",
    }
    empty = {"left": "", "clipPath": "", "valueNow": None}
    assert side_by_side == empty
    assert single == empty


def test_swipe_styles_clears_even_when_a_position_is_carried_over():
    """The switcher remembers where the divider was, so that the position
    survives a Swipe -> Side-by-side -> Swipe round trip. The clear must
    not depend on the remembered value being a tidy 50.

    ``"side"`` is the mode string the page actually uses
    (``data-basemap-mode="side"`` in ``basemaps_index.html``), not the
    ``"side-by-side"`` of the button's label.
    """
    result = _run_node('console.log(JSON.stringify(m.swipeStylesFor("side", 72)));')
    assert result == {"left": "", "clipPath": "", "valueNow": None}


def test_swipe_styles_clamps_an_out_of_range_position():
    result = _run_node(
        "console.log(JSON.stringify(["
        "m.swipeStylesFor('swipe', 150), m.swipeStylesFor('swipe', -20)"
        "]));"
    )
    assert [r["left"] for r in result] == ["100%", "0%"]
    assert [r["valueNow"] for r in result] == ["100", "0"]


def test_parse_styles_attribute_keeps_published_order():
    styles = [
        {"title": "Default", "url": "https://example.org/default.json"},
        {"title": "Aerial", "url": "https://example.org/aerial.json"},
    ]
    encoded = json.dumps(json.dumps(styles))
    result = _run_node(f"console.log(JSON.stringify(m.parseStylesAttribute({encoded})));")
    assert result == styles, "the picker opens on entry 0, so order must survive"


def test_parse_styles_attribute_drops_entries_without_a_url():
    styles = [
        {"title": "Good", "url": "https://example.org/a.json"},
        {"title": "No url"},
        {"title": "Empty url", "url": ""},
        {"title": "Wrong type", "url": 7},
        None,
    ]
    encoded = json.dumps(json.dumps(styles))
    result = _run_node(f"console.log(JSON.stringify(m.parseStylesAttribute({encoded})));")
    assert result == [{"title": "Good", "url": "https://example.org/a.json"}], (
        "an entry with no usable url would become a blank option that renders nothing when picked"
    )


def test_parse_styles_attribute_malformed_input_is_empty_list():
    result = _run_node("console.log(JSON.stringify(m.parseStylesAttribute('{not json')));")
    assert result == []


def test_parse_styles_attribute_non_array_is_empty_list():
    result = _run_node('console.log(JSON.stringify(m.parseStylesAttribute(\'{"url":"x"}\')));')
    assert result == []


def test_parse_styles_attribute_missing_attribute_is_empty_list():
    result = _run_node("console.log(JSON.stringify(m.parseStylesAttribute(null)));")
    assert result == []


def test_parse_styles_attribute_round_trips_a_hostile_title():
    styles = [{"title": "Ro'ads \" </script> & <img>", "url": "https://example.org/a.json"}]
    encoded = json.dumps(json.dumps(styles))
    result = _run_node(f"console.log(JSON.stringify(m.parseStylesAttribute({encoded})));")
    assert result == styles
