"""Unit and HTML-smoke tests for ``pages.py`` (contracts.md §8 last two
bullets; task-6 brief part C).

The smoke tests parse every generated page with a small ``html.parser``
subclass (``_TagBalanceChecker``) that fails on an unbalanced tag, then
check the specific safety properties the brief calls out: every tileset ID
present, the publisher URL present, only known hosts in ``src``/``href``,
no ``on*=`` handler, no ``javascript:`` URL, and no inline ``<script>``
(every ``<script>`` tag here has a ``src``).
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from _manifest_fixtures import NOW_ISO, PUBLIC_BASE, build_full_and_gateway

from portolan_tiles_sync import documents, pages, sanitize

VOID_ELEMENTS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


class _TagBalanceChecker(HTMLParser):
    """Fails (via ``errors``) on a start tag with no matching end tag, or an
    end tag with no matching open one -- a minimal, dependency-free
    stand-in for html5lib's full validation (task-6 brief part C note)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.on_attrs: list[tuple[str, str]] = []
        self.javascript_urls: list[str] = []
        self.scripts: list[dict[str, str | None]] = []
        self.anchors: list[dict[str, str | None]] = []
        self.srcs: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        for name, value in attrs:
            if name.lower().startswith("on"):
                self.on_attrs.append((tag, name))
            if value and value.strip().lower().startswith("javascript:"):
                self.javascript_urls.append(value)
        if tag == "script":
            self.scripts.append(attr_dict)
        if tag == "a":
            self.anchors.append(attr_dict)
        for key in ("src", "href"):
            if attr_dict.get(key):
                self.srcs.append(attr_dict[key])
        if tag not in VOID_ELEMENTS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID_ELEMENTS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unbalanced end tag </{tag}> (stack: {self.stack})")
            return
        self.stack.pop()

    def close(self):
        super().close()
        if self.stack:
            self.errors.append(f"unclosed tags at end of document: {self.stack}")


def _parse(html: str) -> _TagBalanceChecker:
    checker = _TagBalanceChecker()
    checker.feed(html)
    checker.close()
    return checker


ALLOWED_HOSTS = {
    "tiles.portolan-sdi.org",
    "unpkg.com",
    "browser.portolan-sdi.org",
    # basemaps/index.html's one-sentence Overture status note links to the
    # tracking issue (basemapmeta.OVERTURE_TRACKING_ISSUE_URL) on every
    # build, regardless of what basemaps the manifest publishes.
    "github.com",
    # portolan-hybrid's pages link the EOX imagery's licence text itself
    # (pages.EOX_IMAGERY["license_url"]) as a real <a href> -- the one EOX
    # fact shown as a link rather than plain text, since it is the licence
    # a reader actually needs to go read. This is a navigation link, not a
    # resource load, so it is not in CSP_CONTENT_WITH_EOX's img-src/
    # connect-src (that widening is for tiles.maps.eox.at only); it only
    # needs acknowledging here.
    "creativecommons.org",
}


def _publisher_hosts(full: dict) -> set[str]:
    """Every host this fixture's own data legitimately points at -- the
    "publisher hosts" the brief says are expected in src/href alongside
    PUBLIC_BASE and the pinned CDN."""
    from urllib.parse import urlsplit

    hosts = set()
    for record in full.get("tilesets", {}).values():
        hosts.add(urlsplit(record["href"]).hostname)
    for entry in full.get("catalogs", {}).values():
        if entry.get("catalog_url"):
            hosts.add(urlsplit(entry["catalog_url"]).hostname)
    for record in full.get("styles", {}).values():
        if record.get("source_href"):
            hosts.add(urlsplit(record["source_href"]).hostname)
    return {h for h in hosts if h}


def _assert_only_known_hosts(urls: list[str], *, extra_hosts: set[str]) -> None:
    from urllib.parse import urlsplit

    allowed = ALLOWED_HOSTS | extra_hosts
    for url in urls:
        if url.startswith("#"):
            continue
        parsed = urlsplit(url)
        if not parsed.scheme:
            # relative/root-relative: must not escape via backslash or "..".
            assert "\\" not in url, url
            assert ".." not in url, url
            continue
        assert parsed.hostname in allowed, f"unexpected host in {url!r}"


def _assert_valid_relative_links(html_text: str) -> None:
    for href in re.findall(r'href="(/[^"]*)"', html_text):
        assert "\\" not in href, href
        assert ".." not in href, href
        assert "//" not in href[1:], href  # no empty segment past the leading slash


# --- shared fixture ----------------------------------------------------------


@pytest.fixture
def built_pages(tmp_path):
    full, gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    return tmp_path, full, gateway


# --- generic page shape: every page -------------------------------------------


def _all_html_files(out_dir: Path) -> list[Path]:
    return sorted(out_dir.rglob("*.html"))


# task-15 brief: the catalog page's new "Rasters" section (contracts.md
# §18) -- a ready-to-paste tile URL template and the preset list.
def test_catalog_page_shows_a_raster_tile_url_and_the_preset_list(tmp_path):
    full, _gateway = build_full_and_gateway()
    full = dict(full)
    full["rasters"] = {
        "unosat/cog-asset": {
            "catalog": "unosat",
            "collection_id": "cog-asset",
            "collection_href": "https://registry.example.com/collection.json",
            "title": "A COG Raster",
            "description": None,
            "kind": "cog",
            "asset_key": "data",
            "variable": None,
            "href": "https://unosat.example.org/data/cog.tif",
            "read_url": "https://unosat.example.org/data/cog.tif",
            "size": 1,
            "etag": '"e"',
            "last_modified": None,
            "crs": "EPSG:3857",
            "bounds": None,
            "minzoom": 7,
            "maxzoom": 18,
            "band_count": 3,
            "dtype": "uint8",
            "nodata": None,
            "overview_count": 11,
            "levels": None,
            "presets": {"natural": {"title": None, "source": "rgb", "bidx": [1, 2, 3]}},
            "attribution": None,
            "license": None,
            "status": "ok",
            "first_seen": NOW_ISO,
            "last_ok": NOW_ISO,
            "last_probed": NOW_ISO,
            "fail_count": 0,
            "fail_reason": None,
            "warnings": [],
        }
    }
    pages.write_pages(tmp_path, full)
    html = (tmp_path / "catalogs" / "unosat" / "index.html").read_text()
    assert f"{PUBLIC_BASE}/raster/unosat/cog-asset/{{preset}}/{{z}}/{{x}}/{{y}}.png" in html
    assert f"{PUBLIC_BASE}/raster/unosat/cog-asset/{{preset}}/tilejson.json" in html
    assert "natural" in html


# --- a temporal raster's time axis on the catalog page ------------------------


def _temporal_raster_record(**overrides: object) -> dict:
    """A ``cog-mosaic`` record carrying a time axis (contracts.md §18's
    ``"t"``), shaped like the Sentinel-2 quarterly mosaics this service
    mirrors: a band group for ``asset_key``, and ``steps`` oldest-first
    with ``default_step`` the newest of them."""
    record: dict = {
        "catalog": "unosat",
        "collection_id": "cog-asset",
        "collection_href": "https://registry.example.com/collection.json",
        "title": "A Quarterly Mosaic",
        "description": None,
        "kind": "cog-mosaic",
        "asset_key": ["B04", "B03", "B02"],
        "variable": None,
        "href": "https://unosat.example.org/data/cog.tif",
        "read_url": "https://unosat.example.org/data/cog.tif",
        "size": 1,
        "etag": '"e"',
        "last_modified": None,
        "crs": "EPSG:3857",
        "bounds": [-180.0, -90.0, 180.0, 90.0],
        "minzoom": 0,
        "maxzoom": 14,
        "band_count": 3,
        "dtype": "uint16",
        "nodata": None,
        "overview_count": 11,
        "levels": None,
        "presets": {"natural": {"title": None, "source": "rgb", "bidx": [1, 2, 3]}},
        "attribution": None,
        "license": None,
        "status": "ok",
        "first_seen": NOW_ISO,
        "last_ok": NOW_ISO,
        "last_probed": NOW_ISO,
        "fail_count": 0,
        "fail_reason": None,
        "warnings": [],
        "steps": ["2024.Q3", "2024.Q4", "2025.Q1"],
        "default_step": "2025.Q1",
    }
    record.update(overrides)
    return record


def _catalog_html_for_rasters(tmp_path: Path, rasters: dict) -> str:
    full, _gateway = build_full_and_gateway()
    full = dict(full)
    full["rasters"] = rasters
    pages.write_pages(tmp_path, full)
    return (tmp_path / "catalogs" / "unosat" / "index.html").read_text()


# The page used to say nothing at all about a record's time axis: every step
# but the default was reachable only by reading §17 and guessing where the
# segment goes. The option now carries the pattern itself, so the picker can
# offer the steps and the page can show a reader the URL to paste.
def test_a_temporal_raster_option_carries_its_step_url_pattern(tmp_path):
    html = _catalog_html_for_rasters(tmp_path, {"unosat/cog-asset": _temporal_raster_record()})
    assert 'data-temporal="1"' in html
    expected = f"{PUBLIC_BASE}/raster/unosat/cog-asset/natural/" + "{step}/{z}/{x}/{y}.png"
    assert f'data-step-tiles-url="{expected}"' in html


def test_a_non_temporal_raster_option_carries_no_time_axis_attributes(tmp_path):
    html = _catalog_html_for_rasters(
        tmp_path,
        {"unosat/cog-asset": _temporal_raster_record(steps=None, default_step=None)},
    )
    assert "data-temporal" not in html
    assert "data-step-tiles-url" not in html


# Mirrors the style picker's own row -- hidden until the selected option has
# something to put in it -- so a catalog with no temporal raster looks exactly
# as it did.
def test_the_catalog_page_ships_a_hidden_step_picker_and_pattern_explainer(tmp_path):
    html = _catalog_html_for_rasters(tmp_path, {"unosat/cog-asset": _temporal_raster_record()})
    assert 'id="step-picker"' in html
    assert 'id="step-picker-row"' in html
    assert 'id="step-pattern"' in html


# --- naming the asset a raster record renders --------------------------------


# Every raster record of one collection inherits that collection's title
# verbatim, so a collection published as several band records read
# identically in the picker and only the preset id told them apart. The
# option now names the record's own asset keys.
def test_a_band_group_option_names_the_bands_it_renders(tmp_path):
    html = _catalog_html_for_rasters(
        tmp_path, {"unosat/cog-asset": _temporal_raster_record()}
    )
    assert (
        "A Quarterly Mosaic &mdash; bands B04, B03, B02 (cog-mosaic, preset natural)"
        in html
    )


def test_a_single_asset_option_names_that_one_asset(tmp_path):
    html = _catalog_html_for_rasters(
        tmp_path,
        {
            "unosat/cog-asset": _temporal_raster_record(
                asset_key="B02", presets={"blue": {"title": None, "bidx": [1]}}
            )
        },
    )
    assert "A Quarterly Mosaic &mdash; asset B02 (cog-mosaic, preset blue)" in html


def test_an_option_for_a_record_with_no_asset_key_reads_as_it_always_did(tmp_path):
    # No asset key and no variable: nothing to name, and the option keeps
    # exactly the text it had before this field existed.
    html = _catalog_html_for_rasters(
        tmp_path, {"unosat/cog-asset": _temporal_raster_record(asset_key=None)}
    )
    assert "A Quarterly Mosaic (cog-mosaic, preset natural)" in html
    assert "&mdash; asset" not in html
    assert "&mdash; bands" not in html


def test_write_pages_produces_the_expected_files(built_pages):
    out_dir, _full, _gateway = built_pages
    assert (out_dir / "index.html").exists()
    assert (out_dir / "catalogs" / "index.html").exists()
    assert (out_dir / "catalogs" / "trimet" / "index.html").exists()
    assert (out_dir / "catalogs" / "unosat" / "index.html").exists()
    assert (out_dir / "catalogs" / "bad-catalog" / "index.html").exists()
    assert (out_dir / "assets" / "site.css").exists()
    assert (out_dir / "assets" / "site.js").exists()
    assert (out_dir / "stats" / "index.html").exists()
    assert (out_dir / "assets" / "stats.js").exists()


