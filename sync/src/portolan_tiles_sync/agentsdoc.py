"""The site-root ``/AGENTS.md`` (contracts.md §2/§9).

Kept in its own module, rather than inline in ``pages.py``, specifically so
a change here never touches that file's own diff -- `pages.py`,
`templates/basemaps_index.html` and `static/site.{css,js}` are mid-review
elsewhere (PR #68) at the time this was written, and this module's only
footprint there is one import and a two-line call site in `write_pages`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import basemapmeta, documents
from .styles import PUBLIC_BASE


def _zoom(value: Any) -> str:
    return "?" if value is None else str(value)


def build_agents_md(
    basemap_sources: Mapping[str, Mapping[str, Any]],
    *,
    eox_imagery: Mapping[str, Any],
) -> str:
    """A terse prose entry point for an agent arriving with no other
    context -- the ecosystem convention Portolan catalogs already use
    (``AGENTS.md`` linked ``rel: agents``; this service mirrors catalogs
    but is not one itself, so there is no STAC document to link it from,
    but the same filename and purpose). There is deliberately no
    ``llms.txt``: Portolan dropped that convention catalog-wide.

    Every URL here is read from ``documents.ENDPOINTS`` or ``eox_imagery``
    rather than retyped, so this can never drift from the routes the edge
    actually serves or the licence text the hybrid pages show. Counts
    (catalogs, tilesets, styles) are deliberately NOT restated here --
    ``/index.json`` is the live source for those; this file is a map of
    *routes and gotchas*, not a cached copy of the manifest.

    ``basemap_sources`` is ``pages._basemap_style_sources(full,
    warnings)``'s result -- the same data ``/basemaps/`` itself is built
    from, so the style list here can never name a style that has no page.
    ``eox_imagery`` is ``pages.EOX_IMAGERY``, passed in rather than
    imported, so this module never imports ``pages`` (which imports this
    one) and the two never need to agree on an import order."""
    names = sorted(basemap_sources, key=basemapmeta.style_order_key)
    style_lines = "\n".join(
        f"  - `{name}` (zoom {_zoom(basemap_sources[name].get('minzoom'))}"
        f"\u2013{_zoom(basemap_sources[name].get('maxzoom'))}): "
        f"{documents.ENDPOINTS['basemap_style'].format(name=name)}"
        for name in names
    ) or "  (none published yet -- see /index.json)"
    eox = eox_imagery
    e = documents.ENDPOINTS
    return f"""# Agent guide: tiles.portolan-sdi.org

> A public, keyless CDN for Portolan's cloud-native geospatial catalogs:
> cached XYZ vector tiles, TileJSON, MapLibre styles, rendered PNG/WebP/JPEG
> tiles, WMTS, OGC API - Tiles, raster (COG/Zarr) tiles, and a set of
> ready-made basemap styles. Nothing here exists that the publisher's own
> files don't already have -- this service only adds convenience (a cache,
> a TileJSON, a ready-made style) for a client that doesn't want to speak
> PMTiles range requests or run its own server.

## Start here

- `{PUBLIC_BASE}/index.json` -- every catalog, live counts, and the
  `endpoints` object naming every URL template this service exposes.
  Fetch this first and prefer it over this file's own copies below if
  the two ever disagree.
- `{e["catalog_index"]}` -- one catalog's tilesets, styles and raster
  records, each with a ready-to-paste URL.
- `{PUBLIC_BASE}/lookup.json` and `{e["href_lookup_shard"]}` -- resolve a
  publisher's own archive URL to the tileset/raster ID(s) served here.

## Route families

- Vector tiles: `{e["tiles"]}`; TileJSON at `{e["tilejson"]}`. Paste the
  plain `tiles` URL anywhere persistent -- TileJSON's own `tiles[]` entry
  carries a *versioned*, immutable-cached route instead, meant to be
  refetched, not pasted.
- Styles: `{e["style"]}` (one per tileset) and `{e["basemap_style"]}`
  (basemaps) -- each is a plain, public MapLibre style document. Load it
  directly; no server, API key or build step needed.
