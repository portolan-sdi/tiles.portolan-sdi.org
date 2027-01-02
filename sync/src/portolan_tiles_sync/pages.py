"""Human-readable HTML pages (contracts.md §8 last two bullets; task-6
brief part C): ``index.html``, ``catalogs/index.html``,
``catalogs/{catalog}/index.html``, plus the shared ``assets/site.css`` and
``assets/site.js``.

Rendered with Jinja2, ``autoescape=True`` for every template, so no
publisher-derived string is ever marked safe and no page is built by string
concatenation. A publisher URL is placed in an ``href`` only after
``is_https_url`` confirms it is ``https``, and is rendered with
``rel="noopener noreferrer nofollow"``.

Every page carries a strict Content-Security-Policy meta tag
(``CSP_CONTENT``): ``default-src 'none'``; scripts and styles load only
from ``'self'`` and the one pinned CDN origin (``CDN_ORIGIN``, matching the
pinned MapLibre GL JS version); no inline script anywhere -- the map/search
glue lives entirely in ``assets/site.js``, loaded with a plain ``<script
src>``, and the data it needs travels as ``data-*`` attributes on the
tileset picker's ``<option>`` elements or is fetched from the catalog's own
``index.json`` (CSP's ``connect-src 'self'``), never as inline JSON.

A page renders tileset sections until it has 50 of them or 250,000 bytes of
rendered section HTML, whichever comes first; ``assets/site.js`` fetches the
rest from ``catalogs/{catalog}/index.json`` on demand. Every page here,
including the sections a paginated catalog does render, is readable with
JavaScript disabled -- only the live map preview and the search-box
filtering (and the tilesets past the inline ones) need it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, Template

from . import basemapmeta, documents, guard, llmstxt, sanitize, siteio
from .styles import PUBLIC_BASE

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

#: Pinned MapLibre GL JS release (task-6 brief part C): version, URLs, and
#: the Subresource Integrity hash of each file as published at that version
#: (computed once, during development, from the exact files these URLs serve).
MAPLIBRE_VERSION = "3.6.2"
CDN_ORIGIN = "https://unpkg.com"
MAPLIBRE_JS_URL = f"{CDN_ORIGIN}/maplibre-gl@{MAPLIBRE_VERSION}/dist/maplibre-gl.js"
MAPLIBRE_CSS_URL = f"{CDN_ORIGIN}/maplibre-gl@{MAPLIBRE_VERSION}/dist/maplibre-gl.css"
MAPLIBRE_JS_INTEGRITY = (
    "sha384-3WUbXI7T+/GIrWP/5MDMjhzLyHQ+0utF3PnJ7ozD7UeN1/bbZ96Hk+Vvd024VYfW"
)
MAPLIBRE_CSS_INTEGRITY = (
    "sha384-p5cy4wHtKSqjnLUNjQ+8ffCwUp0vlLS+6lg1lc3qqXax2E1EmVCMCAimU+R0MOZH"
)

#: Pinned OpenLayers + ol-mapbox-style releases for ``/basemaps/openlayers/``,
#: the one page that renders these styles in a renderer other than MapLibre.
#: Same rule as ``MAPLIBRE_VERSION`` above: exact version, exact file, and the
#: Subresource Integrity hash of the bytes that URL serves at that version
#: (recomputed, not copied, whenever a version here changes --
#: ``curl -sL <url> | openssl dgst -sha384 -binary | openssl base64 -A``).
#:
#: ``ol`` is pinned EXPLICITLY and deliberately, not left to float:
#: ``ol-mapbox-style`` declares ``peerDependencies: {"ol": "*"}`` and pins
#: nothing, and ``ol <= 10.4.x`` throws ``e.split is not a function`` on a
#: ``symbol-placement: line`` layer whose ``text-field`` is a multi-section
#: ``format`` expression -- which ``roads_labels_major``,
#: ``roads_labels_minor`` and ``water_waterway_label`` all are in every style
#: this service publishes. ``ol >= 10.5.0`` fixed that upstream
#: (``render/canvas/Executor.js`` reduces a rich-text array to plain text
#: instead of crashing), so a reader following this page must be told which
#: version to be on; ``tests/openlayers/`` pins the same two versions and
#: reproduces both halves of that (blank at 10.4.0, drawn at this pin).
#:
#: ``ol``'s npm package is ES modules, but it DOES ship the browser build at
#: ``dist/ol.js`` (a classic script defining the global ``ol``), and
#: ``ol-mapbox-style`` ships the UMD bundle ``dist/olms.js`` (global
#: ``olms``), which does not bundle ``ol`` -- it reads it off that same
#: global. Both files were confirmed to exist at these exact versions before
#: being written down here; neither library needs a module script, so this
#: page stays a plain pinned-CDN page exactly like the MapLibre ones.
OL_VERSION = "10.11.0"
OLMS_VERSION = "13.11.0"
OL_JS_URL = f"{CDN_ORIGIN}/ol@{OL_VERSION}/dist/ol.js"
OL_CSS_URL = f"{CDN_ORIGIN}/ol@{OL_VERSION}/ol.css"
OLMS_JS_URL = f"{CDN_ORIGIN}/ol-mapbox-style@{OLMS_VERSION}/dist/olms.js"
OL_JS_INTEGRITY = (
    "sha384-rwbCGPbgxLkcQaFvIra1Vz3KBT1yBeF2/1VgLs/gCCNCJ61GHJGimHpkufVKcqap"
)
OL_CSS_INTEGRITY = (
    "sha384-Jpg1uvTciFJuHq+90Ly0/2SKRT9yS5OhbIN5FuFoFWji9fc44ok8xxO88CJi8Z5W"
)
OLMS_JS_INTEGRITY = (
    "sha384-LDwYsAggpIwI/KwFY71bLXYTc9ZYIOkDoPyjGCnfYLijFzlMYqcxwCEDpBZf08h1"
)

#: contracts.md §8 / task-6 brief part C: default-src 'none'; scripts and
#: styles only from 'self' and the one pinned CDN origin; img-src 'self'
#: data: blob: (MapLibre draws tiles to a canvas via blob/data URIs);
#: connect-src 'self' (tile/TileJSON/style fetches never leave this host);
#: worker-src blob: (MapLibre's web worker is created from a blob: URL);
#: child-src blob: (the worker above is also a "child" in older engines);
#: base-uri 'none' and form-action 'none' (review fix round 1, item 5:
#: nothing on these pages ever needs <base> or a form submission, so both
#: are shut off rather than left to their default-src fallback).
CSP_CONTENT = (
    "default-src 'none'; "
    f"script-src 'self' {CDN_ORIGIN}; "
    f"style-src 'self' {CDN_ORIGIN}; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "worker-src blob:; "
    "child-src blob:; "
    "base-uri 'none'; "
    "form-action 'none'"
)

#: The raster record whose tiles the hybrid basemaps draw beneath
#: themselves. ``portolan-hybrid`` is overlayOnly (lines and symbols, no
#: background, no fill: basemaps/portolan-flavors.mjs's comment on
#: ``PORTOLAN_HYBRID``) -- a map of it alone is nearly blank, so selecting
#: it on ``/basemaps/`` (on either side of a compare mode) and its own
#: detail page both draw imagery underneath.
#:
#: Until 2027-01-02 that imagery was EOX's EOxCloudless service, a stopgap
#: the basemaps-pages design doc (2026-12-17) said should move to this
#: service's own Sentinel-2 quarterly cloudless mosaics "once those are
#: served as raster tiles". #111 made them renderable and #108 gave every
#: quarter an overview, so this is that move. Three things get better as
#: a result:
#:
#: - **Licence.** EOX's tiles are CC BY-NC-SA 4.0, non-commercial only, so
#:   every page showing them had to tell a reader to supply their own
#:   imagery under their own terms. These are Copernicus Sentinel data
#:   under the Copernicus Sentinel Data Legal Notice: free, open, and
#:   commercial use allowed. The warning goes away because the constraint
#:   it warned about does.
#: - **CSP.** The tiles are same-origin, so ``connect-src 'self'`` already
#:   covers them and every page keeps the strict ``CSP_CONTENT``. The
#:   widened ``CSP_CONTENT_WITH_EOX`` and its ``_EOX_HOST`` are gone
#:   rather than left allowing a host nothing loads from any more.
#: - **Staleness.** The URL carries NO step segment, which is not an
#:   oversight: a step-less raster URL serves the record's default step by
#:   contract (§17 R10(a)), and the default step is the newest one
#:   (``documents``). So this tracks the latest published quarter for ever
#:   without this file, or any page, naming a quarter at all.
#:
#: Verified facts (2027-01-02), not assumed, against the live service:
#: - The record's own per-preset TileJSON reports ``minzoom`` 0,
#:   ``maxzoom`` 14 and 36 steps; ``max_zoom`` below is that 14, NOT EOX's
#:   18. Native Sentinel-2 ground detail runs out around z13-14 either
#:   way, so what changes is that MapLibre now overzooms honestly instead
#:   of requesting tiles the publisher interpolated.
#: - ``{z}/{x}/{y}`` is the ordinary axis order here. EOX's WMTS needed
#:   ``{z}/{y}/{x}`` (row before column); do not carry that over.
#: - The collection declares no ``attribution`` string of its own, so the
#:   one below is written from its STAC ``providers`` (ESA as producer,
#:   the European Commission as licensor).
#:
#: Every fact about the imagery shown lives in this one dict, which is
#: what made this swap a small change; keep it that way. Nothing in the
#: rest of this module, the templates, or ``site.js`` hard-codes any of
#: it -- they all read ``imagery.*``.
#:
#: ``HYBRID_IMAGERY_RASTER_ID`` is pinned in ``sources/overrides.yaml``
#: (which is also where the record's title and its ``natural`` preset come
#: from), and ``test_basemaps_pages`` asserts the two still agree -- so if
#: that key is ever renamed, CI says so rather than the hybrid pages
#: quietly serving 404s.
HYBRID_IMAGERY_RASTER_ID = (
    "sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02"
)
HYBRID_IMAGERY_PRESET = "natural"

HYBRID_IMAGERY = {
    "tile_url": (
        f"{PUBLIC_BASE}/raster/{HYBRID_IMAGERY_RASTER_ID}"
        f"/{HYBRID_IMAGERY_PRESET}/{{z}}/{{x}}/{{y}}.png"
    ),
    "tile_size": 256,
    "max_zoom": 14,
    "attribution": (
        "Contains modified Copernicus Sentinel data, processed by "
        "Sinergise and CloudFerro, hosted by Taylor Geospatial Engine"
    ),
    "license": "Copernicus Sentinel Data Legal Notice",
    "license_url": (
        "https://sentinels.copernicus.eu/documents/247904/690755/"
        "Sentinel_Data_Legal_Notice"
    ),
}

#: How much of a catalog a page renders server-side (review fix round 5,
#: ruling 4): sections are added until either of these is reached, and the
#: rest are fetched from the catalog's index.json by ``assets/site.js``. The
#: old rule -- render everything below 200 tilesets, 50 above it -- meant a
#: 62-tileset catalog rendered all 62, which for worst-case tilesets
#: measured a 413,797-byte page; a byte budget bounds the page whatever the
#: tilesets look like, and the count keeps an ordinary page small.
MAX_INLINE_TILESETS = 50
MAX_INLINE_SECTION_BYTES = 250_000

#: The last line of defence for a page, the way ``documents.MAX_DOCUMENT_BYTES``
#: is for a document (ruling 4): a rendered page past this is not written --
#: a minimal page pointing at the catalog's index.json is written instead,
#: with a run-level warning.
MAX_PAGE_BYTES = 2 * 1024 * 1024

#: contracts.md §2 route table; review fix round 1, item 5.
ROBOTS_TXT = "User-agent: *\nAllow: /\n"

#: Review fix round 1, item 3: the catalog-level "styles we could not use"
#: list (rejected styles with no tileset section of their own to live in)
#: is capped in HTML the same way tileset sections are; the full list is
#: always in catalogs/{catalog}/index.json.
MAX_INLINE_REJECTED_STYLES = 50

#: Review fix round 2, item 1: a page lists at most this many layer ids per
#: tileset section, with a "+N more" count taken from the entry's
#: ``layer_count`` -- the catalog index document itself carries at most
#: ``documents.MAX_LAYERS_IN_INDEX_ENTRY`` ids (review fix round 4, item 1c).
MAX_LAYERS_SHOWN_ON_PAGE = 100

#: Review fix round 4, item 3: the only basemap style names index.html will
#: build a link for -- the characters a ``basemaps/styles/{name}.json``
#: route can actually carry, unescaped and unambiguous (RFC 3986 unreserved
#: characters, at most 64 of them). A name outside this gets no link at all.
#: A dot-only name is refused here too (task-13 brief E3): it is the same
#: pattern ``basemaps.STYLE_NAME_RE`` enforces on the way in.
BASEMAP_STYLE_NAME_RE = re.compile(r"(?!\.+\Z)(?!.*\.\.)[A-Za-z0-9._~-]{1,64}")

#: Review fix round 3, item 1d: a publisher URL shown as its own link
#: text (or as plain display text) is truncated to this length; the
#: href (where there is one) always keeps the full URL.
MAX_URL_DISPLAY_LENGTH = 200

#: pages-brief part 1: the one basemap style this service's preview map
#: looks for, named once here and read from the manifest's own
#: ``basemaps`` section (never a second constant) -- so a build with no
#: basemaps, or one that built a different style only, leaves the preview
#: exactly as it was before this feature (no ``data-basemap-url``, no
#: dependency on a basemap existing at all).
DEFAULT_BASEMAP_STYLE_NAME = "protomaps-light"

#: /stats/ draws its heat layer on a dark canvas, so it asks for a dark
#: basemap style instead of the light one the catalog previews use, in
#: this order of preference. None of these existing is not a failure:
#: ``stats.js`` then draws its own graticule on the plain dark
#: background, exactly as it does when no basemaps were built at all --
#: what it never does is fall back to ``DEFAULT_BASEMAP_STYLE_NAME``,
#: whose light land and white labels would wash the heat layer out.
#:
#: ``portolan-dark`` leads since the Overture styles were withdrawn
#: (issue #63): it was built for this, where ``protomaps-dark`` was not.
#: Measured against each style's own ``earth`` fill, Portolan Dark's label
#: colours sit at 5.7-9.7x the contrast ratio of Protomaps Dark's 1.5-3.8x,
#: and it draws water *darker* than land rather than lighter -- which keeps
#: the land reading as the surface a heat layer sits on top of.
#: ``overture-dark`` was the third entry here until that withdrawal; it
#: never failed loudly, it simply stopped being built and fell through.
STATS_BASEMAP_STYLE_NAMES = ("portolan-dark", "protomaps-dark", "protomaps-black")


@dataclass(frozen=True, slots=True)
class PagesWritten:
    """What ``write_pages`` did: the site-bucket keys it wrote, any
    run-level warnings (a page replaced for its size), and the keys it
    INTENDED to write but could not (contracts.md §6 ``"skipped"``, fix
    round 2 M2)."""

    keys: list[str]
    warnings: list[str]
    skipped: list[str] = field(default_factory=list)


def truncation_notice(index: Mapping[str, Any]) -> str:
    """The one sentence a page shows when the catalog index it was built
    from had to be truncated (review fix round 5, ruling 5), or ``""``.

    ``assets/site.js``'s ``truncationNotice`` builds the identical string
    from the same document, so the server-rendered page and the
    client-rendered one say the same thing instead of one of them implying
    the listing is complete."""
    if not index.get("truncated"):
        return ""
    shown = len(index.get("tilesets") or [])
    total = index.get("tileset_count")
    return (
        f"This catalog has {total} tilesets, more than this listing can hold: "
        f"only the first {shown} appear here and in index.json."
    )


def styles_notice(index: Mapping[str, Any]) -> str:
    """The one sentence a page shows when the catalog index's own
    ``styles`` list was capped (task-13 brief C3), or ``""``.

    The count comes from the document's ``style_count`` -- the true total --
    not from the length of the capped list, which would always say "and 0
    more". ``assets/site.js``'s ``stylesNotice`` builds the identical
    string from the same document."""
    total = index.get("style_count")
    shown = len(index.get("styles") or [])
    if not isinstance(total, int) or total <= shown:
        return ""
    return (
        f"This catalog has {total} styles, more than this listing can hold: "
        f"only the first {shown} appear here and in index.json."
    )


def _environment() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        # Review fix round 1, item 5: unconditionally True, not
        # select_autoescape(["html"]) -- a future template added under a
        # different extension must never silently lose escaping.
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def is_https_url(value: str | None) -> bool:
    """Whether ``value`` is a well-formed ``https`` URL with a hostname and
    no embedded username/password -- the check a publisher URL must pass
    before it is placed in an ``href`` (contracts.md §8 / task-6 brief
    part C; the username/password check is review fix round 2, item 4,
    matching the equivalent check ``assets/site.js``'s ``isHttpsUrl``
    performs with the parsed ``URL`` object there)."""
    if not value:
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    return not parsed.username and not parsed.password


def _maplibre_source(tileset: Mapping[str, Any]) -> dict[str, Any]:
    if tileset["kind"] == "raster":
        return {"type": "raster", "url": tileset["tilejson_url"], "tileSize": 256}
    return {"type": "vector", "url": tileset["tilejson_url"]}


def _qgis_tiles_url(tileset: Mapping[str, Any]) -> str:
    """The tile URL QGIS's "Vector Tiles" connection actually expects.

    The generic XYZ template and TileJSON correctly keep the ``.mvt``
    extension (contracts.md §2/§8), but QGIS's Vector Tiles connection
    dialog wants the real MVT file extension, ``.pbf`` (review fix round
    1, item 1). A raster tileset keeps its real image extension.
    """
    if tileset["kind"] != "vector":
        return tileset["tiles_url"]
    prefix, _, _ext = tileset["tiles_url"].rpartition(".")
    return f"{prefix}.pbf"


def _default_basemap_style_url(full: Mapping[str, Any]) -> str | None:
    """The URL of the preview map's one basemap style
    (``DEFAULT_BASEMAP_STYLE_NAME``), or ``None`` when no basemap set has
    built that style -- in which case the preview renders exactly as it
    did before this feature, with a plain background (pages-brief part
    1: "the basemap is an enhancement, never a dependency").

    Reads ``full["basemaps"]`` the same way ``_basemap_style_sources`` does
    for the ``/basemaps/`` pages, rather than hard-coding the route a
    second time."""
    for entry in full.get("basemaps", {}).values():
        if DEFAULT_BASEMAP_STYLE_NAME in (entry.get("styles") or []):
            return f"{PUBLIC_BASE}/basemaps/styles/{DEFAULT_BASEMAP_STYLE_NAME}.json"
    return None


def _stats_basemap_style_url(full: Mapping[str, Any]) -> str | None:
    """The URL of the dark basemap style the /stats/ hero map draws on
    (``STATS_BASEMAP_STYLE_NAMES``, in preference order), or ``None`` when
    no basemap set has built any of them -- in which case the hero keeps
    its plain dark canvas and its own graticule."""
    built = {
        name
        for entry in full.get("basemaps", {}).values()
        for name in entry.get("styles") or []
    }
    for name in STATS_BASEMAP_STYLE_NAMES:
        if name in built:
            return f"{PUBLIC_BASE}/basemaps/styles/{name}.json"
    return None


def _openlayers_snippet(tileset: Mapping[str, Any], style_links: list[dict[str, str]]) -> str:
    """The "Use in OpenLayers" snippet text (pages-brief part 4), next to
    ``_maplibre_snippet`` for every tileset that gets one.

    Checked against the OpenLayers API docs rather than memory (2026-12-02,
    https://openlayers.org/en/latest/apidoc/):
    - vector: ``import VectorTileLayer from 'ol/layer/VectorTile.js'``,
      ``import VectorTileSource from 'ol/source/VectorTile.js'``,
      ``import MVT from 'ol/format/MVT.js'``.
    - raster: ``import TileLayer from 'ol/layer/Tile.js'``,
      ``import XYZ from 'ol/source/XYZ.js'``.
    - ``minZoom``/``maxZoom`` are placed on the *source* (both
      ``VectorTileSource`` and ``XYZ`` accept them directly; each doc page
      notes they are "not used if tileGrid is provided" -- no tile grid is
      built here, so they take effect).

    Every interpolated value is a JSON-encoded string/number LITERAL
    (``json.dumps``), never raw string concatenation. ``ensure_ascii=False``
    is deliberate: ``site.js``'s ``JSON.stringify`` never backslash-escapes
    a non-ASCII character or U+2028/U+2029 either (only '"', '\\\\' and the
    C0 control characters are escaped by either language's encoder), so
    matching that -- not Python's default ``ensure_ascii=True`` -- is what
    keeps the two snippets byte-identical (parity test in test_pages.py).
    The attribution text used is the same already-HTML-decoded plain text
    ``_tileset_section`` shows in its own "Attribution" row, so this
    snippet and the page agree on what the publisher actually wrote.
    """
    attribution = sanitize.decode_plain_attribution_entities(tileset.get("attribution") or "")
    tiles_url = tileset["tiles_url"]
    minzoom = tileset["minzoom"]
    maxzoom = tileset["maxzoom"]

    def lit(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    if tileset["kind"] == "raster":
        lines = [
            "import TileLayer from 'ol/layer/Tile.js';",
            "import XYZ from 'ol/source/XYZ.js';",
            "",
            "const layer = new TileLayer({",
            "  source: new XYZ({",
        ]
    else:
        lines = [
            "import VectorTileLayer from 'ol/layer/VectorTile.js';",
            "import VectorTileSource from 'ol/source/VectorTile.js';",
            "import MVT from 'ol/format/MVT.js';",
            "",
            "const layer = new VectorTileLayer({",
            "  source: new VectorTileSource({",
            "    format: new MVT(),",
        ]
    lines.append(f"    url: {lit(tiles_url)},")
    lines.append(f"    minZoom: {minzoom},")
    lines.append(f"    maxZoom: {maxzoom},")
    if attribution:
        lines.append(f"    attributions: {lit(attribution)},")
    lines.append("  }),")
    lines.append("});")
    if style_links:
        lines.append(
            "// A published style is available; apply it with ol-mapbox-style: "
            f"{style_links[0]['url']}"
        )
    return "\n".join(lines)


def _qgis_snippet(tileset: Mapping[str, Any], style_links: list[dict[str, str]]) -> str:
    lines = [
        "Layer type: Vector Tiles" if tileset["kind"] == "vector" else "Layer type: Raster",
        f"URL: {_qgis_tiles_url(tileset)}",
        f"Min. Zoom Level: {tileset['minzoom']}",
        f"Max. Zoom Level: {tileset['maxzoom']}",
    ]
    if style_links:
        lines.append("Style(s): " + ", ".join(link["url"] for link in style_links))
    return "\n".join(lines)


def _maplibre_snippet(tileset: Mapping[str, Any]) -> str:
    """The "Use in MapLibre" snippet text. Deliberately *not*
    ``sort_keys=True`` (review fix round 1, item 4): ``_maplibre_source``
    already builds its dict in a fixed, intentional order (``type``,
    ``url``, then ``tileSize`` for raster), and ``json.dumps`` preserves
    that -- matching what ``site.js``'s ``JSON.stringify`` (which always
    preserves insertion order) produces for the exact same object shape,
    so the server- and client-rendered snippets are byte-identical."""
    source_id = tileset["id"].replace("/", "-")
    return json.dumps({"sources": {source_id: _maplibre_source(tileset)}}, indent=2)


#: The imagery tile URL the "Use in MapLibre" snippet tells a reader to
#: put beneath ``portolan-hybrid``. This used to be a deliberately
#: generic placeholder: the preview's own imagery was EOX's, under a
#: non-commercial licence, so naming it here would have read as "this is
#: where you get imagery from" -- a claim this service could not make.
#: It can now. The imagery is this service's own raster tiles, openly
#: licensed (``HYBRID_IMAGERY``), so the snippet names the real URL and a
#: reader can paste it and have a working map, which is the whole point
#: of a snippet. README.md's "basemap style URLs" section shows the same
#: one.
_HYBRID_IMAGERY_SNIPPET_TILE_URL = HYBRID_IMAGERY["tile_url"]


def _basemap_maplibre_snippet(
    style_url: str, *, is_hybrid: bool, style_name: str
) -> str:
    """The "Use in MapLibre" snippet for a basemap *style* page (as opposed
    to ``_maplibre_snippet``, which is for one tileset's own overlay
    style). Every interpolated value is a JSON-encoded literal
    (``json.dumps``), matching ``_maplibre_snippet``'s own rule, for the
    same reason: no raw string concatenation into a code sample a reader
    is told to paste verbatim."""

    def lit(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    lines = [
        "const map = new maplibregl.Map({",
        "  container: 'map',",
        f"  style: {lit(style_url)},",
        "});",
    ]
    if is_hybrid:
        lines += [
            "",
            f"// {style_name} ships no imagery or background of its own --",
            "// add a raster source beneath it. This is the same Sentinel-2",
            "// quarterly cloudless mosaic this page's own preview draws, and",
            "// it serves the newest published quarter: the URL carries no",
            "// time step, and a step-less raster URL is the default step,",
            "// which is the newest one. Swap in any imagery you like.",
            "map.on('load', () => {",
            "  map.addSource('imagery', {",
            "    type: 'raster',",
            f"    tiles: [{lit(_HYBRID_IMAGERY_SNIPPET_TILE_URL)}],",
            "    tileSize: 256,",
            "  });",
            "  map.addLayer(",
            "    { id: 'imagery', type: 'raster', source: 'imagery' },",
            "    map.getStyle().layers[0].id,",
            "  );",
            "});",
        ]
    return "\n".join(lines)


def _basemap_qgis_snippet(
    style_url: str, *, is_hybrid: bool, style_name: str
) -> str:
    """The "Use in QGIS" snippet for a basemap style page. QGIS's "Vector
    Tiles" connection (Data Source Manager -> Vector Tiles -> New Generic
    Connection) takes a Style URL directly and parses the data source from
    it, so Source URL is optional -- verified against QGIS's own
    documentation (`Using Vector Tiles services`, qgis-documentation
    user_manual/managing_data_source/opening_data.rst, 2026-12-17), not
    assumed from the tileset-page QGIS snippet's shape."""
    lines = [
        "Connection type: Vector Tiles (Generic)",
        f"Style URL: {style_url}",
        "Source URL: leave blank. QGIS parses it from the style above.",
    ]
    if is_hybrid:
        lines += [
            "",
            f"{style_name} draws no imagery of its own: add a separate",
            "XYZ/WMTS raster connection for your own imagery first, then add",
            "this style's vector tile connection on top of it.",
        ]
    return "\n".join(lines)


