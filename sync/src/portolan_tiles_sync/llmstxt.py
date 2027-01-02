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

Every URL here is read from ``documents.ENDPOINTS`` or ``imagery``
rather than retyped, so this can never drift from the routes the edge
actually serves or the licence text the hybrid pages show. Counts
(catalogs, tilesets, styles) are deliberately NOT restated here --
``/index.json`` is the live source for those; this file is a map of
*routes and gotchas*, not a cached copy of the manifest.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    imagery: Mapping[str, Any],
    font_families: Sequence[str],
) -> str:
    """A terse, link-led ``llms.txt`` (llmstxt.org shape: an H1, a one-line
    blockquote summary, then H2 sections of markdown links, each
    ``[name](url): one-line note``) for an agent arriving with no other
    context.

    ``basemap_sources`` is ``pages._basemap_style_sources(full,
    warnings)``'s result -- the same data ``/basemaps/`` itself is built
    from, so the style list here can never name a style that has no page.
    ``imagery`` is ``pages.HYBRID_IMAGERY`` and ``font_families`` is
    ``pages.HOSTED_FONT_FAMILIES``, both passed in rather than imported,
    so this module never imports ``pages`` (which imports this one) and
    the two never need to agree on an import order. Taking the font list
    rather than spelling it out keeps the fonts gotcha below from going
    stale the next time a family is added to the build."""
    names = sorted(basemap_sources, key=basemapmeta.style_order_key)
    e = documents.ENDPOINTS
    style_lines = "\n".join(
        f"- [{name}]({e['basemap_style'].format(name=name)}): "
        f"zoom {_zoom(basemap_sources[name].get('minzoom'))}"
        f"\u2013{_zoom(basemap_sources[name].get('maxzoom'))}, "
        f"[its own page]({e['basemap_page'].format(name=name)})"
        for name in names
    ) or "- (none published yet; see /index.json)"
    # "A, B and C" from the live list, so adding a family to the build
    # updates this file rather than leaving it to be noticed later.
    fams = list(font_families)
    font_families_prose = (
        " and ".join(fams)
        if len(fams) < 3
        else ", ".join(fams[:-1]) + " and " + fams[-1]
    )
    customize_url = f"{PUBLIC_BASE}/basemaps/customize/"
    return f"""# tiles.portolan-sdi.org

> A public, keyless CDN serving cached vector tiles, TileJSON, MapLibre
> styles, rendered PNG/WebP/JPEG tiles, WMTS, OGC API - Tiles, raster
> (COG/Zarr) tiles, and a set of ready-made basemap styles, for the
> [Portolan](https://www.portolan-sdi.org/) geospatial data infrastructure.

Every dataset served here comes from a Portolan publisher's own files. This
service adds only convenience: a cache, a TileJSON document and a
ready-made style, for a client that does not want to make PMTiles range
requests or run its own server. The [Portolan registry]({REGISTRY_BASE}/)
lists what data exists; this service serves tiles for it.

## Start here

- [{PUBLIC_BASE}/index.json]({PUBLIC_BASE}/index.json): every catalog, live
  counts, and the `endpoints` object naming every URL template this
  service exposes. Prefer this over this file's own copies below if the
  two ever disagree.
- `{e["catalog_index"]}`: one catalog's tilesets, styles and raster
  records, each with a ready-to-paste URL. `{{catalog}}` is the registry's
  own `portolan_registry:id` for that catalog. See "The registry" below.
  A raster entry carries `"temporal": true` when it has a time axis, so
  finding a catalog's temporal rasters never needs fetching a TileJSON
  per (record, preset) just to find out.
- [{PUBLIC_BASE}/lookup.json]({PUBLIC_BASE}/lookup.json) and
  `{e["href_lookup_shard"]}`: resolve a
  publisher's own archive URL to the tileset/raster ID(s) served here.

## Routes

- Vector tiles: `{e["tiles"]}`; TileJSON at `{e["tilejson"]}`. Paste the
  plain `tiles` URL anywhere persistent. TileJSON's own `tiles[]` entry
  carries a versioned, immutable-cached route, which is meant to be
  refetched rather than pasted.
- Styles: `{e["style"]}` (one per tileset) and `{e["basemap_style"]}`
  (basemaps). Each is a plain, public MapLibre style document. Load it
  directly; no server, API key or build step is needed.
- [Basemaps]({e["basemaps_index"]}): human index with a live compare map;
  one page per style at `{e["basemap_page"]}`, TileJSON at
  `{e["basemap_tilejson"]}`. Read the basemaps page before editing paint
  properties: it covers customizing a style's cartography.
- Rendered PNG/WebP/JPEG of a vector or raster style: `{e["rendered_tiles"]}`
  (PNG/WebP are transparent; JPEG composites onto black, a chiitiler
  limitation).
- WMTS: `{e["wmts_capabilities"]}`.
- OGC API - Tiles: `{e["ogc_landing"]}` (landing page; one *collection* per
  tileset/raster record underneath it).
- Raster tiles from COG/Zarr, only for a record with a published preset:
  `{e["raster_tiles"]}`, TileJSON at `{e["raster_tilejson"]}`.
- A raster record covering the same area at several dates serves each
  date from one optional **step** segment, immediately before `{{z}}`:
  `/raster/{{raster_id}}/{{preset}}/{{step}}/{{z}}/{{x}}/{{y}}.png`. With no
  step segment you get the newest. The step labels are the publisher's
  own partition values where declared, else derived `YYYY-MM` month
  labels, and are discoverable without guessing: the record's TileJSON
  carries `steps` (oldest first) and `default_step`, and WMTS advertises
  the same list as a `TIME` dimension. A step not in that TileJSON's
  `steps` list returns `404`; the list is exhaustive (a very long history
  is trimmed from the oldest end), so a 404 there means the step never
  existed or was trimmed, not a guess gone wrong.
- [Thumbnails]({e["thumbnails_index"]}): a self-describing discovery
  document for the thumbnail mirror.

## Published basemap styles

{style_lines}

## The registry and the Portolan skills

- [{REGISTRY_BASE}/]({REGISTRY_BASE}/): the Portolan registry's own site
  (HTML). Browse what is published.
- [{REGISTRY_BASE}/v0.1/catalogs.json]({REGISTRY_BASE}/v0.1/catalogs.json):
  a STAC Catalog whose `rel: child` links are every registered Portolan
  catalog, each carrying a `portolan_registry:id`. That id is the
  `{{catalog}}` segment in every route this service serves (verified: a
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

## Gotchas

- **Only a fixed set of typefaces is hosted.** `/basemaps/fonts/{{fontstack}}/{{range}}.pbf`
  serves {font_families_prose}, each in three cuts (Regular, Medium,
  Italic), where Medium is the family's emphasis cut whatever its real
  weight. The stack's first face decides: the family is matched by
  prefix and the cut by weight keyword. Any family outside that list
  falls back to Noto Sans, so a style's `text-font` naming anything else
  is ignored rather than failing. A `200` from this route therefore does
  not prove that the typeface you named exists, because an invented
  family name returns real Noto Sans bytes. To change a style's
  typeface, use one of the hosted families, or the customizer at
  {customize_url}.
- **The Overture-palette basemap styles were withdrawn.** `overture-*`
  style names return 404. The two colour palettes survive as
  `portolan-bright`/`portolan-dark`, ported onto the Protomaps data; the
  original Overture tiles exceeded this service's tile-size limit. See
  `basemaps/README.md` and issue #63 in the source repository.
- **A tile over 4 MiB decompressed answers 502** rather than a partial
  tile. This mostly affects a global dataset's lowest zooms.
- **`/raster/*` exists only for a record with a published preset.** A
  raster collection with none is left off `/raster`, WMTS and OGC
  entirely; its catalog page names the reason. There is no
  render-parameter query string anywhere under `/raster`. A named preset
  is the only way to choose rendering, and any query string is ignored.
- **A non-default step returns `204` (empty) at low zooms unless it has
  an overview of its own.** Below the zoom where an overview COG takes
  over from the item mosaic, each step draws ITS OWN overview: where the
  publisher declares one per Item -- as a quarterly mosaic does -- every
  step draws there, each its own date. Where a step has none (a
  collection declaring only one collection-level overview, an Item
  declaring no overview, an overview the build could not read) that step
  answers empty rather than serving another date's pixels under a `200`.
  An empty tile from an older step at world view is this rule, not
  missing data; zoom in to the mosaic's own range and the step renders.
- **Some records draw only from mid zooms up.** A record whose items are
  full-resolution imagery can carry a raised mosaic floor, so every zoom
  below it answers `204` for every step that has no overview of its own
  (see the bullet above). `minzoom` in TileJSON is one number for the
  whole record and cannot express a per-step floor, so read the `204` as
  "not at this zoom for this step", never as "no data here".
- **`manifest/*` is private.** `manifest/full.json` and
  `manifest/gateway.json` are never served; every path under `manifest/`
  404s at the edge by design. Use `/index.json`, a catalog index, or
  `/lookup.json` instead.
- **The overlay styles ship no imagery of their own.** `portolan-hybrid`
  and `portolan-paper-hybrid` are overlays. Each draws lines,
  boundaries and labels over transparency, and is meant to sit on
  satellite or aerial imagery. Each style's own page, and the
  `/basemaps/` preview where built, draw this service's own Sentinel-2
  quarterly cloudless mosaic beneath them:
  `{imagery["tile_url"]}`. That URL carries no time step, so it serves the
  newest published quarter; it is Sentinel-2 resolution, so it has no
  detail past zoom {imagery["max_zoom"]}. The imagery is licensed
  {imagery["license"]} ({imagery["license_url"]}) -- free and open,
  commercial use allowed. Required attribution:
  "{imagery["attribution"]}". You may use that imagery under either style,
  or supply your own.
- **Keyless, CORS-open, rate-limited.** There is no account or API key.
  Every response carries `Access-Control-Allow-Origin: *`. A WAF rule
  returns `429` above 12,000 requests per 5 minutes from one IP. Two
  exceptions matter when budgeting a crawl: the limit for `/rendered/*`
  is 2,400, and the limit for `/raster/*` is 48,000.

## What not to do

- Do not invent query parameters on `/raster/*`. None are read.
- Do not treat a `200` from the fonts route as proof a typeface exists.
- Do not paste a `/basemaps/tiles/{{set}}/{{build}}/...` URL anywhere
  persistent. `{{build}}` changes on every basemap rebuild; use the style
  or TileJSON URL above instead and let the client resolve it.
- Do not fetch anything under `manifest/`. It is never public.
- Do not use an overlay style's imagery without the Copernicus
  attribution above.

## Optional

- Full interface contract: `docs/contracts.md` in
  https://github.com/portolan-sdi/tiles.portolan-sdi.org. This file is
  generated by `sync/src/portolan_tiles_sync/llmstxt.py`; edit it there,
  not by hand.
"""


__all__ = ["build_llms_txt", "PORTOLAN_SKILLS_REPO", "REGISTRY_BASE"]