- Basemaps: `{e["basemaps_index"]}` (human index, links every style),
  one page per style at `{e["basemap_page"]}`, TileJSON at
  `{e["basemap_tilejson"]}`. Published today:
{style_lines}
- Rendered PNG/WebP/JPEG of a vector or raster style:
  `{e["rendered_tiles"]}` (PNG/WebP are transparent; JPEG composites onto
  black -- a chiitiler limitation).
- WMTS: `{e["wmts_capabilities"]}`.
- OGC API - Tiles: `{e["ogc_landing"]}` (landing page; one *collection*
  per tileset/raster record underneath it).
- Raster tiles from COG/Zarr, only for a record with a published preset:
  `{e["raster_tiles"]}`, TileJSON at `{e["raster_tilejson"]}`.
- Thumbnails: `{e["thumbnails_index"]}` is a self-describing discovery
  document for the thumbnail mirror.

## Gotchas that will cost you time if you skip them

- **Fonts are not configurable.** Every `/basemaps/fonts/{{fontstack}}/{{range}}.pbf`
  request is aliased, by weight keyword only, onto one of three bundled
  faces (Noto Sans Regular/Medium/Italic) -- the family name you ask for
  is discarded. A `200` from this route proves nothing about whether the
  typeface you named exists; an invented family name still returns real
  Noto Sans bytes.
- **The Overture-palette basemap styles were withdrawn, not deprecated.**
  `overture-*` style names 404. The two colour palettes survive as
  `portolan-bright`/`portolan-dark`, ported onto the Protomaps data; the
  original Overture tiles exceeded this service's tile-size limit. See
  `basemaps/README.md` and issue #63 in the source repository.
- **A tile over 4 MiB decompressed answers 502**, not a partial tile --
  mostly a global dataset's lowest zooms.
- **`/raster/*` exists only for a record with a published preset.** A
  raster collection with none is left off `/raster`, WMTS and OGC
  entirely; its catalog page names the reason. There is no
  render-parameter query string anywhere under `/raster` -- a named
  preset is the only way to choose rendering, and any query string is
  silently ignored.
- **`manifest/*` is private.** `manifest/full.json` and
  `manifest/gateway.json` are never served; every path under `manifest/`
  404s at the edge by design. Use `/index.json`, a catalog index, or
  `/lookup.json` instead.
- **`portolan-hybrid` ships no imagery of its own** -- lines, boundaries
  and labels over transparency, meant to sit on satellite/aerial imagery
  you supply. Its own page (and the `/basemaps/` preview, where built)
  stands that imagery in with EOX's EOxCloudless Sentinel-2 mosaic,
  licensed {eox["license"]} ({eox["license_url"]}) -- **non-commercial
  use only**. Required attribution for that specific imagery:
  "{eox["attribution"]}". This service hosts and proxies none of it --
  if you reuse this style, you supply your own imagery under your own
  provider's terms.
- **Keyless, CORS-open, rate-limited.** No account or API key anywhere;
  every response carries `Access-Control-Allow-Origin: *`; a WAF rule
  returns `429` above 3,000 requests/5 minutes from one IP.

## What not to do

- Don't invent query parameters on `/raster/*` -- none are read.
- Don't treat a `200` from the fonts route as proof a typeface exists.
- Don't paste a `/basemaps/tiles/{{set}}/{{build}}/...` URL anywhere
  persistent -- `{{build}}` changes on every basemap rebuild; use the
  style or TileJSON URL above instead and let the client resolve it.
- Don't fetch anything under `manifest/` -- it is never public.
- Don't redistribute `portolan-hybrid`'s stand-in imagery, or reuse EOX's
  tiles commercially, without meeting the licence above.

Full interface contract: `docs/contracts.md` in
https://github.com/portolan-sdi/tiles.portolan-sdi.org. This file is
generated by `sync/src/portolan_tiles_sync/agentsdoc.py`; edit it there,
not by hand.
"""


__all__ = ["build_agents_md"]
