"""The site-root ``/llms.txt`` (contracts.md §2/§9).

Kept in its own module, rather than inline in ``pages.py``, for the same
reason the earlier ``agentsdoc.py`` was: a change here never touches
``pages.py``'s own diff -- that file, ``templates/basemaps_index.html`` and
``static/site.{css,js}`` have their own active review history, and this
module's only footprint there is one import and a two-line call site in
``write_pages``.

This is a *web-service* entry point, not a Portolan catalog one. Portolan
catalogs serve their own ``AGENTS.md`` because an agent reading a catalog
is pointed at *data* (PMTiles, GeoParquet, COGs) and needs join keys and
format quirks -- that is what ``reading-portolan``'s own ``AGENTS.md``
guidance is for. This service is not a catalog; it is a website that
happens to be useful to agents, and `llms.txt <https://llmstxt.org/>`_ is
the convention aimed at exactly that case: a site telling a model what it
offers and where to look. The repository-root ``AGENTS.md`` (a different
file, in source control, never written into the site tree) is the right
place for *that* convention -- it covers an agent changing this codebase,
not one using the deployed service.

Every URL here is read from ``documents.ENDPOINTS`` or ``eox_imagery``
rather than retyped, so this can never drift from the routes the edge
actually serves or the licence text the hybrid pages show. Counts
(catalogs, tilesets, styles) are deliberately NOT restated here --
``/index.json`` is the live source for those; this file is a map of
*routes and gotchas*, not a cached copy of the manifest.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import basemapmeta, documents
from .styles import PUBLIC_BASE

#: The canonical home of the Portolan skills an agent would install to go
#: deeper than this file's own links -- verified against the marketplace's
#: own ``.claude-plugin/marketplace.json`` (name ``portolan-skills``, plugin
#: ``portolan``) and its README's own quickstart, not invented. Keep this in
#: sync with that repository if the marketplace or plugin name ever changes.
PORTOLAN_SKILLS_REPO = "https://github.com/portolan-sdi/portolan-skills"

#: The live Portolan registry: lists every Portolan catalog (this service
#: serves tiles *for* them, it does not list them itself). Verified live:
#: ``{REGISTRY_BASE}/v0.1/catalogs.json`` is a STAC Catalog (id
#: ``portolan-registry``) whose ``rel: child`` links are PUBLIC_BASE
#: catalogs by ``portolan_registry:id`` -- the exact string this service
#: uses as ``{catalog}`` in every route below (confirmed against a real
#: catalog: registry child ``portolan_registry:id: "agea-it-aerial-ortho"``
#: is the same ``agea-it-aerial-ortho`` this service serves at
#: ``/catalogs/agea-it-aerial-ortho/index.json``). ``{REGISTRY_BASE}/`` itself
#: serves HTML; ``{REGISTRY_BASE}/v0.1/collections.parquet`` is the same data
#: one level down (per-collection, not per-catalog), queryable directly with
#: DuckDB -- see this repository's ``sync/tests/fixtures/README.md`` for
#: working example queries.
REGISTRY_BASE = "https://registry.portolan-sdi.org"


def _zoom(value: Any) -> str:
    return "?" if value is None else str(value)


def build_llms_txt(
    basemap_sources: Mapping[str, Mapping[str, Any]],
    *,
    eox_imagery: Mapping[str, Any],
) -> str:
    """A terse, link-led ``llms.txt`` (llmstxt.org shape: an H1, a one-line
    blockquote summary, then H2 sections of markdown links, each
    ``[name](url): one-line note``) for an agent arriving with no other
    context.

    ``basemap_sources`` is ``pages._basemap_style_sources(full,
    warnings)``'s result -- the same data ``/basemaps/`` itself is built
    from, so the style list here can never name a style that has no page.
    ``eox_imagery`` is ``pages.EOX_IMAGERY``, passed in rather than
    imported, so this module never imports ``pages`` (which imports this
    one) and the two never need to agree on an import order."""
    names = sorted(basemap_sources, key=basemapmeta.style_order_key)
    e = documents.ENDPOINTS
    style_lines = "\n".join(
        f"- [{name}]({e['basemap_style'].format(name=name)}): "
        f"zoom {_zoom(basemap_sources[name].get('minzoom'))}"
        f"\u2013{_zoom(basemap_sources[name].get('maxzoom'))}, "
        f"[its own page]({e['basemap_page'].format(name=name)})"
        for name in names
    ) or "- (none published yet -- see /index.json)"
    eox = eox_imagery
    return f"""# tiles.portolan-sdi.org