def test_write_pages_includes_stats_in_the_written_keys_and_nav(built_pages):
    out_dir, _full, _gateway = built_pages
    result = pages.write_pages(out_dir, _full)
    assert "stats/index.html" in result.keys
    assert "assets/stats.js" in result.keys
    for key in ("index.html", "catalogs/index.html"):
        html_text = (out_dir / key).read_text()
        assert 'href="/stats/"' in html_text


def test_stats_page_structural_hooks_present(built_pages):
    out_dir, _full, _gateway = built_pages
    html_text = (out_dir / "stats" / "index.html").read_text()
    for hook_id in (
        "stats-totals",
        "stats-map",
        "stats-edges-toggle",
        "stats-sparkline",
        "stats-datasets-body",
        # Added by the design pass: the ranked edge list, the
        # "show all"/"show top" control, the generated-at line and the
        # heat-ramp legend's maximum.
        "stats-edges-list",
        "stats-datasets-more",
        "stats-updated",
        "stats-legend-max",
    ):
        assert f'id="{hook_id}"' in html_text
    assert "/assets/stats.js" in html_text
    # Plainly worded privacy/operator-testing note (usage-stats spec).
    assert "operator testing" in html_text.lower() or "no per-user" in html_text.lower()


def test_stats_page_labels_its_table_chart_and_map_for_assistive_tech(built_pages):
    out_dir, _full, _gateway = built_pages
    html_text = (out_dir / "stats" / "index.html").read_text()
    # The datasets table names its own heading and sub-line.
    assert 'aria-labelledby="stats-datasets-heading"' in html_text
    assert 'aria-describedby="stats-datasets-sub"' in html_text
    # The map is a labelled region, not an unlabelled <div> of canvas.
    assert 'id="stats-map"' in html_text
    assert 'role="region"' in html_text
    # Column headers are scoped.
    assert 'scope="col"' in html_text


def test_stats_page_asks_for_a_dark_basemap_when_one_is_built(tmp_path):
    full, _gateway = build_full_and_gateway()
    full["basemaps"] = {
        "protomaps": {
            "build": "2026-11-20",
            "read_url": "https://example.org/protomaps.pmtiles",
            "version": "abc123abc123",
            "header": {},
            "attribution": "OpenStreetMap contributors",
            "license": "ODbL",
            "styles": ["protomaps-light", "protomaps-dark"],
        }
    }
    pages.write_pages(tmp_path, full)
    stats_text = (tmp_path / "stats" / "index.html").read_text()
    assert f'data-basemap-url="{PUBLIC_BASE}/basemaps/styles/protomaps-dark.json"' in stats_text
    # ...while the catalog preview keeps the light one it has always used.
    catalog_text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert f'data-basemap-url="{PUBLIC_BASE}/basemaps/styles/protomaps-light.json"' in catalog_text


def test_stats_page_prefers_portolan_dark_over_protomaps_dark(tmp_path):
    # ``STATS_BASEMAP_STYLE_NAMES`` leads with ``portolan-dark``, which is
    # the style built for this job: measured against each style's own
    # ``earth`` fill its label colours sit at 5.7-9.7x contrast where
    # ``protomaps-dark`` manages 1.5-3.8x, and it draws water darker than
    # land rather than lighter. The test above proves an *unbuilt* first
    # preference is skipped; this one proves the order itself, so that
    # reordering the tuple back -- or dropping portolan-dark -- cannot pass
    # in silence.
    full, _gateway = build_full_and_gateway()
    full["basemaps"] = {
        "protomaps": {
            "build": "2026-11-20",
            "read_url": "https://example.org/protomaps.pmtiles",
            "version": "abc123abc123",
            "header": {},
            "attribution": "OpenStreetMap contributors",
            "license": "ODbL",
            "styles": ["protomaps-light", "protomaps-dark", "portolan-dark"],
        }
    }
    pages.write_pages(tmp_path, full)
    stats_text = (tmp_path / "stats" / "index.html").read_text()
    assert f'data-basemap-url="{PUBLIC_BASE}/basemaps/styles/portolan-dark.json"' in stats_text
    assert "protomaps-dark.json" not in stats_text


def test_stats_page_takes_no_basemap_rather_than_a_light_one(tmp_path):
    # A light basemap under the heat layer would wash it out, so the hero
    # keeps its plain dark canvas instead (stats.js draws a graticule).
    full, _gateway = build_full_and_gateway()
    full["basemaps"] = {
        "protomaps": {
            "build": "2026-11-20",
            "read_url": "https://example.org/protomaps.pmtiles",
            "version": "abc123abc123",
            "header": {},
            "attribution": "OpenStreetMap contributors",
            "license": "ODbL",
            "styles": ["protomaps-light"],
        }
    }
    pages.write_pages(tmp_path, full)
    assert "data-basemap-url" not in (tmp_path / "stats" / "index.html").read_text()


def test_every_page_is_tag_balanced_and_has_no_unsafe_constructs(built_pages):
    out_dir, _full, _gateway = built_pages
    for path in _all_html_files(out_dir):
        text = path.read_text()
        checker = _parse(text)
        assert checker.errors == [], f"{path}: {checker.errors}"
        assert checker.on_attrs == [], f"{path}: on*= handlers: {checker.on_attrs}"
        assert checker.javascript_urls == [], f"{path}: javascript: urls"
        for script in checker.scripts:
            assert script.get("src"), f"{path}: inline <script> with no src: {script}"
        _assert_valid_relative_links(text)


def test_every_page_has_strict_csp_meta_tag(built_pages):
    out_dir, _full, _gateway = built_pages
    for path in _all_html_files(out_dir):
        text = path.read_text()
        match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', text)
        assert match, f"{path}: missing CSP meta tag"
        # The HTML source may entity-escape "'" (e.g. &#39;); browsers
        # decode attribute values before evaluating the policy, so the
        # check below compares against the decoded form too.
        import html as _html

        csp = _html.unescape(match.group(1))
        assert "default-src 'none'" in csp
        assert "connect-src 'self'" in csp
        assert "worker-src blob:" in csp
        assert "img-src 'self' data: blob:" in csp
        # review fix round 1, item 5.
        assert "child-src blob:" in csp
        assert "base-uri 'none'" in csp
        assert "form-action 'none'" in csp


def test_jinja_environment_has_autoescape_unconditionally_true():
    # review fix round 1, item 5: autoescape=True, not select_autoescape,
    # so a future template with a non-.html extension can never slip
    # through un-escaped.
    env = pages._environment()
    assert env.autoescape is True


def test_only_known_hosts_appear_in_src_or_href(built_pages):
    out_dir, full, _gateway = built_pages
    publisher_hosts = _publisher_hosts(full)
    for path in _all_html_files(out_dir):
        checker = _parse(path.read_text())
        _assert_only_known_hosts(checker.srcs, extra_hosts=publisher_hosts)


# --- index.html ----------------------------------------------------------------


def test_index_page_mentions_no_server_required_and_links_catalogs(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "index.html").read_text()
    assert re.search(r"convenience\s+layer", text, re.IGNORECASE)
    assert 'href="/catalogs/"' in text


# --- catalogs/index.html ---------------------------------------------------


def test_catalogs_index_lists_every_catalog(built_pages):
    out_dir, full, _gateway = built_pages
    text = (out_dir / "catalogs" / "index.html").read_text()
    for catalog_id in full["catalogs"]:
        assert catalog_id in text


# --- catalogs/{catalog}/index.html ------------------------------------------


def test_catalog_detail_page_lists_eligible_tileset_ids(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "trimet/roads" in text
    assert "trimet/stops" in text  # degraded: still eligible
    # not eligible for the page:
    assert "trimet/old-routes" not in text
    assert "trimet/retired-layer" not in text


def test_catalog_detail_page_shows_publisher_source_url(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "https://trimet.example.org/data/roads.pmtiles" in text


def test_catalog_page_shows_the_wmts_and_ogc_urls_and_a_rendered_tile_url(built_pages):
    # task-15 brief: the catalog page advertises the new WMTS/OGC
    # endpoints and at least one example rendered-tile URL.
    out_dir, full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert documents.ENDPOINTS["wmts_capabilities"].format(catalog="trimet") in text
    assert documents.ENDPOINTS["ogc_landing"].format(catalog="trimet") in text
    catalog_doc = documents.build_catalog_index("trimet", full)
    entry = next(t for t in catalog_doc["tilesets"] if t["id"] == "trimet/roads")
    rendered_url = next(iter(entry["rendered_urls"].values()))
    assert rendered_url in text


def test_catalog_detail_page_truncates_a_long_source_url_as_link_text(tmp_path):
    # review fix round 3, item 1d: a URL longer than 200 characters is
    # shown truncated as link TEXT; the href keeps the full URL so the
    # link still works.
    full, _gateway = build_full_and_gateway()
    long_path = "a" * 2000
    long_url = f"https://trimet.example.org/data/{long_path}.pmtiles"
    full["tilesets"]["trimet/roads"]["href"] = long_url
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    source_links = [a for a in checker.anchors if a.get("href") == long_url]
    assert source_links, "the full URL must still be the href"
    match = re.search(r'<a href="' + re.escape(long_url) + r'"[^>]*>([^<]+)</a>', text)
    assert match, "source link not found"
    assert len(match.group(1)) == 201
    assert match.group(1).endswith("…")


def test_catalog_detail_page_shows_attribution_and_license(built_pages):
    # review fix round 1, item 5 (attribution/license shown at all); review
    # fix round 2, item 4 (the characters shown match the client exactly,
    # not double-escaped): sanitize.decode_plain_attribution_entities
    # reverses plain_attribution's own entity escaping before handing the
    # text to the template, so Jinja's single autoescape pass produces
    # "&amp;" in the raw HTML source (rendering as a plain "&"), never the
    # double-escaped "&amp;amp;" -- and never by marking anything "safe".
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "Some Publisher &amp; Co." in text


def test_attribution_with_literal_entity_text_never_becomes_a_real_tag(tmp_path):
    # review fix round 3, item 2: a publisher attribution that is
    # literally the text "&lt;script&gt;alert(1)&lt;/script&gt;" (no real
    # "<"/">" characters, just text that happens to look like entities)
    # must render as that same inert text, never as a real <script> tag
    # -- which the old, recursive decode_plain_attribution_entities
    # (chained .replace() calls) would have produced.
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["attribution"] = "&lt;script&gt;alert(1)&lt;/script&gt;"
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    assert "<script>alert(1)</script>" not in text
    # the HTML source should carry the text, double-escaped exactly once
    # by Jinja on top of plain_attribution's own single escaping of the
    # literal "&"s in "&lt;"/"&gt;": "&amp;lt;script&amp;gt;...".
    assert "&amp;lt;script&amp;gt;alert(1)&amp;lt;/script&amp;gt;" in text
    assert "&amp;amp;" not in text
    assert "CC-BY-4.0" in text


def test_catalog_detail_page_shows_the_full_layer_list_not_just_default(built_pages):
    # review fix round 1, item 2: "Layers" shows the full vector_layers id
    # list (here, just "roads", same as default_layers in the fixture --
    # a dedicated fixture with a non-default extra layer pins the
    # distinction precisely in test_documents.py; this just pins that the
    # page reads from "layers").
    out_dir, _full, _gateway = built_pages
    checker = _parse((out_dir / "catalogs" / "trimet" / "index.html").read_text())
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "roads" in text
    assert checker.errors == []


def test_site_js_shows_the_same_facts_as_the_server_rendered_section(built_pages):
    # review fix round 1, item 4: a structural check (no browser) that
    # assets/site.js's client-side renderer presents every fact label the
    # server template shows for a tileset section. Pulls the labels
    # straight from the rendered page's first tileset section's <dt>
    # elements, so this breaks the moment the two ever drift apart again.
    out_dir, _full, _gateway = built_pages
    page_text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    section_start = page_text.index("data-tileset-section")
    section_end = page_text.index("</section>", section_start)
    section_html = page_text[section_start:section_end]
    dt_labels = re.findall(r"<dt>([^<]+)</dt>", section_html)
    assert set(dt_labels) == {
        "Zoom range",
        "Layers",
        "Tile URL",
        "TileJSON",
        "Rendered tile URL",
        "Styles",
        "Attribution",
        "License",
        "Publisher source (original archive)",
    }
    detail_labels = re.findall(r"<summary>([^<]+)</summary>", section_html)
    assert set(detail_labels) == {"Use in QGIS", "Use in MapLibre", "Use in OpenLayers"}

    js_text = (out_dir / "assets" / "site.js").read_text()
    for label in [*dt_labels, *detail_labels]:
        assert json.dumps(label) in js_text, f"label {label!r} not found in site.js"


def test_catalog_detail_page_layers_differ_from_default_layers_when_they_do(tmp_path):
    full, gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 12},
        {"id": "bridges", "fields": {}, "minzoom": 0, "maxzoom": 12},
    ]
    # default_layers stays just ["roads"] (the fixture default).
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert "roads, bridges" in text  # the full "Layers" row
    # review fix round 2, item 3: layer ids are JSON-encoded in the
    # attribute, not comma-joined (a comma inside an id would otherwise
    # split into bogus source-layer values).
    assert 'data-layers=\'["roads", "bridges"]\'' in text


