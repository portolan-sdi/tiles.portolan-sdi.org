# Temporal raster support — design

**Status:** draft, awaiting approval
**Date:** 2026-12-30
**Repo:** `tiles.portolan-sdi.org`
**Companion:** a Portolan spec proposal (filed separately as a draft PR against
`portolan-sdi/portolan-spec`) and a best-practice implementation PR against the
Sentinel-2 quarterly cloudless mosaics catalog.

---

## Intent, and the why

A STAC collection whose items are **time steps** — the same footprint at
different dates — is currently flattened into a single first-wins spatial
mosaic. That is wrong three ways, all measured on
`openlandmap-ecodatacube/olm-lst_mod11a2-daytime` (264 monthly global 1 km
rasters, 2000-01 → 2022-01):

1. **The output is wrong.** `rio_tiler.mosaic.mosaic_reader` with `FirstMethod`
   is pixel-wise first-wins, so every tile renders **January 2000**. The other
   263 months are unreachable.
2. **The index is pure overhead.** Every one of the 4,096 quadkeys in each
   shard lists all 264 items, because every item covers the whole world —
   ~13 million item references across 12 shards. Document size is roughly
   `65,536 quadkeys × item count`. A quadkey index answers "which items touch
   this tile?"; when the answer is "all of them, everywhere," it encodes
   nothing.
3. **It serves one zoom.** `minzoom: 8, maxzoom: 8` at 1 km GSD — 45.8 MB of
   index for a single zoom level.

Across that catalog, 37 such mosaics hold 59% of all mosaic document bytes.

What the user wants is the feature the data is already shaped for: **one layer
per temporal collection**, with time selectable in XYZ and exposed as a WMTS
dimension — so someone can step or animate through the series, *and* pin one
specific step as a stable URL to paste into a map config. For Sentinel-2
quarterly cloudless mosaics that means a complete global baselayer per quarter,
which is the original request this whole thread started from.

## Goals

- A temporal collection publishes **one** raster record carrying a time axis.
- `GET /raster/{id}/{preset}/{time}/{z}/{x}/{y}.{fmt}` returns that step's tile,
  with `{time}` as a **path segment** — see "Serving" for why not a query
  parameter.
- The same URL without the `{time}` segment returns the **most recent** step,
  byte-for-byte as it does today.
- WMTS exposes `TIME` as a dimension with a default and an enumerated value
  list, so a client can populate a time slider from one capabilities fetch.
- The step list is discoverable from **one small document**, never N fetches —
  this is what makes animation smooth.
- `sentinel-2-quarterly-cloudless-mosaics` serves a global natural-colour
  mosaic per quarter, addressable as `/raster/{id}/natural/2025-Q4/{z}/{x}/{y}.png`.
- `openlandmap-ecodatacube` LST serves 264 months as one layer instead of one
  45.8 MB first-wins mosaic.
- **Zero publisher action required to be correct today.** Both reference
  catalogs already carry enough to infer the right answer; the declaration is
  an authoritative override, not a prerequisite.

## Non-goals

- **Compositing across time** — cloud-free compositing, medians, "best pixel".
  The tiler renders a step, it does not synthesise one. A publisher who wants a
  composite publishes it as an item.
- **Arbitrary datetime interpolation.** Only declared or discovered steps are
  addressable; a `2025-07-13` step segment against a quarterly collection is an error,
  not a nearest-match.
- **Scene archives get no raster layer at all.** Not deferred — ruled out, with
  `tge-labs/s2-stac-geoparquet` as the worked example. See "Scene archives"
  below for why, and for what serves them instead.
- Changing anything about how non-temporal collections are served.

## Anti-goals — this fails even if it technically works

- **A record, TileJSON or WMTS layer per time step.** A 264-step collection
  would publish 264 of each and recreate exactly the document explosion that
  took the sync down on 2026-12-30. One record plus a parameter must keep a
  264-step collection costing about what a 1-step collection costs.
- **Breaking or silently changing an existing no-time URL** for any layer that
  is not temporal. Every current client — the browser, the hybrid map, any WMTS
  consumer — asks without a time parameter today.
- **Guessing when the publisher has declared.** If a collection declares its
  time axis, inference must not override it.
- Serving a temporal collection as a spatial mosaic because the declaration was
  absent and the inference was timid.

## Constraints

- `docs/contracts.md` is the binding interface spec. Any new route must be in
  its §2 table *and* in `edge/viewer-request.js`'s `route()` — except
  `/raster/*`, which is routed by **`edge/raster-viewer-request.js`** (verified;
  an earlier draft of this work named the wrong file).