> A public, keyless CDN serving cached vector tiles, TileJSON, MapLibre
> styles, rendered PNG/WebP/JPEG tiles, WMTS, OGC API - Tiles, raster
> (COG/Zarr) tiles, and a set of ready-made basemap styles, for the
> [Portolan](https://www.portolan-sdi.org/) geospatial data infrastructure.

Nothing here exists that a Portolan publisher's own files don't already
have -- this service only adds convenience (a cache, a TileJSON, a
ready-made style) for a client that doesn't want to speak PMTiles range
requests or run its own server. The [Portolan registry]({REGISTRY_BASE}/)
lists what data exists; this service serves tiles for it.

## Start here

- [{PUBLIC_BASE}/index.json]({PUBLIC_BASE}/index.json): every catalog, live
  counts, and the `endpoints` object naming every URL template this
  service exposes. Prefer this over this file's own copies below if the
  two ever disagree.
- `{e["catalog_index"]}`: one catalog's tilesets, styles and raster
  records, each with a ready-to-paste URL. `{{catalog}}` is the registry's
  own `portolan_registry:id` for that catalog -- see "The registry" below.
- [{PUBLIC_BASE}/lookup.json]({PUBLIC_BASE}/lookup.json) and
  `{e["href_lookup_shard"]}`: resolve a
  publisher's own archive URL to the tileset/raster ID(s) served here.

## Routes

- Vector tiles: `{e["tiles"]}`; TileJSON at `{e["tilejson"]}`. Paste the
  plain `tiles` URL anywhere persistent -- TileJSON's own `tiles[]` entry
  carries a *versioned*, immutable-cached route instead, meant to be
  refetched, not pasted.
- Styles: `{e["style"]}` (one per tileset) and `{e["basemap_style"]}`
  (basemaps) -- each is a plain, public MapLibre style document. Load it
  directly; no server, API key or build step needed.
- [Basemaps]({e["basemaps_index"]}): human index with a live compare map;
  one page per style at `{e["basemap_page"]}`, TileJSON at
  `{e["basemap_tilejson"]}`. The basemaps page also covers customizing a
  style's cartography -- read it before editing paint properties.
- Rendered PNG/WebP/JPEG of a vector or raster style: `{e["rendered_tiles"]}`
  (PNG/WebP are transparent; JPEG composites onto black -- a chiitiler
  limitation).
- WMTS: `{e["wmts_capabilities"]}`.
- OGC API - Tiles: `{e["ogc_landing"]}` (landing page; one *collection* per
  tileset/raster record underneath it).
- Raster tiles from COG/Zarr, only for a record with a published preset:
  `{e["raster_tiles"]}`, TileJSON at `{e["raster_tilejson"]}`.
- [Thumbnails]({e["thumbnails_index"]}): a self-describing discovery
  document for the thumbnail mirror.

## Published basemap styles

{style_lines}

## The registry and the Portolan skills

- [{REGISTRY_BASE}/]({REGISTRY_BASE}/): the Portolan registry's own site
  (HTML) -- browse what's published.
- [{REGISTRY_BASE}/v0.1/catalogs.json]({REGISTRY_BASE}/v0.1/catalogs.json):
  a STAC Catalog whose `rel: child` links are every registered Portolan
  catalog, each carrying a `portolan_registry:id` -- **that id is the
  `{{catalog}}` segment in every route this service serves** (verified: a
  registry child's `portolan_registry:id` is the exact string this
  service's `/catalogs/{{catalog}}/index.json` expects).
- [{REGISTRY_BASE}/v0.1/collections.parquet]({REGISTRY_BASE}/v0.1/collections.parquet):
  the same registry, one row per *collection* rather than per catalog,
  queryable directly with DuckDB (`INSTALL httpfs; LOAD httpfs; SELECT *
  FROM read_parquet('{REGISTRY_BASE}/v0.1/collections.parquet') ...`).
- [{PORTOLAN_SKILLS_REPO}]({PORTOLAN_SKILLS_REPO}): the Portolan skills
  marketplace (plugin `portolan`, skills prefixed `portolan:`). For an
  agent that wants to go deeper than this file: `reading-portolan` (query
  a Portolan catalog's GeoParquet/DuckDB/COG/PMTiles data), `portolan-cli`
  (the publishing/conversion CLI these catalogs are built with),
  `portolan-bootstrap` (build a new catalog from a source), `catalog-grader`
  (grade a published catalog's quality) and `register-catalog` (submit a
  catalog to the registry above).

## Gotchas that will cost you time if you skip them

- **Fonts are not configurable.** Every `/basemaps/fonts/{{fontstack}}/{{range}}.pbf`
  request is aliased, by weight keyword only, onto one of three bundled
  faces (Noto Sans Regular/Medium/Italic) -- the family name you ask for
  is discarded, and a style's `text-font` is therefore cosmetic only. A
  `200` from this route proves nothing about whether the typeface you
  named exists; an invented family name still returns real Noto Sans
  bytes.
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
  returns `429` above 3,000 requests/5 minutes from one IP, with two
  exceptions that matter if you are budgeting a crawl: `/rendered/*` is
  five times tighter at 600, and `/raster/*` is looser at 12,000.

## What not to do

- Don't invent query parameters on `/raster/*` -- none are read.
- Don't treat a `200` from the fonts route as proof a typeface exists.
- Don't paste a `/basemaps/tiles/{{set}}/{{build}}/...` URL anywhere
  persistent -- `{{build}}` changes on every basemap rebuild; use the
  style or TileJSON URL above instead and let the client resolve it.
- Don't fetch anything under `manifest/` -- it is never public.
- Don't redistribute `portolan-hybrid`'s stand-in imagery, or reuse EOX's
  tiles commercially, without meeting the licence above.

## Optional

- Full interface contract: `docs/contracts.md` in
  https://github.com/portolan-sdi/tiles.portolan-sdi.org. This file is
  generated by `sync/src/portolan_tiles_sync/llmstxt.py`; edit it there,
  not by hand.
"""


__all__ = ["build_llms_txt", "PORTOLAN_SKILLS_REPO", "REGISTRY_BASE"]
