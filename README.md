# tiles.portolan-sdi.org

[![CI](https://github.com/portolan-sdi/tiles.portolan-sdi.org/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/portolan-sdi/tiles.portolan-sdi.org/actions/workflows/ci.yml)

A public, keyless CDN and tile service for the [Portolan](https://www.portolan-sdi.org/)
spatial data infrastructure. **Live** at `https://tiles.portolan-sdi.org`
(phase 1: vector tiles and basemaps — about 5,000 vector tilesets from
about 100 catalogs, plus the Protomaps/OpenStreetMap basemap).

Phase 2 (rendered PNG/WebP/JPEG tiles, WMTS, and OGC API - Tiles — see
"Rendered tiles, WMTS and OGC API - Tiles" below) is **live**: the
rasterizer and the `/rendered`/`/wmts`/`/ogc` routes rolled out behind
two dark-by-default switches (`infra/README.md`, "The rasterizer
rollout") on 2026-12-06, and the nightly OGC conformance run
(`docs/runbook/operations.md`, "OGC compliance") exercises the live
`/ogc/{catalog}/` routes against production every night.

Phase 3 (raster tiles straight from COG and Zarr — see "Raster tiles from
COG and Zarr" below) is **live** too: `/raster` rolled out behind its own
pair of dark-by-default switches (`infra/README.md`, "The raster-data
rollout") on 2026-12-08, and `scripts/phase3-check.sh` exercises the live
COG, mosaic and Zarr routes against production daily.

## What this is

[Portolan](https://www.portolan-sdi.org/) publishes geospatial catalogs as
cloud-native files — PMTiles, COG, GeoParquet, Zarr — that any modern
client can read directly over HTTPS range requests, no server in between.
Browse what's published in the [Portolan registry](https://registry.portolan-sdi.org/).

This service adds nothing a client could not get from the publisher's own
files; it only adds convenience, for a client that wants cached XYZ
vector tiles, a TileJSON document, a ready-made style or a basemap
without running its own server, holding an API key, or speaking the
PMTiles range-request protocol itself. If your client already reads
PMTiles natively, read the publisher's file instead — you don't need
this service.

## Using a tileset

### Find one

- Browse `https://tiles.portolan-sdi.org/catalogs/`, or one catalog
  directly, e.g. [`/catalogs/trimet/`](https://tiles.portolan-sdi.org/catalogs/trimet/)
  — each tileset section has copy-paste MapLibre and QGIS snippets.
- [`/index.json`](https://tiles.portolan-sdi.org/index.json): every
  catalog, title and tileset count.
- [`/lookup.json`](https://tiles.portolan-sdi.org/lookup.json): maps a
  publisher's archive URL, or `(catalog, collection id)`, to the tileset
  ID(s) served here. Its `by_raster_href` map does the same for rasters:
  a publisher's COG/Zarr asset URL (or, for an item-level mosaic, the
  collection's item-mirror URL) to the raster ID(s) and preset ids served
  under `/raster`.
- `/lookup/{prefix}.json`: one 256th of `lookup.json`'s `by_href` and
  `by_raster_href` maps, keyed
  by the first 2 hex characters of `sha256(href)` -- fetch one small shard
  instead of the whole index to resolve a single archive URL. The shard
  template is in `/index.json`'s `endpoints.href_lookup_shard`.
- `/catalogs/{catalog}/index.json` (e.g.
  [`trimet`](https://tiles.portolan-sdi.org/catalogs/trimet/index.json)):
  every tileset/style in a catalog, with ready-to-use and publisher URLs.
- [`/stats/`](https://tiles.portolan-sdi.org/stats/): a usage dashboard
  built nightly from aggregated, anonymized CDN access logs — most-
  requested datasets, a world map of where requests come from, and
  overall traffic trends. No per-user or per-session data exists
  anywhere in this pipeline; see `docs/contracts.md` §13.

### For agents

[`/llms.txt`](https://tiles.portolan-sdi.org/llms.txt) is a generated,
terse entry point for an agent arriving with no other context: the route
families, the published basemap styles, the registry relationship (see
below), and the gotchas below (fontstack aliasing, the 4 MiB tile cap,
`/raster`'s preset requirement, `manifest/*` being private, the Overture
withdrawal, and the overlay styles' imagery license) — in the
[llms.txt](https://llmstxt.org/) shape (an H1, a one-line summary, then
link lists under headings). This is **not** the repository-root
`AGENTS.md` a coding agent would read before changing this codebase (see
that file for the hard constraints on the edge function's byte budget,
page CSP and Jinja autoescaping), and it is also not a Portolan catalog's
own `AGENTS.md`: a Portolan catalog serves `AGENTS.md` because an agent
reading it is pointed at *data* (PMTiles, GeoParquet, COGs) and needs join
keys and format quirks — that's what the `reading-portolan` skill's own
`AGENTS.md` guidance is for. This service is not a catalog; it's a website
that happens to be useful to agents, which is exactly the case `llms.txt`
is for, so that's the convention it follows here instead.

This service serves tiles *for* catalogs; it doesn't list what catalogs
exist. For that, see the [Portolan registry](https://registry.portolan-sdi.org/):
[`/v0.1/catalogs.json`](https://registry.portolan-sdi.org/v0.1/catalogs.json)
is a STAC Catalog whose `rel: child` links are every registered catalog,
each carrying a `portolan_registry:id` — that id is the `{catalog}`
segment in every route this service serves (e.g. registry id
`agea-it-aerial-ortho` is this service's
[`/catalogs/agea-it-aerial-ortho/index.json`](https://tiles.portolan-sdi.org/catalogs/agea-it-aerial-ortho/index.json)).
[`/v0.1/collections.parquet`](https://registry.portolan-sdi.org/v0.1/collections.parquet)
is the same registry one level down (per collection), queryable directly
with DuckDB. For deeper, interactive work with a Portolan catalog's own
data (GeoParquet, DuckDB, COGs, PMTiles) or with the registry itself, see
the Portolan skills at
[`github.com/portolan-sdi/portolan-skills`](https://github.com/portolan-sdi/portolan-skills)
— particularly `reading-portolan`, `portolan-cli`, `portolan-bootstrap`,
`catalog-grader` and `register-catalog`.

A prompt to hand an agent that needs to use this service, with no other
context:

```
You can use https://tiles.portolan-sdi.org, a public, keyless tile
service for Portolan geospatial catalogs. Start by fetching
https://tiles.portolan-sdi.org/llms.txt — it lists every route family
and the gotchas below. Then, for machine-readable discovery, fetch
https://tiles.portolan-sdi.org/index.json for live counts and the
`endpoints` URL-template object, and
https://tiles.portolan-sdi.org/catalogs/{catalog}/index.json for one
catalog's tilesets, styles and raster records with ready-to-paste URLs.

This service serves tiles for Portolan catalogs; it does not list what
catalogs exist. For that, use the Portolan registry
(https://registry.portolan-sdi.org/, or
https://registry.portolan-sdi.org/v0.1/catalogs.json for a machine-
readable STAC Catalog of every registered one) — a registry catalog's
`portolan_registry:id` is the `{catalog}` segment in every URL above. For
deeper work with a catalog's own data, or with the registry itself, use
the Portolan skills (github.com/portolan-sdi/portolan-skills):
reading-portolan, portolan-cli, portolan-bootstrap, catalog-grader,
register-catalog.

Known gotchas, so you don't waste a round trip rediscovering them:
- Every basemap/style URL is a plain, public MapLibre style JSON — load
  it directly, no server or API key needed. To customize one, fetch its
  style URL, edit colours/paint properties, and host or load your own
  copy — but changing `text-font` does nothing: see the fontstack gotcha
  below. See https://tiles.portolan-sdi.org/basemaps/ for details.
- `/basemaps/fonts/{fontstack}/{range}.pbf` aliases EVERY requested
  fontstack onto one of three bundled Noto Sans faces by weight keyword
  only; a 200 response proves nothing about whether the font you asked
  for exists, and editing a style's `text-font` has no visible effect.
- `overture-*` basemap style names are withdrawn (404), not merely
  deprecated; use `portolan-bright`/`portolan-dark` for the same colour
  palette over Protomaps data.
- A decompressed tile over 4 MiB answers 502.
- `/raster/{raster_id}/{preset}/...` only exists for a record with at
  least one published preset — check a catalog's index.json first; there
  is no query-string way to render a raster dataset that has none.
- `manifest/full.json` and `manifest/gateway.json` are private; don't
  try to fetch them. Use `/index.json`, a catalog index, or
  `/lookup.json` instead.
- `portolan-hybrid` and `portolan-paper-hybrid` ship no imagery of their
  own; their preview pattern draws this service's Sentinel-2 quarterly
  cloudless mosaic beneath them. That imagery is Copernicus Sentinel data,
  free and open, commercial use allowed — attribute it, and expect no
  detail past zoom 14.

Do not invent endpoints outside what /index.json and /llms.txt
advertise, and do not assume a URL works just because it matches the
shape of one that does — fetch and check.
```

### MapLibre GL JS

A map with one of the basemap styles plus a vector tileset on top
(verified against the live service):

```html
<link href="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css" rel="stylesheet" />
<script src="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"></script>
<div id="map" style="height: 480px"></div>
<script>
  const map = new maplibregl.Map({
    container: "map",
    style: "https://tiles.portolan-sdi.org/basemaps/styles/protomaps-light.json",
    center: [-122.68, 45.51],
    zoom: 10,
  });

  map.on("load", () => {
    map.addSource("trimet-rail-lines", {
      type: "vector",
      url: "https://tiles.portolan-sdi.org/vector/trimet/rail-lines/tilejson.json",
    });
    map.addLayer({
      id: "trimet-rail-lines",
      type: "line",
      source: "trimet-rail-lines",
      "source-layer": "rail-lines",
      paint: { "line-color": "#c0392b", "line-width": 2 },
    });
  });
</script>
```

Each tileset also has its own ready-made style (sanitized and rewritten
from the publisher's, contracts.md §8) you can load as `style:` on its
own, e.g. `/styles/trimet/rail-lines/style.json`.

### QGIS

QGIS's "Vector Tiles" connection (Layer → Add Layer → Add Vector Tile
Layer → New Connection) wants the `.pbf` extension, not `.mvt`; every
catalog page prints this block already filled in for each tileset:

```
Layer type: Vector Tiles
URL: https://tiles.portolan-sdi.org/vector/trimet/rail-lines/{z}/{x}/{y}.pbf
Min. Zoom Level: 0
Max. Zoom Level: 14
Style(s): https://tiles.portolan-sdi.org/styles/trimet/rail-lines/style.json
```

This is the plain, UNVERSIONED route (no version segment ahead of
`{z}/{x}/{y}`), and it's deliberate: a pasted URL like this one has to keep
working indefinitely, across any number of future re-syncs, with nothing
around to refetch it (`docs/contracts.md` §2/§4/§8). There's also a
**versioned** route, `/vector/{tileset ID}/{v}/{z}/{x}/{y}.pbf`, where `{v}`
is the tileset's current version token (`portolan:version` in its TileJSON,
below) -- it gets an immutable, year-long cache policy once its `v` matches,
and otherwise is served exactly like the unversioned route above (never a
404) -- but it's used only inside TileJSON's own `tiles[]` entry, which a
client refetches rather than a human pasting it, never in a page snippet
like this one.

### TileJSON and basemap style URLs

- TileJSON for a vector tileset:
  `https://tiles.portolan-sdi.org/vector/{tileset ID}/tilejson.json`, e.g.
  [`/vector/trimet/rail-lines/tilejson.json`](https://tiles.portolan-sdi.org/vector/trimet/rail-lines/tilejson.json).
- A basemap style:
  `https://tiles.portolan-sdi.org/basemaps/styles/{name}.json`, e.g.
  [`/basemaps/styles/protomaps-light.json`](https://tiles.portolan-sdi.org/basemaps/styles/protomaps-light.json).
  Current basemap style names: `protomaps-{light,dark,white,grayscale,black}`
  and `portolan-{positron,paper,light,bright,dark,hybrid,paper-hybrid}`.

  Every basemap style URL above is, like the per-tileset ones, a plain,
  public MapLibre style document: open it directly in MapLibre, or point
  QGIS's Vector Tiles connection's "Style(s)" field at it, same as the
  QGIS block above — no account, server or build step of its own. Each
  style's own page at `/basemaps/{name}/` (e.g.
  [`/basemaps/portolan-light/`](https://tiles.portolan-sdi.org/basemaps/portolan-light/))
  shows its current zoom range (0–15 for every style today, since they
  all draw from the same Protomaps/OpenStreetMap source — check that page
  for the live value rather than assuming it never changes) plus
  ready-to-paste MapLibre/QGIS/OpenLayers snippets. The underlying tiles
  are cached and rate-limited the same way as any other tile on this
  service (see "Usage terms" below).

  The seven `portolan-*` styles are this service's own cartography over the
  same Protomaps/OpenStreetMap tiles:
  - **`portolan-positron`** — a port of the CARTO/Stamen "Positron" basemap
    (warm off-white land, blue-grey water, white roads, dusty-rose
    boundaries). Use it where you would otherwise reach for CARTO Positron
    or Esri Light Gray Canvas; `protomaps-light` is a notably darker grey.
  - **`portolan-light`** — Portolan's own light flavor: still a backdrop,
    but on a warm paper base with land cover differentiated enough to read
    as landscape (sage woodland, warmer farmland, muted teal water).
  - **`portolan-bright`** — the higher-contrast counterpart to
    `portolan-light`, ported from the Overture Maps Explorer's default
    flavor: cream land, a saturated sky-blue sea, white roads with a warm
    tan reserved for motorways, and land cover that reads as land cover at
    continental zooms. For a preview whose overlay is a single outline or a
    sparse point layer, where a near-blank canvas has nothing to say.
  - **`portolan-dark`** — Portolan's dark flavor, ported from the same
    source's dark one. Unlike `protomaps-dark`, which paints water
    *lighter* than land, this keeps Overture's direction: a blue-tinted
    near-black sea under slightly lighter land, so the land stays the
    surface an overlay is drawn on and the coastline does not become the
    brightest thing in frame.
  - **`portolan-hybrid`** — roads, boundaries and labels over transparency,
    for drawing on top of satellite or aerial imagery. White marks with
    dark halos, yellow-green administrative boundaries, road fills slightly
    transparent so imagery reads through. It ships **no imagery and no
    background**: add a raster source beneath it.

    ```js
    map.addSource("imagery", { type: "raster", tiles: ["https://tiles.portolan-sdi.org/raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/natural/{z}/{x}/{y}.png"], tileSize: 256, maxzoom: 14 });
    map.addLayer({ id: "imagery", type: "raster", source: "imagery" }, map.getStyle().layers[0].id);
    ```

    That URL is this service's own Sentinel-2 quarterly cloudless mosaic,
    which is what this page's preview and each overlay style's detail page
    draw beneath the overlay. It carries **no time step**, so it serves the
    newest published quarter; the record also serves all 36 quarters
    individually, a step at a time (see the catalog page's time-step
    picker). The imagery is Copernicus Sentinel data under the
    [Copernicus Sentinel Data Legal Notice](https://sentinels.copernicus.eu/documents/247904/690755/Sentinel_Data_Legal_Notice)
    — free, open, **commercial use allowed**. Required attribution:
    *Contains modified Copernicus Sentinel data, processed by Sinergise and
    CloudFerro, hosted by Taylor Geospatial Engine*. It is Sentinel-2
    resolution, so it has no detail past zoom 14; for street-level work,
    put higher-resolution imagery of your own underneath instead. That is
    the imagery licence, not this service's own.

  - **`portolan-paper`** — the cartography of the redesigned Portolan Browser
    interface, carried onto the map. Every neutral is the browser's one ink
    (`#1B1A17`) blended over its one warm paper (`#F6F5F1`), so the whole
    backdrop is a single ladder of that ink. It holds no accent blue, which
    leaves blue free to mean data: a blue overlay on top reads as the
    overlay, not as part of the basemap.
  - **`portolan-paper-hybrid`** — the same paper cartography as an overlay:
    roads, boundaries and labels over transparency, haloed in the browser's
    ink rather than in pure black. Like `portolan-hybrid` it ships **no
    imagery and no background** — add your own raster source beneath it, and
    see that bullet for the imagery this service's own previews stand in.

### Rendered tiles, WMTS and OGC API - Tiles

Three more endpoint families for a client that wants rendered raster
images, or that only speaks WMTS or OGC API - Tiles instead of a raw XYZ
vector tile (`docs/contracts.md` §14-§16; **live** since 2026-12-06 —
see the rollout note at the top of this file). Rendered tiles substitute
[Noto Sans](https://fonts.google.com/noto/specimen/Noto+Sans) for fonts
this service does not host, since the rasterizer never fetches a
publisher's own font files.

- **`/rendered`** — a PNG/WebP/JPEG raster of a published vector or
  raster style, rendered on demand and cached like any other tile:
  `https://tiles.portolan-sdi.org/rendered/{catalog}/{collection path}/{style ID}/{z}/{x}/{y}.{png,webp,jpg}`
  (also `…/{y}@2x.{ext}` for a double-resolution tile). For example,
  `/rendered/gaul-geoparquet/l1/style/4/8/5.png`. PNG and WebP are
  transparent; JPEG composites transparent areas onto black (a chiitiler
  limitation, `docs/contracts.md` §14) — use PNG or WebP if you need
  transparency. A basemap style renders at
  `/rendered/basemaps/{name}/{z}/{x}/{y}.{ext}`.
- **WMTS** — one RESTful capabilities document per catalog:
  `https://tiles.portolan-sdi.org/wmts/{catalog}/1.0.0/WMTSCapabilities.xml`,
  e.g. `/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml`. Each tileset is
  one `<Layer>` (its `ows:Identifier` is the tileset ID verbatim, slashes
  kept), with each of its published styles as a `<Style>`. A catalog over
  500 layers keeps its catalog-level document too — truncated to the
  first 500 layers, with an XML comment saying so — and **additionally**
  (never instead) gets one smaller document per first collection-path
  segment, each holding every layer under that segment in full
  (`docs/contracts.md` §15).
- **OGC API - Tiles** — a global landing page at `/ogc/` plus one
  conformant root per catalog at `/ogc/{catalog}/`. A tileset's own
  metadata document is
  `/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad`,
  where `{collectionId}` **is the tileset ID itself** (`docs/contracts.md`
  §16) — so the catalog name appears twice in the URL whenever the
  tileset ID starts with its own catalog name, which it always does, e.g.
  `/ogc/gaul-geoparquet/collections/gaul-geoparquet/l1/tiles/WebMercatorQuad`.
  That document is JSON metadata, not a tile: it carries templated `item`
  links — `application/vnd.mapbox-vector-tile` pointing at the ordinary
  `/vector/…/{tileMatrix}/{tileCol}/{tileRow}.mvt` route and `image/png`
  pointing at `/rendered/…/{tileMatrix}/{tileCol}/{tileRow}.png` — which
  is where actual tile bytes come from; a client library like OpenLayers'
  `OGCVectorTile`/`OGCMapTile` reads those templates for you. Only
  `WebMercatorQuad` is supported; there are no HTML representations in
  Phase 2 (`docs/plan.md`, deviation D3) — `?f=json`/`?f=html` both return
  the same JSON, since the query string is discarded at the edge.

#### Client HOWTOs (UNVERIFIED — pending desktop-client testing)

The snippets below have not been exercised against a desktop GIS client
or a browser; they follow the route grammar in `docs/contracts.md`
§2/§15/§16 and the Task 19 plan
(`.superpowers/sdd/2026-12-05-phase-2-compat-layer/task-19-brief.md`),
but Task 19 (QGIS, ArcGIS Pro, OpenLayers — run by a human at a desktop)
has not happened yet. In particular, ArcGIS Pro's handling of a
slash-bearing WMTS layer identifier is explicitly the step most likely to
fail (see that task's brief); treat both snippets as a starting point to
verify, not a confirmed-working recipe.

- **QGIS / ArcGIS Pro — WMTS.** Add a new WMTS connection with the URL
  `https://tiles.portolan-sdi.org/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml`;
  the layer list should include `gaul-geoparquet/l1` with its style(s).
- **OpenLayers — OGC API - Tiles.**

  ```js
  import MVT from "ol/format/MVT.js";
  import OGCVectorTile from "ol/source/OGCVectorTile.js";
  import VectorTileLayer from "ol/layer/VectorTile.js";

  const vectorTileLayer = new VectorTileLayer({
    source: new OGCVectorTile({
      url: "https://tiles.portolan-sdi.org/ogc/gaul-geoparquet/collections/gaul-geoparquet/l1/tiles/WebMercatorQuad",
      format: new MVT(),
      mediaType: "application/vnd.mapbox-vector-tile",
    }),
  });
  ```

  `OGCMapTile` (from `ol/source/OGCMapTile.js`) works the same way against
  the same tileset URL and draws the rendered PNG instead.

### Raster tiles from COG and Zarr (`/raster`)

A fourth endpoint family, for a published Cloud-Optimized GeoTIFF (COG)
or Zarr store that is not a PMTiles archive at all (`docs/contracts.md`
§17-§18; **live since 2026-12-08**, when the raster-data rollout ran --
`infra/README.md`, "The raster-data rollout"):

```
https://tiles.portolan-sdi.org/raster/{raster ID}/{preset}/{z}/{x}/{y}.png
```

`{raster ID}` is `{catalog}/{collection path}` (plus an asset or variable
segment when a collection has more than one raster asset), the same
shape as a tileset ID. There is no `?url=`, `?bidx=`, `?rescale=`,
`?colormap=`, or any other render-parameter query string -- **a named
preset, never a query string, is how render parameters are chosen**;
the app has no code path that reads one, so a client-supplied query
string (including an attacker-controlled one) is silently ignored and
the tile renders exactly as the clean URL would. A COG preset and a
Zarr preset look identical on the wire:

```
# COG: global-data/ftw-raster-2024, preset "natural" (FTW global field & boundary probabilities, z0-10)
https://tiles.portolan-sdi.org/raster/global-data/ftw-raster-2024/natural/4/8/5.png

# Zarr: agea-it-aerial-ortho/orthophoto-mosaic, preset "natural" (an Italian aerial orthophoto)
https://tiles.portolan-sdi.org/raster/agea-it-aerial-ortho/orthophoto-mosaic/natural/18/140245/97756.png
```

Besides tiles, each raster ID also serves `/raster/{raster ID}/{preset}/
tilejson.json` and a suffixless, preset-less `/raster/{raster ID}/info`
(dataset-level metadata, §17). WMTS and OGC API - Tiles pick up a raster
record the same way they pick up a tileset -- one `<Layer>`/`<Style>` per
preset in WMTS (§15), one *collection* with a PNG-only `item` link per
preset in OGC API - Tiles (§16), with no `application/vnd.mapbox-vector-
tile` link, since a raster collection never carries MVT.

This phase ships three Zarr stores: `agea-it-aerial-ortho/
orthophoto-mosaic` ("Italy", a pyramided aerial orthophoto, presets from
the automatic ladder below); `global-data/predictions-zarr` and
`global-data/s2-planting-harvest-composites-zarr` (two "Farm to Water"
field-boundary stores with no pyramid, each at a single legal zoom --
their presets are hand-written in `sources/overrides.yaml`, since
neither store's shape lets the automatic ladder pin a preset on its own;
those overrides merged on 2026-12-08, so all three stores render). Every
raster ID's available presets come from an automatic ladder (STAC
`renders`, `classification:classes`, a `*.classes.parquet` sidecar, a
natural 3-/4-band guess, or a single-band statistics guess -- §18) or
from an explicit override (`sources/README.md`, "Overriding a raster");
a record that matches none of these is left off `/raster`, WMTS and OGC
entirely, with the reason shown on its catalog page.

### Usage terms

- **Keyless.** No account, API key or auth header.
- **CORS open.** Every response carries `Access-Control-Allow-Origin: *`,
  whether it's a tile from the gateway (`docs/contracts.md` §4) or a static
  document like `/lookup.json` or a TileJSON (§5) -- unconditionally, even
  for a request with no `Origin` header, so a browser's HTTP cache never
  serves a copy missing the header to a later cross-origin `fetch()`.
- **Rate limited per IP.** A WAF rule at the edge returns HTTP 429 above
  3,000 requests per 5 minutes from one IP (`infra/README.md`,
  `rateLimitAction`, default `block`).
- **Attribution.** Attribution text comes from the original publisher
  (shown in every TileJSON, style and catalog page) and must be displayed
  per that data's own license, same as reading the publisher's file
  directly. This service adds no attribution requirement of its own.
- **No SLA.** A convenience layer with no uptime guarantee; see "Known
  limitations" below for what it does not serve.
- **Multi-region.** Every gateway response carries
  `X-Portolan-Gateway-Region: {region}` naming the AWS region that produced
  it. CloudFront caches this header with the tile, so on a cache HIT it
  names whichever region produced the cached copy (not necessarily the
  region closest to you); it identifies the serving region only on a cache
  MISS (`docs/contracts.md` §4).

## Publishing your data here

Every catalog in the [Portolan registry](https://registry.portolan-sdi.org/)
is picked up automatically, nothing to register here specifically:

1. Register (or already have) your catalog in the registry with a valid
   STAC collection, with a PMTiles archive linked as a `rel: pmtiles` link
   or an asset of type `application/vnd.pmtiles` (or `.pmtiles` href); a
   style asset with role `style` gets sanitized and published too
   (`docs/contracts.md` §1, §8).
2. The nightly sync job (`sync.yml`, cron `23 5 * * *` UTC, plus
   `repository_dispatch` and any push touching `sources/**`/`sync/**`)
   crawls the registry and republishes. A change is live here by the next
   nightly run at the latest — sooner once the registry's own
   `repository_dispatch` to this repo is wired up (see
   `docs/runbook/operations.md`, "Pending manual step").

Not in the registry at all? An admin can add it via the allowlist in
`sources/` (see `sources/README.md`) as `sources/extra/{name}.yaml`,
through a pull request merged by a repository owner (`.github/CODEOWNERS`).

### What gets an archive refused

- **Unsupported metadata compression.** Only uncompressed or gzip
  PMTiles metadata is read; brotli or zstd fails the probe.
- **A leaf directory or tile too large for one read.** The root directory
  may not name a single read over 8 MiB — see "Known limitations" below.
- **A schema or ID problem.** A bad registry catalog ID, or an admin
  `sources/extra/*.yaml` file that fails validation, is left out with a
  report rather than crashing the run (`docs/contracts.md` §1).
- **The circuit breaker.** A run that would change or remove more than 5%
  of tilesets (minimum 20), or remove more than 200, publishes nothing at
  all (`docs/contracts.md` §7).

Only archives listed on the collection document itself are indexed. A
PMTiles archive attached to a STAC item (for example one archive per
partition) is not picked up yet.

None of these are fixed by editing STAC metadata alone — see "Known
limitations" for the two needing a different archive.

## How it works

```
clients (MapLibre, QGIS, curl, ...)
            |
            v
  CloudFront + WAF (one distribution)
  CloudFront Function: routing, 404s
     |                        |
     v                        v
S3 "site" bucket       routing table (KeyValueStore)
(pages, JSON,                 |
 styles, fonts)                v
                     pmtiles-gateway (Rust Lambda), one per region
                     us-west-2 (home) | eu-central-1 | ...
                                |
                                v
                     publisher's PMTiles archive
                     (HTTPS range requests)

sync job (nightly, GitHub Actions): Portolan registry + sources/
allowlist -> manifest + every generated document -> site bucket
                 |
                 +-> measures read time per storage host from every
                     region, assigns each one to its fastest region,
                     and publishes the result into the routing table
```

### Multi-region gateway

The gateway runs in more than one AWS region (`us-west-2`, the home
region, plus any configured in `gatewayRegions` — see `infra/README.md`).
Every region can serve every tileset correctly; a background sync step
measures how long a 16 KiB read takes from each region for each storage
host behind the published archives, and routes each tileset's requests to
whichever region reads its archive fastest — an optimization, not a
requirement for correctness. A request that lands in the "wrong" region
(or in a region whose routing assignment has not propagated yet) is still
served correctly, just without that latency win.

### Repository layout

| Directory | Contents |
|---|---|
| `.github/` | CI/CD workflows (`ci.yml`, `validate-sources.yml`, `sync.yml`, `deploy.yml`) and `CODEOWNERS` |
| `basemaps/` | Builds the basemap styles, and fetches the fonts and sprites, served under `/basemaps` |
| `docs/` | `plan.md` (design), `contracts.md` (binding interfaces) and `runbook/` (operations) |
| `edge/` | The CloudFront Function (`viewer-request.js`) that routes every request, plus its tests |
| `engines/pmtiles-gateway/` | The Rust Lambda that serves vector (and some raster) tiles out of remote PMTiles archives |
| `engines/rasterizer/` | The chiitiler+shim container Lambda behind `/rendered` (phase 2, live — see "Rendered tiles, WMTS and OGC API - Tiles" above) |
| `engines/raster-data/` | The titiler-based container Lambda behind `/raster` -- COG and Zarr tiles, TileJSON and info (phase 3, live — see "Raster tiles from COG and Zarr" above) |
| `infra/` | The AWS CDK (TypeScript) app defining every stack |
| `schema/` | JSON Schemas for the `sources/` allowlist files and the two manifests |
| `scripts/` | Account bootstrap, the `cdk` wrapper, and local end-to-end test scripts |
| `sources/` | The git-backed admin allowlist: added sources, denials, overrides, basemap config |
| `sync/` | The Python package that crawls the registry and `sources/`, builds the manifest and every generated document, and publishes to S3 |

### URL scheme (phases 0-3)

`{catalog}` is the registry ID (`x-{stem}` for admin-added sources).
`{collection path}` is the STAC collection ID with its slashes kept.
`{tileset ID}` is `{catalog}/{collection path}`, or
`{catalog}/{collection path}/{archive stem}` when a collection has more than
one PMTiles archive. See `docs/contracts.md` §1 for exactly how IDs are
assigned and kept stable across runs.

| Route | Served by | Notes |
|---|---|---|
| `/` | site bucket `index.html` | |
| `/index.json`, `/lookup.json`, `/robots.txt`, `/favicon.ico` | site bucket | |
| `/llms.txt` | site bucket | the agent-facing entry point -- a generated, terse map of this service's routes and known gotchas, in the llms.txt shape; see "For agents" below |
| `/assets/{file}` | site bucket | CSS/JS/images for the pages |
| `/catalogs/`, `/catalogs/{catalog}/` | site bucket `…/index.html` | |
| `/catalogs/{catalog}/index.json` | site bucket | |
| `/vector/{tileset ID}/{z}/{x}/{y}.mvt` (also `.pbf`) | gateway | unversioned, short-lived cache |
| `/vector/{tileset ID}/{v}/{z}/{x}/{y}.mvt` (also `.pbf`) | gateway | versioned (issue #18): immutable once `v` matches; otherwise served exactly like the unversioned route above, never a 404 |
| `/vector/{tileset ID}/tilejson.json` | site bucket | `tiles[]` points at the versioned route |
| `/styles/{catalog}/{collection path}/{style ID}.json` | site bucket | |
| `/thumbnails/index` | site bucket | self-describing discovery document (JSON): the URL template, how to fill it, an example -- point an agent at this URL |
| `/thumbnails/{catalog}/{collection path}/thumbnail.png` | site bucket | the collection's publisher thumbnail, mirrored nightly by the sync job and served CDN-cached (`public, max-age=86400`) with CORS -- for browser apps whose publishers serve thumbnails uncacheable |
| `/basemaps/tiles/{set}/{build}/{z}/{x}/{y}.mvt` (also `.pbf`) | gateway | immutable |
| `/basemaps/{set}.json` | site bucket | TileJSON pointing at the current build |
| `/basemaps/styles/{name}.json` | site bucket | |
| `/basemaps/fonts/{fontstack}/{range}.pbf` | site bucket | fontstack aliased at the edge |
| `/basemaps/sprites/{path}` | site bucket | |
| `/lookup/{prefix}.json` | site bucket | `{prefix}` is 2 lowercase hex chars of `sha256(href)` |
| `/stats/`, `/stats/index.html` | site bucket | usage-stats dashboard |
| `/stats/{doc}.json` | site bucket | `{doc}` is one of `summary`, `datasets`, `map`, `edges` |
| `/rendered/{catalog}/{collection path}/{style ID}/{z}/{x}/{y}.{ext}` (also `…/{y}@2x.{ext}`) | rasterizer | phase 2, **live**; `{ext}` is one of `png`, `webp`, `jpg` |
| `/rendered/basemaps/{name}/{z}/{x}/{y}[@2x].{ext}` | rasterizer | phase 2, live; `basemaps` is reserved under `/rendered` |
| `/wmts/{catalog}/1.0.0/WMTSCapabilities.xml` (+ one per first collection-path segment over 500 layers), `/wmts/basemaps/1.0.0/WMTSCapabilities.xml` | site bucket | phase 2, live |
| `/ogc/`, `/ogc/tileMatrixSets`, `/ogc/tileMatrixSets/WebMercatorQuad`, `/ogc/{catalog}/`, `/ogc/{catalog}/conformance`, `/ogc/{catalog}/api`, `/ogc/{catalog}/collections`, `/ogc/{catalog}/collections/{collectionId}`, `/ogc/{catalog}/collections/{collectionId}/tiles`, `/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad` | site bucket | phase 2, live; `{collectionId}` is the tileset ID itself |
| `/raster/{raster ID}/{preset}/{z}/{x}/{y}.png` | raster-data | phase 3, **live** (see "Raster tiles from COG and Zarr" above) |
| `/raster/{raster ID}/{preset}/tilejson.json`, `/raster/{raster ID}/info` | raster-data | phase 3, live; `info` names no preset |
| `/wmts/{catalog}/1.0.0/WMTSCapabilities.xml` raster `<Layer>`s, `/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad` raster collections | site bucket | phase 3, live; `{collectionId}` is the raster ID itself, same shape as a tileset's |
| anything else | 404 generated at the edge | includes `/manifest/*` |

### Running each component locally

| Component | Tests | Local run |
|---|---|---|
| `edge/` | `cd edge && npm test` | — (loaded by CloudFront, see `edge/viewer-request.js`) |
| `engines/pmtiles-gateway/` | `cd engines/pmtiles-gateway && cargo test && cargo clippy --all-targets --all-features -- -D warnings && cargo fmt --check` | `MANIFEST_PATH=./gateway.json PORT=8080 cargo run --features local-server --bin local`, then `curl -i http://localhost:8080/vector/<tileset-id>/5/9/12.mvt` |
| `engines/rasterizer/` | `cd engines/rasterizer && npm test` | `npm start` (chiitiler + the shim, until Ctrl-C), or `npm run demo` for a read-only render demo against the live service — see `engines/rasterizer/README.md` |
| `engines/raster-data/` | `cd engines/raster-data && uv run pytest && uv run ruff check .` | `bash scripts/local-tiles.sh` for a read-only render demo against real published COGs (no AWS, no Docker), or `uv run python -m portolan_raster_data.bin.local --manifest scripts/demo-manifest.json --port 8080` directly — see `engines/raster-data/README.md` |
| `sync/` | `cd sync && uv run pytest && uv run ruff check .` | `uv run --project sync portolan-tiles-sync build --out build/site` (from the repo root; `--out` must be empty or hold a previous build of this job -- pass `--overwrite` to empty it first; see `sync/` for `validate-sources` and `publish`) |
| `infra/` | `cd infra && pnpm install && pnpm test` | `pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org` (dry run; nothing here is deployed by this repository's own tooling) |

See each component's own README (`engines/pmtiles-gateway/README.md`,
`engines/rasterizer/README.md`, `infra/README.md`) for details, including
environment variables and the reasoning behind stack boundaries.

### `build` exit codes (docs/contracts.md §6)

| Code | Meaning |
|---|---|
| 0 | Complete: every manifest, document and page was written. |
| 2 | Circuit breaker tripped (too many tilesets would change status or be removed compared with the previous manifest); nothing written. Pass `--force` to override. |
| 3 | The `--previous` manifest could not be parsed, or its root is not an object; nothing written. Never treated as "no previous manifest". |
| 4 | `lookup.json` or `index.json` is over its hard size limit; nothing written this step. |
| 5 | Too many site-bucket keys were skipped (more than 50, or more than 1% of the keys the run set out to write); the manifests were not written. |
| 6 | `--out` is not empty (and, with `--overwrite`, does not look like a previous build of this job); nothing written. |

Command-line usage errors (a bad flag, a missing required argument) are
`argparse`'s own exit code, also 2 -- distinct in cause from the circuit
breaker, but sharing the same number by `argparse` convention.

## CI/CD

Five workflows under `.github/workflows/`:

| Workflow | Trigger | Does |
|---|---|---|
| `ci.yml` | every pull request, push to `main`, plus a daily `phase-check` job (below) | edge, gateway, sync and infra tests in parallel; a `summary` job always reports and is the required check |
| `validate-sources.yml` | pull requests touching `sources/**` | `validate-sources --probe`, report in the job summary; no secrets, no AWS access |
| `sync.yml` | nightly cron, `repository_dispatch` (`registry-export-updated`), push to `main` touching `sources/**`/`sync/**`, manual | rebuilds the manifest and generated documents and publishes them to the site bucket, by assuming `gha-sync`; also runs a `Stats` step (aggregates CloudFront access logs into `stats/`, docs/contracts.md §13) when the `STATS_ENABLED` repository variable is `true` |
| `deploy.yml` | push to `main` touching `infra/**`/`edge/**`/`engines/**`, manual | builds the gateway Lambda artifact, builds and pushes the rasterizer and raster-data container images to ECR, and runs `cdk deploy` for every stack except `OidcStack`, by assuming `gha-deploy` under the `production` GitHub environment (must exist and be restricted to `main` — see `docs/runbook/phase-0-account.md`) |
| `ogc-ets.yml` | nightly cron, manual — never on a pull request | runs the OGC conformance test suite (`ets-ogcapi-tiles10`) against three fixed catalogs' `/ogc/{catalog}/` landing pages on the live site (`docs/runbook/operations.md`, "OGC compliance") |

`ci.yml`'s `phase-check` job (daily cron, manual, and on push to `main` —
never on a pull request) runs `scripts/phase2-check.sh` against the live
site: one tile fetched through the plain XYZ, WMTS and OGC URL forms,
asserting byte-identical bytes, plus a labelled-render sanity check and
the foreign-style-URL (SSRF) guard. Phase 2 has been live since
2026-12-06, and this job has run green against production ever since —
see `docs/runbook/operations.md`, "Phase 2 end-to-end check". The same
job also runs `scripts/phase3-check.sh`, the
Phase 3 counterpart: one COG tile and one tile from each of the three
live Zarr stores, through the same XYZ/WMTS/OGC comparison, plus the
`TILE_TIMEOUT_S` latency check and the `/raster`-specific hostile-input
cases. Phase 3 has been live since 2026-12-08, and that check passes
against production (57 checks, 0 failures as of 2026-12-14) — see
`docs/runbook/operations.md`, "Phase 3 end-to-end check".

`gha-sync` and `gha-deploy` are GitHub OIDC roles defined in
`infra/lib/oidc-stack.ts` (no long-lived AWS credentials are stored in
GitHub). A third role, `gha-plan`, is also defined there (trusted for
`pull_request` runs, scoped to a read-only `cdk diff`) but is not yet
consumed by any workflow in this repository; its ARN is still exposed as a
repository variable below so a future PR-time plan workflow can use it
without a `infra/` change.

The trust conditions match GitHub's **immutable** subject claim for this
repository (`owner@ownerId/name@repoId`, not plain `owner/name`) -- see
`infra/README.md`, "GitHub OIDC trust uses the repository's immutable
subject" -- so these roles survive a repository rename, but must be
redeployed (`OidcStack`) if the repository is ever transferred or
re-created.

These repository **variables** (Settings → Secrets and variables → Actions
→ Variables) must be set before `sync.yml` or `deploy.yml` can run for real;
they are not secrets, since OIDC means no access keys ever need to be
stored:

| Variable | Used by | Value |
|---|---|---|
| `AWS_ACCOUNT_ID` | `deploy.yml` | the 12-digit "Portolan Tiles" account ID (CDK context `account`) |
| `GHA_DEPLOY_ROLE_ARN` | `deploy.yml` | `arn:aws:iam::<account>:role/gha-deploy` |
| `GHA_SYNC_ROLE_ARN` | `sync.yml` | `arn:aws:iam::<account>:role/gha-sync` |
| `SITE_BUCKET_NAME` | `sync.yml` | the site bucket's name, from `DataStack` |
| `DISTRIBUTION_ID` | `sync.yml` | the CloudFront distribution ID, from `CdnStack` |
| `GATEWAY_RESERVED_CONCURRENCY` | `deploy.yml` | optional; CDK context `gatewayReservedConcurrency` on the `ComputeStack` deploy, only passed when this variable is non-empty. With no value, the gateway Lambda has no concurrency ceiling of its own, and it **cannot be set at all while the account's Lambda concurrency limit is 10** (any reservation needs 10 unreserved). Set to `50` as a named pre-launch step once a quota increase is granted (see `infra/README.md`). `0` is the documented kill switch. |
| `RATE_LIMIT_ACTION` | `deploy.yml` | optional; CDK context `rateLimitAction` on the `EdgeStack` deploy, only passed when this variable is non-empty. Default (when unset, same as the CDK default) is `block`: the WAF per-IP rate rule (3,000 requests/5 min) returns a 429. Set to `count` to switch to observing only (blocks nothing). |
| `GATEWAY_ROUTING` | `deploy.yml` | optional; CDK context `gatewayRouting` (`on`/`off`) on every stack deploy — the routing kill switch. Unset keeps the default (`on`). See `docs/runbook/operations.md`, "Routing kill switch". |
| `RENDERED_ROUTING` | `deploy.yml` | optional; CDK context `renderedRouting` (`on`/`off`) on the `RasterizerStack` and `CdnStack` deploys — the second of Phase 2's two rollout switches (`infra/README.md`, "The rasterizer rollout"), and the panic switch's durable half. Unset keeps the default (`off`, dark). See `docs/runbook/operations.md`, "Pull the rasterizer breaker". |
| `RASTER_ROUTING` | `deploy.yml` | optional; CDK context `rasterRouting` (`on`/`off`) on the `RasterDataStack` and `CdnStack` deploys — the second of Phase 3's two rollout switches (`infra/README.md`, "The raster-data rollout"), mirroring `RENDERED_ROUTING` exactly. Unset keeps the default (`off`, dark). See `docs/runbook/operations.md`, "Pull the raster-data breaker". |
| `ROUTING_KVS_ARN` | `sync.yml` | the routing KeyValueStore's ARN (`CdnStack`'s `routingKeyValueStore`), passed as `--kvs-arn` so the sync job can publish the measured routing table, and the gate on whether it reads `infra/cdk.json`'s `gatewayRegions` and measures at all. Unset means exactly today's behaviour: the sync job still runs, it just never measures or publishes the routing table. See `docs/runbook/operations.md`, "Adding a gateway region". |

There is no `GATEWAY_REGIONS` repository variable. `gatewayRegions` has
exactly one source, the committed `infra/cdk.json` — both `deploy.yml`
(CDK context) and `sync.yml` (`--gateway-regions`, read from that same
file) read the identical, single list.

> `GHA_PLAN_ROLE_ARN` (`arn:aws:iam::<account>:role/gha-plan`) is not in the
> table above because no workflow in this repository consumes it yet — see
> the `gha-plan` paragraph just above. Set it only once a PR-time `cdk diff`
> workflow is added that actually reads it.

This repository **secret** (Settings → Secrets and variables → Actions →
Secrets) must also be set before `deploy.yml` can run for real:

| Secret | Used by | Value |
|---|---|---|
| `ALERT_EMAIL` | `deploy.yml` | address subscribed to budget/ops alarms (CDK context `alertEmail`). A secret, not a variable, because repository variables are unmasked in this public repo's Actions logs. |

All actions in these workflows are pinned to full commit SHAs (see the
trailing comment on each `uses:` line for the tag that SHA corresponds to).

## Known limitations

Things this service does not do for a published archive. All three are
properties of the archive or of the service's size limits, not of your
catalog metadata, so re-publishing the metadata will not change them.

- **Brotli- and zstd-compressed archive metadata is not served.** A PMTiles
  archive may compress its internal metadata with any of several codecs;
  this service reads uncompressed and gzip metadata only. An archive whose
  metadata uses brotli or zstd fails its probe and is left out, so none of
  its tiles are served. Re-writing the archive with gzip (the PMTiles
  default) or uncompressed metadata fixes it.
- **Very large tiles answer 502; archives with an oversize leaf directory or
  an oversize tile named by the root directory are not published at all.**
  Two separate limits, with different reach:
  - A tile larger than 4 MiB once decompressed cannot be served, and only
    that tile returns HTTP 502. It is usually a global dataset's z0–z2
    tiles, which carry every feature; re-tiling with less detail at the
    lowest zooms fixes it. This case cannot be detected ahead of time, so
    such a tileset is still published.
  - The gateway reads a leaf directory, or a tile, in one read, and any
    single read above 8 MiB is refused. The probe catches this from the
    archive's root directory — either a leaf directory, or an ordinary
    tile entry the root addresses directly (`hydroatlas-mirror`'s
    `riveratlas` is this second case: it has no leaf directories at all,
    just root-level tile entries up to 67.5 MB) — and fails with a stated
    reason, so the tileset is left out the same as any other probe
    failure. Re-tiling with smaller leaf directories or tiles fixes it.
    (The same case one level down — a leaf directory that itself points at
    an oversize leaf or tile — is not detected this way and is still
    published.)
- **Raw `.pmtiles` downloads are not offered here.** This service serves
  tiles, TileJSON and styles; it never re-hosts the archive itself. Each
  catalog page links to the publisher's own file instead, which is where
  the data has always been.

## Runbooks

- `docs/runbook/phase-0-account.md` — one-time AWS account setup: creating
  the member account, the Identity Center permission set, guard policies,
  the Lambda quota increase, `cdk bootstrap`, DNS delegation, and the
  checks that prove phase 0 is done.
- `docs/runbook/operations.md` — day-to-day operation: adding or denying a
  source, forcing a sync, reading a circuit-breaker failure, rolling back a
  bad publish, the kill switch, and where costs show up.

## Roadmap

Phases 1, 2 and 3 are all live: vector tiles and basemaps, plus a
rendered PNG/WebP/JPEG endpoint, WMTS and OGC API - Tiles
(`docs/plan.md`'s "Phase 2 as built", `docs/contracts.md` §14-§16) —
rolled out 2026-12-06; see the rollout note near the top of this file
and `infra/README.md`, "The rasterizer rollout". Phase 3 —
raster tiles from COG and Zarr (`/raster`, plus raster layers in WMTS
and OGC API - Tiles, `docs/contracts.md` §17-§18) — rolled out
2026-12-08; see "Raster tiles from COG and Zarr" above and
`infra/README.md`, "The raster-data rollout". Three Zarr stores ship
this phase, all three rendering: the two "Farm to Water" field-boundary
stores need hand-written presets in `sources/overrides.yaml`, which
merged the same day — see `docs/runbook/operations.md`, "A raster has no
preset". See `docs/plan.md`, "Phases", for the full sequence beyond this.

## License

Apache-2.0. See `LICENSE`.
