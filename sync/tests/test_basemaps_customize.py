"""Tests for ``/basemaps/customize/`` -- the guided basemap customizer.

Two halves, in one file because they check two ends of the same feature:

- Python: the page is written, always, with the right CSP, the full-viewport
  app shell and the right ``data-`` attributes; the committed token maps are
  copied into the build output under the single-segment
  ``assets/tokenmap-{name}.json`` names the edge can actually serve;
  ``customize`` is reserved against a style of that name; and
  ``pages.HOSTED_FONT_FAMILIES`` has not drifted from
  ``basemaps/check-fonts.mjs``'s ``KNOWN_FAMILIES``.
- Node: the OKLCH colour maths and the grouping in ``assets/site.js``,
  exercised against the REAL committed styles and token maps rather than
  fixtures, because the properties worth pinning (every token lands in
  exactly one group; ``background`` follows water in the dark style and land
  in the light ones; a family swap never touches a per-script font arm) are
  properties of those documents as much as of the code.

Conventions follow ``test_basemaps_pages.py`` (``_basemaps_full``-style
manifests, ``test_pages.py``'s ``_parse`` checker) and ``test_site_js.py``
(``node -e`` over the real script through its CommonJS export guard).
"""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from _manifest_fixtures import PUBLIC_BASE, build_full_and_gateway
from test_pages import _parse

from portolan_tiles_sync import cli, pages

REPO_ROOT = Path(__file__).resolve().parents[2]
SITE_JS = REPO_ROOT / "sync" / "src" / "portolan_tiles_sync" / "static" / "site.js"
TOKENMAPS_DIR = REPO_ROOT / "basemaps" / "tokenmaps"
STYLES_DIR = REPO_ROOT / "basemaps" / "styles"
CHECK_FONTS_MJS = REPO_ROOT / "basemaps" / "check-fonts.mjs"

#: Every portolan style that has both a committed style document and a
#: committed token map -- what the Node half is run against.
PORTOLAN_STYLES = [
    "portolan-positron",
    "portolan-light",
    "portolan-bright",
    "portolan-dark",
    "portolan-hybrid",
    "portolan-paper",
    "portolan-paper-hybrid",
]

# The published typeface per flavor. Nunito is the 2026-12-18 decision for
# every Portolan style. The paper flavors are a deliberate exception from
# 2026-12-23: they match the Portolan Browser interface, which is Inter.
PORTOLAN_STYLE_FONT_FAMILIES = {
    "portolan-paper": "Inter",
    "portolan-paper-hybrid": "Inter",
}


def _published_family(style_name: str) -> str:
    return PORTOLAN_STYLE_FONT_FAMILIES.get(style_name, "Nunito")


def _header() -> dict:
    return {
        "tile_type": "mvt",
        "tile_compression": "gzip",
        "minzoom": 0,
        "maxzoom": 15,
        "bounds": [-180, -85, 180, 85],
        "center": [0, 0, 2],
    }


def _basemaps_full(extra_styles: list[str] | None = None) -> dict:
    full, _gateway = build_full_and_gateway()
    full["basemaps"] = {
        "protomaps": {
            "build": "2026-11-20",
            "read_url": "https://example.org/protomaps.pmtiles",
            "version": "abc123abc123",
            "header": _header(),
            "attribution": "© OpenStreetMap contributors, Protomaps",
            "license": "ODbL",
            "styles": [*PORTOLAN_STYLES, *(extra_styles or [])],
        }
    }
    return full


def _page(tmp_path: Path) -> str:
    return (tmp_path / "basemaps" / "customize" / "index.html").read_text()


def _csp_of(text: str) -> str:
    match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', text)
    assert match, "no CSP meta on the page"
    return html.unescape(match.group(1))


# --- the page itself ---------------------------------------------------------


def test_customize_page_is_always_written(tmp_path):
    # Same rule as the landing and OpenLayers pages: written even by a build
    # that publishes no basemaps at all, so the link to it is never dead.
    full, _gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    assert "nothing to customize here" in _page(tmp_path)