def test_data_layers_json_encoding_survives_commas_quotes_and_newlines(tmp_path):
    # review fix round 2, item 4: a layer id containing a comma used to
    # split into bogus source-layer values under the old comma-joined
    # attribute; JSON-encoding (parsed with JSON.parse client-side)
    # carries any id through intact, including one with a comma, a
    # double quote, a single quote, "<", and a newline.
    full, gateway = build_full_and_gateway()
    hostile_ids = ["a,b", 'a"b', "a'b", "a<b", "a\nb"]
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": lid, "fields": {}, "minzoom": 0, "maxzoom": 12} for lid in hostile_ids
    ]
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    assert checker.on_attrs == []

    # Extract the data-layers attribute's raw (single-quoted) value and
    # confirm it round-trips through json.loads back to the original ids
    # -- i.e. a real client-side JSON.parse would recover them exactly.
    import html as _html
    import json as _json

    match = re.search(r"data-layers='([^']*)'", text)
    assert match, "data-layers attribute not found"
    decoded_attr = _html.unescape(match.group(1))
    # "a\nb"'s control character is deliberately stripped by
    # sanitize.display_text (item 1), so it survives as "ab"; the other
    # four -- comma, double quote, single quote, "<" -- are not control
    # characters and must round-trip exactly.
    expected = [sanitize.display_text(lid, 200) for lid in hostile_ids]
    assert _json.loads(decoded_attr) == expected
    assert expected == ["a,b", 'a"b', "a'b", "a<b", "ab"]


def test_preview_data_layers_is_empty_for_a_vector_tileset_with_no_known_layers(tmp_path):
    # review fix round 1, item 2: a vector tileset asset-discovered with no
    # pmtiles:layers link carries no known layer ids at all; the preview
    # must never emit a layer with no source-layer (MapLibre rejects that
    # at style validation), so the picker option's data-layers is simply
    # empty and assets/site.js shows "no preview available" instead.
    full, gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["vector_layers"] = []
    full["tilesets"]["trimet/roads"]["default_layers"] = []
    full["tilesets"]["trimet/roads"]["styles"] = []
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert "data-layers='[]'" in text


def test_catalog_detail_page_publisher_link_has_safe_rel(built_pages):
    out_dir, _full, _gateway = built_pages
    checker = _parse((out_dir / "catalogs" / "trimet" / "index.html").read_text())
    publisher_links = [
        a
        for a in checker.anchors
        if a.get("href") == "https://trimet.example.org/data/roads.pmtiles"
    ]
    assert publisher_links, "publisher source URL not rendered as a link"
    for link in publisher_links:
        assert link.get("rel") == "noopener noreferrer nofollow"


def test_catalog_detail_page_shows_rejected_style_notes(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "no layers left" in text


def test_tileset_section_shows_ok_with_notes_style_notes(tmp_path):
    # review fix round 2, item 2: "notes for styles that were rejected or
    # changed" -- an ok_with_notes ("changed") style's own notes must show
    # next to its link inside the tileset section that uses it, not just
    # in the catalog-level "could not use" (rejected-only) list.
    full, _gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    section_start = text.index("data-tileset-section")
    section_end = text.index("</section>", section_start)
    section_html = text[section_start:section_end]
    assert "muted" in section_html  # the ok_with_notes style's id
    assert "sprite dropped" in section_html  # its note


def test_tileset_section_style_notes_on_a_server_rendered_section_match_js_structure(built_pages):
    out_dir, _full, _gateway = built_pages
    checker = _parse((out_dir / "catalogs" / "trimet" / "index.html").read_text())
    assert checker.errors == []  # the new nested <ul class="notes"> stays tag-balanced


def test_catalog_detail_page_flags_invalid_stac(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "bad-catalog" / "index.html").read_text()
    assert "did not validate" in text.lower()


def test_catalog_detail_page_valid_catalog_has_no_stac_notice(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "did not validate" not in text.lower()


def test_page_shows_each_collections_own_style_url_despite_a_bare_id_collision(tmp_path):
    # review fix round 2, item 3: two collections in the same catalog each
    # publish a style with the bare id "default". The rendered page must
    # show each tileset's OWN style URL, never the other one's.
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

    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    # the tileset picker's <option> elements also carry each tilejson_url
    # (as data-tilejson-url) earlier in the page, before the actual
    # <section data-tileset-section> elements -- search from there on.
    sections_start = text.index('id="tileset-sections"')

    def section_for(tileset_id):
        idx = text.index(f"/vector/{tileset_id}/tilejson.json", sections_start)
        start = text.rindex("data-tileset-section", sections_start, idx)
        end = text.index("</section>", idx)
        return text[start:end]

    roads_section = section_for("trimet/roads")
    signals_section = section_for("trimet/signals")
    assert f"{PUBLIC_BASE}/styles/trimet/roads/default.json" in roads_section
    assert f"{PUBLIC_BASE}/styles/trimet/signals/default.json" not in roads_section
    assert f"{PUBLIC_BASE}/styles/trimet/signals/default.json" in signals_section
    assert f"{PUBLIC_BASE}/styles/trimet/roads/default.json" not in signals_section


def test_maplibre_snippet_key_order_matches_what_site_js_would_produce(built_pages):
    # review fix round 1, item 4 (parity, discovered while implementing
    # it): Python's json.dumps(sort_keys=True) would put "tileSize" before
    # "type"/"url" for a raster tileset, but JS's JSON.stringify preserves
    # insertion order -- so the server and client snippets must agree on
    # a fixed key order instead of either language's default sort.
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "unosat" / "index.html").read_text()
    maplibre_start = text.index("Use in MapLibre")
    snippet_start = text.index("<pre>", maplibre_start) + len("<pre>")
    snippet_end = text.index("</pre>", snippet_start)
    import html as _html

    snippet = _html.unescape(text[snippet_start:snippet_end])
    type_pos = snippet.index('"type"')
    url_pos = snippet.index('"url"')
    tile_size_pos = snippet.index('"tileSize"')
    assert type_pos < url_pos < tile_size_pos


def test_catalog_detail_page_has_qgis_and_maplibre_snippets(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "Use in QGIS" in text
    assert "Use in MapLibre" in text
    # PR #19 review, design ruling B: a human-paste surface -- these
    # snippets share documents.unversioned_tiles_url, never the versioned
    # template TileJSON's tiles[] uses -- so the page must outlive a resync.
    assert f"{PUBLIC_BASE}/vector/trimet/roads/{{z}}/{{x}}/{{y}}.mvt" in text
    assert "abcdef012345" not in text


def test_qgis_snippet_uses_pbf_extension_for_a_vector_tileset(built_pages):
    # review fix round 1, item 1: QGIS's Vector Tiles connection needs the
    # real MVT extension, .pbf, even though the generic XYZ template and
    # TileJSON correctly keep .mvt.
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    qgis_start = text.index("Use in QGIS")
    maplibre_start = text.index("Use in MapLibre")
    qgis_block = text[qgis_start:maplibre_start]
    # PR #19 review, design ruling B: human-paste surface, unversioned.
    assert f"{PUBLIC_BASE}/vector/trimet/roads/{{z}}/{{x}}/{{y}}.pbf" in qgis_block
    assert ".mvt" not in qgis_block


def test_qgis_snippet_keeps_the_real_extension_for_a_raster_tileset(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "unosat" / "index.html").read_text()
    qgis_start = text.index("Use in QGIS")
    maplibre_start = text.index("Use in MapLibre")
    qgis_block = text[qgis_start:maplibre_start]
    # PR #19 review, design ruling B: human-paste surface, unversioned.
    assert f"{PUBLIC_BASE}/vector/unosat/imagery/{{z}}/{{x}}/{{y}}.png" in qgis_block


def test_catalog_detail_page_maplibre_script_has_sri_and_crossorigin(built_pages):
    out_dir, _full, _gateway = built_pages
    checker = _parse((out_dir / "catalogs" / "trimet" / "index.html").read_text())
    maplibre_scripts = [s for s in checker.scripts if "unpkg.com" in (s.get("src") or "")]
    assert maplibre_scripts
    for script in maplibre_scripts:
        assert script.get("integrity", "").startswith("sha384-")
        assert script.get("crossorigin")


# --- pagination ----------------------------------------------------------------


def _full_with_many_tilesets(count: int):
    from copy import deepcopy

    full, gateway = build_full_and_gateway()
    template = full["tilesets"]["trimet/roads"]
    for i in range(count):
        tid = f"trimet/generated-{i}"
        record = deepcopy(template)
        record["collection_id"] = f"generated-{i}"
        record["href"] = f"https://trimet.example.org/data/generated-{i}.pmtiles"
        record["version"] = f"{i:012x}"
        full["tilesets"][tid] = record
        header = record["header"]
        gateway["vector"][tid] = {
            "u": record["href"],
            "v": record["version"],
            "t": header["tile_type"],
            "z": [header["minzoom"], header["maxzoom"]],
        }
    return full, gateway


def test_catalog_with_over_200_tilesets_paginates_at_50(tmp_path):
    full, gateway = _full_with_many_tilesets(205)
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert text.count("data-tileset-section") == 50
    assert "load-more-tilesets" in text
    assert "trimet/generated-0" in text
    assert "trimet/generated-204" not in text


def test_catalog_of_62_tilesets_renders_the_first_50_and_paginates(tmp_path):
    # review fix round 5, ruling 4: the old rule rendered every section of a
    # catalog below 200 tilesets, so these 62 all landed in the HTML (which
    # for worst-case tilesets measured 413,797 bytes). The rule is now a flat
    # 50 sections / 250,000 bytes for every catalog.
    full, gateway = _full_with_many_tilesets(60)
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert text.count("data-tileset-section") == 50
    assert "load-more-tilesets" in text


def _full_with_many_tilesets_and_styles(count: int):
    # review fix round 1, item 3 repro: a catalog with "count" tilesets,
    # each with its own ok style, plus "count" rejected styles that have
    # no tileset of their own -- the scenario the reviewer measured at
    # 1,490,318 bytes before the fix.
    from copy import deepcopy

    full, gateway = build_full_and_gateway()
    template = full["tilesets"]["trimet/roads"]
    for i in range(count):
        tid = f"trimet/generated-{i}"
        record = deepcopy(template)
        record["collection_id"] = f"generated-{i}"
        record["href"] = f"https://trimet.example.org/data/generated-{i}.pmtiles"
        record["version"] = f"{i:012x}"
        record["styles"] = [f"style-{i}"]
        full["tilesets"][tid] = record
        header = record["header"]
        gateway["vector"][tid] = {
            "u": record["href"],
            "v": record["version"],
            "t": header["tile_type"],
            "z": [header["minzoom"], header["maxzoom"]],
        }
        full["styles"][f"trimet/generated-{i}/style-{i}"] = {
            "tileset_ids": [tid],
            "source_href": f"https://trimet.example.org/styles/style-{i}.json",
            "title": f"Style {i}",
            "is_default": True,
            "result": "ok",
            "notes": [],
        }
        full["styles"][f"trimet/generated-{i}/rejected-{i}"] = {
            "tileset_ids": [],
            "source_href": f"https://trimet.example.org/styles/rejected-{i}.json",
            "title": f"Rejected {i}",
            "is_default": False,
            "result": "rejected",
            "notes": ["no layers left"],
        }
    return full, gateway


def test_catalog_page_stays_small_with_5000_tilesets_and_styles(tmp_path):
    full, _gateway = _full_with_many_tilesets_and_styles(5000)
    pages.write_pages(tmp_path, full)
    size = (tmp_path / "catalogs" / "trimet" / "index.html").stat().st_size
    assert size < 300_000, f"catalog page is {size} bytes"


def test_catalog_page_stays_small_with_50000_char_values_everywhere(tmp_path):
    # review fix round 2, item 1 repro: a 50,000-char catalog title and
    # style title/note alone produced a 206,248-byte page carrying each
    # twice. Poisons every capped field at once (catalog title, tileset
    # title/description/license, a layer id, a style title and note) and
    # asserts the page stays small.
    full, _gateway = build_full_and_gateway()
    huge = "X" * 50_000
    full["catalogs"]["trimet"]["title"] = huge
    full["tilesets"]["trimet/roads"]["title"] = huge
    full["tilesets"]["trimet/roads"]["description"] = huge
    full["tilesets"]["trimet/roads"]["license"] = huge
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": huge, "fields": {}, "minzoom": 0, "maxzoom": 12}
    ]
    full["styles"]["trimet/roads/default"]["title"] = huge
    full["styles"]["trimet/stops/broken"]["notes"] = [huge]

    pages.write_pages(tmp_path, full)
    size = (tmp_path / "catalogs" / "trimet" / "index.html").stat().st_size
    assert size < 20_000, f"catalog page is {size} bytes"


def test_index_json_stays_small_with_a_50000_char_catalog_title(tmp_path):
    full, _gateway = build_full_and_gateway()
    full["catalogs"]["trimet"]["title"] = "X" * 50_000
    documents.write_documents(tmp_path, full, _gateway)
    size = (tmp_path / "index.json").stat().st_size
    assert size < 10_000, f"index.json is {size} bytes"


def test_catalog_index_json_stays_bounded_with_50000_char_values_everywhere(tmp_path):
    full, _gateway = build_full_and_gateway()
    huge = "X" * 50_000
    full["catalogs"]["trimet"]["title"] = huge
    full["tilesets"]["trimet/roads"]["title"] = huge
    full["tilesets"]["trimet/roads"]["description"] = huge
    full["tilesets"]["trimet/roads"]["license"] = huge
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": huge, "fields": {}, "minzoom": 0, "maxzoom": 12}
    ]
    full["styles"]["trimet/roads/default"]["title"] = huge
    full["styles"]["trimet/stops/broken"]["notes"] = [huge]
    documents.write_documents(tmp_path, full, _gateway)
    size = (tmp_path / "catalogs" / "trimet" / "index.json").stat().st_size
    assert size < 10_000, f"catalog index.json is {size} bytes"


