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
- `GET /raster/{id}/{z}/{x}/{y}.{fmt}?time=…` returns that step's tile.
- The same URL with no `time` returns the **most recent** step.
- WMTS exposes `TIME` as a dimension with a default and an enumerated value
  list, so a client can populate a time slider from one capabilities fetch.
- The step list is discoverable from **one small document**, never N fetches —
  this is what makes animation smooth.
- `sentinel-2-quarterly-cloudless-mosaics` serves a global natural-colour
  mosaic per quarter, addressable as `?time=2025-Q4`.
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
  addressable; `?time=2025-07-13` against a quarterly collection is an error,
  not a nearest-match.
- **Scene collections** whose items overlap in both space and time and need a
  choice rule (least cloud, latest). Out of scope here; see "What's left open".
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
```

`datetime` being null is **correct** STAC for an item covering an interval, not
sloppiness. Both catalogs are well-formed. The defect is entirely ours:
`mosaics.mosaic_for`'s scan selects `id`, `bbox`, the asset href, `gsd` and
projection, and never reads the temporal columns.

## Approaches

### A. One record, time as a parameter — **chosen**

One `kind: "cog-mosaic-temporal"` record carrying the step list. The tile route
takes `?time=`; the mosaic document is resolved per step. Pinning a quarter is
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
   One extra aggregate on the item mirror, alongside the count the pricing stage
   already runs:

   ```sql
   SELECT count(*),
          count(DISTINCT (bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax)),
          count(DISTINCT coalesce(datetime, start_datetime))
   FROM read_parquet(<mirror>)
   ```

   `distinct_bbox = 1 AND distinct_time > 1` → temporal series. This is cheap
   (same scan, more aggregates) and decisive on both reference catalogs.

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
/raster/{id}/{z}/{x}/{y}.png            → default_step (most recent)
/raster/{id}/{z}/{x}/{y}.png?time=2025-Q4
WMTS  <Dimension><Identifier>TIME</Identifier>
        <Default>2025-Q4</Default><Value>2024-Q1</Value>…
```

An unknown `time` value is a 400 naming the valid range, never a silent
nearest-match and never a 500. A `time` on a non-temporal layer is ignored, so
a client can send it uniformly.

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

## What's left open, deliberately

- **Scene collections.** Items overlapping in both space and time need a choice
  rule. `grid:code` does *not* settle this: it is Item-only by schema, carries
  no disjointness guarantee (Planet Ortho Tiles overlap neighbours by 1 km *by
  design*), says nothing about time, and N time steps over one footprint all
  carry the same code. Deferred.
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