def test_only_styles_with_a_committed_token_map_are_offered(tmp_path):
    # An upstream protomaps-* flavor is published as-is and has no token map,
    # so there is nowhere to write a colour or a font for it: offering it
    # would be offering eight controls that do nothing. It keeps its own
    # detail page and its place on /basemaps/.
    full = _basemaps_full(extra_styles=["protomaps-light", "protomaps-dark"])
    pages.write_pages(tmp_path, full)
    text = _page(tmp_path)
    for style_name in PORTOLAN_STYLES:
        assert f'data-style-name="{style_name}"' in text
    for style_name in ("protomaps-light", "protomaps-dark"):
        assert f'data-style-name="{style_name}"' not in text
        # ...but it is still a published style with a page of its own.
        assert (tmp_path / "basemaps" / style_name / "index.html").is_file()


def test_with_no_token_map_directory_every_style_is_still_offered(tmp_path, monkeypatch):
    # A build from a tree without basemaps/tokenmaps/ must not silently
    # produce an empty customizer: it lists every style, and site.js says per
    # style that the colour map could not be loaded.
    monkeypatch.setattr(pages, "DEFAULT_TOKENMAPS_DIR", tmp_path / "absent")
    full = _basemaps_full(extra_styles=["protomaps-light"])
    out = tmp_path / "out"
    pages.write_pages(out, full)
    text = (out / "basemaps" / "customize" / "index.html").read_text()
    assert 'data-style-name="protomaps-light"' in text


def test_customize_page_carries_imagery_config_for_hybrid_without_widening_csp(tmp_path):
    # portolan-hybrid is offered, so the customizer must be able to draw the
    # same imagery under it as /basemaps/ and the hybrid detail page do: the
    # map element carries the data-imagery-* attributes site.js's
    # imagerySourceFromElement reads. That imagery is this service's own
    # raster tiles, so unlike the EOX stopgap it needed no CSP widening at
    # all -- connect-src 'self' covers it, as it does the style and token
    # map this page already fetched.
    pages.write_pages(tmp_path, _basemaps_full())
    text = _page(tmp_path)
    csp = _csp_of(text)
    assert csp == pages.CSP_CONTENT
    assert "connect-src 'self';" in csp
    assert "eox" not in csp
    assert f'data-imagery-tile-url="{html.escape(pages.HYBRID_IMAGERY["tile_url"])}"' in text
    assert f'data-imagery-attribution="{html.escape(pages.HYBRID_IMAGERY["attribution"])}"' in text


def test_customize_page_keeps_the_strict_csp_without_hybrid(tmp_path):
    # Without an overlay among the offered styles, no imagery config rides
    # on the map element for site.js to act on. The CSP is the same strict
    # one either way now that the imagery is same-origin; what this pins is
    # the attribute gate, for every overlay rather than just the first.
    from portolan_tiles_sync import basemapmeta

    full = _basemaps_full()
    full["basemaps"]["protomaps"]["styles"] = [
        name for name in PORTOLAN_STYLES if not basemapmeta.is_overlay_style(name)
    ]
    pages.write_pages(tmp_path, full)
    text = _page(tmp_path)
    csp = _csp_of(text)
    assert csp == pages.CSP_CONTENT
    assert "connect-src 'self';" in csp
    assert "data-imagery-tile-url" not in text


def test_customize_page_is_a_full_viewport_app_not_a_document(tmp_path):
    # The user's design call: the map has to be visible WHILE colours are
    # being changed, so the page is an app shell (body flex column, no
    # document max-width, no footer) rather than a long document with a map
    # somewhere in it. Nothing above the map in the flow, either -- the
    # intro copy lives in the panel.
    pages.write_pages(tmp_path, _basemaps_full())
    text = _page(tmp_path)
    assert '<body class="app-shell">' in text
    assert '<main class="customize-shell">' in text
    assert "site-footer" not in text
    # The panel precedes the map in the source (it holds the h1 and every
    # control); CSS puts the map first on a narrow screen.
    assert text.index("customize-panel") < text.index("basemap-customize-map")
    # Every other page keeps the plain body and the footer.
    index_text = (tmp_path / "basemaps" / "index.html").read_text()
    assert "<body>" in index_text
    assert "site-footer" in index_text