def test_reviewers_exact_hostile_collection_stays_within_concrete_ceilings(tmp_path):
    # review fix round 3, item 1: the reviewer's exact repro -- 1,500
    # vector_layers of 50,000 characters each, a 50,000-character
    # collection id, 50,000-character URLs, and control/bidi characters
    # in attribution -- run through the *real* input-boundary functions
    # (sanitize.bounded_vector_layers, sanitize.bounded_url, and the same
    # cut crawl.py applies to a collection id/title/description/license
    # at intake) to build the full.json record a real crawl+probe run
    # would actually produce, then checked against the three ceilings
    # the controller asked for by name.
    from portolan_tiles_sync import crawl, sanitize

    full, gateway = build_full_and_gateway()

    # The reviewer's literal repro: 1,500 layers, each only an oversized
    # id (no description/fields) -- exactly what produced the
    # 75,389,973-byte TileJSON before this fix.
    hostile_layers_raw = [{"id": "L" * 50_000} for _ in range(1500)]
    bounded_layers, dropped = sanitize.bounded_vector_layers(hostile_layers_raw)
    # review fix round 4, item 1a: the 262,144-byte total budget now stops
    # this list well before the 1,000-layer cap would (1,000 x a 500-
    # character id is itself ~0.5MB of output), and every refused layer is
    # counted in the drop count.
    assert len(bounded_layers) < sanitize.MAX_VECTOR_LAYERS
    assert dropped == len(hostile_layers_raw) - len(bounded_layers)

    hostile_collection_id = "C" * 50_000
    # crawl.py skips a collection id this long entirely (MAX_COLLECTION_ID_LENGTH
    # = 1,000); a surviving collection id is therefore never longer than that.
    assert len(hostile_collection_id) > crawl.MAX_COLLECTION_ID_LENGTH

    hostile_url = "https://trimet.example.org/data/" + ("U" * 50_000) + ".pmtiles"
    # crawl.py's bounded_url rejects this outright (> 2,048 characters);
    # the longest a URL that actually reaches the manifest can be is 2,048.
    assert sanitize.bounded_url(hostile_url) is None
    worst_case_url = "https://trimet.example.org/data/" + ("a" * 2000) + ".pmtiles"
    assert len(sanitize.bounded_url(worst_case_url)) <= sanitize.MAX_URL_LENGTH

    worst_case_title = sanitize.display_text("T" * 50_000, crawl.MAX_INTAKE_TITLE_LENGTH)
    worst_case_collection_id = "c" * crawl.MAX_COLLECTION_ID_LENGTH

    full["tilesets"]["trimet/roads"]["collection_id"] = worst_case_collection_id
    full["tilesets"]["trimet/roads"]["href"] = worst_case_url
    full["tilesets"]["trimet/roads"]["vector_layers"] = bounded_layers
    full["tilesets"]["trimet/roads"]["title"] = worst_case_title
    full["tilesets"]["trimet/roads"]["attribution"] = "safe‮unsafe⁦ & <b>text</b>"
    gateway["vector"]["trimet/roads"]["u"] = worst_case_url

    documents.write_documents(tmp_path, full, gateway)
    pages.write_pages(tmp_path, full)

    tilejson_path = tmp_path / "vector" / "trimet" / "roads" / "tilejson.json"
    tilejson_size = tilejson_path.stat().st_size
    assert tilejson_size < 2 * 1024 * 1024, f"TileJSON is {tilejson_size} bytes"
    # the control/bidi characters never survive into the published document.
    tilejson_text = tilejson_path.read_text()
    assert "‮" not in tilejson_text
    assert "⁦" not in tilejson_text

    catalog_index = json.loads((tmp_path / "catalogs" / "trimet" / "index.json").read_text())
    roads_entry = next(t for t in catalog_index["tilesets"] if t["id"] == "trimet/roads")
    entry_size = len(json.dumps(roads_entry))
    assert entry_size < 1024 * 1024, f"catalog index tileset entry is {entry_size} bytes"

    page_size = (tmp_path / "catalogs" / "trimet" / "index.html").stat().st_size
    assert page_size < 300_000, f"catalog page is {page_size} bytes"


def test_60_tileset_catalog_page_stays_under_300kb_with_one_hostile_tileset(tmp_path):
    # the controller's third named ceiling: "a 60-tileset catalog page
    # under 300 KB" -- with one of those 60 being the reviewer's hostile
    # tileset (worst case after input bounding), not just 60 ordinary ones.
    full, gateway = _full_with_many_tilesets(58)  # + the 2 original = 60
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": f"layer-{i}" * 10, "description": "d" * 1000, "minzoom": 0, "maxzoom": 12}
        for i in range(1000)
    ]
    full["tilesets"]["trimet/roads"]["title"] = "T" * 50_000
    full["tilesets"]["trimet/roads"]["attribution"] = "safe‮unsafe⁦text"
    pages.write_pages(tmp_path, full)
    size = (tmp_path / "catalogs" / "trimet" / "index.html").stat().st_size
    assert size < 300_000, f"catalog page is {size} bytes"


# --- assets --------------------------------------------------------------------


def test_site_css_and_site_js_are_copied_verbatim(built_pages):
    out_dir, _full, _gateway = built_pages
    package_dir = Path(pages.__file__).parent
    assert (out_dir / "assets" / "site.css").read_text() == (
        package_dir / "static" / "site.css"
    ).read_text()
    assert (out_dir / "assets" / "site.js").read_text() == (
        package_dir / "static" / "site.js"
    ).read_text()


def test_write_pages_writes_robots_txt(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "robots.txt").read_text()
    assert "User-agent: *" in text
    assert "Allow: /" in text


# --- llms.txt (basemaps-docs brief: a site-root agent entry point) -----------


def test_write_pages_writes_llms_txt(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "llms.txt").read_text()
    # Route families and gotchas are static facts, present regardless of
    # what this build's manifest publishes (the default fixture has no
    # basemaps at all -- see test_basemaps_pages.py for the dynamic,
    # basemap-name-listing content).
    assert text.startswith("# tiles.portolan-sdi.org")
    lines = text.splitlines()
    assert lines[1] == ""  # llms.txt shape: H1, a blank line, then a blockquote
    assert lines[2].startswith(">")
    assert "/index.json" in text
    assert documents.ENDPOINTS["catalog_index"] in text
    assert "manifest/full.json" in text and "never served" in text
    assert "overture-*" in text and "404" in text
    assert "Noto Sans" in text
    assert "429" in text
    assert "(none published yet" in text  # no basemaps in this fixture
    # Root-level agent guidance: the registry relationship and the
    # Portolan skills, per the basemaps-docs brief's "root guidance" ask.
    # Assert the full URLs, not bare hostnames. A bare-host substring
    # check is both weaker (it would pass on any string containing the
    # host anywhere) and trips CodeQL's
    # py/incomplete-url-substring-sanitization, which cannot tell a test
    # assertion from a URL allowlist check.
    assert "https://registry.portolan-sdi.org/v0.1/catalogs.json" in text
    assert "https://registry.portolan-sdi.org/v0.1/collections.parquet" in text
    assert "portolan_registry:id" in text
    assert "https://github.com/portolan-sdi/portolan-skills" in text
    assert "reading-portolan" in text


def test_llms_txt_documents_the_optional_raster_step_segment(built_pages):
    # The temporal-raster branch's one new public affordance: an agent
    # that cannot see the step segment here will never find it, since no
    # route listing shows it and a stepless URL serves the newest step
    # silently.
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "llms.txt").read_text()
    assert "/raster/{raster_id}/{preset}/{step}/{z}/{x}/{y}.png" in text
    # Discoverable rather than guessed: TileJSON's own step list, and the
    # WMTS TIME dimension that carries the same labels.
    assert "`steps`" in text and "`default_step`" in text
    assert "`TIME` dimension" in text
    # And the one behaviour that reads as a bug when it is not: an older
    # step is empty below the overview switch zoom (contracts.md §17's
    # ruling R10).
    assert "non-default step returns `204`" in text
    # F6 (2027-01-01 adversarial review, finding 6): the provenance claim
    # must not overstate STEPPED as universal -- a SERIES record's labels
    # are derived YYYY-MM months, not a publisher partition value. (Text
    # is wrapped at fixed columns in the source, so these checks stay
    # within one physical line each rather than spanning a line break.)
    assert "the publisher's" in text
    assert "own partition values where declared, else derived" in text
    assert "`YYYY-MM` month" in text and "labels," in text
    # P3 tail (same reviewer): a trimmed/typo'd step both 404, and the
    # TileJSON list is the one exhaustive source of truth.
    assert "A step not in that TileJSON's" in text
    assert "list returns `404`" in text
    assert "the list is exhaustive" in text
    assert "trimmed from the oldest end" in text
    # P3-k (documents.py's catalog-index `"temporal": true` entry key).
    assert '`"temporal": true`' in text


def test_llms_txt_is_not_html(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "llms.txt").read_text()
    # Plain markdown, not run through the HTML page machinery: no <html>,
    # no CSP meta tag, no Jinja template artifacts.
    assert "<html" not in text
    assert "<!DOCTYPE" not in text


