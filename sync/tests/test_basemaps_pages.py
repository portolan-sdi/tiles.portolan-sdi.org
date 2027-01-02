"""Tests for the ``/basemaps/`` landing page and its per-style detail pages
(``docs/superpowers/specs/2026-12-17-basemaps-pages-design.md``, plus the
coordinator's two mid-build changes: a single switcher map rather than one
map per card, and Overture dropped from the pages entirely in favour of a
one-sentence status note).

Conventions follow ``test_pages.py`` (the ``_TagBalanceChecker``/
``_assert_only_known_hosts`` helpers are imported from there rather than
duplicated) and ``_manifest_fixtures.build_full_and_gateway()`` for the
base manifest every test starts from and overrides ``full["basemaps"]``
on, the same way the existing basemap-adjacent tests in test_pages.py do.
"""

from __future__ import annotations

import pathlib
import re

import pytest
from _manifest_fixtures import PUBLIC_BASE, build_full_and_gateway
from test_pages import _assert_only_known_hosts, _parse, _publisher_hosts

from portolan_tiles_sync import basemapmeta, pages


@pytest.fixture
def built_pages(tmp_path):
    """Same fixture as ``test_pages.py``'s own (default manifest, no
    basemaps at all) -- kept as a separate definition rather than an
    import, since a fixture imported by name into a second test module
    reads, to a linter, as an unused import shadowed by every test
    function parameter of the same name."""
    full, gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    return tmp_path, full, gateway


def _header(minzoom: int = 0, maxzoom: int = 15) -> dict:
    return {
        "tile_type": "mvt",
        "tile_compression": "gzip",
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "bounds": [-180, -85, 180, 85],
        "center": [0, 0, 2],
    }


#: A realistic ``full["basemaps"]`` for these tests: one "protomaps" set
#: feeding both the protomaps-* flavors and every portolan-* style (exactly
#: how the real build works -- portolan-positron/light/bright/dark/hybrid
#: are all generated from the same upstream protomaps.json source; see
#: basemaps/portolan-flavors.mjs).
def _basemaps_full(extra_styles: list[str] | None = None, **overrides):
    full, _gateway = build_full_and_gateway()
    styles = [
        "portolan-positron",
        "portolan-light",
        "portolan-bright",
        "portolan-dark",
        "portolan-hybrid",
        "protomaps-light",
        "protomaps-dark",
        "protomaps-white",
        "protomaps-grayscale",
        "protomaps-black",
        *(extra_styles or []),
    ]
    entry = {
        "build": "2026-11-20",
        "read_url": "https://example.org/protomaps.pmtiles",
        "version": "abc123abc123",
        "header": _header(),
        "attribution": "© OpenStreetMap contributors, Protomaps",
        "license": "ODbL",
        "styles": styles,
        **overrides,
    }
    full["basemaps"] = {"protomaps": entry}
    return full


def _headings(text: str) -> list[str]:
    return re.findall(r"<h2[^>]*>([^<]+)</h2>", text)


# --- basemaps/index.html: families, order, no Overture ---------------------


def test_basemaps_index_is_always_written(built_pages):
    out_dir, _full, _gateway = built_pages
    assert (out_dir / "basemaps" / "index.html").exists()