def test_customize_page_carries_the_customizer_data_attributes(tmp_path):
    pages.write_pages(tmp_path, _basemaps_full())
    text = _page(tmp_path)
    assert "data-customizer" in text
    name = pages.CUSTOMIZE_DEFAULT_STYLE_NAME
    assert f'data-default-style-name="{name}"' in text
    assert f'data-default-style-url="{PUBLIC_BASE}/basemaps/styles/{name}.json"' in text
    assert f'data-default-tokenmap-url="/assets/tokenmap-{name}.json"' in text
    for key in ("lon", "lat", "zoom"):
        assert f'data-view-{key}="{pages.CUSTOMIZE_VIEW[key]}"' in text


def test_customize_page_offers_every_published_style_with_its_token_map(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _page(tmp_path)
    for style_name in full["basemaps"]["protomaps"]["styles"]:
        assert f'data-style-name="{style_name}"' in text
        assert f'data-tokenmap-url="/assets/tokenmap-{style_name}.json"' in text
        # Every entry is a real link to that style's own page first, so the
        # list is usable with no JavaScript at all.
        assert f'href="/basemaps/{style_name}/"' in text


def test_customize_page_renders_one_row_per_colour_group(tmp_path):
    pages.write_pages(tmp_path, _basemaps_full())
    text = _page(tmp_path)
    for group in pages.CUSTOMIZE_COLOR_GROUPS:
        assert f'data-group="{group["id"]}"' in text
        assert f'data-anchor-token="{group["anchor"]}"' in text
        assert f'data-group-input="{group["id"]}"' in text
        assert f'data-group-reset="{group["id"]}"' in text
    assert text.count('data-group="') == len(pages.CUSTOMIZE_COLOR_GROUPS)
    # Halos are deliberately not a group: the page has to say where they
    # went, or a reader will go looking for a control that does not exist.
    assert "halos move with" in text


def test_customize_page_offers_every_hosted_font_family_and_preselects_none(tmp_path):
    pages.write_pages(tmp_path, _basemaps_full())
    text = _page(tmp_path)
    for family in pages.HOSTED_FONT_FAMILIES:
        assert f'<option value="{family}">' in text
    assert text.count("<option value=") == len(pages.HOSTED_FONT_FAMILIES)
    # site.js sets the picker from the loaded style's own font token, so a
    # server-side `selected` would only ever be wrong for some style.
    assert "selected" not in text


def test_customize_page_has_no_inline_script_and_no_structural_problems(tmp_path):
    pages.write_pages(tmp_path, _basemaps_full())
    checker = _parse(_page(tmp_path))
    assert checker.errors == []
    assert checker.on_attrs == []
    assert checker.javascript_urls == []
    assert checker.scripts
    for script in checker.scripts:
        assert script.get("src"), script


def test_basemaps_index_links_the_customizer(tmp_path):
    pages.write_pages(tmp_path, _basemaps_full())
    assert 'href="/basemaps/customize/"' in (tmp_path / "basemaps" / "index.html").read_text()


def test_export_promise_is_stated_on_the_page(tmp_path):
    # The downloaded style keeps pointing at this service; a reader has to be
    # told that is allowed before they wonder whether they are stealing
    # bandwidth.
    pages.write_pages(tmp_path, _basemaps_full())
    text = _page(tmp_path)
    assert "data-download-style" in text
    assert "data-copy-style" in text
    assert "allowed and free" in text


# --- the agent prompt --------------------------------------------------------


def test_agent_prompt_names_every_fact_an_agent_needs(tmp_path):
    pages.write_pages(tmp_path, _basemaps_full())
    prompt = re.search(r"data-agent-prompt>(.*?)</textarea>", _page(tmp_path), re.S)
    assert prompt, "no agent prompt on the page"
    body = prompt.group(1)
    # The two documents to download, injected per style by site.js.
    assert "{STYLE_URL}" in body
    assert "{TOKENMAP_URL}" in body
    assert "{STYLE_NAME}" in body
    # Glyphs: the URL template and the exact set of served faces, because a
    # fontstack that is not served validates and then renders nothing.
    assert f"{PUBLIC_BASE}/basemaps/fonts/{{fontstack}}/{{range}}.pbf" in body
    for family in pages.HOSTED_FONT_FAMILIES:
        assert family in body
    assert "Noto Sans Devanagari Regular v1" in body
    # Where the deeper edits belong, and how to regenerate properly.
    assert "OKLCH" in body
    assert "zoom ramp" in body.lower()
    assert pages.BASEMAPS_GENERATOR_PACKAGE in body
    assert pages.BASEMAPS_GENERATOR_VERSION in body
    assert "basemaps/portolan-flavors.mjs" in body
    assert pages.BASEMAPS_REPO_URL in body


# --- "customize" is reserved against a style of that name --------------------


def test_customize_is_a_reserved_style_name(tmp_path):
    # Same reasoning as "openlayers": this module writes its own page at
    # basemaps/customize/index.html, and a style of that name would have its
    # detail page silently overwrite it (or be overwritten by it).
    assert "customize" in pages._RESERVED_BASEMAP_STYLE_NAMES
    result = pages.write_pages(tmp_path, _basemaps_full(extra_styles=["customize"]))
    assert "data-customizer" in _page(tmp_path)
    index_text = (tmp_path / "basemaps" / "index.html").read_text()
    assert 'data-style-name="customize"' not in index_text
    assert any("customize" in warning for warning in result.warnings)


# --- the token maps reach the build output, under servable names -------------


def test_token_maps_are_copied_as_single_segment_assets(tmp_path):
    # routeAssets (edge/viewer-request.js) serves /assets/{file} for
    # single-segment names only, so assets/tokenmaps/{name}.json would 404 in
    # production however correct it looked locally.
    warnings: list[str] = []
    written = cli._copy_basemap_tokenmaps(tmp_path, warnings=warnings, skipped=[])
    assert warnings == []
    assert written, "no token maps were copied"
    for key in written:
        assert key.startswith("assets/tokenmap-")
        assert key.count("/") == 1
        assert (tmp_path / key).is_file()
    # Every committed style that has a token map is reachable by the exact URL
    # the page asks for.
    for style_path in sorted(TOKENMAPS_DIR.glob("*.json")):
        expected = pages.TOKENMAP_ASSET_TEMPLATE.format(name=style_path.stem).lstrip("/")
        assert expected in written


def test_copied_token_maps_are_the_committed_documents_verbatim(tmp_path):
    cli._copy_basemap_tokenmaps(tmp_path, warnings=[], skipped=[])
    for style_path in sorted(TOKENMAPS_DIR.glob("*.json")):
        key = pages.TOKENMAP_ASSET_TEMPLATE.format(name=style_path.stem).lstrip("/")
        assert (tmp_path / key).read_bytes() == style_path.read_bytes()


def test_a_token_map_with_an_unsafe_filename_is_skipped_with_a_warning(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "portolan-dark.json").write_text('{"style": "portolan-dark", "tokens": {}}')
    (source / "..json").write_text("{}")
    warnings: list[str] = []
    out = tmp_path / "out"
    written = cli._copy_basemap_tokenmaps(out, tokenmaps_dir=source, warnings=warnings, skipped=[])
    assert written == ["assets/tokenmap-portolan-dark.json"]
    assert any("route-safe" in warning for warning in warnings)


def test_a_missing_token_map_directory_is_not_an_error(tmp_path):
    assert cli._copy_basemap_tokenmaps(tmp_path, tokenmaps_dir=tmp_path / "nope") == []


# --- the font inventory has one source of truth ------------------------------


def _known_font_families_from_check_fonts() -> list[str]:
    """The family names ``basemaps/check-fonts.mjs``'s ``KNOWN_FAMILIES``
    implies, with the Regular/Medium/Italic cut stripped. Parsed, not
    duplicated: that file is the inventory of what is really fetched and
    served, and a family offered on ``/basemaps/customize/`` but absent there
    would render no text at all."""
    source = CHECK_FONTS_MJS.read_text()
    block = re.search(r"export const KNOWN_FAMILIES = \[(.*?)\];", source, re.S)
    assert block, "KNOWN_FAMILIES not found in check-fonts.mjs"
    # One quoted face per line; the block also carries // comments, whose
    # prose would otherwise be picked up by a bare quoted-string search.
    faces = re.findall(r'^\s*"([^"]+)",?\s*$', block.group(1), re.M)
    assert faces, "no faces parsed out of KNOWN_FAMILIES"
    families: list[str] = []
    for face in faces:
        family, _, cut = face.rpartition(" ")
        assert cut in pages.CUSTOMIZE_FONT_CUTS, face
        if family not in families:
            families.append(family)
    return families


def test_hosted_font_families_match_the_served_glyph_inventory():
    assert pages.HOSTED_FONT_FAMILIES == _known_font_families_from_check_fonts()


def test_every_hosted_family_is_served_in_all_three_cuts():
    source = CHECK_FONTS_MJS.read_text()
    for family in pages.HOSTED_FONT_FAMILIES:
        for cut in pages.CUSTOMIZE_FONT_CUTS:
            assert f'"{family} {cut}"' in source, f"{family} {cut} is not a known face"


# --- the per-script font arms the family swap must never touch ---------------


def test_committed_styles_carry_per_script_arms_the_font_swap_leaves_alone():
    # The swap is a literal string replacement of "Noto Sans <cut>". This is
    # safe ONLY because no per-script arm contains one of those three names
    # as a substring -- "Noto Sans Regular" is not a substring of "Noto Sans
    # Devanagari Regular v1". If a future generator emitted an arm that did
    # (say "Noto Sans Regular Devanagari"), the swap would silently rewrite a
    # script face to a family that cannot draw that script, and every label
    # in it would vanish. This test is that tripwire.
    sources = [f"Noto Sans {cut}" for cut in pages.CUSTOMIZE_FONT_CUTS]
    seen_arms = set()
    for style_path in sorted(STYLES_DIR.glob("portolan-*.json")):
        text = style_path.read_text()
        for face in set(re.findall(r'"(Noto Sans [^"]+)"', text)):
            if face in sources:
                continue
            seen_arms.add(face)
            for source in sources:
                assert source not in face, (
                    f"{style_path.name}: per-script face {face!r} contains {source!r}, "
                    "so a font-family swap would rewrite it"
                )
    assert "Noto Sans Devanagari Regular v1" in seen_arms


# --- the colour maths and grouping, under Node -------------------------------

_needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _run_node(js_tail: str):
    script = f"const m = require({json.dumps(str(SITE_JS))});\n{js_tail}"
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, f"node failed: {result.stderr}"
    return json.loads(result.stdout)


def _node_prelude(style_name: str) -> str:
    style = STYLES_DIR / f"{style_name}.json"
    tokenmap = TOKENMAPS_DIR / f"{style_name}.json"
    return (
        "const fs = require('fs');\n"
        f"const style = JSON.parse(fs.readFileSync({json.dumps(str(style))}, 'utf8'));\n"
        f"const tokenMap = JSON.parse(fs.readFileSync({json.dumps(str(tokenmap))}, 'utf8'));\n"
        "const groups = m.buildCustomizeGroups(tokenMap);\n"
    )


@_needs_node
@pytest.mark.parametrize("colour", ["#1c1c1e", "#86d2f4", "#ffffff", "#000000", "#aabbcc"])
def test_oklch_round_trips_a_committed_style_colour_exactly(colour):
    out = _run_node(
        "console.log(JSON.stringify(m.formatCssColor(m.oklchToRgb(m.rgbToOklch("
        f"m.parseCssColor({json.dumps(colour)}))))));"
    )
    assert out == colour


@_needs_node
def test_rgba_colours_keep_their_alpha_through_the_transform():
    # Every portolan-hybrid token is rgba: an overlay style leans on
    # transparency, and a picker that cannot express alpha must not drop it.
    out = _run_node(
        "console.log(JSON.stringify("
        "m.transformTokenColor('rgba(228, 209, 161, 0.95)', 'rgba(0, 0, 0, 0.72)', '#203040')));"
    )
    assert out.startswith("rgba(")
    assert out.endswith(", 0.95)")


@_needs_node
@pytest.mark.parametrize("style_name", PORTOLAN_STYLES)
def test_the_anchor_token_comes_out_exactly_as_picked(style_name):
    # The one property a reader can check with their own eyes: the colour
    # they picked for a group IS the colour the group's anchor becomes. True
    # in both chroma branches by construction; pinned here so a future change
    # to either cannot quietly break it.
    out = _run_node(
        _node_prelude(style_name)
        + "console.log(JSON.stringify(groups.map(function (g) {\n"
        + "  return m.transformTokenColor(g.anchorValue, g.anchorValue, '#4477aa');\n"
        + "})));"
    )
    assert out, f"{style_name} produced no groups"
    for value in out:
        # Opaque anchors come back as the hex picked; an rgba anchor keeps
        # its own alpha, which is the whole point of preserving it.
        assert value == "#4477aa" or re.fullmatch(r"rgba\(68, 119, 170, 0\.\d+\)", value), value


@_needs_node
@pytest.mark.parametrize("style_name", PORTOLAN_STYLES)
def test_every_token_lands_in_at_most_one_group(style_name):
    out = _run_node(
        _node_prelude(style_name)
        + "const seen = {}; const dupes = [];\n"
        + "groups.forEach(function (g) { g.members.forEach(function (t) {\n"
        + "  if (seen[t]) dupes.push(t); seen[t] = true; }); });\n"
        + "const colourTokens = Object.keys(tokenMap.tokens).filter(function (t) {\n"
        + "  return m.parseCssColor(tokenMap.tokens[t].value) !== null; });\n"
        + "console.log(JSON.stringify({dupes: dupes, "
        + "unclaimed: colourTokens.filter(function (t) { return !seen[t]; })}));"
    )
    assert out["dupes"] == []
    # portolan-hybrid has no `buildings` anchor at all (it draws no building
    # fill), so its lone `pier` token has no group to join -- an honest gap,
    # not a bug, and the only one across the five styles.
    assert out["unclaimed"] in ([], ["pier"]), out["unclaimed"]


@_needs_node
@pytest.mark.parametrize(
    ("style_name", "expected_group"),
    [
        ("portolan-dark", "water"),
        ("portolan-light", "land"),
        ("portolan-bright", "land"),
        ("portolan-positron", "land"),
    ],
)
def test_background_follows_whichever_token_it_was_drawn_to_match(style_name, expected_group):
    # portolan-dark couples the page background to its water (#262c35 for
    # both); every light style couples it to the land. Deciding that by
    # VALUE at load time, rather than by a hard-coded rule per style, is what
    # keeps a dark style's backdrop moving with its water.
    out = _run_node(
        _node_prelude(style_name)
        + "console.log(JSON.stringify(groups.filter(function (g) {\n"
        + "  return g.members.indexOf('background') !== -1;\n"
        + "}).map(function (g) { return g.id; })));"
    )
    assert out == [expected_group]


@_needs_node
def test_halos_move_with_land_and_are_in_no_other_group():
    out = _run_node(
        _node_prelude("portolan-dark")
        + "const byId = {}; groups.forEach(function (g) { byId[g.id] = g.members; });\n"
        + "console.log(JSON.stringify(byId));"
    )
    assert [name for name in out["land"] if name.endswith("_halo")]
    for group_id, members in out.items():
        if group_id == "land":
            continue
        assert not [name for name in members if name.endswith("_halo")], group_id


@_needs_node
@pytest.mark.parametrize("style_name", PORTOLAN_STYLES)
def test_a_font_swap_rewrites_the_default_stack_and_spares_the_script_arms(style_name):
    # The swap goes through the token map's font tokens, so it hits exactly
    # the default stack and nothing else. The per-script arms are not font
    # tokens, which is why they survive -- and they MUST: those Noto script
    # faces are the only faces that can draw those scripts.
    out = _run_node(
        _node_prelude(style_name)
        + "const before = JSON.stringify(style);\n"
        + "const published = m.publishedFontFamily(tokenMap);\n"
        + "const patched = m.applyFontFamily(JSON.parse(before), tokenMap, 'Red Hat Text');\n"
        + "const text = JSON.stringify(patched);\n"
        + "console.log(JSON.stringify({\n"
        + "  published: published,\n"
        + "  publishedLeft: (text.match("
        + "new RegExp('\"' + published + ' (Regular|Medium|Italic)\"', 'g')) || []).length,\n"
        + "  redHat: (text.match(/\"Red Hat Text (Regular|Medium|Italic)\"/g) || []).length,\n"
        + "  devanagariBefore: (before.match(/Noto Sans Devanagari Regular v1/g) || []).length,\n"
        + "  devanagariAfter: (text.match(/Noto Sans Devanagari Regular v1/g) || []).length,\n"
        + "  originalUntouched: JSON.stringify(style) === before\n"
        + "}));"
    )
    assert out["published"] == _published_family(style_name)
    assert out["publishedLeft"] == 0
    assert out["redHat"] > 0
    assert out["devanagariBefore"] > 0
    assert out["devanagariAfter"] == out["devanagariBefore"]
    assert out["originalUntouched"] is True


@_needs_node
@pytest.mark.parametrize("style_name", PORTOLAN_STYLES)
def test_the_published_font_family_is_read_off_the_style_not_guessed(style_name):
    out = _run_node(
        _node_prelude(style_name) + "console.log(JSON.stringify(m.publishedFontFamily(tokenMap)));"
    )
    assert out in pages.HOSTED_FONT_FAMILIES


@_needs_node
def test_font_tokens_are_never_swept_into_a_colour_group():
    # The token map carries font tokens beside the colour tokens; a colour
    # group that claimed one would try to run a hex colour through OKLCH and
    # write it into a text-font array.
    out = _run_node(
        _node_prelude("portolan-dark")
        + "const members = [];\n"
        + "groups.forEach(function (g) { members.push.apply(members, g.members); });\n"
        + "console.log(JSON.stringify(m.FONT_TOKENS.filter(function (t) {\n"
        + "  return members.indexOf(t) !== -1; })));"
    )
    assert out == []


@_needs_node
def test_patching_writes_the_new_colour_at_every_path_the_token_map_records():
    # The whole reason the token map exists: a token is usually written into
    # several places (a fill-color, a stop inside an interpolate expression,
    # a text-halo-color), and recolouring only the first one is exactly the
    # failure mode this page exists to avoid.
    out = _run_node(
        _node_prelude("portolan-dark")
        + "const patched = m.patchCustomizedStyle(style, tokenMap, groups, "
        + "{water: '#0a2a4a'}, m.publishedFontFamily(tokenMap));\n"
        + "const water = groups.filter(function (g) { return g.id === 'water'; })[0];\n"
        + "const at = function (doc, path) { return path.reduce(function (n, k) {\n"
        + "  return n === undefined || n === null ? n : n[k]; }, doc); };\n"
        + "let total = 0; let changed = 0;\n"
        + "water.members.forEach(function (name) {\n"
        + "  (tokenMap.tokens[name].paths || []).forEach(function (p) {\n"
        + "    total += 1;\n"
        + "    if (at(patched, p) !== at(style, p)) changed += 1;\n"
        + "  });\n"
        + "});\n"
        + "const first = tokenMap.tokens.water.paths[0];\n"
        + "console.log(JSON.stringify({total: total, changed: changed, "
        + "baseUntouched: at(style, first) === tokenMap.tokens.water.value}));"
    )
    assert out["total"] > 1
    assert out["changed"] == out["total"]
    assert out["baseUntouched"] is True


@_needs_node
def test_patching_leaves_untouched_groups_byte_identical():
    out = _run_node(
        _node_prelude("portolan-dark")
        + "const patched = m.patchCustomizedStyle(style, tokenMap, groups, {}, "
        + "m.publishedFontFamily(tokenMap));\n"
        + "console.log(JSON.stringify(JSON.stringify(patched) === JSON.stringify(style)));"
    )
    assert out is True


@_needs_node
def test_an_unparseable_colour_is_left_exactly_as_it_was():
    out = _run_node(
        "console.log(JSON.stringify(["
        "m.transformTokenColor('hsl(10, 20%, 30%)', '#1c1c1e', '#4477aa'),"
        "m.transformTokenColor('#1c1c1e', 'rebeccapurple', '#4477aa'),"
        "m.parseCssColor(['interpolate'])"
        "]));"
    )
    assert out == [None, None, None]


@_needs_node
def test_every_colour_group_id_is_rendered_by_the_server():
    # site.js owns the membership rules, pages.py owns the labels and the
    # order, and the two are joined by the group id alone -- so a group in
    # one and not the other is a control with no effect, or an effect with no
    # control.
    ids = _run_node(
        "console.log(JSON.stringify(m.COLOR_GROUPS.map(function (g) { return g.id; })));"
    )
    assert ids == [group["id"] for group in pages.CUSTOMIZE_COLOR_GROUPS]
    anchors = _run_node(
        "console.log(JSON.stringify(m.COLOR_GROUPS.map(function (g) { return g.anchor; })));"
    )
    assert anchors == [group["anchor"] for group in pages.CUSTOMIZE_COLOR_GROUPS]


@_needs_node
def test_the_client_reads_the_overlay_set_from_the_page():
    # The two styledata handlers used to ask `name === "portolan-hybrid"`.
    # They ask this instead, so a third overlay needs no client change.
    out = _run_node(
        "const el = { getAttribute: function (k) {\n"
        "  return k === 'data-overlay-styles'\n"
        "    ? ' portolan-hybrid  portolan-paper-hybrid '\n"
        "    : null;\n"
        "} };\n"
        "const isOverlay = m.overlayStyleTest(el);\n"
        "const bare = m.overlayStyleTest({ getAttribute: function () { return null; } });\n"
        "console.log(JSON.stringify({\n"
        "  hybrid: isOverlay('portolan-hybrid'),\n"
        "  paperHybrid: isOverlay('portolan-paper-hybrid'),\n"
        "  paper: isOverlay('portolan-paper'),\n"
        "  empty: isOverlay(''),\n"
        "  withoutAttribute: bare('portolan-hybrid')\n"
        "}));"
    )
    assert out["hybrid"] is True
    assert out["paperHybrid"] is True
    # A ground style, and the empty name a missing attribute would produce,
    # must never pull imagery under a style that has its own background.
    assert out["paper"] is False
    assert out["empty"] is False
    # A page with no overlay published carries no attribute at all, and must
    # then treat every style as a backdrop rather than crashing.
    assert out["withoutAttribute"] is False


def test_customize_map_names_every_published_overlay_for_the_client(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _page(tmp_path)
    assert 'data-overlay-styles="portolan-hybrid portolan-paper-hybrid"' in text


def test_customize_map_carries_no_overlay_list_without_an_overlay(tmp_path):
    from portolan_tiles_sync import basemapmeta

    full = _basemaps_full()
    full["basemaps"]["protomaps"]["styles"] = [
        name for name in PORTOLAN_STYLES if not basemapmeta.is_overlay_style(name)
    ]
    pages.write_pages(tmp_path, full)
    text = _page(tmp_path)
    assert "data-overlay-styles" not in text


# --- every overlay style gets the overlay treatment, not just the first one --


@pytest.mark.parametrize("style_name", ["portolan-hybrid", "portolan-paper-hybrid"])
def test_every_overlay_style_offers_imagery_under_it(style_name):
    # An overlay draws lines and labels over transparency. A reader who
    # copies a snippet without the raster block gets a blank map. The service
    # knew this for portolan-hybrid and has to know it for every overlay.
    from portolan_tiles_sync import basemapmeta

    assert basemapmeta.is_overlay_style(style_name)
    url = f"https://tiles.portolan-sdi.org/basemaps/styles/{style_name}.json"
    for snippet in (
        pages._basemap_maplibre_snippet(url, is_hybrid=True, style_name=style_name),
        pages._basemap_qgis_snippet(url, is_hybrid=True, style_name=style_name),
        pages._basemap_openlayers_snippet(url, is_hybrid=True, style_name=style_name),
    ):
        # The URL carries the style name too, so `style_name in snippet` on
        # its own proves nothing about the prose. What has to hold is that
        # the imagery note names THIS style and no other: strip the URL
        # line out and the name must still be there.
        prose = "\n".join(line for line in snippet.splitlines() if url not in line)
        assert style_name in prose, "the imagery note does not name this style"
        if style_name != "portolan-hybrid":
            assert "portolan-hybrid" not in prose, "the note names the first overlay"


def test_a_ground_style_is_not_an_overlay():
    from portolan_tiles_sync import basemapmeta

    assert not basemapmeta.is_overlay_style("portolan-paper")
    assert not basemapmeta.is_overlay_style("portolan-light")