# --- index.html basemaps paragraph (basemaps-pages design doc, 2026-12-17:
# the old per-style list is gone; the root page now carries one paragraph,
# in every build regardless of what the manifest publishes, ending in a
# link to /basemaps/). The style-list tests this section used to hold
# (route-safety skipping, hostile-set-name truncation) now live in
# test_basemaps_pages.py, against basemaps/index.html and
# basemaps/{name}/index.html -- the pages that actually show styles now:
# test_non_route_safe_style_name_gets_no_page_and_no_link (review fix
# round 6, item 2: restored to the original seven hostile cases, not just
# one, since a hostile name is now a real output-tree directory, not only
# an href) and test_detail_page_truncates_a_hostile_basemap_set_name (set
# names, unlike style names, are display text, not a route segment, so
# they are bounded through sanitize.display_text rather than skipped). --


def test_index_html_has_no_basemaps_style_list_and_links_basemaps(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "index.html").read_text()
    assert 'href="/basemaps/"' in text
    # the old per-style <li> list and its style-JSON links are gone.
    assert "/basemaps/styles/" not in text


def test_index_html_links_basemaps_even_with_no_basemaps_built(built_pages):
    # The paragraph (like the catalogs one above it) is unconditional: it
    # does not wait for the manifest to have basemaps, the same way
    # catalogs_index.html's own existence never waited for catalogs.
    out_dir, full, _gateway = built_pages
    assert full.get("basemaps") in (None, {})
    text = (out_dir / "index.html").read_text()
    assert 'href="/basemaps/"' in text


# --- hostile manifest: permanent regression test (review fix round 1, item 5) --
#
# This is the exact kind of probing the reviewer ran by hand against this
# page layer (markup, attribute-breakout quotes, template-injection
# markers, javascript: URLs, and a hostile id), kept as a permanent test
# across every page type so it can never regress silently.

TEXT_HOSTILE = (
    '<script>alert(1)</script>"><img src=x onerror=alert(1)>'
    "{{1337*1337}}{% if true %}pwn{% endif %}"
)
# No "/" -- used as a dict key that becomes a single path segment.
ID_HOSTILE = "<img src=x onerror=alert(1)>\"'{{1337*1337}}"
JAVASCRIPT_URL = "javascript:alert(document.domain)"
#: review fix round 2, item 4: a product that cannot occur in this
#: fixture's own numbers by chance (unlike "49" from "7*7", which is
#: small enough to collide with an ordinary count/zoom/etc. value) --
#: if Jinja ever re-parsed a rendered value as a template, "{{1337*1337}}"
#: would evaluate to this and leak into the page.
_INJECTION_PRODUCT = str(1337 * 1337)


def test_hostile_manifest_strings_never_produce_unescaped_markup_on_any_page(tmp_path):
    from copy import deepcopy

    full, _gateway = build_full_and_gateway()

    full["tilesets"]["trimet/roads"]["title"] = TEXT_HOSTILE
    full["tilesets"]["trimet/roads"]["description"] = TEXT_HOSTILE
    full["tilesets"]["trimet/roads"]["attribution"] = TEXT_HOSTILE
    full["tilesets"]["trimet/roads"]["license"] = TEXT_HOSTILE
    full["tilesets"]["trimet/roads"]["href"] = JAVASCRIPT_URL  # must never become an href
    full["catalogs"]["trimet"]["title"] = TEXT_HOSTILE
    full["catalogs"]["trimet"]["catalog_url"] = JAVASCRIPT_URL
    full["styles"]["trimet/stops/broken"]["title"] = TEXT_HOSTILE
    full["styles"]["trimet/stops/broken"]["notes"] = [TEXT_HOSTILE]
    full["styles"]["trimet/stops/broken"]["source_href"] = JAVASCRIPT_URL

    # A hostile catalog id: defense in depth against a bug elsewhere in
    # the pipeline letting an unsanitized id reach the page layer.
    full["catalogs"][ID_HOSTILE] = deepcopy(full["catalogs"]["bad-catalog"])
    full["catalogs"][ID_HOSTILE]["title"] = TEXT_HOSTILE

    pages.write_pages(tmp_path, full)

    html_files = sorted(tmp_path.rglob("*.html"))
    assert len(html_files) >= 4  # index, catalogs index, >=2 catalog detail pages

    saw_injection_marker = False
    for path in html_files:
        text = path.read_text()
        checker = _parse(text)
        assert checker.errors == [], f"{path}: {checker.errors}"
        assert checker.on_attrs == [], f"{path}: on*= handlers: {checker.on_attrs}"
        assert checker.javascript_urls == [], f"{path}: javascript: urls"
        # the raw markup/attribute-breakout payload never appears unescaped.
        assert "<script>alert(1)</script>" not in text, path
        assert "<img src=x onerror=alert(1)>" not in text, path
        assert '"><img' not in text, path
        # template injection never evaluates: the product is absent, and
        # the literal (HTML-escape-safe, since "{"/"}" need no escaping)
        # marker survives verbatim wherever this hostile string landed.
        assert _INJECTION_PRODUCT not in text, f"{path}: template injection may have evaluated"
        if "{{1337*1337}}" in text:
            saw_injection_marker = True
        # every href/src found is https:// or root-relative -- never
        # javascript:, data:, a bare "//host", or any other scheme.
        for url in checker.srcs:
            assert url.startswith("https://") or url.startswith("/"), f"{path}: {url!r}"

    assert saw_injection_marker, "the literal template-injection marker never showed up anywhere"


def test_catalog_page_counts_the_layers_it_does_not_show_from_layer_count(tmp_path):
    # review fix round 4, item 1c: the catalog index entry now carries at
    # most 100 layer ids plus the true total, so the page's "+N more" text
    # must come from layer_count -- not from the length of the (capped)
    # list, which would always say "+0 more".
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["vector_layers"] = [
        {"id": f"layer-{i}", "fields": {}, "minzoom": 0, "maxzoom": 12} for i in range(450)
    ]
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert "(+350 more" in text
    assert "layer-99" in text
    assert "layer-100," not in text


# --- the named ceilings, measured against the worst inputs the bounds admit
# (review fix round 4, item 1d; review fix round 5 adds the non-BMP input,
# the 200-tileset cases and manifest/full.json) ------------------------------

WORST_NON_BMP = "\U0001d54f"  # MATHEMATICAL DOUBLE-STRUCK CAPITAL X


def _worst_case_record(full, gateway, tileset_id, *, alphabet):
    """Rewrite ``tileset_id``'s record into the worst one a real crawl and
    probe could produce, in one of the two worst alphabets.

    ``"ascii"``: 1,500 layers each with a 600-character id, a 2,000-character
    description and 600 fields of 300-character keys and values; 1,500
    over-long default layers; 50,000-character title/description/licence/
    attribution; a 2,048-byte URL.

    ``"non-bmp"``: the same shape in U+1D54F, which is one character but
    twelve bytes of escaped JSON -- the reviewer's input, which measured a
    996,373-byte record when the caps counted characters.

    Everything goes through the real boundary functions: the probe's
    ``bounded_vector_layers``/``bounded_layer_ids``, the crawl's intake
    byte caps and provider-attribution join, ``bounded_url``, and finally
    ``manifest.bound_tileset_record``, which is what a real run applies to
    the assembled record.
    """
    from portolan_tiles_sync import crawl, manifest, sanitize

    char = "L" if alphabet == "ascii" else WORST_NON_BMP
    id_length = 600 if alphabet == "ascii" else 250
    raw_layers = [
        {
            "id": f"{index:05d}" + char * id_length,
            "description": char * 2000,
            "fields": {f"{i:04d}" + char * 296: char * 300 for i in range(600)},
        }
        for index in range(1500)
    ]
    bounded_layers, dropped = sanitize.bounded_vector_layers(raw_layers)
    assert dropped > 0

    record = full["tilesets"][tileset_id]
    record["vector_layers"] = bounded_layers
    record["default_layers"] = sanitize.bounded_layer_ids(
        [f"{index:05d}" + char * id_length for index in range(1500)]
    )
    bidi = "\u202e\u2066\x07\x00"
    record["title"] = sanitize.display_text(
        char * 50_000 + bidi,
        crawl.MAX_INTAKE_TITLE_LENGTH,
        byte_limit=crawl.MAX_INTAKE_TITLE_JSON_BYTES,
    )
    record["description"] = sanitize.display_text(
        char * 50_000 + bidi,
        crawl.MAX_INTAKE_DESCRIPTION_LENGTH,
        byte_limit=crawl.MAX_INTAKE_DESCRIPTION_JSON_BYTES,
        preserve_newlines=True,
    )
    record["license"] = sanitize.display_text(
        char * 50_000 + bidi,
        crawl.MAX_INTAKE_LICENSE_LENGTH,
        byte_limit=crawl.MAX_INTAKE_LICENSE_JSON_BYTES,
    )
    record["attribution"] = crawl.attribution_from_providers(
        {"providers": [{"name": char * 50_000 + bidi}, {"name": char * 50_000}]}
    )
    record["href"] = "https://trimet.example.org/data/" + ("a" * 2000) + ".pmtiles"
    assert sanitize.bounded_url(record["href"]) == record["href"]
    record, _warning = manifest.bound_tileset_record(tileset_id, record)
    full["tilesets"][tileset_id] = record
    if tileset_id in gateway["vector"]:
        gateway["vector"][tileset_id]["u"] = record["href"]
    return record


def _copy_worst_case_over(full, gateway, template_record, tileset_ids):
    """Give every id in ``tileset_ids`` a copy of ``template_record`` -- the
    record a worst-case probe produces -- without re-running the boundary
    functions for each (which would cost minutes for 200 tilesets)."""
    from copy import deepcopy

    for index, tileset_id in enumerate(tileset_ids):
        record = deepcopy(template_record)
        record["collection_id"] = f"worst-{index}"
        record["href"] = (
            "https://trimet.example.org/data/" + f"{index:06d}" + "a" * 1994 + ".pmtiles"
        )
        record["version"] = f"{index:012x}"
        full["tilesets"][tileset_id] = record
        header = record["header"]
        gateway["vector"][tileset_id] = {
            "u": record["href"],
            "v": record["version"],
            "t": header["tile_type"],
            "z": [header["minzoom"], header["maxzoom"]],
        }


@pytest.mark.parametrize("alphabet", ["ascii", "non-bmp"])
def test_worst_case_tileset_stays_within_the_named_document_ceilings(tmp_path, alphabet):
    full, gateway = build_full_and_gateway()
    record = _worst_case_record(full, gateway, "trimet/roads", alphabet=alphabet)

    # 2. the manifest record itself.
    record_size = len(json.dumps(record))
    assert record_size <= 400_000, f"manifest record is {record_size} bytes"

    result = documents.write_documents(tmp_path, full, gateway)
    assert result.warnings == []
    pages.write_pages(tmp_path, full)

    # 1. the tileset's TileJSON.
    tilejson_size = (tmp_path / "vector" / "trimet" / "roads" / "tilejson.json").stat().st_size
    assert tilejson_size <= 400_000, f"TileJSON is {tilejson_size} bytes"

    # 3. its entry in the catalog index.
    catalog_index = json.loads((tmp_path / "catalogs" / "trimet" / "index.json").read_text())
    entry = next(t for t in catalog_index["tilesets"] if t["id"] == "trimet/roads")
    entry_size = len(json.dumps(entry))
    assert entry_size <= 64_000, f"catalog index entry is {entry_size} bytes"

    # no control or bidi character survives into any published document.
    for path in sorted(tmp_path.rglob("*.json")) + sorted(tmp_path.rglob("*.html")):
        text = path.read_text()
        assert "\u202e" not in text and "\u2066" not in text, path
        assert "\x07" not in text and "\x00" not in text, path