def test_basemaps_index_lists_every_published_style_portolan_first(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    for style_name in full["basemaps"]["protomaps"]["styles"]:
        assert f'data-style-name="{style_name}"' in text
        assert f'href="/basemaps/{style_name}/"' in text

    # No per-family <h2> any more (2026-12-18 compare-mode rework: the fat
    # card grid under separate family headings was replaced by a compact
    # picker whose family-switch buttons carry the same family.title text,
    # in the same order) -- check that ordering directly on the family
    # switch buttons instead of on now-nonexistent headings.
    assert text.index(">Portolan styles<") < text.index(">Protomaps styles<")


def test_portolan_family_orders_positron_light_bright_dark_hybrid(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    expected_order = [
        "portolan-positron",
        "portolan-light",
        "portolan-bright",
        "portolan-dark",
        "portolan-hybrid",
    ]
    positions = [text.index(f'data-style-name="{name}"') for name in expected_order]
    assert positions == sorted(positions)


def test_portolan_paper_sits_between_positron_and_light(tmp_path):
    # Asked for 2026-12-25: the paper ground is barely darker than
    # positron's, so it belongs second on the pale-to-dark ramp rather than
    # in a pair of its own at the end. Its overlay stays with the other
    # overlay -- see basemapmeta.STYLE_ORDER's own comment.
    full = _basemaps_full(extra_styles=["portolan-paper", "portolan-paper-hybrid"])
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    expected_order = [
        "portolan-positron",
        "portolan-paper",
        "portolan-light",
        "portolan-bright",
        "portolan-dark",
        "portolan-hybrid",
        "portolan-paper-hybrid",
    ]
    positions = [text.index(f'data-style-name="{name}"') for name in expected_order]
    assert positions == sorted(positions)


def test_no_overture_heading_or_styles_anywhere(tmp_path):
    # Overture is gone from these pages entirely (coordinator note,
    # 2026-12-17): no "Experimental"/"Overture" section, no overture-*
    # entries in the switcher, even when transitionally still present in
    # the build -- see test_unknown_style_falls_back_to_other_family below
    # for what happens to such a style instead.
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert "Overture styles" not in text
    assert "Experimental" not in text
    assert "overture-" not in text.lower()
    # The one permitted mention is the status note's own exact sentence.
    assert text.count(basemapmeta.OVERTURE_NOTE) == 1


def test_overture_status_note_always_present_and_links_the_tracking_issue(built_pages):
    # Present even on the default fixture, which publishes no basemaps at
    # all -- the note is about future work, not about what is published.
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "basemaps" / "index.html").read_text()
    assert basemapmeta.OVERTURE_NOTE in text
    assert f'href="{basemapmeta.OVERTURE_TRACKING_ISSUE_URL}"' in text
    assert "issues/63" in text


def test_basemaps_index_says_so_when_nothing_is_published_yet(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "basemaps" / "index.html").read_text()
    assert "No basemap styles are published yet." in text


# --- per-style detail pages --------------------------------------------------


def test_one_detail_page_per_published_style(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    for style_name in full["basemaps"]["protomaps"]["styles"]:
        detail = tmp_path / "basemaps" / style_name / "index.html"
        assert detail.exists(), style_name


def test_detail_page_has_dl_facts_and_three_snippets(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "portolan-positron" / "index.html").read_text()
    style_url = f"{PUBLIC_BASE}/basemaps/styles/portolan-positron.json"
    assert style_url in text
    assert "ODbL" in text
    assert "0&ndash;15" in text
    assert "Use in MapLibre" in text
    assert "Use in QGIS" in text
    assert "Use in OpenLayers" in text
    # Review fix round 6, item 7: text.count(style_url) >= 3 is satisfied
    # by the <dl> link's href, its text, and the map div's own
    # data-style-url attribute, without ever looking at a snippet -- so it
    # did not prove the claim this test's name makes. Pull each <pre>
    # block out by its own <summary> heading and check the URL is inside
    # THAT one, individually, instead of counting hits over the whole page.
    for heading in ("Use in MapLibre", "Use in QGIS", "Use in OpenLayers"):
        match = re.search(rf"{re.escape(heading)}</summary>\n<pre>(.*?)</pre>", text, re.S)
        assert match, f"{heading!r} snippet block not found"
        assert style_url in match.group(1), f"{heading!r} snippet does not carry the style URL"


def test_detail_page_checker_finds_no_structural_problems(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "portolan-light" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    assert checker.on_attrs == []
    assert checker.javascript_urls == []


def test_detail_page_truncates_a_hostile_basemap_set_name(tmp_path):
    # Review fix round 6, item 2: _basemap_detail_context runs every set
    # name through sanitize.display_text (pages.py's own "display_sets"),
    # same as any other operator-chosen display text -- a SET name, unlike
    # a STYLE name, is never constrained by BASEMAP_STYLE_NAME_RE (it never
    # becomes a route segment, only a <dd> on the style's own page), so an
    # over-long one must still be bounded on the page, not a 50,000-char
    # blob. Nothing exercised this before this test.
    full, _gateway = build_full_and_gateway()
    huge_set = "S" * 50_000
    full["basemaps"] = {
        huge_set: {
            "build": "2026-11-20",
            "read_url": "https://example.org/streets.pmtiles",
            "version": "abc123abc123",
            "header": _header(),
            "attribution": "Basemap Co.",
            "license": "ODbL",
            "styles": ["protomaps-light"],
        }
    }
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "protomaps-light" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    # 201 chars: sanitize.MAX_TITLE_LENGTH (200) plus the trailing ellipsis
    # display_text appends to anything it cuts.
    display_set_match = re.search(r"<dd>(S+(?:…)?)</dd>", text)
    assert display_set_match, "basemap set <dd> text not found"
    assert len(display_set_match.group(1)) == 201
    # the style URL itself is unaffected.
    assert f"{PUBLIC_BASE}/basemaps/styles/protomaps-light.json" in text


# --- route-unsafe style names: no page, no link, no write outside the
# expected tree ---------------------------------------------------------

#: Review fix round 6, item 2: the original coverage (test_pages.py, before
#: this feature moved style names out of index.html's <li> list and into
#: their own pages) exercised all seven of these; the relocation to this
#: module kept only "dark\x00". Restored here, against the pages that
#: actually show styles now -- the traversal case matters MORE here than
#: it did there, since the style name is now a real directory under the
#: output tree (basemaps/{name}/index.html), not only an href.
_HOSTILE_STYLE_NAMES = (
    "dark\x00",
    "da\u202erk",
    "dark\u0007",
    "../../etc/passwd",
    "a b",
    "x" * 65,
    "",
)


def test_non_route_safe_style_name_gets_no_page_and_no_link(tmp_path):
    safe_control = "light-v1.0_final~2"
    full = _basemaps_full(extra_styles=[*_HOSTILE_STYLE_NAMES, safe_control])
    result = pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()

    # the one additional route-safe name is paged and linked...
    assert (tmp_path / "basemaps" / safe_control / "index.html").exists()
    assert f'href="/basemaps/{safe_control}/"' in text

    # ...and none of the hostile ones are, anywhere. "" needs its own exact
    # check: every basemaps/ key starts with "basemaps/" + "" trivially, so
    # startswith(f"basemaps/{hostile}") would wrongly flag the safe pages too.
    for hostile in _HOSTILE_STYLE_NAMES:
        if hostile == "":
            assert "basemaps//index.html" not in result.keys
        else:
            assert not any(key.startswith(f"basemaps/{hostile}") for key in result.keys)
    assert "passwd" not in text
    assert "\x00" not in text and "\u202e" not in text and "\x07" not in text
    assert "x" * 65 not in text

    # No page was written anywhere outside the expected tree: the only
    # entries under basemaps/ are index.html plus the route-safe style
    # directories, and nothing escaped tmp_path itself (e.g. via
    # "../../etc/passwd" -- BASEMAP_STYLE_NAME_RE's own "no .." rule is
    # what should have stopped this, but the directory listing checks it
    # independently of that rule holding).
    expected_safe_names = {
        safe_control,
        *(
            name
            for name in full["basemaps"]["protomaps"]["styles"]
            if name not in _HOSTILE_STYLE_NAMES and name != safe_control
        ),
    }
    actual_names = {p.name for p in (tmp_path / "basemaps").iterdir()}
    # "openlayers" and "customize" are this module's own always-written
    # pages, not style directories -- see the OpenLayers section at the end
    # of this file, and test_basemaps_customize.py for the other.
    assert actual_names == {"index.html", "openlayers", "customize", *expected_safe_names}
    assert not (tmp_path.parent / "etc").exists()


# --- reserved names and ".json"-suffixed names: no page, no link, a build
# warning (review fix round 6, item 3) ---------------------------------------


@pytest.mark.parametrize(
    "reserved", ["tiles", "styles", "fonts", "sprites", "openlayers", "customize"]
)
def test_reserved_style_name_gets_no_page_no_link_and_a_warning(tmp_path, reserved):
    # routeBasemaps (edge/viewer-request.js) checks the first four prefixes
    # before its own page branch, so a style named one of them would be
    # linked from /basemaps/ and 404 in production. "openlayers" is reserved
    # for a different reason: this module writes its own page there, and a
    # style of that name would have its detail page silently overwritten.
    # BASEMAP_STYLE_NAME_RE alone admits every one of these, so
    # _basemap_style_sources must exclude them too, with the same warning
    # shape guard.item_guard would otherwise have produced one level deeper
    # (at render time) for a name route-safe enough to reach it.
    full = _basemaps_full(extra_styles=[reserved])
    result = pages.write_pages(tmp_path, full)
    own_pages = {"openlayers": "data-ol-switcher", "customize": "data-customizer"}
    if reserved in own_pages:
        # The directory exists, but as this module's own page -- the point is
        # that it is NOT a style detail page for the style of that name,
        # which is what an unguarded name would have written here.
        assert own_pages[reserved] in (tmp_path / "basemaps" / reserved / "index.html").read_text()
    else:
        assert not (tmp_path / "basemaps" / reserved).exists()
    text = (tmp_path / "basemaps" / "index.html").read_text()
    # No card for it, under any family. (The href is checked separately for
    # every name but the two this module owns pages for, whose URLs the
    # landing page's own intro paragraph links on purpose -- those links are
    # those pages, not style cards, and `data-style-name` above is what
    # distinguishes them.)
    assert f'data-style-name="{reserved}"' not in text
    if reserved not in own_pages:
        assert f'href="/basemaps/{reserved}/"' not in text
    assert any(reserved in warning for warning in result.warnings)


def test_json_suffixed_style_name_gets_no_page_no_link_and_a_warning(tmp_path):
    # A name ending ".json" makes the local write basemaps/{name}/index.html
    # a directory literally named "{name}.json", colliding with the
    # sibling file basemaps/{set}.json (the set's own TileJSON) on the
    # local output tree -- the same NotADirectory failure mode as the
    # thumbnails/index note (contracts.md §2).
    hostile = "protomaps.json"
    full = _basemaps_full(extra_styles=[hostile])
    result = pages.write_pages(tmp_path, full)
    assert not (tmp_path / "basemaps" / hostile).exists()
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert f'data-style-name="{hostile}"' not in text
    assert f'href="/basemaps/{hostile}/"' not in text
    assert any(hostile in warning for warning in result.warnings)


# --- a style in the manifest absent from basemapmeta.STYLE_META -----------


def test_unknown_style_falls_back_to_other_family_with_a_warning(tmp_path):
    full = _basemaps_full(extra_styles=["mystery-flavor"])
    result = pages.write_pages(tmp_path, full)
    index_text = (tmp_path / "basemaps" / "index.html").read_text()
    assert "Other styles" in index_text
    assert 'data-style-name="mystery-flavor"' in index_text
    assert (tmp_path / "basemaps" / "mystery-flavor" / "index.html").exists()
    assert any("mystery-flavor" in warning for warning in result.warnings)


# --- a metadata row ahead of the manifest (portolan-bright/-dark as of
# 2026-12-17) must not produce a dead link or an empty card ------------------


def test_a_metadata_row_with_no_published_style_produces_no_link_or_page(tmp_path):
    full = _basemaps_full()
    # Drop portolan-bright from what the manifest actually built, even
    # though basemapmeta.STYLE_META still describes it (it is a real row,
    # just ahead of this build).
    full["basemaps"]["protomaps"]["styles"] = [
        name for name in full["basemaps"]["protomaps"]["styles"] if name != "portolan-bright"
    ]
    assert "portolan-bright" in basemapmeta.STYLE_META
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert "portolan-bright" not in text
    assert not (tmp_path / "basemaps" / "portolan-bright").exists()


# --- portolan-hybrid: its imagery, attribution, licence and strict CSP -----


def _csp_of(text: str) -> str:
    match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', text)
    assert match
    import html as _html

    return _html.unescape(match.group(1))


def test_hybrid_detail_page_states_the_imagery_attribution_and_open_licence(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "portolan-hybrid" / "index.html").read_text()
    assert pages.HYBRID_IMAGERY["attribution"] in text
    assert pages.HYBRID_IMAGERY["license_url"] in text
    assert "Copernicus" in text
    # The page used to have to warn a reader off: EOX's imagery was
    # CC BY-NC-SA 4.0, non-commercial only, so it could not be offered for
    # reuse. This imagery can be, and the page must not still say otherwise.
    assert "non-commercial" not in text.lower()
    assert "CC BY-NC-SA" not in text
    assert "commercial use" in text.lower()


def test_every_basemap_page_keeps_the_strict_csp(tmp_path):
    """The hybrid pages used to widen ``connect-src`` to EOX's host, since
    the imagery under the overlay came from a third party. It is now this
    service's own raster tiles, same-origin, which ``connect-src 'self'``
    already covers -- so no basemap page widens anything, and none names a
    third-party host at all."""
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    for relative in (
        ("basemaps", "portolan-hybrid", "index.html"),
        ("basemaps", "portolan-positron", "index.html"),
        ("basemaps", "index.html"),
        ("basemaps", "customize", "index.html"),
    ):
        csp = _csp_of((tmp_path / pathlib.Path(*relative)).read_text())
        assert csp == pages.CSP_CONTENT, relative
        assert "eox" not in csp, relative
        assert "connect-src 'self';" in csp, relative


def test_the_hybrid_imagery_url_points_at_a_record_sources_overrides_pins(tmp_path):
    """The hybrid pages' imagery URL names one raster ID, and that ID is
    pinned by a ``sources/overrides.yaml`` entry (which is also where the
    record's title and its ``natural`` preset come from). If that key is
    ever renamed, the pages would quietly serve 404s -- so the two are
    asserted to still agree here rather than discovered in production."""
    overrides = (
        pathlib.Path(__file__).resolve().parents[2] / "sources" / "overrides.yaml"
    ).read_text()
    assert f"{pages.HYBRID_IMAGERY_RASTER_ID}:" in overrides
    assert f"{pages.HYBRID_IMAGERY_PRESET}:" in overrides
    assert pages.HYBRID_IMAGERY_RASTER_ID in pages.HYBRID_IMAGERY["tile_url"]
    assert f"/{pages.HYBRID_IMAGERY_PRESET}/" in pages.HYBRID_IMAGERY["tile_url"]
    # No time step in the URL: a step-less raster URL serves the record's
    # default step, which is its newest (contracts.md §17 R10(a)), so this
    # tracks the latest published quarter without naming one.
    assert pages.HYBRID_IMAGERY["tile_url"].endswith("/{z}/{x}/{y}.png")


def test_a_missing_pinned_imagery_record_is_warned_about(tmp_path):
    """The other half of the pin guard (review of PR #121). The test above
    catches the override being RENAMED; it cannot catch the record going
    away, because ``sources/overrides.yaml`` keeps its entry when the
    upstream Item is archived. A run whose rasters no longer carry the
    pinned id says so, rather than publishing three pages that request
    tiles from a route answering 404."""
    full = _basemaps_full()
    full["rasters"] = {}

    result = pages.write_pages(tmp_path, full)

    assert any(
        pages.HYBRID_IMAGERY_RASTER_ID in warning and "404" in warning
        for warning in result.warnings
    ), result.warnings


def test_a_present_pinned_imagery_record_is_not_warned_about(tmp_path):
    # The guard must stay quiet on a healthy run, or it is noise every
    # operator learns to skip.
    full = _basemaps_full()
    full["rasters"] = {pages.HYBRID_IMAGERY_RASTER_ID: {"kind": "cog-mosaic"}}

    result = pages.write_pages(tmp_path, full)

    assert not any(
        pages.HYBRID_IMAGERY_RASTER_ID in warning for warning in result.warnings
    ), result.warnings


def test_hybrid_detail_map_div_carries_the_imagery_data_attributes(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "portolan-hybrid" / "index.html").read_text()
    assert f'data-imagery-tile-url="{pages.HYBRID_IMAGERY["tile_url"]}"' in text
    assert 'data-imagery-tile-size="256"' in text


def test_non_hybrid_detail_map_div_carries_no_imagery_attributes(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "portolan-positron" / "index.html").read_text()
    assert "data-imagery-tile-url" not in text


# --- only known hosts, across every basemaps page ---------------------------


def test_basemaps_pages_only_use_known_hosts_including_openlayers(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    publisher_hosts = _publisher_hosts(full)
    for path in sorted((tmp_path / "basemaps").rglob("*.html")):
        checker = _parse(path.read_text())
        _assert_only_known_hosts(checker.srcs, extra_hosts=publisher_hosts)


# --- the compact chip picker + compare mode (2026-12-18 rework) ------------
#
# The fat 3-up card grid (one <h2> per family, one multi-line <a> card per
# style) is gone; these tests pin what replaced it: single-line name-only
# chips grouped by a family switch, a left AND a right picker (the right
# one for Swipe/Side-by-side), a fixed description line per side, and the
# map stage/mode-switch/swipe-divider markup site.js's initBasemapCompare
# drives. See docs/superpowers/specs/2026-12-17-basemaps-pages-design.md
# and the coordinator's 2026-12-18 compare-mode brief.


def test_index_has_no_per_family_heading_or_old_card_markup(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    # No per-family <h2> any more -- only "Compare styles" plus the
    # basemaps-docs brief's usage/customization sections (correction 2),
    # which are static prose, present regardless of what this build's
    # manifest publishes.
    assert _headings(text) == [
        "Compare styles",
        "Using a style directly",
        "Customizing a style's cartography",
    ]
    # The old per-style card and its three-part contents are gone outright.
    assert "basemap-card" not in text
    assert "See this style's own page" not in text
    # Replaced by name-only chips.
    assert "basemap-chip" in text
    assert text.count("basemap-chip-row") >= 2  # left picker: at least Portolan + Protomaps.


def test_index_has_both_a_left_and_a_right_picker_right_hidden_by_default(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    left = re.search(r'<div class="basemap-picker" data-basemap-picker="left"[^>]*>', text)
    right = re.search(r'<div class="basemap-picker" data-basemap-picker="right"[^>]*>', text)
    assert left and right
    assert "hidden" not in left.group(0)
    assert "hidden" in right.group(0)


def test_every_chip_is_a_real_link_to_its_own_detail_page_on_both_sides(tmp_path):
    # The bug this must never reintroduce (brief item 1): the selected
    # chip must still be a real, working <a href>, on both the left and
    # the right picker, not just the unselected ones.
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    for side in ("left", "right"):
        for style_name in full["basemaps"]["protomaps"]["styles"]:
            match = re.search(
                rf'<a class="basemap-chip[^"]*"\s+href="(/basemaps/{re.escape(style_name)}/)"'
                rf'\s+data-basemap-switch="{side}"',
                text,
            )
            assert match, f"{side} picker: no working link chip for {style_name!r}"


def test_each_side_has_exactly_one_active_chip_with_aria_current(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    for side in ('"left"', '"right"'):
        chips_for_side = re.findall(
            r'<a class="basemap-chip([^"]*)"[^>]*data-basemap-switch=' + side, text
        )
        active = [c for c in chips_for_side if "is-active" in c]
        assert len(active) == 1, f"{side}: expected exactly one active chip, got {active}"
    assert text.count('aria-current="true"') == 2  # one per side.


def test_right_pickers_default_style_differs_from_the_lefts(tmp_path):
    # Brief: "Default the right-hand style to something visibly different
    # from the left so the feature demonstrates itself on first use."
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    left_match = re.search(
        r'<a class="basemap-chip is-active"[^>]*data-basemap-switch="left"[^>]*'
        r'data-style-name="([^"]+)"',
        text,
    )
    right_match = re.search(
        r'<a class="basemap-chip is-active"[^>]*data-basemap-switch="right"[^>]*'
        r'data-style-name="([^"]+)"',
        text,
    )
    assert left_match and right_match
    assert left_match.group(1) != right_match.group(1)


def test_description_line_is_fixed_and_present_once_per_side(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    for side in ("left", "right"):
        assert f'data-basemap-description-text="{side}"' in text
        assert f'data-basemap-description-link="{side}"' in text


def test_mode_switch_and_map_stage_markup_present(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert "data-basemap-mode-switch" in text
    for mode in ("single", "swipe", "side"):
        assert f'data-basemap-mode="{mode}"' in text
    assert "data-basemap-stage" in text
    assert 'id="basemap-switcher-map-right"' in text
    assert "data-basemap-swipe-divider" in text
    assert 'role="slider"' in text


def test_both_maps_carry_imagery_attributes_when_hybrid_is_published(tmp_path):
    # Item 3 of the brief: the index's right-hand map must be able to show
    # imagery under portolan-hybrid exactly like the left one and the
    # detail page already do.
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert text.count(f'data-imagery-tile-url="{pages.HYBRID_IMAGERY["tile_url"]}"') == 2


def test_index_maps_name_every_published_overlay_for_the_client(tmp_path):
    # site.js decides whether to put stand-in imagery under the style it is
    # about to show by testing the name against data-overlay-styles. It used
    # to compare against the literal "portolan-hybrid", so the second overlay
    # drew its lines and labels over nothing while the page still carried
    # the imagery attribution. Both of the index's maps need the list, for the same
    # reason both carry the data-imagery-* block.
    full = _basemaps_full(extra_styles=["portolan-paper", "portolan-paper-hybrid"])
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    expected = 'data-overlay-styles="portolan-hybrid portolan-paper-hybrid"'
    assert text.count(expected) == 2
    # A ground style published alongside them is not in the list.
    assert "portolan-paper " not in expected


def test_index_maps_carry_no_overlay_list_without_an_overlay(tmp_path):
    # The attribute travels with the data-imagery-* block: a page that can never
    # show imagery must not carry imagery config, per the CSP pairing that
    # _basemaps_index_context's own comment describes.
    full = _basemaps_full()
    full["basemaps"]["protomaps"]["styles"] = [
        name
        for name in full["basemaps"]["protomaps"]["styles"]
        if not basemapmeta.is_overlay_style(name)
    ]
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert "data-overlay-styles" not in text
    assert "data-imagery-tile-url" not in text


def test_index_names_every_published_overlay_in_its_overlay_warning(tmp_path):
    # The paragraph telling a reader that an overlay shows nothing on its own
    # named one style by hand. With two published it has to name both, or the
    # second one's readers are told nothing.
    full = _basemaps_full(extra_styles=["portolan-paper", "portolan-paper-hybrid"])
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    warning = text.split("are overlay-only")[0].rsplit("<p>", 1)[-1]
    assert "portolan-hybrid" in warning
    assert "portolan-paper-hybrid" in warning
    # The template builds this sentence out of {% %} tags, and trim_blocks
    # eats the newline after each one, so a tag on its own line glues the
    # words around it ("portolan-paper-hybridare overlay-only"). Check the
    # rendered words, not just the names.
    assert "</code> are overlay-only" in text
    assert "<code>portolan-hybrid</code> and <code>portolan-paper-hybrid</code>" in text


def test_index_counts_the_flavors_it_claims_to_have(tmp_path):
    # This prose said "five portolan-* colour flavors" on the day a seventh
    # shipped. It is counted from STYLE_META now, so it cannot say five again
    # while seven exist.
    full = _basemaps_full(extra_styles=["portolan-paper", "portolan-paper-hybrid"])
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert basemapmeta.family_style_count("portolan") == 7
    assert "seven <code>portolan-*</code>" in text
    assert "five <code>protomaps-*</code>" in text


def test_index_structural_checker_finds_no_problems(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    assert checker.on_attrs == []
    assert checker.javascript_urls == []


# --- /basemaps/openlayers/: the same styles in a second renderer -----------
#
# The page exists because "these styles are plain MapLibre style documents,
# not MapLibre-only" is a claim this service makes, and a reader should be
# able to check it rather than take it. Its own browser-level check -- that
# the styles really do draw in headless Chromium through ol-mapbox-style --
# lives in tests/openlayers/; what is asserted here is only what Python can
# know: the page is written, it is written for every style, it carries the
# pinned CDN assets with their SRI hashes, and it widens nothing.


def _openlayers_page(tmp_path) -> str:
    return (tmp_path / "basemaps" / "openlayers" / "index.html").read_text()


def test_openlayers_page_is_always_written(built_pages):
    # Same rule as the landing page: written even by a build that publishes
    # no basemaps at all, so the link to it from /basemaps/ is never dead.
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "basemaps" / "openlayers" / "index.html").read_text()
    assert "No basemap styles are published yet" in text


def test_openlayers_page_lists_every_published_style_as_a_switch(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    for style_name in full["basemaps"]["protomaps"]["styles"]:
        assert f'data-style-name="{style_name}"' in text
        assert f"{PUBLIC_BASE}/basemaps/styles/{style_name}.json" in text
        # Every switch is a real link to that style's own page first, so the
        # page is usable with no JavaScript at all.
        assert f'href="/basemaps/{style_name}/"' in text
    # One switch per style and no more (the map div's own `data-ol-switcher`
    # attribute is a different name, deliberately -- site.js selects the
    # switches by `[data-ol-switch]` and would otherwise pick up the map).
    assert text.count('data-style-name="') == len(full["basemaps"]["protomaps"]["styles"])


def test_openlayers_page_defaults_to_the_recommended_style(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    assert pages.OPENLAYERS_DEFAULT_STYLE_NAME in basemapmeta.STYLE_META
    assert f'data-default-style-name="{pages.OPENLAYERS_DEFAULT_STYLE_NAME}"' in text
    assert (
        'data-default-style-url="'
        f'{PUBLIC_BASE}/basemaps/styles/{pages.OPENLAYERS_DEFAULT_STYLE_NAME}.json"' in text
    )


def test_openlayers_page_falls_back_when_the_recommended_style_is_unpublished(tmp_path):
    full = _basemaps_full()
    full["basemaps"]["protomaps"]["styles"] = [
        name
        for name in full["basemaps"]["protomaps"]["styles"]
        if name != pages.OPENLAYERS_DEFAULT_STYLE_NAME
    ]
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    assert f'data-default-style-name="{pages.OPENLAYERS_DEFAULT_STYLE_NAME}"' not in text
    # The first style in the same family order /basemaps/ itself uses.
    assert 'data-default-style-name="portolan-positron"' in text


def test_openlayers_page_carries_the_pinned_cdn_assets_with_sri(tmp_path):
    # The whole reason this page can exist under a no-inline-script CSP: two
    # pinned, integrity-checked classic scripts from the one allowed CDN
    # origin, plus ol's stylesheet. A floating version here would be worse
    # than useless -- ol <= 10.4.x renders these styles blank.
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    for url, integrity in (
        (pages.OL_JS_URL, pages.OL_JS_INTEGRITY),
        (pages.OL_CSS_URL, pages.OL_CSS_INTEGRITY),
        (pages.OLMS_JS_URL, pages.OLMS_JS_INTEGRITY),
    ):
        assert f'"{url}"' in text
        assert f'integrity="{integrity}"' in text
        assert url.startswith(f"{pages.CDN_ORIGIN}/")
        assert integrity.startswith("sha384-")
    # An exact pin, not a range or a major-version alias.
    assert f"ol@{pages.OL_VERSION}/" in pages.OL_JS_URL
    assert f"ol-mapbox-style@{pages.OLMS_VERSION}/" in pages.OLMS_JS_URL
    assert tuple(int(part) for part in pages.OL_VERSION.split(".")[:2]) >= (10, 5)


def test_openlayers_page_keeps_the_strict_csp_and_loads_no_third_party_host(tmp_path):
    # Unlike the landing and hybrid detail pages, this one shows
    # portolan-hybrid over a plain dark panel rather than raster imagery, so it
    # needs no widening at all: default-src 'none', connect-src 'self'.
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    csp = _csp_of(_openlayers_page(tmp_path))
    assert csp == pages.CSP_CONTENT
    assert csp == pages.CSP_CONTENT
    assert "connect-src 'self';" in csp
    assert pages.CDN_ORIGIN in csp


def test_openlayers_page_passes_the_city_view_as_data_attributes(tmp_path):
    # Zoom has to stay >= 12 or the page shows a reader nothing about the
    # one thing it exists for: symbol-placement:line labels, which is where
    # OpenLayers used to break (roads_labels_major is minzoom 11).
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    assert pages.OPENLAYERS_VIEW["zoom"] >= 12
    for key in ("lon", "lat", "zoom"):
        assert f'data-view-{key}="{pages.OPENLAYERS_VIEW[key]}"' in text


def test_openlayers_page_marks_the_hybrid_style_overlay_only_and_says_so(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    hybrid_card = re.search(r"<a [^>]*data-style-name=\"portolan-hybrid\"[^>]*>", text)
    assert hybrid_card, "no portolan-hybrid switch on the page"
    assert 'data-overlay-only="true"' in hybrid_card.group(0)
    # Only the hybrid style is overlay-only; nothing else gets the backdrop.
    assert text.count('data-overlay-only="true"') == 1
    assert "no background, no land fill" in text


def test_openlayers_page_has_no_inline_script_and_no_structural_problems(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = _openlayers_page(tmp_path)
    checker = _parse(text)
    assert checker.errors == []
    assert checker.on_attrs == []
    assert checker.javascript_urls == []
    # Every <script> on the page is a src= script (CSP has no
    # 'unsafe-inline' and no nonce, so an inline one would simply not run).
    assert checker.scripts
    for script in checker.scripts:
        assert script.get("src"), script
    assert "data-ol-switcher" in text


# --- llms.txt: real basemap style names and zoom range ----------------------


def test_llms_txt_lists_every_published_basemap_style_with_its_zoom_range(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "llms.txt").read_text()
    for name in (
        "portolan-positron",
        "portolan-light",
        "portolan-bright",
        "portolan-dark",
        "portolan-hybrid",
        "protomaps-light",
        "protomaps-dark",
        "protomaps-white",
        "protomaps-grayscale",
        "protomaps-black",
    ):
        assert f"[{name}]({pages.documents.ENDPOINTS['basemap_style'].format(name=name)})" in text
        assert "zoom 0\u201315" in text
        assert f"/basemaps/styles/{name}.json" in text
    # The withdrawn Overture styles are named only as a prose gotcha, never
    # as a live link alongside the real ones.
    assert "/basemaps/styles/overture-" not in text


def test_llms_txt_names_the_hybrid_imagery_licence_and_url_verbatim(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "llms.txt").read_text()
    assert pages.HYBRID_IMAGERY["attribution"] in text
    assert pages.HYBRID_IMAGERY["license_url"] in text
    assert pages.HYBRID_IMAGERY["tile_url"] in text
    # An agent reading this file must not be told the old, wrong thing:
    # that the overlay styles' imagery is non-commercial and cannot be
    # reused. It is Copernicus data, and it can.
    assert "Copernicus" in text
    assert "non-commercial" not in text.lower()
    assert "CC BY-NC-SA" not in text


def test_llms_txt_names_no_published_basemaps_when_none_are_built(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "llms.txt").read_text()
    assert "(none published yet" in text


def test_basemaps_index_links_the_openlayers_page(tmp_path):
    full = _basemaps_full()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "basemaps" / "index.html").read_text()
    assert 'href="/basemaps/openlayers/"' in text


# /basemaps/ gives the customizer a visible entry point (2026-12-18)


def test_the_basemaps_index_links_the_customizer_outside_a_paragraph(
    built_pages,
) -> None:
    """Before this the customizer was reachable only from two inline links
    buried in body paragraphs, so a reader scanning the page never learned
    the styles were editable at all.
    """
    out_dir, _full, _gateway = built_pages
    basemaps_index_html = (out_dir / "basemaps" / "index.html").read_text()
    assert 'class="basemap-cta-row"' in basemaps_index_html
    assert (
        '<a class="basemap-cta basemap-cta-primary" href="/basemaps/customize/">'
        in basemaps_index_html
    )
    assert '<a class="basemap-cta" href="/basemaps/openlayers/">' in basemaps_index_html


def test_the_customize_font_picker_opts_out_of_form_restoration(tmp_path) -> None:
    """site.js sets this control from the loaded style's own font token.

    Without `autocomplete="off"` Chrome restores the previously chosen
    value on a reload or back-navigation, so the picker can name a family
    the map is not drawing -- seen in production on 2026-12-18 reading
    Inter over a Nunito map.
    """
    pages.write_pages(tmp_path, _basemaps_full())
    html = (tmp_path / "basemaps" / "customize" / "index.html").read_text()
    assert 'data-font-select autocomplete="off"' in html


def test_the_openlayers_map_has_a_class_that_gives_it_a_height(tmp_path) -> None:
    """The OpenLayers page shipped with a 0x0 map div.

    It carried `basemap-switcher-map`, which site.css sizes only through
    `.basemap-map-stage .basemap-switcher-map`. That stage wrapper is the
    index page's compare machinery; this page has one map and no compare,
    so the rule never matched and the div collapsed. OpenLayers rendered
    into a box with no height, so the page showed cards and no map.
    """
    pages.write_pages(tmp_path, _basemaps_full())
    html = (tmp_path / "basemaps" / "openlayers" / "index.html").read_text()
    css = (tmp_path / "assets" / "site.css").read_text()

    assert 'id="basemaps-openlayers-map" class="basemap-detail-map"' in html
    # The class must be one that sizes itself, with no ancestor required.
    assert "\n.basemap-detail-map {" in css
    # And the page must NOT rely on the stage-scoped rule it cannot satisfy.
    assert 'id="basemaps-openlayers-map" class="basemap-switcher-map"' not in html


def test_the_overlay_only_background_still_reaches_the_openlayers_map(
    tmp_path,
) -> None:
    """The dark panel portolan-hybrid is drawn against must actually apply.

    CSS fails silently. This rule was `.basemap-switcher-map.is-overlay-only`
    and the map element's layout class changed, so the selector matched
    nothing: no error, it simply stopped applying. portolan-hybrid publishes
    no background layer of its own, so in light mode its white roads and
    labels would have been drawn on the page's white background.

    Checked against the element site.js actually toggles the class on,
    rather than "does any page carry this class" -- the looser form passes
    while the rule is dead here, because the index page still carries the
    old layout class.
    """
    pages.write_pages(tmp_path, _basemaps_full())
    css = re.sub(r"/\*.*?\*/", " ", (tmp_path / "assets" / "site.css").read_text(), flags=re.S)
    js = (tmp_path / "assets" / "site.js").read_text()
    html = (tmp_path / "basemaps" / "openlayers" / "index.html").read_text()

    # site.js toggles the state class on this element and no other.
    assert 'classList.toggle("is-overlay-only"' in js
    match = re.search(r'<div id="basemaps-openlayers-map"[^>]*class="([^"]*)"', html) or re.search(
        r'<div id="basemaps-openlayers-map" class="([^"]*)"', html
    )
    assert match is not None, "the OpenLayers map element moved or lost its class"
    classes = set(match.group(1).split())

    # Every selector that sets the overlay background, as written in the CSS.
    selectors = re.findall(r"([^{}]*)\{[^{}]*background:\s*#1c1c1e", css)
    assert selectors, "the overlay-only background rule is gone entirely"

    def reaches(selector: str) -> bool:
        """Can this selector match the map element carrying is-overlay-only?"""
        for part in selector.split(","):
            part = part.strip().split("/*")[0].strip()
            if not part.endswith(".is-overlay-only"):
                continue
            prefix = part[: -len(".is-overlay-only")].strip()
            if prefix == "":
                return True  # state-only: always reaches it
            if prefix.startswith(".") and prefix[1:] in classes:
                return True
            if prefix == "#basemaps-openlayers-map":
                return True
        return False

    assert any(reaches(selector) for selector in selectors), (
        "no overlay-only rule can match the OpenLayers map element "
        f"(its classes are {sorted(classes)}); portolan-hybrid would draw "
        "white-on-white in light mode"
    )