def _basemap_openlayers_snippet(
    style_url: str, *, is_hybrid: bool, style_name: str
) -> str:
    """The "Use in OpenLayers" snippet for a basemap style page, via
    ol-mapbox-style's ``apply()`` (verified against its own README,
    2026-12-17: ``apply(target, styleUrl)`` builds an entire map from a
    style URL) -- the same function ``_tileset_section.html``'s own style
    links already point a reader at ("apply it with ol-mapbox-style")."""

    def lit(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    lines = [
        "import { apply } from 'ol-mapbox-style';",
        "",
        f"apply('map', {lit(style_url)});",
    ]
    if is_hybrid:
        lines += [
            "",
            f"// {style_name} ships no imagery of its own; add your own",
            "// raster layer to the map before calling apply(), so the",
            "// overlay has something underneath it to draw on.",
        ]
    return "\n".join(lines)


def _tileset_section(
    tileset: Mapping[str, Any], styles_by_key: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    # Review fix round 2, item 3: tileset["styles"] is now the list of full
    # style keys whose tileset_ids include this tileset (documents.py), so
    # looking them up here by that same full key -- never the bare style
    # id -- is what keeps two same-named styles in different collections
    # from being confused with one another.
    style_links = [
        {
            "key": style_key,
            "id": styles_by_key[style_key]["id"],
            "url": styles_by_key[style_key]["url"],
            # The publisher's own title for the style. The preview's style
            # picker shows it verbatim rather than deriving a label from the
            # asset key, which would be us inventing names for their work.
            # Falls back to the style id so an option is never blank.
            "title": styles_by_key[style_key].get("title")
            or styles_by_key[style_key]["id"],
            # already capped by sanitize.display_notes in documents.py.
            "notes": styles_by_key[style_key].get("notes") or [],
        }
        for style_key in tileset.get("styles", [])
        if style_key in styles_by_key and "url" in styles_by_key[style_key]
    ]

    # task-13 brief C2: the entry's ``styles`` list is capped at 50 keys and
    # 16,384 written bytes with the true total beside it, so the "+N more"
    # count comes from that total.
    style_count = tileset.get("style_count")
    if not isinstance(style_count, int) or style_count < len(style_links):
        style_count = len(style_links)

    layers = tileset.get("layers") or []
    layers_shown = layers[:MAX_LAYERS_SHOWN_ON_PAGE]
    # Review fix round 4, item 1c: the catalog-index entry carries at most
    # documents.MAX_LAYERS_IN_INDEX_ENTRY ids plus the true total, so the
    # "+N more" count comes from that total -- the length of the capped
    # list would always say "+0 more".
    layer_count = tileset.get("layer_count")
    if not isinstance(layer_count, int) or layer_count < len(layers):
        layer_count = len(layers)
    layers_remaining = layer_count - len(layers_shown)

    # task-15 brief: one example rendered-tile URL, from the entry's own
    # (already bounded) rendered_urls dict -- never rebuilt here, so the
    # page and the catalog index it comes from can never disagree about
    # the URL shown. None for a tileset with no published style (an empty
    # dict, e.g. every raster tileset) -- the template hides the row then.
    rendered_urls = tileset.get("rendered_urls") or {}
    rendered_tile_url = next(iter(rendered_urls.values()), None)

    return {
        **tileset,
        "style_links": style_links,
        # What the preview's style picker needs, and nothing else: the
        # <option> carries this as a JSON attribute, so it stays small.
        #
        # Order comes from documents._build_tileset_style_index, which puts
        # the collection's declared default (the Portolan `default: true`
        # marker) first. Not from styles.py's sort, which governs only its
        # own per-collection processing cap and never reaches this list --
        # a misreading that shipped a picker opening on the wrong style.
        "style_options": [
            {"url": link["url"], "title": link["title"]} for link in style_links
        ],
        "rendered_tile_url": rendered_tile_url,
        "styles_remaining": style_count - len(style_links),
        "layers_shown": layers_shown,
        "layers_remaining": layers_remaining,
        "qgis_snippet": _qgis_snippet(tileset, style_links),
        "maplibre_snippet": _maplibre_snippet(tileset),
        "openlayers_snippet": _openlayers_snippet(tileset, style_links),
        "source_is_https": is_https_url(tileset.get("source_url")),
        # Review fix round 3, item 1d: the href keeps the full URL (the
        # link must still work); the visible text is truncated like any
        # other display text, so a hostile-long publisher URL can't bloat
        # the page just because it's shown as its own link text.
        "source_url_display": sanitize.display_text(
            tileset.get("source_url") or "", MAX_URL_DISPLAY_LENGTH
        ),
        # Review fix round 2, item 4: plain_attribution's own entity
        # escaping is for a map-client consumer that renders it as HTML;
        # a page's own template will escape this value again on its own
        # (autoescape=True), so decoding first here -- never marking it
        # "safe" -- is what keeps the server- and client-rendered page
        # showing the same characters instead of a double-escaped one.
        "attribution": sanitize.decode_plain_attribution_entities(
            tileset.get("attribution") or ""
        ),
    }


#: review fix (raster-preview, nit 2): the preview picker's raster
#: entries go through a real budget of their own, the same way tileset
#: sections do -- ``catalogs/{catalog}/index.json``'s own ``rasters``
#: array holds up to ``documents.MAX_RASTERS_IN_INDEX`` (500) entries, and
#: inlining 500 ``<option>`` elements unconditionally is exactly the
#: unbounded page growth ``MAX_INLINE_SECTION_BYTES`` exists to prevent.
#: This budget is SEPARATE from the tileset-section one rather than carved
#: out of it (the way the rejected-styles list is), so a catalog with 50
#: fat tilesets still previews its rasters and a catalog with 500 rasters
#: still renders its tileset sections -- neither can crowd the other out.
#: 50 matches ``MAX_INLINE_TILESETS`` (a picker longer than that is not a
#: usable picker anyway); 25,000 B is 10% of the section budget and fits
#: 50 ordinary options (~250 B each) several times over.
MAX_INLINE_RASTER_PREVIEWS = 50
MAX_INLINE_RASTER_PREVIEW_BYTES = 25_000


#: Where a step segment sits in a raster tile path (contracts.md §17): it
#: is the segment IMMEDIATELY before ``{z}/{x}/{y}``, never anywhere else,
#: and never a query parameter. Matched against the catalog index entry's
#: own ``tiles_url`` template rather than rebuilt from parts, so the
#: step-bearing pattern this page shows and the step-less one it already
#: showed can never drift apart.
_TILE_XYZ_SUFFIX = "/{z}/{x}/{y}."


def _step_tiles_url_template(entry: Mapping[str, Any], preset: str) -> str | None:
    """The ready-to-paste TEMPORAL tile-URL pattern for a raster entry that
    has a time axis, or ``None`` for one that has not (issue: "the page
    exposes nothing about the temporal stuff").

    The entry's own ``tiles_url`` is a ``{preset}``/``{z}``/``{x}``/``{y}``
    template; this substitutes the concrete preset the picker will use --
    the same one ``tilejson_url`` gets, so a reader who pastes either lands
    on the same record -- and inserts a literal ``{step}`` in the one place
    §17 accepts one. ``{step}`` is left UNFILLED on purpose: the step
    labels are the per-preset TileJSON's ``steps``/``default_step`` (§8),
    which is their one exhaustive list, and the picker fills it in the
    browser from exactly that document rather than from a copy baked into
    this page.

    ``None`` whenever the entry is not temporal or its template is not the
    expected shape, so a record whose URL shape this function does not
    recognise shows no pattern rather than a wrong one."""
    if not entry.get("temporal"):
        return None
    template = entry.get("tiles_url")
    if not isinstance(template, str) or _TILE_XYZ_SUFFIX not in template:
        return None
    return template.replace("{preset}", preset).replace(
        _TILE_XYZ_SUFFIX, "/{step}" + _TILE_XYZ_SUFFIX
    )


def _raster_previews(
    catalog_doc: Mapping[str, Any], *, template: Template
) -> tuple[list[dict[str, Any]], int]:
    """The preview-picker entries for this catalog's renderable raster
    records, and how many did not fit (raster-preview brief): the catalog
    page's Preview map used to cover vector/raster *tilesets* only, so a
    catalog that publishes nothing but COG/Zarr records under ``/raster``
    (contracts.md §18) read "No published tilesets to preview" while
    listing every one of those records as plain text below.

    Each entry carries a CONCRETE TileJSON URL -- the entry's own
    ``{preset}`` template with its first preset substituted -- because a
    raster TileJSON URL names a preset where a vector one does not
    (§18), and a URL with a literal ``{preset}`` in it fetches nothing.
    The first preset of the entry's own already-sorted, already-bounded
    ``presets`` list is used, so the page and
    ``catalogs/{catalog}/index.json`` name the same one; the other
    presets stay visible (and paste-able) in the Rasters section below.

    A record with no preset is not here at all: it has no tiles and no
    TileJSON (§18) and is listed under "Rasters we could not render"
    instead. ``bounds`` comes from the index entry (``documents.
    _catalog_raster_entry``), the same ``[w, s, e, n]`` that record's
    TileJSON carries, and is what the picker's ``data-bounds`` frames the
    map to -- exactly as a tileset option's own does.

    ``MAX_INLINE_RASTER_PREVIEWS`` / ``MAX_INLINE_RASTER_PREVIEW_BYTES``
    bound what goes into the page, measured on the very template the page
    includes for each entry -- the same "render it once to measure it"
    rule ``_inline_sections`` uses, so the budget is real bytes and no
    pre-rendered HTML is ever marked safe. Unlike a tileset section,
    though, the FIRST entry is always kept: a tileset the budget drops is
    still rendered in the browser from the catalog index, where a raster
    entry has no such second path, and a preview map with nothing in it
    is worse than one option over budget -- one option being itself
    bounded by the index entry's own title/URL/preset caps (§8). The
    records that did not fit stay listed, with their tile and TileJSON
    URLs, in the page's own Rasters section, and the count returned here
    is what the page says about them."""
    candidates: list[dict[str, Any]] = []
    for entry in catalog_doc.get("rasters") or []:
        presets = entry.get("presets") or []
        url_template = entry.get("tilejson_url")
        if not presets or not url_template:
            continue
        preset = presets[0]
        bounds = entry.get("bounds")
        candidates.append(
            {
                "id": entry.get("id"),
                "title": entry.get("title") or entry.get("id"),
                "kind": entry.get("kind"),
                "preset": preset,
                # Which asset(s) of the collection this record renders
                # (``documents._raster_entry_assets``): without it every
                # record of one collection reads identically here, since
                # they all inherit the collection's own title.
                "assets": [a for a in (entry.get("assets") or []) if isinstance(a, str)],
                "temporal": bool(entry.get("temporal")),
                "step_tiles_url": _step_tiles_url_template(entry, preset),
                # A preset id is ``presets.PRESET_ID_RE`` (``[A-Za-z0-9.
                # _~:@-]``) and a raster ID is sanitized to the §1 segment
                # grammar, so substituting one into the other's own
                # template cannot smuggle a path segment, a query or a
                # scheme into the result; the template escapes the value
                # on the way into the attribute regardless.
                "tilejson_url": url_template.replace("{preset}", preset),
                "bounds": bounds if isinstance(bounds, list | tuple) and len(bounds) == 4 else None,
            }
        )

    previews: list[dict[str, Any]] = []
    total_bytes = 0
    for preview in candidates[:MAX_INLINE_RASTER_PREVIEWS]:
        cost = len(template.render(p=preview).encode("utf-8"))
        if previews and total_bytes + cost > MAX_INLINE_RASTER_PREVIEW_BYTES:
            break
        total_bytes += cost
        previews.append(preview)
    return previews, len(candidates) - len(previews)


def _inline_sections(
    sections: Sequence[Mapping[str, Any]], templates: Sequence[Template]
) -> tuple[list[Mapping[str, Any]], int]:
    """The leading sections a page renders server-side, and their rendered
    size (review fix round 5, ruling 4): sections are added until either
    ``MAX_INLINE_TILESETS`` or ``MAX_INLINE_SECTION_BYTES`` of rendered
    HTML is reached, and the rest are left to ``assets/site.js``.

    Each candidate is rendered with the very templates
    ``catalog_detail.html`` includes for it -- its section and its entry in
    the preview picker -- so what is measured here is exactly what the page
    will carry -- and rendering it twice (once to
    measure, once inside the page) is what lets the budget be real bytes
    without any pre-rendered HTML ever being marked safe.

    task-13 brief C4: the first section is **not** kept unconditionally.
    One worst-case tileset's section (up to 50 style links, 100 layer ids,
    and the picker option that repeats the layer ids) can exceed the whole
    budget on its own; when it does, zero sections are rendered
    server-side and the browser renders every one of them from the catalog
    index, which is strictly better than a page that blows its own
    ceiling and gets replaced by the short stand-in."""
    kept: list[Mapping[str, Any]] = []
    total_bytes = 0
    for section in sections[:MAX_INLINE_TILESETS]:
        rendered = sum(
            len(template.render(s=section).encode("utf-8")) for template in templates
        )
        if total_bytes + rendered > MAX_INLINE_SECTION_BYTES:
            break
        total_bytes += rendered
        kept.append(section)
    return kept, total_bytes


def _catalog_detail_context(
    catalog_id: str, full: Mapping[str, Any], *, env: Environment
) -> dict[str, Any]:
    # Review fix round 5, ruling 5: the page is built from the same index
    # document that gets written -- truncated or not -- so the two can never
    # disagree about how many tilesets this catalog has. Before, the page
    # paginated over tilesets a truncated index no longer listed, and
    # "Load the rest" could not reach them.
    catalog_doc, _warning = documents.catalog_index_document(catalog_id, full)
    catalog_doc = dict(catalog_doc)
    catalog_doc["catalog_url_is_https"] = is_https_url(catalog_doc.get("catalog_url"))

    styles_by_key = {style["key"]: style for style in catalog_doc["styles"]}
    tilesets = catalog_doc["tilesets"]
    total = len(tilesets)
    # The section's own DOM id used to come from the template's loop
    # counter; it is passed in now, because a section is rendered on its own
    # to measure it (``_inline_sections``) as well as inside the page, and
    # the two must be byte-identical.
    all_sections = [
        {**_tileset_section(tileset, styles_by_key), "section_index": index}
        for index, tileset in enumerate(tilesets, start=1)
    ]
    # Both of the per-tileset templates the page includes: its section, and
    # its entry in the preview picker (whose data-layers attribute carries
    # the same layer ids again, so it is as big as the section itself).
    sections, section_bytes = _inline_sections(
        all_sections,
        [
            env.get_template("_tileset_section.html"),
            env.get_template("_tileset_option.html"),
        ],
    )
    paginate = len(sections) < total

    # ...and the picker's raster entries, through their own budget
    # (``MAX_INLINE_RASTER_PREVIEWS``), measured on the very template the
    # page includes for each of them.
    raster_previews, raster_previews_remaining = _raster_previews(
        catalog_doc, template=env.get_template("_raster_option.html")
    )

    # Review fix round 1, item 3: an ok/ok_with_notes style already shows
    # inside the section of the tileset(s) that use it; only "the styles
    # we could not use" (rejected -- they have no tileset of their own to
    # live in) get a catalog-level list, and that list is itself capped in
    # HTML (the full list is always in catalogs/{catalog}/index.json).
    rejected_styles = [
        {
            **s,
            # Review fix round 3, item 1d: same display-length cap as a
            # tileset's source_url; this position has no href at all
            # (shown as plain <code> text), so there's no link to keep
            # working, but it's still display text that shouldn't carry
            # a hostile-long URL onto the page.
            "source_url_display": sanitize.display_text(
                s.get("source_url") or "", MAX_URL_DISPLAY_LENGTH
            ),
        }
        for s in catalog_doc["styles"]
        if s.get("result") == "rejected"
    ]
    # task-13 brief C4: the rejected-styles list is rendered through the
    # SAME 250,000-byte budget the tileset sections used, and gets whatever
    # they left -- 50 rejected styles with 20 notes each could otherwise
    # add megabytes on their own, after the sections had been carefully
    # bounded. Then "and N more", from the true count.
    rejected_template = env.get_template("_rejected_style.html")
    remaining_budget = MAX_INLINE_SECTION_BYTES - section_bytes
    rejected_shown: list[Mapping[str, Any]] = []
    for style in rejected_styles[:MAX_INLINE_REJECTED_STYLES]:
        cost = len(rejected_template.render(style=style).encode("utf-8"))
        if remaining_budget - cost < 0:
            break
        remaining_budget -= cost
        rejected_shown.append(style)
    rejected_remaining = len(rejected_styles) - len(rejected_shown)

    return {
        "csp": CSP_CONTENT,
        "maplibre_js_url": MAPLIBRE_JS_URL,
        "maplibre_css_url": MAPLIBRE_CSS_URL,
        "maplibre_js_integrity": MAPLIBRE_JS_INTEGRITY,
        "maplibre_css_integrity": MAPLIBRE_CSS_INTEGRITY,
        "catalog": catalog_doc,
        "truncation_notice": truncation_notice(catalog_doc),
        "styles_notice": styles_notice(catalog_doc),
        "sections": sections,
        # raster-preview brief part 3: the Preview section's empty state
        # ("No published tilesets or rasters to preview") is only reached
        # when BOTH of these are empty.
        "raster_previews": raster_previews,
        "raster_previews_remaining": raster_previews_remaining,
        "paginate": paginate,
        "shown": len(sections),
        "total": total,
        "basemap_style_url": _default_basemap_style_url(full),
        "rejected_styles": rejected_shown,
        "rejected_styles_remaining": rejected_remaining,
    }


#: Review fix round 6, item 3: names ``BASEMAP_STYLE_NAME_RE`` admits but
#: that still can't get a working page. ``edge/viewer-request.js``'s
#: ``routeBasemaps`` checks these four literal prefixes (``tiles/``,
#: ``styles/``, ``fonts/``, ``sprites/``) BEFORE it ever reaches its own
#: page branch (correctly -- those routes must win), so a style named
#: e.g. ``"styles"`` would be linked from ``/basemaps/`` and its own
#: ``/basemaps/styles/`` page would 404 in production. A name ending
#: ``.json`` is worse: the local write for its page is
#: ``basemaps/{name}/index.html``, i.e. a directory literally named
#: ``{name}.json`` -- which collides on this build's local output tree
#: with the sibling file ``basemaps/{set}.json`` (the set's own TileJSON,
#: written by ``cli.py``) whenever that file's stem matches, raising
#: ``NotADirectory`` -- the same failure mode as the ``thumbnails/index``
#: note in contracts.md §2.
#:
#: ``openlayers`` and ``customize`` are reserved for a different reason, and
#: not at the edge: this module writes its own always-published pages at
#: ``basemaps/openlayers/index.html`` (``_basemaps_openlayers_context``) and
#: ``basemaps/customize/index.html`` (``_basemaps_customize_context``). A
#: style of either name would have its detail page silently overwritten by
#: whichever of the two was written second, so it gets the same treatment --
#: no page, no link, one build warning -- rather than a page that is not the
#: page its link promises.
_RESERVED_BASEMAP_STYLE_NAMES = frozenset(
    {"tiles", "styles", "fonts", "sprites", "openlayers", "customize"}
)


def _basemap_style_sources(
    full: Mapping[str, Any], warnings: list[str]
) -> dict[str, dict[str, Any]]:
    """For every ROUTE-SAFE basemap style name in the manifest's
    ``basemaps`` section (contracts.md §6), the set name(s) it draws tiles
    from plus that set's attribution/license/zoom range -- the facts a
    style's own detail page shows beside the style URL itself, and the
    source of truth for which styles get a ``/basemaps/{name}/`` page at
    all. The single filter both the detail-page loop and the index context
    read (``write_pages`` calls this once and passes the result to
    ``_basemaps_index_context``), so a link on ``/basemaps/`` and the page
    it points at can never disagree about which styles exist.

    A style whose name is not ``BASEMAP_STYLE_NAME_RE``, or that IS one of
    ``_RESERVED_BASEMAP_STYLE_NAMES``, or that ends ``.json``, is skipped
    outright with a build warning (same rule, same reasoning, as the
    pre-existing basemap-list code this replaces: the name becomes a route
    segment, an ``href`` and a directory on disk, and there is no safe way
    to show a link, or write a page, built from an unsafe name).

    A style can be named by more than one set entry (an Overture style is
    built from several theme archives, each its own ``full["basemaps"]``
    entry, per ``basemaps.discover_style_references``); every matching set
    name is kept, in sorted order, but attribution/license/zoom are taken
    from the first one seen, since ``sources/basemaps.yaml`` gives every
    entry under one top-level set exactly the same values for all three."""
    result: dict[str, dict[str, Any]] = {}
    for set_name, entry in sorted(full.get("basemaps", {}).items()):
        if not isinstance(entry, Mapping):
            continue
        header = entry.get("header") or {}
        for style_name in entry.get("styles") or []:
            if not isinstance(style_name, str) or not BASEMAP_STYLE_NAME_RE.fullmatch(style_name):
                continue
            if style_name in _RESERVED_BASEMAP_STYLE_NAMES or style_name.endswith(".json"):
                if style_name not in result:
                    warnings.append(
                        f"basemap style {style_name!r} is a reserved name or ends '.json'; "
                        "it would 404 at the edge, collide with a page this build writes, "
                        "or collide with a TileJSON file on disk, "
                        "so it gets no page and no link on /basemaps/"
                    )
                continue
            info = result.setdefault(
                style_name,
                {
                    "sets": [],
                    "attribution": entry.get("attribution") or "",
                    "license": entry.get("license"),
                    "minzoom": header.get("minzoom"),
                    "maxzoom": header.get("maxzoom"),
                },
            )
            info["sets"].append(set_name)
    return result


def _warn_unknown_basemap_styles(style_names: Sequence[str], warnings: list[str]) -> None:
    """Appends one warning per style the manifest publishes that
    ``basemapmeta.STYLE_META`` does not describe (design doc Rules:
    "never crash, never omit silently without a warning") -- called once
    per ``write_pages`` run, over the full set of published style names,
    so a style used by BOTH the index context and its own detail context
    (every style is) is warned about exactly once, not twice."""
    for style_name in style_names:
        if style_name not in basemapmeta.STYLE_META:
            warnings.append(
                f"basemap style {style_name!r} has no entry in basemapmeta.STYLE_META; "
                "showing it under 'Other styles' with a generic fallback description"
            )


def _basemap_card(style_name: str, info: Mapping[str, Any]) -> dict[str, Any]:
    """The shared per-style dict both ``/basemaps/`` (as a card) and
    ``/basemaps/{name}/`` (as its own header) are built from, so the two
    pages can never show a different title or description for the same
    style. Pure (no warning side effect, unlike an earlier version of this
    function) -- see ``_warn_unknown_basemap_styles`` for that, called
    once, separately, over every published style name."""
    meta = basemapmeta.describe_style(style_name)
    return {
        "name": style_name,
        "family": meta.family,
        "title": meta.title,
        "description": meta.description,
        "standing": meta.standing,
        "style_url": f"{PUBLIC_BASE}/basemaps/styles/{style_name}.json",
        "detail_url": f"/basemaps/{style_name}/",
        "is_hybrid": basemapmeta.is_overlay_style(style_name),
        "sets": list(info.get("sets") or []),
    }


def _pick_contrasting_card(
    default_card: Mapping[str, Any] | None, families: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """The compare view's default RIGHT-hand style (2026-12-18 compare-mode
    brief: "Default the right-hand style to something visibly different
    from the left so the feature demonstrates itself on first use").

    Prefers a style from a family other than ``default_card``'s own (a
    Portolan vs. Protomaps split reads as different at a glance no matter
    which two styles are picked); within that pool, prefers a dark-sounding
    name (``dark``/``black`` in the style name) for the strongest light/dark
    contrast against a typically pale default left style. Falls back to any
    other published style, then to ``default_card`` itself when it is the
    only style published at all -- never ``None`` while at least one style
    exists, so the right picker's initial render always has something to
    show once a reader enters a compare mode."""
    if default_card is None:
        for family in families:
            if family["styles"]:
                return family["styles"][0]
        return None
    candidates = [
        style
        for family in families
        for style in family["styles"]
        if style["name"] != default_card["name"]
    ]
    if not candidates:
        return default_card
    other_family = [c for c in candidates if c["family"] != default_card["family"]]
    pool = other_family or candidates
    dark = next((c for c in pool if "dark" in c["name"] or "black" in c["name"]), None)
    return dark or pool[0]


#: The overlay style ids a page offers, space-separated, for
#: ``data-overlay-styles`` on a map element. site.js tests the style it is
#: about to show against this list to decide whether imagery belongs
#: underneath. It used to compare the name against the literal
#: ``"portolan-hybrid"`` in two places, which meant the second overlay
#: (portolan-paper-hybrid, 2026-12-23) drew its lines and labels over
#: nothing on ``/basemaps/`` and in the customizer, even though the CSP and
#: the data-imagery-* attributes had already been made overlay-generic.
#: Derived
#: from ``basemapmeta.OVERLAY_STYLE_IDS``, so a third overlay needs no
#: client change at all. Sorted only so the attribute is deterministic.
#: Small counts spelled out, because the pages write prose ("the seven
#: portolan-* colour flavors"), not figures. Only the range a style family
#: can plausibly reach is covered; anything past it falls back to the
#: numeral, which is wrong-looking enough to notice but still true.
_NUMBER_WORDS = {
    1: "one",
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
    11: "eleven",
    12: "twelve",
}


def _spelled(count: int) -> str:
    return _NUMBER_WORDS.get(count, str(count))


def _overlay_style_names(names: Iterable[str]) -> str:
    return " ".join(sorted(name for name in names if basemapmeta.is_overlay_style(name)))


def _basemaps_index_context(
    full: Mapping[str, Any], sources: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """Context for ``basemaps_index.html``: every published, route-safe
    style grouped into its family section, Portolan first, Protomaps
    second (design doc: "Portolan styles first... then Protomaps
    styles") -- plus the shared compare map's default style(s) and
    whatever ``site.js`` needs to draw this service's own Sentinel-2
    imagery under ``portolan-hybrid`` when a reader selects it, on either
    side of a compare mode.

    ``sources`` is ``_basemap_style_sources(full, warnings)``'s result,
    computed once by ``write_pages`` and passed in here rather than
    recomputed (review fix round 6, item 7): the detail-page loop and this
    index context must read the identical filtered set, and a second call
    would either duplicate every build warning
    ``_basemap_style_sources``/``_warn_unknown_basemap_styles`` emit or
    require threading ``warnings`` through here too for no benefit.

    No Overture section (coordinator note, 2026-12-17; see
    ``basemapmeta``'s module docstring): this function never assumes an
    ``overture-*`` family exists -- it walks only whatever families
    ``basemapmeta.FAMILY_ORDER`` names and the manifest actually
    populates, so Overture's removal from the build (a separate change)
    needed no change here at all. The page instead always carries one
    short, factual note (``basemapmeta.OVERTURE_NOTE``) that an
    Overture-sourced basemap is being worked on, regardless of what the
    manifest currently publishes.

    Per the 2026-12-17 design doc, as revised 2026-12-18 (compare-mode
    brief): one or two MapLibre maps back this page -- one in Single mode,
    two (left/right) in Swipe or Side-by-side -- switched between styles by
    clicking a name chip (each chip is a real ``<a href="/basemaps/{name}/">``
    first, so the page works with no JS at all -- see basemaps_index.html
    and site.js's initBasemapCompare). The second map is created and torn
    down by site.js as a reader enters/leaves a compare mode; this context
    only supplies the two default styles (``default_card``/
    ``default_right_card``) it would start from."""
    cards_by_family: dict[str, list[dict[str, Any]]] = {}
    for style_name in sorted(sources, key=basemapmeta.style_order_key):
        card = _basemap_card(style_name, sources[style_name])
        cards_by_family.setdefault(card["family"], []).append(card)

    families = [
        {
            "id": family_id,
            "title": basemapmeta.FAMILY_TITLES[family_id],
            "styles": cards_by_family[family_id],
        }
        for family_id in basemapmeta.FAMILY_ORDER
        if cards_by_family.get(family_id)
    ]

    default_card = families[0]["styles"][0] if families and families[0]["styles"] else None
    default_right_card = _pick_contrasting_card(default_card, families)
    needs_imagery = any(
        card["is_hybrid"] for family in families for card in family["styles"]
    )
    overlay_style_names = _overlay_style_names(
        card["name"] for family in families for card in family["styles"]
    )

    return {
        "csp": CSP_CONTENT,
        "maplibre_js_url": MAPLIBRE_JS_URL,
        "maplibre_css_url": MAPLIBRE_CSS_URL,
        "maplibre_js_integrity": MAPLIBRE_JS_INTEGRITY,
        "maplibre_css_integrity": MAPLIBRE_CSS_INTEGRITY,
        "families": families,
        "default_card": default_card,
        "default_right_card": default_right_card,
        "overture_note": basemapmeta.OVERTURE_NOTE,
        "overture_tracking_issue_url": basemapmeta.OVERTURE_TRACKING_ISSUE_URL,
        # Review fix round 6, item 7: used to be unconditional, which
        # contradicted site.js's own imagerySourceFromElement comment
        # ("that absence is exactly what tells this code never to touch
        # the map's sources") -- on this page the attributes were never
        # absent, even with portolan-hybrid not published
        # (``needs_imagery`` False). Matching that same gate here is what
        # makes the comment true again, and it is one fewer attribute on
        # a page that will never draw imagery anyway.
        "imagery": HYBRID_IMAGERY if needs_imagery else None,
        # Travels with ``imagery`` for the same reason the comment above
        # gives: the attribute is only useful on a page that can show it.
        "overlay_style_names": overlay_style_names,
        # The "these style documents are generated" paragraph names how many
        # flavors the source repository defines, per family. Counted, not
        # written out: see basemapmeta.family_style_count.
        "portolan_flavor_count": _spelled(basemapmeta.family_style_count("portolan")),
        "protomaps_flavor_count": _spelled(basemapmeta.family_style_count("protomaps")),
        # The overlay-only cards this build published, for the paragraph that
        # warns a reader an overlay shows nothing on its own. Named rather
        # than counted, because the reader needs the ids.
        "overlay_cards": [
            card
            for family in families
            for card in family["styles"]
            if card["is_hybrid"]
        ],
        # The customizing section names the hosted typefaces. Taken from
        # the same list the edge and the customizer use, so adding a
        # family cannot leave this page telling readers it is unsupported.
        "font_families": HOSTED_FONT_FAMILIES,
    }


#: The style ``/basemaps/openlayers/`` opens on when the build published it.
#: A light style is the better first impression for "does the cartography
#: survive a second renderer" -- labels, halos, shields and casing are all
#: easier to judge on it than on a dark backdrop. When it is not published,
#: the page falls back to the first style in the same family order
#: ``/basemaps/`` itself uses, so the page is never empty while any style
#: exists, and never carries a hard-coded name that the build does not have.
OPENLAYERS_DEFAULT_STYLE_NAME = "portolan-light"

#: Where ``/basemaps/openlayers/`` opens: a city view, not the world. Every
#: layer that OpenLayers used to choke on is ``symbol-placement: line``
#: (``roads_labels_major`` is minzoom 11), so a world view would show a
#: reader nothing about the one thing this page exists to demonstrate.
#: Central London at zoom 13 puts road labels, a waterway label, water,
#: buildings and place labels on screen at once -- the same view
#: ``tests/openlayers/run.mjs`` checks every style at.
OPENLAYERS_VIEW = {"lon": -0.1246, "lat": 51.5007, "zoom": 13}


def _basemaps_openlayers_context(
    sources: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Context for ``basemaps_openlayers.html``: the same published,
    route-safe styles ``/basemaps/`` lists, switched in ONE OpenLayers map
    built by ``ol-mapbox-style``'s ``apply()``.

    Reads the identical ``sources`` mapping ``_basemaps_index_context``
    does (computed once per run by ``write_pages``) rather than its own
    list, so the three basemap page kinds -- landing, per style, and this
    one -- can never disagree about which styles exist.

    No raster imagery here, unlike the landing and detail pages:
    ``portolan-hybrid`` is shown over a plain dark CSS background instead
    (``.ol-map.is-overlay-only`` in site.css), the page says so in as many
    words, and the CSP therefore stays ``CSP_CONTENT`` untouched -- this
    page talks to no host but this one plus the pinned CDN. Showing a
    reader that the overlay's lines and labels draw in OpenLayers is the
    whole job; imagery under them would add a second licence note and a
    third-party connect-src for nothing.

    ``OPENLAYERS_VIEW`` is passed as plain data attributes, not baked into
    the script, for the same reason every other datum on these pages is:
    the CSP forbids inline script, and ``assets/site.js`` is one shared,
    cacheable file that no page may specialise by generation."""
    cards = [
        _basemap_card(style_name, sources[style_name])
        for style_name in sorted(sources, key=basemapmeta.style_order_key)
    ]
    default_card = next(
        (card for card in cards if card["name"] == OPENLAYERS_DEFAULT_STYLE_NAME),
        cards[0] if cards else None,
    )
    return {
        "csp": CSP_CONTENT,
        "ol_js_url": OL_JS_URL,
        "ol_css_url": OL_CSS_URL,
        "ol_js_integrity": OL_JS_INTEGRITY,
        "ol_css_integrity": OL_CSS_INTEGRITY,
        "olms_js_url": OLMS_JS_URL,
        "olms_js_integrity": OLMS_JS_INTEGRITY,
        "ol_version": OL_VERSION,
        "olms_version": OLMS_VERSION,
        "styles": cards,
        "default_card": default_card,
        # The URL in the page's paste-me snippet: a style the build actually
        # published, so a reader who copies it gets a map rather than a 404.
        # With nothing published it falls back to the name this page prefers,
        # which is what that URL will be once a build publishes anything.
        "example_style_url": (
            default_card["style_url"]
            if default_card
            else f"{PUBLIC_BASE}/basemaps/styles/{OPENLAYERS_DEFAULT_STYLE_NAME}.json"
        ),
        "view": OPENLAYERS_VIEW,
    }


#: The glyph families this service actually serves, by family name (no
#: ``Regular``/``Medium``/``Italic`` cut suffix) -- the list
#: ``/basemaps/customize/``'s font picker offers, and the ONE place in this
#: package to extend when a typeface is added.
#:
#: This mirrors, and must stay in lockstep with, two files outside this
#: package: ``edge/viewer-request.js``'s ``FONT_FAMILIES`` (plus its implicit
#: ``Noto Sans`` fallback in ``fontFace()``) and ``basemaps/check-fonts.mjs``'s
#: ``KNOWN_FAMILIES`` (which spells out all three cuts per family). A family
#: belongs here only once its glyph PBFs are really fetched/built and
#: published -- a style naming a fontstack that is not served validates
#: perfectly against the MapLibre style spec and then renders no text at all.
#: ``tests/test_basemaps_customize.py`` parses ``check-fonts.mjs`` and asserts
#: the two agree, so a one-sided edit fails the suite rather than the browser.
#: Extending this list is the whole job of adding a family to the picker --
#: nothing else in this package, the templates or ``site.js`` names a family.
HOSTED_FONT_FAMILIES = [
    "Noto Sans",
    "Red Hat Text",
    "Nunito",
    "Inter",
    "Fira Sans",
    "PT Sans",
    "Montserrat",
]

#: The cuts each family is served in. A style's default stack is spelled
#: ``<Family> <Cut>``, which is what makes a family swap on
#: ``/basemaps/customize/`` a one-word substitution on the *font tokens* a
#: style's token map already records (``CUSTOMIZE_FONT_TOKENS``) rather than
#: a blind search-and-replace over the whole document.
#:
#: That distinction is load-bearing: a generated style also carries per-script
#: arms (``Noto Sans Devanagari Regular v1`` and the like) which the token map
#: does NOT list, because they are not the flavor's font tokens. Swapping
#: through the token map therefore leaves every per-script fallback pointing
#: at the Noto script faces that are the only faces able to draw those
#: scripts. Required behaviour, not an accident;
#: ``tests/test_basemaps_customize.py`` pins it.
CUSTOMIZE_FONT_CUTS = ["Regular", "Medium", "Italic"]

#: The token-map entries holding a ``text-font`` name rather than a colour
#: (``basemaps/build-styles.mjs`` emits these beside the colour tokens).
#: ``/basemaps/customize/`` reads them for two things: which family the style
#: is actually published in -- so the picker opens on the truth rather than a
#: hard-coded guess -- and where to write the family a reader picks.
CUSTOMIZE_FONT_TOKENS = ["regular", "bold", "italic"]

#: The style ``/basemaps/customize/`` opens on. The dark style is the one a
#: reader is most likely to be adapting (it is the backdrop style for data
#: visualisation), and its land/water coupling -- ``background`` equal to
#: ``water`` rather than to ``earth`` -- is the interesting case the page's
#: grouping has to get right. Falls back to the first style in
#: ``/basemaps/``'s own family order when it is not published.
CUSTOMIZE_DEFAULT_STYLE_NAME = "portolan-dark"

#: Where ``/basemaps/customize/`` opens: close enough in that every group the
#: panel offers is actually on screen (land, water, parks, roads with casing,
#: buildings, labels and POIs all draw at z13), so a colour change is visible
#: the moment it is made.
CUSTOMIZE_VIEW = {"lon": -0.1246, "lat": 51.5007, "zoom": 13}

#: Where ``assets/tokenmap-{name}.json`` is served from. ``cli.py``'s
#: ``_copy_basemap_tokenmaps`` writes the file; this template is what the
#: page and the agent prompt point at, so the writer and the readers cannot
#: drift. One flat ``assets/`` file per style on purpose:
#: ``edge/viewer-request.js``'s ``routeAssets`` serves ``/assets/{file}`` for
#: SINGLE-segment names only, so ``assets/tokenmaps/{name}.json`` would 404 in
#: production however correct it looked locally.
TOKENMAP_ASSET_TEMPLATE = "/assets/tokenmap-{name}.json"

#: Where the committed token maps live (``basemaps/build-styles.mjs`` writes
#: them beside the styles ``basemaps.DEFAULT_STYLES_DIR`` points at; spelled
#: out the same way rather than imported, so page rendering does not pull in
#: that module's HTTP stack). This module reads the directory listing only to
#: decide which styles ``/basemaps/customize/`` offers
#: (``_customizable_style_names``); ``cli._copy_basemap_tokenmaps`` is what
#: copies the files themselves.
#: ``sync/src/portolan_tiles_sync/pages.py`` -> repo root is 3 parents up.
DEFAULT_TOKENMAPS_DIR = Path(__file__).resolve().parents[3] / "basemaps" / "tokenmaps"


def _customizable_style_names(tokenmaps_dir: Path = DEFAULT_TOKENMAPS_DIR) -> set[str] | None:
    """The style names that have a committed token map, or ``None`` when the
    directory is absent.

    Only these can be customised: without a token map there is nowhere to
    write a colour or a font. Today that is the five ``portolan-*`` styles;
    the upstream ``protomaps-*`` flavors are published as-is and have none,
    so offering them would be offering eight controls that do nothing.

    ``None`` (no directory at all -- a build from a tree without
    ``basemaps/tokenmaps/``) means "do not filter": the page still lists
    every published style and says, per style, that its colour map could not
    be loaded. Never an empty page, and never a silent claim that a style is
    unpublished."""
    if not tokenmaps_dir.is_dir():
        return None
    return {path.stem for path in tokenmaps_dir.glob("*.json")}

#: The upstream generator a reader needs to name if they want to regenerate a
#: style properly rather than patch a downloaded copy -- kept beside the
#: prompt text it appears in, and pinned to what ``basemaps/package.json``
#: actually depends on.
BASEMAPS_GENERATOR_PACKAGE = "@protomaps/basemaps"
BASEMAPS_GENERATOR_VERSION = "5.7.2"
BASEMAPS_REPO_URL = "https://github.com/portolan-sdi/tiles.portolan-sdi.org"

#: The guided colour groups ``/basemaps/customize/`` shows, in order, each
#: with the token whose colour the group's single input edits directly (its
#: "anchor") and the one-line explanation of what moves with it.
#:
#: Only the group's identity, label, anchor and blurb live here; WHICH tokens
#: each group covers is decided in ``static/site.js``'s ``COLOR_GROUPS``,
#: because membership is a set of name patterns evaluated against whichever
#: tokens the selected style's token map actually carries (``portolan-hybrid``
#: has no ``background``, no ``park_b`` and no ``buildings`` at all, so its
#: groups differ from every other style's). The server renders one row per
#: group id and ``site.js`` fills in the values, hiding a row whose anchor the
#: current style does not have -- so the page degrades to a visible, honest
#: list rather than to nothing, and the two halves are joined by the group id
#: alone.
CUSTOMIZE_COLOR_GROUPS = [
    {
        "id": "land",
        "label": "Land",
        "anchor": "earth",
        "blurb": (
            "The land fill and every surface drawn as a tint of it: hospital, "
            "school, industrial, pedestrian, sand, glacier, aerodrome and the "
            "landcover washes."
        ),
    },
    {
        "id": "greens",
        "label": "Parks and vegetation",
        "anchor": "park_b",
        "blurb": "Parks, woods, scrub, farmland, grassland and the zoo tint.",
    },
    {
        "id": "water",
        "label": "Water",
        "anchor": "water",
        "blurb": "Rivers, lakes, the sea, and the ocean label drawn in it.",
    },
    {
        "id": "roads",
        "label": "Roads and rail",
        "anchor": "highway",
        "blurb": (
            "Every road class with its casing, plus tunnels, bridges, rail, "
            "runways and the text on route shields. The casing/fill offset "
            "that keeps a road readable is preserved."
        ),
    },
    {
        "id": "buildings",
        "label": "Buildings",
        "anchor": "buildings",
        "blurb": "Building footprints and piers.",
    },
    {
        "id": "boundaries",
        "label": "Boundaries",
        "anchor": "boundaries",
        "blurb": "Country, state and other administrative lines.",
    },
    {
        "id": "labels",
        "label": "Labels",
        "anchor": "city_label",
        "blurb": (
            "Place, road and address label text. Their halos are not here: a "
            "halo is the land colour by design in every one of these styles, "
            "so halos move with Land."
        ),
    },
    {
        "id": "pois",
        "label": "Points of interest",
        "anchor": "pois.blue",
        "blurb": "The six POI icon colours, as one family.",
    },
]


def _basemaps_customize_context(
    sources: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Context for ``basemaps_customize.html``: ONE MapLibre map plus a side
    panel that rewrites the selected style's colour tokens and font family in
    the browser and hands the reader the result as a downloadable
    ``style.json``.

    Reads the same ``sources`` mapping ``/basemaps/`` and
    ``/basemaps/openlayers/`` do (computed once per run by ``write_pages``),
    so the four basemap page kinds can never disagree about which styles
    exist.

    Nothing here is server-side rendering of a *customised* style: the page
    fetches the committed ``/basemaps/styles/{name}.json`` and its token map
    (``TOKENMAP_ASSET_TEMPLATE``) from this same origin and does all the work
    client-side. ``connect-src 'self'`` covers both fetches -- and, since
    2027-01-02, the hybrid imagery too, which is this service's own raster
    tiles rather than a third party's -- so every one of these pages keeps
    the strict ``CSP_CONTENT``. When ``portolan-hybrid`` is among the
    offered styles the page also passes ``HYBRID_IMAGERY`` through, so the
    customizer draws the same imagery under hybrid that every other page
    showing it does.

    Only styles with a committed token map are offered
    (``_customizable_style_names``): without one there is nowhere to write a
    colour or a font, so an upstream ``protomaps-*`` flavor would be eight
    controls that do nothing. They keep their own detail pages and their place
    on ``/basemaps/``; they are simply not customisable here.

    Every datum the panel needs is a ``data-`` attribute, for the reason
    every other datum on these pages is: the CSP forbids inline script, and
    ``assets/site.js`` is one shared, cacheable file that no page may
    specialise by generation."""
    # Passed explicitly, not left to the parameter default: the default is
    # bound once at import, so a test that points DEFAULT_TOKENMAPS_DIR
    # somewhere else would otherwise not be honoured here.
    customizable = _customizable_style_names(DEFAULT_TOKENMAPS_DIR)
    cards = [
        _basemap_card(style_name, sources[style_name])
        for style_name in sorted(sources, key=basemapmeta.style_order_key)
        if customizable is None or style_name in customizable
    ]
    for card in cards:
        card["tokenmap_url"] = TOKENMAP_ASSET_TEMPLATE.format(name=card["name"])
    default_card = next(
        (card for card in cards if card["name"] == CUSTOMIZE_DEFAULT_STYLE_NAME),
        cards[0] if cards else None,
    )
    # Hybrid among the offered styles is what turns the imagery machinery
    # on, mirroring _basemaps_index_context's own ``needs_imagery``.
    needs_imagery = any(basemapmeta.is_overlay_style(card["name"]) for card in cards)
    return {
        "csp": CSP_CONTENT,
        "imagery": HYBRID_IMAGERY if needs_imagery else None,
        "overlay_style_names": _overlay_style_names(card["name"] for card in cards),
        "maplibre_js_url": MAPLIBRE_JS_URL,
        "maplibre_css_url": MAPLIBRE_CSS_URL,
        "maplibre_js_integrity": MAPLIBRE_JS_INTEGRITY,
        "maplibre_css_integrity": MAPLIBRE_CSS_INTEGRITY,
        "styles": cards,
        "default_card": default_card,
        "font_families": HOSTED_FONT_FAMILIES,
        "font_cuts": CUSTOMIZE_FONT_CUTS,
        "font_tokens": CUSTOMIZE_FONT_TOKENS,
        "color_groups": CUSTOMIZE_COLOR_GROUPS,
        "view": CUSTOMIZE_VIEW,
        "fonts_url_template": f"{PUBLIC_BASE}/basemaps/fonts/{{fontstack}}/{{range}}.pbf",
        "generator_package": BASEMAPS_GENERATOR_PACKAGE,
        "generator_version": BASEMAPS_GENERATOR_VERSION,
        "repo_url": BASEMAPS_REPO_URL,
        "public_base": PUBLIC_BASE,
    }


def _basemap_detail_context(style_name: str, info: Mapping[str, Any]) -> dict[str, Any]:
    """Context for one ``basemaps/{name}/index.html`` (``basemap_detail.html``):
    a full-width live map of this style alone, its facts, and
    ready-to-paste snippets, matching ``_tileset_section.html``'s existing
    ``<dl>`` + three ``<details>`` pattern (design doc: "A page per style:
    a live map of that style alone, its URLs, and ready-to-paste snippets
    for MapLibre, QGIS and OpenLayers")."""
    card = _basemap_card(style_name, info)
    is_hybrid = card["is_hybrid"]
    style_url = card["style_url"]
    return {
        "csp": CSP_CONTENT,
        "maplibre_js_url": MAPLIBRE_JS_URL,
        "maplibre_css_url": MAPLIBRE_CSS_URL,
        "maplibre_js_integrity": MAPLIBRE_JS_INTEGRITY,
        "maplibre_css_integrity": MAPLIBRE_CSS_INTEGRITY,
        "style": card,
        "display_sets": [
            sanitize.display_text(set_name, sanitize.MAX_TITLE_LENGTH) for set_name in card["sets"]
        ],
        "attribution": sanitize.decode_plain_attribution_entities(info.get("attribution") or ""),
        "license": info.get("license"),
        "minzoom": info.get("minzoom"),
        "maxzoom": info.get("maxzoom"),
        "maplibre_snippet": _basemap_maplibre_snippet(
            style_url, is_hybrid=is_hybrid, style_name=style_name
        ),
        "qgis_snippet": _basemap_qgis_snippet(
            style_url, is_hybrid=is_hybrid, style_name=style_name
        ),
        "openlayers_snippet": _basemap_openlayers_snippet(
            style_url, is_hybrid=is_hybrid, style_name=style_name
        ),
        "imagery": HYBRID_IMAGERY if is_hybrid else None,
    }


def _write_page(
    out_dir: Path,
    key: str,
    html: str,
    *,
    env: Environment,
    heading: str,
    json_url: str,
    keys: list[str],
    warnings: list[str],
) -> None:
    """Write one rendered page, unless it is past ``MAX_PAGE_BYTES`` (review
    fix round 5, ruling 4) -- in which case a minimal valid page naming the
    listing and linking to its JSON is written instead, and the run records
    a warning. The page is always written: a missing page is a dead link
    (and, with ``publish --delete``, a deletion), where a short page still
    takes a reader to the data."""
    body = html.encode("utf-8")
    if len(body) > MAX_PAGE_BYTES:
        warnings.append(
            f"{key} rendered to {len(body)} bytes, over the {MAX_PAGE_BYTES}-byte page "
            f"limit; wrote a minimal page linking to {json_url} instead"
        )
        html = env.get_template("page_too_large.html").render(
            csp=CSP_CONTENT, heading=heading, json_url=json_url
        )
    siteio.write_site_file(out_dir, key, html)
    keys.append(key)


def write_pages(out_dir: Path, full: Mapping[str, Any]) -> PagesWritten:
    """Render and write every HTML page and the shared static assets into
    ``out_dir``, through ``siteio.write_site_file``. Returns the site-bucket
    keys written and any run-level warnings (a page replaced for its size)."""
    now_iso = full["generated"]
    env = _environment()
    index_doc = documents.build_index(full, now_iso)
    written: list[str] = []
    warnings: list[str] = []
    skipped: list[str] = []
    page_counts: dict[str, int] = {}

    index_html = env.get_template("index.html").render(
        csp=CSP_CONTENT,
        counts=index_doc["counts"],
        catalogs=index_doc["catalogs"],
    )
    _write_page(
        out_dir,
        "index.html",
        index_html,
        env=env,
        heading="Portolan Tiles",
        json_url="/index.json",
        keys=written,
        warnings=warnings,
    )

    catalogs_index_html = env.get_template("catalogs_index.html").render(
        csp=CSP_CONTENT, catalogs=index_doc["catalogs"]
    )
    _write_page(
        out_dir,
        "catalogs/index.html",
        catalogs_index_html,
        env=env,
        heading="Catalogs",
        json_url="/index.json",
        keys=written,
        warnings=warnings,
    )

    # /basemaps/ (design doc: a landing page always exists, the way
    # catalogs/index.html does, even with zero styles published yet) and
    # one /basemaps/{name}/ per published, route-safe style. A style's own
    # page failing to render (a future bad entry) never takes the landing
    # page or any other style's page with it -- the same per-item
    # isolation the catalog-page loop below uses.
    basemap_sources = _basemap_style_sources(full, warnings)
    _warn_unknown_basemap_styles(list(basemap_sources), warnings)
    basemaps_context = _basemaps_index_context(full, basemap_sources)
    # The hybrid basemaps' imagery is one PINNED raster id (review of
    # PR #121). ``test_basemaps_pages`` asserts that id still has an
    # ``overrides.yaml`` entry, which catches the override being RENAMED
    # -- but not the record going away. ``overrides.yaml`` is
    # admin-edited and does not drop its own entry when the upstream Item
    # is archived, so that test keeps passing while all three basemap
    # pages request tiles from a route that answers 404, discovered in
    # production. This says so in the run's warnings instead.
    #
    # Gated on the context's OWN ``imagery``, not on the id alone: a run
    # that publishes no overlay style draws no imagery and does not need
    # the record, so warning there would be noise. Reusing the gate the
    # pages themselves took means the two can never disagree.
    #
    # A WARNING, not a build failure: one absent record must not cost the
    # whole site its build, and the pages degrade to a missing backdrop.
    if basemaps_context.get("imagery") is not None and HYBRID_IMAGERY_RASTER_ID not in (
        full.get("rasters") or {}
    ):
        warnings.append(
            f"the hybrid basemaps' pinned imagery record "
            f"{HYBRID_IMAGERY_RASTER_ID!r} is not in this run's rasters, so every "
            "basemap page showing an overlay style will request tiles from a route "
            "that answers 404; re-pin it in pages.HYBRID_IMAGERY_RASTER_ID"
        )
    basemaps_index_html = env.get_template("basemaps_index.html").render(**basemaps_context)
    _write_page(
        out_dir,
        "basemaps/index.html",
        basemaps_index_html,
        env=env,
        heading="Basemaps",
        json_url="/index.json",
        keys=written,
        warnings=warnings,
    )

    # /basemaps/openlayers/ -- the same styles in OpenLayers via
    # ol-mapbox-style, so a reader can see for themselves that these styles
    # are not MapLibre-only. Always written, exactly like the landing page
    # above: with zero styles published it says so, rather than vanishing
    # and leaving the link from /basemaps/ dead. Needs no edge change --
    # "openlayers" is not one of routeBasemaps's reserved prefixes, so
    # /basemaps/openlayers/ falls to the default behaviour like every other
    # /basemaps/{name}/ page (contracts.md §2).
    openlayers_html = env.get_template("basemaps_openlayers.html").render(
        **_basemaps_openlayers_context(basemap_sources)
    )
    _write_page(
        out_dir,
        "basemaps/openlayers/index.html",
        openlayers_html,
        env=env,
        heading="Basemaps in OpenLayers",
        json_url="/index.json",
        keys=written,
        warnings=warnings,
    )

    # /basemaps/customize/ -- the guided customizer: pick a style, pick a
    # hosted font family, move eight colour groups, download the result.
    # Always written, exactly like the two pages above: with zero styles
    # published it says so rather than leaving the link from /basemaps/ dead.
    # Needs no edge change for the page itself ("customize" is not one of
    # routeBasemaps's reserved prefixes, so it falls to the default behaviour
    # like every /basemaps/{name}/ page); the token maps it fetches are
    # copied to assets/tokenmap-{name}.json by cli.py, single-segment,
    # because routeAssets serves single-segment /assets/{file} only.
    customize_html = env.get_template("basemaps_customize.html").render(
        **_basemaps_customize_context(basemap_sources)
    )
    _write_page(
        out_dir,
        "basemaps/customize/index.html",
        customize_html,
        env=env,
        heading="Customize a basemap",
        json_url="/index.json",
        keys=written,
        warnings=warnings,
    )

    basemap_detail_template = env.get_template("basemap_detail.html")
    for style_name in sorted(basemap_sources, key=basemapmeta.style_order_key):
        page_key = f"basemaps/{style_name}/index.html"
        with guard.item_guard(
            "basemap style page",
            page_key,
            warnings,
            skipped=skipped,
            key=page_key,
            counts=page_counts,
        ):
            context = _basemap_detail_context(style_name, basemap_sources[style_name])
            html = basemap_detail_template.render(**context)
            _write_page(
                out_dir,
                page_key,
                html,
                env=env,
                heading=context["style"]["title"],
                json_url=f"{PUBLIC_BASE}/basemaps/styles/{style_name}.json",
                keys=written,
                warnings=warnings,
            )

    detail_template = env.get_template("catalog_detail.html")
    for catalog_id in sorted(full.get("catalogs", {})):
        # contracts.md §8: one catalog's page never aborts the step. A
        # malformed record in one catalog used to take every later
        # catalog's page -- and the static assets and robots.txt -- with it.
        page_key = f"catalogs/{catalog_id}/index.html"
        with guard.item_guard(
            "catalog page", page_key, warnings, skipped=skipped, key=page_key, counts=page_counts
        ):
            context = _catalog_detail_context(catalog_id, full, env=env)
            html = detail_template.render(**context)
            _write_page(
                out_dir,
                page_key,
                html,
                env=env,
                heading=context["catalog"]["title"],
                json_url=f"/catalogs/{catalog_id}/index.json",
                keys=written,
                warnings=warnings,
            )
    guard.finish_counts(page_counts, warnings)

    stats_html = env.get_template("stats.html").render(
        csp=CSP_CONTENT,
        maplibre_css_url=MAPLIBRE_CSS_URL,
        maplibre_css_integrity=MAPLIBRE_CSS_INTEGRITY,
        maplibre_js_url=MAPLIBRE_JS_URL,
        maplibre_js_integrity=MAPLIBRE_JS_INTEGRITY,
        basemap_style_url=_stats_basemap_style_url(full),
    )
    _write_page(
        out_dir,
        "stats/index.html",
        stats_html,
        env=env,
        heading="Usage stats",
        json_url="/stats/summary.json",
        keys=written,
        warnings=warnings,
    )

    for asset_name in ("site.css", "site.js", "stats.js"):
        content = (STATIC_DIR / asset_name).read_text(encoding="utf-8")
        key = f"assets/{asset_name}"
        siteio.write_site_file(out_dir, key, content)
        written.append(key)

    siteio.write_site_file(out_dir, "robots.txt", ROBOTS_TXT)
    written.append("robots.txt")

    llms_txt = llmstxt.build_llms_txt(
        basemap_sources,
        imagery=HYBRID_IMAGERY,
        font_families=HOSTED_FONT_FAMILIES,
    )
    siteio.write_site_file(out_dir, "llms.txt", llms_txt)
    written.append("llms.txt")

    return PagesWritten(keys=written, warnings=warnings, skipped=skipped)


__all__ = [
    "BASEMAPS_GENERATOR_PACKAGE",
    "BASEMAPS_GENERATOR_VERSION",
    "BASEMAPS_REPO_URL",
    "CDN_ORIGIN",
    "CSP_CONTENT",
    "CUSTOMIZE_COLOR_GROUPS",
    "CUSTOMIZE_DEFAULT_STYLE_NAME",
    "CUSTOMIZE_FONT_CUTS",
    "CUSTOMIZE_FONT_TOKENS",
    "CUSTOMIZE_VIEW",
    "DEFAULT_BASEMAP_STYLE_NAME",
    "DEFAULT_TOKENMAPS_DIR",
    "HYBRID_IMAGERY",
    "HYBRID_IMAGERY_PRESET",
    "HYBRID_IMAGERY_RASTER_ID",
    "HOSTED_FONT_FAMILIES",
    "MAPLIBRE_CSS_INTEGRITY",
    "MAPLIBRE_CSS_URL",
    "MAPLIBRE_JS_INTEGRITY",
    "MAPLIBRE_JS_URL",
    "MAPLIBRE_VERSION",
    "MAX_INLINE_RASTER_PREVIEWS",
    "MAX_INLINE_RASTER_PREVIEW_BYTES",
    "MAX_INLINE_SECTION_BYTES",
    "MAX_INLINE_TILESETS",
    "MAX_PAGE_BYTES",
    "OLMS_JS_INTEGRITY",
    "OLMS_JS_URL",
    "OLMS_VERSION",
    "OL_CSS_INTEGRITY",
    "OL_CSS_URL",
    "OL_JS_INTEGRITY",
    "OL_JS_URL",
    "OL_VERSION",
    "OPENLAYERS_DEFAULT_STYLE_NAME",
    "OPENLAYERS_VIEW",
    "PUBLIC_BASE",
    "STATS_BASEMAP_STYLE_NAMES",
    "TOKENMAP_ASSET_TEMPLATE",
    "is_https_url",
    "write_pages",
]