@pytest.mark.parametrize("alphabet", ["ascii", "non-bmp"])
def test_62_worst_case_tilesets_stay_within_the_named_catalog_ceilings(tmp_path, alphabet):
    full, gateway = _full_with_many_tilesets(60)  # + the 2 original = 62
    template = _worst_case_record(full, gateway, "trimet/roads", alphabet=alphabet)
    eligible = [
        tileset_id
        for tileset_id, record in full["tilesets"].items()
        if record["catalog"] == "trimet"
        and record["status"] in documents.ELIGIBLE_TILESET_STATUSES
        and tileset_id != "trimet/roads"
    ]
    assert len(eligible) == 61
    _copy_worst_case_over(full, gateway, template, eligible)

    documents.write_documents(tmp_path, full, gateway)
    page_result = pages.write_pages(tmp_path, full)
    assert page_result.warnings == []

    # 5. catalogs/{catalog}/index.json for 62 such tilesets.
    index_size = (tmp_path / "catalogs" / "trimet" / "index.json").stat().st_size
    assert index_size <= 5 * 1024 * 1024, f"catalog index is {index_size} bytes"

    # 4. the catalog page for 62 such tilesets -- pinned at the measured
    # value plus 2% (review fix round 5, item 8), not a round number nothing
    # holds it to: 248,098 bytes for the ASCII input, 250,842 for the
    # non-BMP one, where the 250,000-byte section budget is what bounds it.
    page_size = (tmp_path / "catalogs" / "trimet" / "index.html").stat().st_size
    assert page_size <= 256_000, f"catalog page is {page_size} bytes"


@pytest.mark.parametrize("alphabet", ["ascii", "non-bmp"])
def test_200_worst_case_tilesets_stay_within_the_named_ceilings(tmp_path, alphabet):
    from portolan_tiles_sync import manifest

    full, gateway = _full_with_many_tilesets(198)  # + the 2 original = 200
    template = _worst_case_record(full, gateway, "trimet/roads", alphabet=alphabet)
    eligible = [
        tileset_id
        for tileset_id, record in full["tilesets"].items()
        if record["catalog"] == "trimet"
        and record["status"] in documents.ELIGIBLE_TILESET_STATUSES
        and tileset_id != "trimet/roads"
    ]
    assert len(eligible) == 199
    _copy_worst_case_over(full, gateway, template, eligible)

    doc_result = documents.write_documents(tmp_path, full, gateway)
    page_result = pages.write_pages(tmp_path, full)
    manifest.write_manifest_json(tmp_path, "manifest/full.json", full)

    # manifest/full.json for 200 such tilesets: never truncated, bounded by
    # its per-record budgets alone.
    full_size = (tmp_path / "manifest" / "full.json").stat().st_size
    assert full_size <= 100 * 1024 * 1024, f"manifest/full.json is {full_size} bytes"

    # catalogs/{catalog}/index.json for 200 such tilesets: under the
    # per-document limit, or truncated and saying so.
    index_path = tmp_path / "catalogs" / "trimet" / "index.json"
    index_size = index_path.stat().st_size
    index = json.loads(index_path.read_text())
    if index_size > documents.MAX_DOCUMENT_BYTES:
        raise AssertionError(f"catalog index is {index_size} bytes and not truncated")
    if index.get("truncated"):
        assert index["tileset_count"] == 200
        assert any("truncated" in warning for warning in doc_result.warnings)

    # the catalog page for 200 such tilesets: the same bound as for 62,
    # because the section budget -- not the tileset count -- is what stops
    # it (measured 248,439 ASCII / 251,143 non-BMP).
    page_size = (tmp_path / "catalogs" / "trimet" / "index.html").stat().st_size
    assert page_size <= 256_000, f"catalog page is {page_size} bytes"
    assert page_result.warnings == []


# --- how many sections a page renders (review fix round 5, ruling 4) ------


def test_catalog_page_renders_at_most_50_sections_whatever_the_catalog_size(tmp_path):
    # the >200-tileset threshold is replaced by a flat 50-section/250,000-byte
    # rule, so a 62-tileset catalog is paginated too (it used to render all
    # 62 inline, and 62 worst-case sections measured 413,797 bytes).
    full, _gateway = _full_with_many_tilesets(60)  # + the 2 original = 62
    result = pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert text.count("data-tileset-section") == 50
    assert "load-more-tilesets" in text
    assert "Showing 50 of 62 tilesets" in text
    assert result.warnings == []


def test_catalog_page_stops_adding_sections_at_the_byte_budget(tmp_path):
    full, _gateway = _full_with_many_tilesets(60)
    for record in full["tilesets"].values():
        record["description"] = "D" * 3000
        record["vector_layers"] = [{"id": f"{i:03d}" + "L" * 200} for i in range(100)]
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    sections = text.count("data-tileset-section")
    assert 0 < sections < 50, sections
    assert len(text.encode()) <= pages.MAX_INLINE_SECTION_BYTES + 100_000
    assert "load-more-tilesets" in text


def test_catalog_page_renders_every_section_of_a_small_catalog(tmp_path):
    full, _gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert text.count("data-tileset-section") == 2
    assert "load-more-tilesets" not in text


# --- the page and the index it links to agree (ruling 5) ------------------


def test_catalog_page_shows_the_truncation_notice_from_the_written_index(tmp_path, monkeypatch):
    full, gateway = _full_with_many_tilesets(60)
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 20_000)
    doc_result = documents.write_documents(tmp_path, full, gateway)
    page_result = pages.write_pages(tmp_path, full)

    index = json.loads((tmp_path / "catalogs" / "trimet" / "index.json").read_text())
    assert index["truncated"] is True
    shown = len(index["tilesets"])
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    # the page says so, with the true and shown counts from that very index.
    assert pages.truncation_notice(index) in text
    assert str(index["tileset_count"]) in text
    # and it never paginates over tilesets the index does not list: at most
    # the index's own tilesets are rendered, and the pagination line (when
    # there is one) counts only those.
    assert text.count("data-tileset-section") == min(shown, pages.MAX_INLINE_TILESETS)
    if shown > pages.MAX_INLINE_TILESETS:
        assert f"of {shown} tilesets" in text
    assert any("truncated" in warning for warning in doc_result.warnings)
    assert page_result.warnings == []


def test_truncation_notice_is_empty_for_a_complete_index():
    assert pages.truncation_notice({"tilesets": [1, 2], "tileset_count": 2}) == ""


# --- the page size net (ruling 4) ----------------------------------------


def test_an_oversized_page_is_replaced_by_a_minimal_valid_page(tmp_path, monkeypatch):
    full, _gateway = _full_with_many_tilesets(60)
    monkeypatch.setattr(pages, "MAX_PAGE_BYTES", 4_000)
    result = pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert len(text.encode()) <= pages.MAX_PAGE_BYTES
    checker = _parse(text)
    assert checker.errors == []
    assert "too large" in text
    assert "/catalogs/trimet/index.json" in text
    assert "data-tileset-section" not in text
    assert any(
        "catalogs/trimet/index.html" in warning and "4000" in warning for warning in result.warnings
    ), result.warnings
    # the other pages are still written normally.
    assert (tmp_path / "index.html").exists()


# --- "index.json" is not a TileJSON: catalog-index link text (brief part 3) --


def test_catalogs_index_page_names_the_catalog_index_link_catalog_index_json(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "index.html").read_text()
    assert ">catalog index (JSON)<" in text
    # every per-catalog index.json link uses the new text; only the root
    # /index.json link (base.html, out of scope) still says "index.json".
    assert re.search(r'/catalogs/[^"]+/index\.json">index\.json<', text) is None


def test_catalog_detail_page_names_every_catalog_index_link_catalog_index_json(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    # the catalog-index link(s) (header; the rejected-styles footer is not
    # on this particular page) no longer use the bare filename as text --
    # only the root /index.json link (base.html, out of scope) still does.
    assert '/catalogs/trimet/index.json">index.json<' not in text
    assert '/catalogs/trimet/index.json">catalog index (JSON)<' in text
    # the root API index link (base.html) is out of scope for this
    # brief part and must be unchanged.
    assert '<a href="/index.json">API index</a>' in text


def test_root_index_page_keeps_its_own_index_json_link_text_unchanged(built_pages):
    # base.html's two /index.json links (the root API index, not a catalog
    # index) are explicitly out of this brief part's scope.
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "index.html").read_text()
    assert '<a href="/index.json">API index</a>' in text
    assert ">index.json</a> records" in text


def test_catalog_with_none_small_enough_to_preview_still_uses_the_new_link_text(
    tmp_path, monkeypatch
):
    # Forcing the per-section byte budget to 0 keeps zero sections inline
    # (review fix round 4, task-13 brief C4: a page never holds a section
    # that alone exceeds the budget), which is what puts the page in its
    # "none of them is small enough" branch.
    monkeypatch.setattr(pages, "MAX_INLINE_SECTION_BYTES", 0)
    full, _gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert "None of them is small enough to" in text
    # the "none of them is small enough" fallback paragraph links to
    # index.json too, with plain prose around it -- its link text is the
    # bare filename and must change like the others.
    assert '/catalogs/trimet/index.json">catalog index (JSON)<' in text


# --- Portolan Browser link (brief part 2) ------------------------------------


def test_catalog_detail_page_links_catalog_to_portolan_browser(built_pages):
    out_dir, full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    expected = documents.browser_url(full["catalogs"]["trimet"]["catalog_url"])
    assert f'href="{expected}"' in text
    assert "Open in Portolan Browser" in text


def test_catalog_detail_page_links_each_tileset_to_portolan_browser(built_pages):
    out_dir, full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    expected = documents.browser_url(full["tilesets"]["trimet/roads"]["collection_href"])
    assert f'href="{expected}"' in text


def test_catalog_detail_page_omits_browser_link_when_collection_href_is_unsafe(tmp_path):
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["collection_href"] = "javascript:alert(1)"
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    # trimet/roads itself gets no browser link; its section has none at all
    # (trimet/stops, section 2, is unaffected and still gets one).
    section_start = text.index('id="tileset-1"')
    section_end = text.index("</section>", section_start)
    assert "Open in Portolan Browser" not in text[section_start:section_end]
    assert "Open in Portolan Browser" in text[section_end:]


def test_catalog_index_document_carries_browser_url_for_the_client_renderer(built_pages):
    # The link itself is never built client-side (site.js only ever reads
    # the field); this confirms the field is present in the exact document
    # catalogs/{catalog}/index.json is written from, so the client-side
    # renderOneTileset (used for tilesets past the first 50) can use it.
    _out_dir, full, _gateway = built_pages
    index_doc = documents.catalog_index_document("trimet", full)[0]
    entry = next(t for t in index_doc["tilesets"] if t["id"] == "trimet/roads")
    assert entry["browser_url"].startswith("https://browser.portolan-sdi.org/")


# --- OpenLayers snippet (brief part 4) ---------------------------------------