- The edge function has a hard 10,240-byte budget; `infra/test/edge-code-generated.test.ts`
  is the only gate that checks it. Measure, do not guess.
- The sync runs on a 16 GB `ubuntu-latest` runner. Document count and peak
  memory are first-class constraints, not afterthoughts.
- `MAX_DOCUMENT_BYTES = 8 MiB` per generated document.
- Verification before any claim: `cd sync && uv run pytest && uv run ruff check .`;
  `cd edge && node --test`; `cd infra && pnpm install --frozen-lockfile && pnpm test`;
  `cd engines/raster-data && uv run pytest`.

## What the reference data already carries

Measured, not assumed:

```
sentinel-2 quarterly, quarter=2025.Q4/items.parquet
  29,738 items · 29,663 distinct grid:code (MGRS-18UYE, …)
  29,738 distinct bbox · 1 distinct start_datetime
  → spatial tiling at one instant within a quarter; 36 quarters across

openlandmap-ecodatacube LST, items.parquet
  no grid:code column · 1 distinct bbox · 264 distinct start_datetime
  datetime NULL on all 264; start_datetime/end_datetime populated on all 264
  → pure temporal series

s2-stac-geoparquet sentinel-2-c1-l2a
  30.4M items (sibling sentinel-2-l2a: 51.25M) · 2015-10 -> now
  partition:strategy temporal, keys [year]; no collection-level mirror asset
  → scene archive: neither a mosaic nor a series (see "Scene archives" below)
```

All three declare their time honestly, and all three need different handling —
which is the whole argument for a declaration. Note that the first and third
both carry `partition:strategy: temporal`, so that field alone cannot separate
them.

`datetime` being null is **correct** STAC for an item covering an interval, not
sloppiness. Both catalogs are well-formed. The defect is entirely ours:
`mosaics.mosaic_for`'s scan selects `id`, `bbox`, the asset href, `gsd` and
projection, and never reads the temporal columns.

## Approaches

### A. One record, time as a parameter — **chosen**

One `kind: "cog-mosaic-temporal"` record carrying the step list. The tile route
takes a step segment; the mosaic document is resolved per step. Pinning a quarter is
the same URL with the value fixed.

- *For:* a 264-step collection costs ~one record, one TileJSON, one WMTS layer.
  Both user asks fall out of one mechanism. The step list is one small document,
  so animation needs no extra round trips.
- *Against:* a new query parameter must reach the engine through
  `_part_args`/`_render_args`, which today carry no such thing; and the record
  grows a list whose length is bounded by the step count.

### B. One record per time step

`…/sentinel-2-quarterly/2025.Q4` as its own raster id.

- *For:* no new parameter anywhere. Stable per-step URLs for free. The existing
  machinery works unchanged.
- *Against:* directly hits the primary anti-goal — 264 records, 264 TileJSONs,
  264 WMTS layers, 264× the `lookup.json` entries, for one collection. It also
  gives no way to *discover* the steps as a set, so animation means guessing
  URLs. Rejected on the document explosion alone.

### C. Time as a preset variant

Reuse the existing per-preset TileJSON machinery, one preset per step.

- *For:* no new route shape; presets already multiply per record.
- *Against:* presets are about *how to draw* a dataset (rescale, colormap), not
  *which* data to draw. Overloading them conflates two axes that both need to
  vary independently — a temporal collection with three presets × 264 steps
  would need 792 presets. Rejected as a category error.

**Chosen: A**, because it is the only one that satisfies both user asks without
multiplying documents, and the document-count discipline is the hard constraint
this service keeps running into.

## The design

### Detecting a temporal collection

Two sources, declaration first:

1. **Declared.** A collection carrying `cube:dimensions` with a temporal
   dimension (`type: "temporal"`, with `extent`, and ideally `sampling` plus
   either `values` or `step`+`count`). This is the STAC datacube extension,
   explicitly `Scope: Item, Collection`. The companion spec proposal is what
   asks publishers to fill the useful subfields — in the wild everyone fills
   only `{type, extent}`, which duplicates `extent.temporal.interval` and tells
   a consumer nothing new.
2. **Inferred**, when no declaration is present — which is every catalog today.
   One extra aggregate alongside the count the pricing stage already runs:

   ```sql
   SELECT count(*),
          count(DISTINCT (bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax)),
          count(DISTINCT coalesce(datetime, start_datetime))
   FROM read_parquet(<one partition>)
   ```

**Per partition, not per collection.** This is the correction the
`s2-stac-geoparquet` test case forced, and getting it wrong would have left the
Sentinel-2 quarterly mosaics — the headline case — without a time axis.

`partition:strategy: temporal` does **not** by itself mean "steppable". Both of
these declare it:

```
quarterly mosaics : partition:keys [quarter] · quarter=*/items.parquet
s2 scene archive  : partition:keys [year]    · year=*/*.parquet
```

What separates them is what is *inside* one partition, measured:

```
quarter=2025.Q4 :  29,738 items · 29,738 distinct bbox · 1 distinct start_datetime
year=2025       :  millions of items · millions of distinct datetimes
```

One partition of the mosaics is a single complete view at one instant; one
partition of the scene archive is a year of overlapping acquisitions. So:

- `distinct_bbox = 1 AND distinct_time > 1` over the whole collection → a
  temporal series of single rasters (openlandmap LST).
- `partition:keys` present AND one partition has a single (or near-single)
  timestamp → each partition is a **step**, and the items within it are a
  spatial mosaic (the quarterly mosaics: both axes).
- `partition:keys` present and one partition has many timestamps over many
  footprints → a **scene archive**. Not a mosaic and not a series; see the
  non-goal below.

Run against a whole collection instead, the first rule would see the quarterly
mosaics' 29,738 distinct bboxes, call them one plain spatial mosaic, and never
discover the quarters.

A declaration always wins over inference. Inference never *downgrades* a
declared spatial mosaic.

### What a temporal record carries

The step list lives on the record, bounded like every other list in a manifest
record (`manifest.py`'s per-record budgets). Each step is a label plus the
mosaic document key that serves it:

- `steps`: ordered labels (`"2025-Q4"`, `"2000-01"`), oldest first.
- `default_step`: the most recent label — what a no-`time` request serves.
- A temporal collection that is *also* spatially tiled (Sentinel-2) keeps one
  mosaic document per step; a pure time series (LST) has one item per step and
  needs no quadkey index at all, which is where the 45.8 MB goes away.

### Step labels

Labels come from the publisher's own partitioning where one exists
(`quarter=2025.Q4` → `2025-Q4`), else from `datetime`/`start_datetime`
normalised to the declared `step` granularity. Labels are what appear in URLs
and in WMTS `<Value>`, so they are sanitised by the same
`rasters.sanitize_segment` that already guards raster id segments — verified:
`sanitize_segment("2025.Q4") == "2025.Q4"`.

### Serving

```
/raster/{id}/{preset}/{z}/{x}/{y}.png              → default_step (most recent)
/raster/{id}/{preset}/2025-Q4/{z}/{x}/{y}.png      → that step
WMTS  <Dimension><Identifier>TIME</Identifier>
        <Default>2025-Q4</Default><Value>2024-Q1</Value>…
```

**Time is a path segment, not a query parameter.** An earlier draft of this
design specified `?time=2025-Q4`. That cannot work here, and would have failed
silently rather than loudly:

- `docs/superpowers/plans/2026-12-05-phase-2-compat-layer.md` sets a binding
  constraint — "**No query-string cache keys, anywhere.** The cache key stays
  the path only (`CachingOptimized`, `contracts.md` §2) … The viewer's query
  string is discarded by the edge on every route."
- `edge/raster-viewer-request.js:137` enforces it: `request.querystring = {}`.

So a `?time=` would never reach the engine, and every step would collide on one
cache key — the same class of silently-wrong output this design exists to
remove. A path segment instead gives one cache entry per step, which is what we
want anyway.

It is also the *correct* shape for this service's WMTS. Capabilities here are
static and RESTful, so a dimension belongs in the `ResourceURL` template path
(`.../{TIME}/{TileMatrix}/{TileRow}/{TileCol}.png`), not in a KVP query. The
query-parameter draft would have been wrong for WMTS independently.

The step segment sits **after `{preset}` and before `{z}`**, so a request is
parsed from the right exactly as `/rendered` already is: the last three segments
are `{z}/{x}/{y}.{ext}`, and whether the segment before them is a preset or a
step is decided by segment count against the record.

An unknown step is a **404** with the service's existing fixed body,
`{"error": "not found"}` — identical to an unknown preset today
(`app.py:654-656`). Not a 400, and never a message naming the valid range: §17
binds every error body to this module's own fixed generic strings, "never a URL,
host, dataset path, preset id or upstream error text" (`respond.py:141-145`),
and a step label is exactly that class of request-derived text. An earlier draft
of this design specified "a 400 naming the valid range"; that is not
implementable here, and the 404 needs no new status, no new error constant and
no change to §17's table.

The valid step list is discoverable where a client should already be looking —
TileJSON and WMTS capabilities — which is the design's "one small document"
goal, not an error body.

A step segment on a non-temporal layer is a 404 from the route parse.

### What stops happening

A collection detected as a pure time series **no longer gets a quadkey mosaic
index at all**. That is the bulk of the measured win: 59% of mosaic document
bytes in `openlandmap-ecodatacube` are 37 documents that exist only to say "all
items, everywhere."

## What's left to the builder

- Where `steps` sits in the compact record (`documents._compact_raster_record`'s
  single-letter keys) and its letter. The compact schema is a contract; pick
  the letter and amend contracts.md §18 in the same commit.
- Whether the engine resolves a step by rewriting the mosaic document key or by
  carrying a per-step `read_url` map. Either is defensible; the record shape
  decides it.
- Exact 400 body for an unknown step, matching the service's existing error
  shape.
- Whether `sampling: "point"` versus `"area"` changes anything in rendering (it
  probably only affects how a label is *displayed*, not which tile is served).

## Scene archives, and why they get nothing

`tge-labs/s2-stac-geoparquet` is the case that settles this. Measured:

- `sentinel-2-c1-l2a` holds **30.4 million** items; `sentinel-2-l2a` holds
  **51.25 million**. `MAX_MOSAIC_ITEMS` is 1,000,000.
- Its only collection-level asset is `thumbnail`. The items sit behind
  `partition:glob`, so `mosaics.items_asset_href` finds nothing and **no mosaic
  candidate is proposed today**, before any of this design.
- Live: `/catalogs/s2-stac-geoparquet/index.json` serves two tilesets
  (`stats`, `stats-c1`) and `rasters: []`.

It should stay that way. There is no single correct composite of 30 million
overlapping scenes at different dates and cloud cover; first-wins would produce
an arbitrary cloudy patchwork, which is worse than no layer. A choice rule
(least cloud, most recent) is a *query*, and a query belongs to the client, not
to a nightly batch that must pick one answer for everybody.

**Three complementary layers serve this, and all three already exist:**

| need | served by | how |
|---|---|---|
| "show something" basemap | `sentinel-2-quarterly-cloudless-mosaics` | raster tiles; z0–z9 today from the collection overview, full resolution and per-quarter once this design lands |
| coverage / scene search | `s2-stac-geoparquet/stats-c1` | its `pmtiles` asset (role `visual`) plus a default style — already two tilesets and two styles on the service |
| the scenes themselves | the published STAC-GeoParquet | the client range-reads it directly, which is what the catalog description says it is for |

### The client contract this must not break

`cng-map-widgets`' imagery-search renders scenes **client-side** — range reads
against the GeoParquet for search, then deck.gl-raster against the chosen COG.
It needs no raster service for scenes, which is why the non-goal above costs
nothing.

But it does use this service for one thing, and the mechanism is specific:
`preferServerTiles`/`resolveCogTileset` looks up a **collection-level overview
COG by its href** in `lookup/{shard}.json`, and when this service has pre-tiled
that exact file it uses `/raster/{id}/{preset}/tilejson.json` instead of
rendering in-browser. Its own comment records checking nine scene hrefs on
2026-12-15, all absent — the service indexes collection-level assets, not items.

**A temporal record must therefore key every step's overview COG href into
`lookup.json`, not only its item-mirror URL.** Today `raster_lookup_href` keys a
`cog-mosaic` by `items_url` alone. Left that way, per-quarter overviews would be
invisible to that lookup and the widget would silently fall back to
client-side-rendering a 1.5 GB COG — a performance regression with no error
anywhere. The builder owns the lookup shape; this is the requirement it must
satisfy, and it is worth a test that asserts a step's overview href resolves.

## What's left open, deliberately

- **A choice rule for overlapping items** (least cloud, most recent) within a
  single step, should a future collection need one. `grid:code` does *not*
  settle it: Item-only by schema, no disjointness guarantee (Planet Ortho Tiles
  overlap neighbours by 1 km *by design*), silent on time, and N time steps over
  one footprint all carry the same code. The widget reads no `grid:code` or
  `proj:*` either, so nothing downstream depends on it today.
- **One-item collections.** 622 of them in `openlandmap-ecodatacube`, with no
  collection-level COG, so suppressing them would remove their only raster
  layer. They are the degenerate case of this design — a time axis of length
  one — and are handled by it rather than by a separate rule. The earlier plan
  to convert them to plain `cog` records is superseded.

## Related work landing first

The sync memory fix (`fix/mosaic-memory`) is independent of every decision here
and unblocks the service: `mosaics.iter_documents_for` streams one record's
documents at a time, and `write_documents` drops each payload once written, so
`manifest/full.json` stops carrying the item indexes. That must land before any
of this is built — Task-equivalent work here depends on a sync that can finish.
