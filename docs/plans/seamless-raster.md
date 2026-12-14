# Seamless raster collections across the Portolan ecosystem

**Status:** approved plan · 2026-12-14
**Owner:** Chris Holmes
**Scope:** tiles.portolan-sdi.org, portolan-browser, portolan-spec,
cng-map-widgets (`@cngeo/*`), a new incubating STAC extension, catalog
metadata PRs, and (future) the QGIS registry plugin.
**Builds on:** [tiles.portolan-sdi.org#36](https://github.com/portolan-sdi/tiles.portolan-sdi.org/issues/36)
(the five gaps: dark rollout, collection-declared mosaics, zoom-range
coverage, href-keyed discovery, national-scale sharding). This plan does
not restate that issue; it adds the temporal dimension, the client
experience, the shared library, and the spec work around it.

## 1. Goal

A user of portolan-browser (and eventually the Portolan registry QGIS
plugin) opens a raster **collection** and simply gets a map: overview
imagery at low zoom, switching seamlessly to full-resolution source data
as they zoom in, with a sensible temporal default (latest year, or best
recent scene) and controls to change it. They never have to visit
individual items to see full resolution.

In parallel, tiles.portolan-sdi.org serves CDN-cached visual tiles with
**one stable XYZ/TileJSON URL per (collection, time slice)** that spans
overview to native resolution — so a client as plain as stock QGIS gets
the seamless experience from a single URL. Wall-to-wall mosaics get that
URL; arbitrary-scene archives get interactive client-side treatment
instead, by design.

## 2. The catalog landscape (research, 2026-12-14)

Five target catalogs, five different time models — which is why spec
work is on the critical path:

| Catalog | Time model | Grid | Item mirror | Overview COG | `renders` | Cloud cover | Items | Visual asset key |
|---|---|---|---|---|---|---|---|---|
| NAIP national (`nthh.github.io/data-publications/naip`) | flat collection; per-item `naip:year`, `datetime` | wall-to-wall quarter-quads | present, **wrong role** (`data`; found only via key `quads`) | ✅ national (+ per-state-year rows in `naip-overviews.parquet`) | ❌ | ❌ | 245,554 | `image` |
| FTW `global-data-2e/raster` | **one collection per year** (2017–2025) | wall-to-wall UTM grid | ✅ exact (`collection-mirror`) | ✅ per year | ❌ | — (derived product) | 14,593 (2024) | `data` (2-band probability — `renders` is load-bearing) |
| Sentinel-2 (`tge-labs/s2-stac-geoparquet`) | flat; year-partitioned parquet; dense time per MGRS tile | regular grid, many collects | ❌ no `collection-mirror` asset | ❌ (per-item `preview` only) | ❌ | ✅ `eo:cloud_cover` | **31,531,697** | `visual` |
| Planet `disasterdata` | event → pre/post → sensor-date collections | arbitrary overlapping | present, **wrong role** (`stac-items`) | ❌ | ❌ | ✅ | small per collection | `visual` |
| OAM (`geospatialjeff/oam-portolan`) | year sub-catalogs per license collection | arbitrary overlapping | ✅ exact | ❌ (PNG thumbnail) | ❌ | unverified | ~21,863 | `visual` (role `data`) |

Other load-bearing findings:

- **tiles service:** Phase 3 raster machinery is built and tested but
  dark (`RASTER_ROUTING=off`; infra/README.md Task 14, "parked").
  Issue #36's code claims verified on main @ 110d2d7. No temporal
  modeling exists for mosaics (only Zarr `sel` preset pins).
  `infra/README.md` is stale about FTW overrides (merged 2026-12-08).
- **portolan-browser:** no zoom-tiered switching anywhere; item mirrors
  read only to count rows (#24 is the central gap). Issues #135, #139,
  #142, #146, #147, #108 each hold one slice of this UX; nothing
  proposes the combined experience. Closest reusable pattern: the Zarr
  zoom-hold logic in `StacMapLayer.js`.
- **cng-map-widgets** is no longer a prototype: `@cngeo/*`, 13 ESM
  packages, framework-agnostic core, hyparquet-based stac-geoparquet
  query engine with profile-driven filters (datetime, `eo:cloud_cover`),
  deck.gl COG rendering lazy-loaded over MapLibre, and a written
  portolan-browser hosting plan (`docs/design/widgets-architecture.md`
  §5.3; the browser already depends on the same hyparquet). Gaps it
  names itself: no Vue wrapper, pre-1.0, version-pin coordination,
  registry `render` column.

## 3. Design decisions

### D1 — Time slices: collections today, a declared slice property via a new extension

Both models are supported, phased:

- **Collections-as-slices** (FTW, st-louis-naip) works with issue #36's
  server work unchanged: one mosaic per collection, one XYZ URL per
  year. Portolan-spec gains guidance for how sibling slice-collections
  declare they are slices of one series.
- **Declared slice property**: a collection with one item mirror
  declares the property that partitions it (e.g. `naip:year`), and the
  sync builds one mosaic per slice value. This is what national NAIP
  needs, and it is the piece the ecosystem lacks.

Both are specified by a **new STAC extension** (working name
`mosaic`), which also defines the **default-selection rule**: "latest
slice", or a predicate such as "most recent where `eo:cloud_cover < 20`"
(CQL2-shaped). The predicate vocabulary is shared with client-side scene
search, so S2/Planet/OAM defaults use the same language even where no
server mosaic exists.

**Incubation path (decided):** the extension is drafted **fully, first**
— schema, README, examples against real catalogs — in a new repo under
`github.com/cholmes` (working name `stac-mosaic`), clearly marked
**incubating**. No PR is opened against anyone else's catalog until the
extension is complete. An issue + PR on **portolan-spec** proposes its
adoption path into Portolan (an `incubating/` home alongside the other
spec changes below); graduation to the `stac-extensions` org follows
maturity.

### D2 — Three rendering tiers, mapped by catalog class

The ladder: **overview COG (z0 → ~native overview zoom) → server mosaic
XYZ (→ GSD-derived max zoom) → client-side item interaction** (viewport
footprints, scene picking, full-res deck.gl COG).

| Class | Tiers used | Single XYZ URL |
|---|---|---|
| Wall-to-wall, time-sliced (NAIP, FTW) | full ladder | ✅ one per slice; overview rendered below mosaic minzoom (#36 G3) |
| Dense-time regular grid (S2) | overview (or footprint fallback) + client scene search; no server mosaic (31.5M rows ≫ any cap) | ❌ by design |
| Arbitrary collects (Planet, OAM) | overview (or footprint fallback) + client scene search; small per-event collections may still get ordinary mosaics | per-event possible; archive-wide no |

**No-overview fallback.** An overview COG is a SHOULD, not a MUST — and
three of the five target catalogs lack one today — so the low-zoom tier
must degrade well without it. The fallback ladder on a collection page:

1. **Footprint PMTiles**, if the collection carries a footprint vector
   tileset — cheap at any scale.
2. Else **direct item-mirror reads**: viewport-filtered, budget-capped
   GeoParquet footprint reads through the @cngeo query engine (row-group
   pruning; "first X rows" as the cold-start cap), drawn as clickable
   footprints.
3. Zoomed in far enough, **actual COGs load** via the existing
   client-side deck.gl path (viewport-scoped, existing 16-COG cap),
   exactly as if the user had navigated to the items — without leaving
   the collection page.

The fallback is a first-class experience, not an error state; catalogs
upgrade themselves by adding an overview (W4 PRs do exactly that). This
is also what closes portolan-browser #24 for raster collections: the
item mirror finally gets read as an item index, not just row-counted.

The "latest" entry point is a small **mutable TileJSON** that points at
the current slice's immutable tile URLs — CDN-friendly (tiles never
change under a URL; only the tiny TileJSON document rolls over). Catalog
pages on tiles.portolan-sdi.org present the latest slice's
XYZ/TileJSON most prominently, with earlier slices listed.

### D3 — Client logic lives in `@cngeo/*`; portolan-browser integrates

A new @cngeo module — the **seamless raster layer** — owns: tier
assembly (overview render → mosaic XYZ source per slice → viewport
footprints from the item mirror → item COG), zoom-threshold switching,
slice/scene selection state, and evaluation of the extension's
default-selection rule. Scene search is the existing `ImagerySearch`.

portolan-browser contributes only its native seams:

- `tileServer.js`: accept raster TileJSON (today it rejects any TileJSON
  without `vector_layers`) and resolve the new raster lookup branch.
- `mapAssets.js` ranking: a mosaic XYZ outranks whole-collection
  client-side COG decode on collection pages.
- A thin Vue wrapper per cng-map-widgets' own §5.3 hosting design.
- A subtle "now showing source data" indicator when the mosaic/item tier
  takes over, with a per-scene link (the FTW ask).

This supersedes/coordinates browser issues #24, #135, #139, #142, #146,
#147 (and #108's colormap fixes stop mattering for mosaics, since the
server renders them).

QGIS consequence: for wall-to-wall catalogs the registry plugin needs
**zero special code** — a single XYZ URL spanning overview→native zoom
is already seamless in stock QGIS. The plugin only has to surface the
latest-slice TileJSON per collection. Scene-interactive catalogs are
real future plugin work (stac-geoparquet reads from QGIS Python,
selection UI) that reuses the same extension vocabulary.

### D4 — One query core, many linked views

The seamless layer's footprint/scene tier, the scene-query UX
(`ImagerySearchControl` in @cngeo), and portolan-browser's recently
landed GeoParquet query feature (`QueryBuilder.vue`, the condition
builder over `ParquetViewer.vue`/`IcebergViewer.vue`'s hyparquet-backed
`runQuery`) are **views of the same core data**: the collection's
stac-geoparquet item mirror, read through one query engine. They must
share state and machinery, not just data:

- **Refactor the browser's query feature into @cngeo** (decided): the
  condition model, column typing/validation, and filter execution move
  into @cngeo core, converging with `extract-core`'s existing
  `predicate.js` so there is exactly one predicate model; @cngeo stays
  framework-free, so portolan-browser keeps only a thin Vue wrapper
  around it (its §5.3 hosting pattern).

- One selection/filter model: setting a date range or cloud-cover filter
  in the query panel changes which footprints/scene the map shows;
  clicking a footprint on the map highlights it in the query results.
- One predicate vocabulary: the filters are the extension's
  default-selection rule made interactive — the default view *is* a
  saved query.
- If they ship as separate widgets, they are linked views over one
  shared store; divergence (different filter semantics, different
  caps, different column handling) is treated as a bug.

### D5 — st-louis-naip is a thin, disposable wrapper

The St. Louis demo must not grow machinery of its own. Its catalog stays
as-is where possible (the `natural` preset comes from this repo's
`overrides.yaml` escape hatch rather than a catalog `renders` PR, unless
a one-line PR is genuinely cheaper), and the catalog is retired in favor
of national NAIP + slice mosaics once upstream adopts the extension.
Its 2.31 GiB baked PMTiles basemap is deleted as soon as the mosaic
serves the same range.

## 4. Workstreams

### W1 — Spec (extension + portolan-spec)

1. Draft `stac-mosaic` extension (repo under `github.com/cholmes`,
   incubating): slice property, series-of-collections declaration,
   default-selection rule, relationship to `collection-mirror` and
   `overview` roles. Examples: NAIP (slice property), FTW
   (collections-as-slices), S2 (selection predicate, no mosaic).
2. portolan-spec issue + PR: `incubating/` adoption path for the
   extension; guidance that a mosaicked collection SHOULD carry a
   `renders` entry naming the item asset key; item-mirror **role**
   conformance (3 of 5 surveyed catalogs get it wrong) including a
   checker rule; raise the `renders`-assets-vs-`item_assets` question
   upstream with the render extension.
3. `portolan check` (rashid): exempt raster PMTiles from
   PTL-AST-009/PORTO-FMT-062; add the mirror-role rule. **Timing:**
   done alongside the nthh metadata PR (late Phase 1), once the
   extension and serving mosaics exist as concrete pieces to point at —
   not filed early as a bare ticket linking to a plan.

### W2 — Server (this repo)

1. **Rollout (no code):** execute infra/README Task 14 — deploy image,
   smoke-test the Lambda directly (incl. memory check + function-URL
   403), flip `RASTER_ROUTING=on`, verify `scripts/phase3-check.sh`
   green against production. Fix the stale FTW paragraph in
   infra/README.md.
2. **Issue #36 P2+P3 as specified there:** role-first item-mirror
   resolution, mosaic auto-detection with `overrides.yaml` as escape
   hatch/suppressor, representative-item probe for presets (unblocks
   plain RGB), overview fallback below minzoom, GSD-derived maxzoom,
   raster branch of `lookup.json`, raster TileJSON, allowlist posture
   for mosaic hosts.
3. **Scale + time:** quadkey-prefix sharding of `mosaic.json` (#36 G5
   Option A); slice-aware sync (group the mirror scan by the declared
   slice property; one sharded mosaic + record per slice; IDs like
   `{catalog}/{collection}/mosaic/{asset}/{slice}`); `latest` TileJSON;
   catalog-page prominence for the latest slice. GTI (Option B) stays a
   measured follow-up, never on the critical path.

### W3 — Client (`@cngeo/*` + portolan-browser)

1. @cngeo: seamless-raster-layer module (tier ladder incl. the
   no-overview footprint fallback, zoom switching, slice/scene state,
   selection-rule evaluation) built on the same query core as
   `ImagerySearchControl`, with a shared selection/filter store (D4);
   profile additions as needed; Vue wrapper package or recipe.
2. portolan-browser: raster TileJSON + raster lookup in
   `tileServer.js`; `preferredVisualAssets` ranking; host the widget on
   collection pages; source-data indicator + scene links; temporal
   switcher UI (year dropdown for slices; search panel for
   scene-interactive catalogs).
3. Query refactor (D4): extract `QueryBuilder`'s condition
   model/validation/execution from portolan-browser into @cngeo,
   converged with `extract-core`'s predicate model; re-wrap in the
   browser (ParquetViewer, IcebergViewer, and the new scene-query uses
   all consume the shared core). Ships with a new cng-map-widgets
   `examples/` demo for querying parquet files (the repo's examples are
   Playwright-verified, so the refactor lands proven, not just moved).

### W4 — Catalog metadata (after W1.1 extension is complete)

- **nthh/data-publications (PR, confirmed welcome):** mirror role →
  `collection-mirror`; add `item_assets.image`; `renders.natural`;
  declare `naip:year` as slice property; optionally register
  per-state-year overviews as per-slice overviews.
- **FTW:** `renders` for the 2-band probability asset; series-of-slices
  declaration across the year collections.
- **tge-labs S2:** `collection-mirror` role asset; representative
  overview COG; default-selection predicate (`latest where
  eo:cloud_cover < 20`).
- **Planet disasterdata:** role fix; per-event overviews later.
- **OAM:** overview COGs; verify cloud-cover availability.
- All drafted centrally; opened only on repos Chris controls or where a
  PR is confirmed welcome.

### W5 — QGIS (future)

Scoping ticket only, this plan: surface latest-slice TileJSON per
collection in the registry plugin (near-zero work once W2 lands); defer
scene-interactive support until the extension stabilizes and a
stac-geoparquet-from-Python pattern is chosen.

## 5. Phasing

**Phase 1 — tiles service + both NAIPs (start now).**
Rollout (W2.1) → st-louis-naip milestone: St. Louis as a single XYZ URL,
z0 overview → z19 native, PMTiles basemap retired (W2.2 + D5) →
extension drafted fully (W1.1) → sharding + slicing (W2.3) → nthh PR
(W4) together with the `portolan check` changes (W1.3) → national NAIP
by year, latest prominent.
*Done when:* issue #36's success criteria 1–4 and 6 hold; plus
`/raster/nthh-data-publications/naip/mosaic/image/2024/natural/{z}/{x}/{y}.png`
(id shape illustrative) serves St. Louis from z0 to native zoom, and a
`latest` TileJSON resolves to 2025.

**Phase 2 — seamless browser experience (wall-to-wall class).**
W3 complete; FTW is the second proof (its W4 PR lands here).
*Done when:* browsing the NAIP or FTW collection in portolan-browser is
one continuous map with a working year switcher, and issue #36 success
criterion 5 holds.

**Phase 3 — scene-interactive class.**
S2, Planet, OAM: client search UX with selection predicates, their
catalog fixes, per-event disaster mosaics where small.
*Done when:* the S2 collection page opens on an overview — or, before
its overview exists, on budget-capped footprints from the mirror — and
zooming in shows a "good" default scene (latest, cloud < 20) with
controls to change the selection, and the query panel and map stay in
sync both directions.

**Phase 4 — ecosystem.**
QGIS plugin work; GTI vs. sharding p95 measurement before advertising
national mosaics widely; extension graduation (portolan-spec
`incubating/` → stac-extensions org).

## 6. Ticket map

| Repo | Tickets |
|---|---|
| tiles.portolan-sdi.org | #36 stays the server umbrella; sub-issues: rollout execution, P2 auto-detection+presets, P3 lookup/TileJSON, G5 sharding, slice-aware mosaics + `latest`, infra/README staleness |
| portolan-browser | umbrella "seamless raster collections" linking #24/#135/#139/#142/#146/#147; specifics: raster TileJSON acceptance, asset ranking, widget hosting, temporal UI |
| portolan-spec | extension adoption path (`incubating/`); renders guidance; mirror-role conformance |
| cholmes/stac-mosaic (new) | the extension itself; incubating banner; examples for all five catalogs |
| cng-map-widgets | seamless-raster-layer module; Vue wrapper; selection-rule evaluation; receive the QueryBuilder refactor (one predicate model with `extract-core`) incl. a parquet-query example in `examples/` |
| portolan-cli / rashid | PTL-AST-009 raster exemption; mirror-role check — opened with the nthh PR, when there are finished pieces to point at |
| nthh/data-publications | metadata PR (after extension complete) |
| others (FTW, tge-labs, Planet, OAM, taylor-geospatial) | drafts held until ownership/welcome confirmed |

## 7. Open questions

- Slice ID segment encoding (`.../mosaic/{asset}/{slice}`) vs. a
  separate record per slice with the slice in the collection path —
  decided during W2.3 design.
- Per-slice overviews: NAIP's `naip-overviews.parquet` has
  state-year rows; whether the overview fallback becomes slice-aware in
  Phase 1 or stays collection-level until Phase 2.
- Whether `ImagerySearch`'s profile vocabulary and the extension's
  selection rule converge on CQL2 exactly or a constrained subset.
- Exact home for the mirror-role checker rule (rashid vs. portolan-cli
  packaging).
- Footprint PMTiles for the fallback tier: publisher-provided asset,
  generated by the tiles service from the item mirror, or both — and
  whether the spec should SHOULD it for large collections.