def test_catalog_detail_page_has_openlayers_snippet_for_vector_tileset(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "Use in OpenLayers" in text
    ol_start = text.index("Use in OpenLayers")
    snippet_start = text.index("<pre>", ol_start) + len("<pre>")
    snippet_end = text.index("</pre>", snippet_start)
    import html as _html

    snippet = _html.unescape(text[snippet_start:snippet_end])
    assert "import VectorTileLayer from 'ol/layer/VectorTile.js';" in snippet
    assert "import VectorTileSource from 'ol/source/VectorTile.js';" in snippet
    assert "import MVT from 'ol/format/MVT.js';" in snippet
    assert "new MVT()" in snippet
    # PR #19 review, design ruling B: human-paste surface, unversioned.
    assert f"{PUBLIC_BASE}/vector/trimet/roads/{{z}}/{{x}}/{{y}}.mvt" in snippet
    assert "minZoom: 0" in snippet
    assert "maxZoom: 12" in snippet


def test_openlayers_snippet_for_raster_tileset_uses_xyz_source(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "unosat" / "index.html").read_text()
    ol_start = text.index("Use in OpenLayers")
    snippet_start = text.index("<pre>", ol_start) + len("<pre>")
    snippet_end = text.index("</pre>", snippet_start)
    import html as _html

    snippet = _html.unescape(text[snippet_start:snippet_end])
    assert "import TileLayer from 'ol/layer/Tile.js';" in snippet
    assert "import XYZ from 'ol/source/XYZ.js';" in snippet
    assert "VectorTile" not in snippet
    # PR #19 review, design ruling B: human-paste surface, unversioned.
    assert f"{PUBLIC_BASE}/vector/unosat/imagery/{{z}}/{{x}}/{{y}}.png" in snippet


def test_openlayers_snippet_includes_attribution_when_present():
    tileset = {
        "kind": "vector",
        "tiles_url": "https://x/{z}/{x}/{y}.mvt",
        "minzoom": 0,
        "maxzoom": 12,
        "attribution": "Some &lt;b&gt;Publisher&lt;/b&gt;",
    }
    snippet = pages._openlayers_snippet(tileset, [])
    assert 'attributions: "Some <b>Publisher</b>"' in snippet


def test_openlayers_snippet_omits_attribution_when_absent():
    tileset = {
        "kind": "vector",
        "tiles_url": "https://x/{z}/{x}/{y}.mvt",
        "minzoom": 0,
        "maxzoom": 12,
        "attribution": "",
    }
    snippet = pages._openlayers_snippet(tileset, [])
    assert "attributions" not in snippet


def test_openlayers_snippet_notes_a_mirrored_style_with_ol_mapbox_style():
    tileset = {
        "kind": "vector",
        "tiles_url": "https://x/{z}/{x}/{y}.mvt",
        "minzoom": 0,
        "maxzoom": 12,
        "attribution": "",
    }
    style_links = [{"key": "k", "id": "default", "url": "https://x/styles/default.json"}]
    snippet = pages._openlayers_snippet(tileset, style_links)
    assert "ol-mapbox-style" in snippet
    assert "https://x/styles/default.json" in snippet


def test_openlayers_snippet_never_breaks_out_of_the_js_string_literal():
    # U+2028 is itself a line terminator for str.splitlines(), so the
    # literal is decoded with a JSON scanner (robust to that) rather than
    # by splitting the snippet into lines.
    hostile = '</pre><script>alert(1)</script>"\\\n '
    tileset = {
        "kind": "vector",
        "tiles_url": "https://x/{z}/{x}/{y}.mvt",
        "minzoom": 0,
        "maxzoom": 12,
        "attribution": hostile,
    }
    snippet = pages._openlayers_snippet(tileset, [])
    marker = "attributions: "
    start = snippet.index(marker) + len(marker)
    decoded, end = json.JSONDecoder().raw_decode(snippet, start)
    assert decoded == hostile
    # the literal ends cleanly -- nothing unescaped follows it but a
    # trailing comma/newline, never raw markup breaking out.
    assert snippet[end : end + 1] in (",", "\n", "")


def test_catalog_detail_page_openlayers_script_never_breaks_the_page(tmp_path):
    full, _gateway = build_full_and_gateway()
    full["tilesets"]["trimet/roads"]["attribution"] = (
        "</pre><script>alert(1)</script>\"'\\" + "\n" + " "
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    assert checker.javascript_urls == []


def test_openlayers_snippet_key_order_matches_what_site_js_would_produce(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    ol_start = text.index("Use in OpenLayers")
    snippet_start = text.index("<pre>", ol_start) + len("<pre>")
    snippet_end = text.index("</pre>", snippet_start)
    import html as _html

    snippet = _html.unescape(text[snippet_start:snippet_end])
    url_pos = snippet.index("url:")
    min_pos = snippet.index("minZoom:")
    max_pos = snippet.index("maxZoom:")
    assert url_pos < min_pos < max_pos


# --- basemap under the preview map (brief part 1) -----------------------------


def test_preview_map_has_no_basemap_attribute_when_manifest_has_no_basemaps(built_pages):
    out_dir, _full, _gateway = built_pages
    text = (out_dir / "catalogs" / "trimet" / "index.html").read_text()
    assert "data-basemap-url" not in text


def test_preview_map_has_basemap_attribute_when_protomaps_light_is_built(tmp_path):
    full, _gateway = build_full_and_gateway()
    full["basemaps"] = {
        "protomaps": {
            "build": "2026-11-20",
            "read_url": "https://example.org/protomaps.pmtiles",
            "version": "abc123abc123",
            "header": {},
            "attribution": "OpenStreetMap contributors",
            "license": "ODbL",
            "styles": ["protomaps-light"],
        }
    }
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert f'data-basemap-url="{PUBLIC_BASE}/basemaps/styles/protomaps-light.json"' in text


def test_preview_map_has_no_basemap_attribute_when_protomaps_light_is_not_among_built_styles(
    tmp_path,
):
    full, _gateway = build_full_and_gateway()
    full["basemaps"] = {
        "protomaps": {
            "build": "2026-11-20",
            "read_url": "https://example.org/protomaps.pmtiles",
            "version": "abc123abc123",
            "header": {},
            "attribution": "OpenStreetMap contributors",
            "license": "ODbL",
            "styles": ["dark"],
        }
    }
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert "data-basemap-url" not in text


# --- raster records in the Preview picker (raster-preview brief) --------------
#
# A catalog that publishes COG/Zarr records under /raster (contracts.md
# §18) used to read "No published tilesets to preview in this catalog yet"
# even though the page listed every one of those records, as text, further
# down: the Preview map covered tilesets only. Each renderable record is
# now one more entry in the same one picker, over the same one map, with a
# CONCRETE preset substituted into its TileJSON URL.


def _preview_raster_record(
    *,
    catalog: str = "gwl-fcs30d",
    collection_id: str = "gwl-fcs30d/mosaic",
    kind: str = "cog-mosaic",
    presets: dict | None = None,
    bounds: list[float] | None = None,
    title: str | None = "GWL-FCS30D item mosaic",
) -> dict:
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://registry.example.com/collection.json",
        "title": title,
        "description": None,
        "kind": kind,
        "asset_key": "data",
        "variable": None,
        "href": None if kind == "cog-mosaic" else "https://publisher.example.org/data.tif",
        "items_url": "https://publisher.example.org/items.parquet",
        "read_url": "raster/gwl-fcs30d/gwl-fcs30d/mosaic/data/mosaic.json",
        "size": 1,
        "etag": None,
        "last_modified": None,
        "crs": "EPSG:4326",
        "bounds": bounds,
        "minzoom": 0,
        "maxzoom": 12,
        "band_count": 1,
        "dtype": "uint8",
        "nodata": 0,
        "overview_count": 4,
        "levels": None,
        "presets": {"classes": {"bidx": [1]}} if presets is None else presets,
        "attribution": None,
        "license": None,
        "status": "ok",
        "first_seen": NOW_ISO,
        "last_ok": NOW_ISO,
        "last_probed": NOW_ISO,
        "fail_count": 0,
        "fail_reason": None,
        "warnings": [],
    }


def _full_with_raster_catalog(rasters: dict, *, catalog: str = "gwl-fcs30d") -> dict:
    """``build_full_and_gateway``'s manifest plus one extra catalog that has
    raster records and no tilesets at all -- exactly the live
    ``gwl-fcs30d`` shape this brief is about."""
    full, _gateway = build_full_and_gateway()
    full = dict(full)
    full["catalogs"] = {
        **full["catalogs"],
        catalog: {
            "title": "Global 30 m Wetlands",
            "source": "registry",
            "catalog_url": f"https://registry.example.com/catalogs/{catalog}.json",
            "stac_valid": True,
            "tileset_count": 0,
            "warnings": [],
        },
    }
    full["rasters"] = rasters
    return full


def test_a_raster_only_catalog_gets_a_preview_picker_instead_of_the_empty_state(tmp_path):
    full = _full_with_raster_catalog(
        {
            "gwl-fcs30d/gwl-fcs30d/mosaic/data": _preview_raster_record(
                presets={"classes": {"bidx": [1]}, "years": {"bidx": [1]}},
                bounds=[-180.0, -60.0, 180.0, 85.0],
            )
        }
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()

    assert "No published tilesets" not in text
    assert 'id="tileset-picker"' in text
    assert 'id="preview-map"' in text
    # The TileJSON URL the option loads is the real, preset-substituted
    # one -- the same key the documents step writes for that preset
    # (documents.raster_tilejson_url), never the "{preset}" template the
    # Rasters section shows for pasting.
    expected = documents.raster_tilejson_url("gwl-fcs30d/gwl-fcs30d/mosaic/data", "classes")
    assert f'data-tilejson-url="{expected}"' in text
    assert (
        'data-tilejson-url="{}"'.format(
            documents.raster_tilejson_url_template("gwl-fcs30d/gwl-fcs30d/mosaic/data")
        )
        not in text
    )
    # ...drawn as a MapLibre raster source, framed on the record's own
    # bounds (the same ones its TileJSON carries).
    assert 'data-kind="raster"' in text
    assert 'data-bounds="-180.0,-60.0,180.0,85.0"' in text


def test_raster_preview_uses_the_first_preset_of_the_index_entrys_own_list(tmp_path):
    # The entry's presets list is sorted (documents._catalog_raster_entry),
    # so "the first preset" is a deterministic choice both the page and
    # catalogs/{catalog}/index.json agree on.
    full = _full_with_raster_catalog(
        {
            "gwl-fcs30d/a": _preview_raster_record(
                collection_id="a", presets={"years": {"bidx": [1]}, "classes": {"bidx": [1]}}
            )
        }
    )
    doc = documents.build_catalog_index("gwl-fcs30d", full)
    entry = doc["rasters"][0]
    assert entry["presets"][0] == "classes"

    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    assert f'data-preset="{entry["presets"][0]}"' in text
    assert f'data-tilejson-url="{PUBLIC_BASE}/raster/gwl-fcs30d/a/classes/tilejson.json"' in text


def test_a_raster_with_no_preset_is_not_previewable_and_the_page_says_so(tmp_path):
    # contracts.md §18: no rung matched means no tiles, no TileJSON -- such
    # a record has nothing to draw, so it stays out of the picker and the
    # empty state is correct for a catalog that has only those.
    full = _full_with_raster_catalog(
        {"gwl-fcs30d/no-presets": _preview_raster_record(collection_id="no-presets", presets={})}
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    assert "No published tilesets or rasters to preview" in text
    assert 'id="tileset-picker"' not in text
    assert "Rasters we could not render" in text


def test_a_catalog_with_no_tilesets_and_no_rasters_still_says_it_is_empty(tmp_path):
    full = _full_with_raster_catalog({})
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    assert "No published tilesets or rasters to preview" in text
    assert 'id="preview-map"' not in text


def test_a_catalog_with_both_tilesets_and_rasters_groups_the_picker(tmp_path):
    full = _full_with_raster_catalog(
        {"unosat/fwi": _preview_raster_record(catalog="unosat", collection_id="fwi")}
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "unosat" / "index.html").read_text()

    # Both kinds of entry in the one picker, each under its own group --
    # the tileset group carries the id assets/site.js appends a
    # fetched-from-index tileset into, so a paginated tileset can never
    # land after the rasters.
    assert '<optgroup label="Tilesets" id="tileset-options">' in text
    assert '<optgroup label="Rasters">' in text
    assert 'value="unosat/imagery"' in text
    assert 'value="unosat/fwi"' in text
    assert f'data-tilejson-url="{PUBLIC_BASE}/raster/unosat/fwi/classes/tilejson.json"' in text


def test_a_tileset_only_catalog_keeps_the_ungrouped_picker_it_always_had(tmp_path):
    full, _gateway = build_full_and_gateway()
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert "optgroup" not in text
    assert ">Tileset</label>" in text


def test_raster_preview_options_are_well_formed_html_with_no_script_or_handler(tmp_path):
    full = _full_with_raster_catalog(
        {
            "gwl-fcs30d/a": _preview_raster_record(collection_id="a"),
            "gwl-fcs30d/b": _preview_raster_record(collection_id="b", kind="zarr"),
        }
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    checker = _parse(text)
    assert checker.errors == []
    assert checker.on_attrs == []
    assert checker.javascript_urls == []
    for script in checker.scripts:
        assert script.get("src")
    _assert_only_known_hosts(checker.srcs, extra_hosts=_publisher_hosts(full))


def test_rasters_are_still_previewable_when_no_tileset_section_fits(tmp_path, monkeypatch):
    # task-13 brief C4: a catalog whose sections do not fit the byte budget
    # renders none of them server-side and says so. Its raster records are
    # not affected by that budget at all, so they still fill the picker --
    # and the "none of them is small enough" sentence is still said.
    monkeypatch.setattr(pages, "MAX_INLINE_SECTION_BYTES", 0)
    full = _full_with_raster_catalog(
        {"unosat/fwi": _preview_raster_record(catalog="unosat", collection_id="fwi")}
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "unosat" / "index.html").read_text()

    assert "None of them is small enough" in text
    assert "No published tilesets" not in text
    assert f'data-tilejson-url="{PUBLIC_BASE}/raster/unosat/fwi/classes/tilejson.json"' in text
    # The tileset group is still there (empty), so the tilesets site.js
    # fetches from the catalog index land in it rather than after the
    # rasters.
    assert '<optgroup label="Tilesets" id="tileset-options">' in text
    assert "load-more-tilesets" in text
    checker = _parse(text)
    assert checker.errors == []


def test_a_raster_only_catalog_labels_the_picker_raster_not_tileset(tmp_path):
    # Review nit 1: a catalog with nothing but raster records (gwl-fcs30d
    # itself) used to label its picker "Tileset or raster" -- there is no
    # tileset in it to pick.
    full = _full_with_raster_catalog({"gwl-fcs30d/a": _preview_raster_record(collection_id="a")})
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    assert ">Raster</label>" in text
    assert "Tileset or raster" not in text

    # ...and a catalog that has both still says so.
    both_full = _full_with_raster_catalog(
        {"unosat/fwi": _preview_raster_record(catalog="unosat", collection_id="fwi")}
    )
    pages.write_pages(tmp_path, both_full)
    both = (tmp_path / "catalogs" / "unosat" / "index.html").read_text()
    assert ">Tileset or raster</label>" in both


def test_the_preview_picker_bounds_how_many_rasters_it_inlines(tmp_path):
    # Review nit 2: catalogs/{catalog}/index.json holds up to
    # documents.MAX_RASTERS_IN_INDEX (500) raster entries, so the picker
    # needs the same kind of budget the tileset sections have.
    rasters = {
        f"gwl-fcs30d/r{index:03d}": _preview_raster_record(collection_id=f"r{index:03d}")
        for index in range(pages.MAX_INLINE_RASTER_PREVIEWS + 7)
    }
    full = _full_with_raster_catalog(rasters)
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()

    assert text.count('data-kind="raster"') == pages.MAX_INLINE_RASTER_PREVIEWS
    # The ones past the budget are counted, and still listed with their
    # URLs in the Rasters section below.
    assert "7 more rasters" in text
    assert f"{PUBLIC_BASE}/raster/gwl-fcs30d/r056/{{preset}}/tilejson.json" in text
    checker = _parse(text)
    assert checker.errors == []


def test_the_raster_picker_budget_is_measured_in_rendered_bytes(tmp_path, monkeypatch):
    # The byte half of the budget, measured on the very template the page
    # includes for each entry (the same rule _inline_sections follows).
    monkeypatch.setattr(pages, "MAX_INLINE_RASTER_PREVIEW_BYTES", 600)
    rasters = {
        f"gwl-fcs30d/r{index}": _preview_raster_record(collection_id=f"r{index}")
        for index in range(6)
    }
    full = _full_with_raster_catalog(rasters)
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    inlined = text.count('data-kind="raster"')
    assert 0 < inlined < 6
    assert f"{6 - inlined} more raster" in text


def test_one_oversized_raster_entry_is_still_previewable(tmp_path, monkeypatch):
    # Unlike a tileset section, the first raster entry is kept even when it
    # alone exceeds the budget: it has no "rendered in the browser from the
    # catalog index" second path, and an empty preview map would be worse.
    monkeypatch.setattr(pages, "MAX_INLINE_RASTER_PREVIEW_BYTES", 1)
    full = _full_with_raster_catalog(
        {
            "gwl-fcs30d/a": _preview_raster_record(collection_id="a"),
            "gwl-fcs30d/b": _preview_raster_record(collection_id="b"),
        }
    )
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "gwl-fcs30d" / "index.html").read_text()
    assert text.count('data-kind="raster"') == 1
    assert "1 more raster" in text
    assert "No published tilesets" not in text


# site.css has to PARSE, not merely exist (2026-12-18)


def _css_source() -> str:
    return (Path(pages.__file__).parent / "static" / "site.css").read_text(encoding="utf-8")


def _css_without_comments(css: str) -> str:
    """``css`` with comments AND string bodies blanked, line numbers kept.

    String-aware on purpose. A brace inside a CSS string is not a brace,
    so ``content: "{"`` would otherwise fail the balance check on
    perfectly valid CSS, and a regex that strips comments without knowing
    about strings would mangle ``content: "/* x */"``. This file already
    carries ``content: ""``, so neither is hypothetical.
    """
    out: list[str] = []
    index = 0
    quote: str | None = None
    while index < len(css):
        char = css[index]
        if quote is not None:
            if char == "\\" and index + 1 < len(css):
                out.append("  ")
                index += 2
                continue
            if char == quote:
                quote = None
                out.append(char)
            else:
                out.append("\n" if char == "\n" else " ")
            index += 1
            continue
        if css.startswith("/*", index):
            end = css.find("*/", index + 2)
            end = len(css) if end == -1 else end + 2
            out.append("\n" * css.count("\n", index, end))
            index = end
            continue
        if char in "\"'":
            quote = char
        out.append(char)
        index += 1
    return "".join(out)


def test_site_css_braces_balance() -> None:
    """A stray brace makes every browser silently drop the rest of the file.

    `test_site_css_and_site_js_are_copied_verbatim` only proves the bytes
    arrive; it cannot tell a stylesheet from a sentence.
    """
    depth = 0
    for char in _css_without_comments(_css_source()):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            assert depth >= 0, "a closing brace with no rule open"
    assert depth == 0, f"{depth} rule(s) are never closed"


def test_every_unindented_rule_in_site_css_starts_at_the_top_level() -> None:
    """The shape an unclosed rule actually takes.

    Shipped on 2026-12-18: a conflict resolution dropped the closing brace
    of `.basemap-map-stage .basemap-switcher-map`, so the whole
    `/basemaps/customize/` block that followed was parsed as part of that
    rule's body. Chrome kept 127 rules and dropped the rest, and the
    customizer rendered as an unstyled document in production.

    Braces still balanced locally for a while, so this checks the
    structure rather than the count: this file indents nested rules inside
    `@media`, so a rule starting in column 0 must open at depth 0.
    """
    depth = 0
    offenders = []
    for number, line in enumerate(_css_without_comments(_css_source()).split("\n"), 1):
        if line[:1].strip() and "{" in line and depth != 0:
            offenders.append(f"line {number}: {line.strip()[:60]}")
        depth += line.count("{") - line.count("}")
    assert offenders == [], "rule(s) swallowed by an unclosed rule above: " + "; ".join(offenders)


def test_the_customize_page_rules_survive_parsing() -> None:
    """The rules the app layout needs, read the way a browser reads them.

    Grepping the file would have passed all through the outage: the text
    was present, just unreachable.
    """
    css = _css_without_comments(_css_source())
    depth = 0
    top_level = []
    for line in css.split("\n"):
        if line[:1].strip() and "{" in line and depth == 0:
            top_level.append(line.split("{")[0].strip())
        depth += line.count("{") - line.count("}")
    joined = " ".join(top_level)
    for selector in ("body.app-shell", ".customize-layout", ".customize-panel"):
        assert selector in joined, f"{selector} is not a top-level rule"


def test_the_css_reader_is_not_confused_by_braces_in_strings() -> None:
    """Guards the guard: these checks must not fire on valid CSS."""
    assert _css_without_comments('a { content: "{"; }').count("{") == 1
    assert _css_without_comments('a { content: "}"; }').count("}") == 1
    assert _css_without_comments('a { content: "/* x */"; }').count("{") == 1


def test_the_selected_basemap_chip_is_not_just_a_hovered_one() -> None:
    """``.basemap-chip.is-active`` must differ from hover by more than a
    border width.

    Both states already share ``border-color: var(--accent)``, so the tint
    and the heavier weight are the whole cue that a chip is SELECTED
    rather than merely under the pointer. ``--accent-tint`` exists for
    exactly this, as its own definition comment says.

    Lost on 2026-12-18 when a brace was restored one declaration too
    early. The brace checks above cannot see this: the file parsed
    perfectly, the rule had simply gone quiet.
    """
    css = _css_without_comments(_css_source())
    start = css.index(".basemap-chip.is-active {")
    body = css[start : css.index("}", start)]
    assert "background: var(--accent-tint)" in body
    assert "font-weight: 700" in body


def _full_with_two_styles_on_one_tileset():
    """trimet/roads with an extra non-default style beside the fixture's own.

    The base fixture already publishes "default" and "muted" for this
    tileset, so this adds a third.
    """
    full, _gateway = build_full_and_gateway()
    full["styles"]["trimet/roads/style-by-type"] = {
        "tileset_ids": ["trimet/roads"],
        "source_href": "https://trimet.example.org/styles/roads-by-type.json",
        "title": "TriMet Roads by type",
        "is_default": False,
        "result": "ok",
        "notes": [],
    }
    return full


def _roads_option(tmp_path) -> str:
    """The rendered <option> for trimet/roads, tag only."""
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    start = text.index('<option value="trimet/roads"')
    return text[start : text.index(">", text.index("data-styles", start)) + 1]


def test_the_tileset_option_carries_every_style_not_just_the_default(tmp_path) -> None:
    """The preview used style_links[0] alone and offered no way to the rest."""
    pages.write_pages(tmp_path, _full_with_two_styles_on_one_tileset())
    option = _roads_option(tmp_path)

    urls = re.findall(r'"url": "([^"]+)"', option)
    assert len(urls) == 3, f"expected all three published styles, got {urls}"
    assert any(url.endswith("style-by-type.json") for url in urls), (
        "the extra style is published but the <option> does not carry it, so "
        "the style picker cannot offer it"
    )
    # The publisher's own titles, shown verbatim rather than derived from
    # the asset key, which would be us inventing names for their work.
    assert "TriMet Roads by type" in option


def test_the_declared_default_style_comes_first_in_the_option(tmp_path) -> None:
    """Entry 0 must be the style the publisher marked default.

    The picker opens on entry 0, so this ordering is the whole reason the
    preview shows the publisher's choice. The obvious test -- compare
    entry 0 against data-style-url -- CANNOT FAIL: both are
    style_links[0], so it only proves the template read index 0 twice.
    That tautology is how an alphabetical order shipped while the code
    claimed to honour the Portolan `default: true` marker.

    So this uses a non-default style whose key sorts BEFORE the default.
    """
    full, _gateway = build_full_and_gateway()
    # "aerial" sorts before "default"; is_default is False.
    full["styles"]["trimet/roads/aerial"] = {
        "tileset_ids": ["trimet/roads"],
        "source_href": "https://trimet.example.org/styles/aerial.json",
        "title": "Aerial",
        "is_default": False,
        "result": "ok",
        "notes": [],
    }
    pages.write_pages(tmp_path, full)
    option = _roads_option(tmp_path)

    urls = re.findall(r'"url": "([^"]+)"', option)
    assert urls[0].endswith("default.json"), (
        f"the picker opens on entry 0, and entry 0 is not the declared default; the list is {urls}"
    )
    # The pre-picker fallback is the same value and was wrong the same way.
    fallback = re.search(r'data-style-url="([^"]+)"', option)
    assert fallback is not None and fallback.group(1).endswith("default.json")


def test_a_single_style_tileset_carries_no_style_list(tmp_path) -> None:
    """The attribute costs bytes against the inline-section budget and the
    picker needs two styles before it shows anything, so a tileset with one
    style must not carry it at all."""
    full, _gateway = build_full_and_gateway()
    for key in [k for k in full["styles"] if k.startswith("trimet/roads/")][1:]:
        del full["styles"][key]
    pages.write_pages(tmp_path, full)
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    start = text.index('<option value="trimet/roads"')
    option = text[start : text.index(">", start) + 1]
    assert "data-style-url=" in option, "the single style is still the preview's"
    assert "data-styles=" not in option


def test_the_catalog_page_has_a_style_picker_the_script_can_fill(tmp_path) -> None:
    pages.write_pages(tmp_path, _full_with_two_styles_on_one_tileset())
    text = (tmp_path / "catalogs" / "trimet" / "index.html").read_text()
    assert 'id="style-picker"' in text
    # Hidden until site.js finds a tileset with more than one style, so a
    # catalog publishing one style per tileset looks exactly as it did.
    assert 'id="style-picker-row" hidden' in text

    js = (tmp_path / "assets" / "site.js").read_text()
    assert "syncStylePicker" in js
    assert 'getElementById("style-picker")' in js
