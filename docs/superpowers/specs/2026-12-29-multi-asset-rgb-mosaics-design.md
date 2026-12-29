# Multi-asset RGB COG mosaics

Design, 2026-12-29. Status: awaiting approval.

## Intent

Make `tge-labs/sentinel-2-quarterly-cloudless-mosaics` usable as a
complete natural-colour imagery baselayer from one XYZ URL: the
collection's RGB overview at low zoom, the per-item 10 m COGs above it,
with no visible seam and no client-side compositing.

The handoff itself already exists. `kind: "cog-mosaic"` records serve an
overview COG below the item index's floor and per-item COGs above it,
capped at a GSD-derived ceiling (contracts.md §17 "Overview fallback" and
"Zoom ceiling", issue #36 G3). Verified live while writing this:

```
/raster/copernicus-dem/glo-30-2024-1/mosaic/edm/classes/{z}/{x}/{y}.png
  tilejson minzoom 0, maxzoom 12
  z0 200 · z2 200 · z6 200 · z10 200 · z13 204
```

What does not exist is natural colour. A mosaic is keyed by exactly one
`item_assets` key, and a preset selects bands *within* that one asset
(`bidx`). Sentinel-2's per-item assets are four separate single-band
COGs — `B02`, `B03`, `B04`, `B08`, each 10 m, each its own `.tif`. No
preset can reach across them, so above the overview's ceiling there is
nothing to show but one band in a colormap.

## Why now

Two of the three things this needs are already true, and the third is a
dead end without this work:

- The browser half is merged and waiting. `src/utils/tileServer.js`
  (`by_raster_href`, `rasterSourceSpec`) and
  `StacMapLayer._addXyzRasterSource` consume `cog-mosaic` records
  already, and `preferredVisualAssets` ranks a server mosaic above
  client-side COG decode. It has nothing to consume for this catalog.
- The overview is a real pyramid, not a thumbnail: `overview.tif` is
  3-band byte RGB, 131072 × 113920, with 9 internal overview levels —
  good on its own to about z9.
- Per-item native resolution is z14 (`156543.03 / 2^z ≤ 10`). So z10–z14
  — the zooms a baselayer is actually for — is exactly the range that
  only multi-asset compositing can fill.

## Goals

- One `/raster/…/{preset}/{z}/{x}/{y}.png` URL that serves natural-colour
  imagery continuously from z0 to z14 for a Sentinel-2 quarter.
- Multi-asset support is **generic**: any collection whose `item_assets`
  declare several single-band COGs can get an RGB preset. Nothing reads a
  catalog or collection id, consistent with the rest of `mosaics.py`.
- The quarter mosaics are discovered from metadata `portolan-spec`
  already mandates, with `sources/overrides.yaml` as the escape hatch —
  the same posture #39 (G2a) established.

## Non-goals

- Changing what the browser does. If a record appears, the browser
  already renders it; no portolan-browser change is in scope.
- Per-slice time handling beyond what this needs (issue #43).
- Making the service a publisher: no derived COG, VRT or composite is
  written into any bucket for someone else's data. (This is what ruled
  out approaches B and C.)
- Band math beyond channel selection — no NDVI, no `expression`. An
  ordered list of asset keys is a band *order*, not an expression
  language.

## Anti-goals

Things that would make this a failure even if tiles render:

- A per-tile read amplification that makes the raster-data Lambda
  time out or cost materially more at the zooms people actually use.
  Three assets per item means 3× the range reads; if
  `MAX_MOSAIC_ASSETS_PER_TILE` keeps counting *hrefs*, an 8-href cap
  becomes 2.67 items per tile and coverage silently goes full of holes.
  That cap must start counting items.
- A visible seam, colour step or resolution step at the overview →
  item handoff zoom.
- Any regression in the 101 single-asset mosaics that `global-data`
  already serves. Single-asset remains the default path, byte-for-byte.

## Constraints

Binding, from `docs/contracts.md` (the spec wins until changed in the
same commit as the code):

- **§2 route table.** No new route. This rides the existing
  `/raster/{catalog}/{collection path}[/{asset or variable}]/{preset}/{z}/{x}/{y}.{ext}`.
  Nothing is added to `edge/viewer-request.js`, so the edge byte budget
  (`infra/test/edge-code-generated.test.ts`) is untouched. Confirm, do
  not assume.
- **§18 raster id grammar.** A mosaic id is
  `{catalog}/{collection path}/mosaic/{asset key}`, the literal `mosaic`
  segment required. A band-group mosaic needs *one* id for *several*
  asset keys, so the final segment must be a single synthesized key.
  It still has to satisfy `^[A-Za-z0-9._~:@-]{1,64}$` and go through
  `rasters.sanitize_asset_key`, and must not collide with a real
  `item_assets` key.
- **§18 preset grammar.** Compact preset keys are exhaustive and
  single-letter: `i` bidx, `r` rescale, `m` colormap, `n` colormap_name,
  `d` nodata, `s` resampling, `e` sel. A new field means amending that
  list in the same commit.
- **§8 mosaic document shape.** Today:
  `{"quadkey_zoom", "minzoom", "maxzoom", "items": [href, …], "tiles": {quadkey: [index, …]}, "item_count"}`,
  sharded by quadkey prefix into a root plus `mosaic/{prefix}.json`
  (#42). `MAX_DOCUMENT_BYTES` is 8 MiB.
- **§18 manifest budget.** ≤ 2 MB uncompressed for 1,000 raster records.
- **Engine reads documents over S3, never the public edge** (§18 C1/C3),
  through two narrow `Resource` globs in
  `infra/lib/raster-data-stack.ts`. Adding a document path means
  extending those globs.
- `MAX_MOSAIC_ITEMS` is 1,000,000 per mosaic; one quarter is 29,738.

## Approaches

Three were considered. The user picked **A**.

**A. Band-group mosaic (picked).** A mosaic record carries an *ordered
set* of asset keys. The mosaic document grows a parallel href list per
band, sharing the existing `tiles` index array. The engine resolves an
item group rather than a bare href, reads the N COGs for one item and
stacks them into one N-band `ImageData` before `mosaic_reader`'s
first-wins merge.

- Trades: 3× range reads per tile; a document-shape change; the
  per-tile cap has to change units.
- Keeps: sharding, the overview fallback, the zoom ceiling, and the
  entire single-asset path, unchanged. Service stays a pure cache.
  Generalises to any per-band catalog.

**B. Per-item VRT indirection.** One href per item, pointing at a GDAL
VRT that stacks the bands. Much smaller engine change. Rejected: it
needs either ~1 M published VRT files for data this service does not own,
or VRT synthesis in the Lambda on every cold read — and a published VRT
makes us a publisher, which the non-goals forbid.

**C. Pre-composited RGB COGs in portolan-mirrors.** Then it is an
ordinary single-asset mosaic and no code changes at all. Rejected: ~50 TB
of reprocessing, and it makes this service the publisher of a derived
Sentinel-2 product rather than a cache of someone else's.

## What the user decided

- Approach **A**.
- **Build the full machinery for all 36 quarters, but publish only the
  latest**, gated through `sources/overrides.yaml`. The quarter → record
  mapping must be general; the default is latest-only so one sync run
  scans ~29,738 rows rather than ~1.07 M, and more quarters are turned on
  by an override entry once the scan cost is measured against a real run.
- **Fix the item mirror upstream, not in this service** (§0 below). The
  mirror is republished as conformant stac-geoparquet in
  `taylor-geospatial/sentinel-2-quarterly-mosaics`, as its own pull
  request, validated with the stac-geoparquet validator, and published.
  `mosaics.py`'s scan is *not* generalized to tolerate the current shape.
- **Move the overview → item handoff to z9 or z10.** Changing
  `mosaic_minzoom` / `MOSAIC_QUADKEY_ZOOM` is therefore **in scope**,
  against the earlier draft that put it out of scope. The z8 floor puts
  4-9 items under one quadkey against an 8-item cap, before the ×3 band
  reads; the busiest zoom is the wrong place to be at the cap.
- **Derive the item stretch from the overview's own per-band
  percentiles**, so the two sides of the handoff agree by construction
  rather than by a hand-tuned constant. This adds a probe to the sync.

### Calls I made, for checking

Settled from the builder check without going back to the user. Each is a
decision a sensible builder could have made; they are recorded here so
they can be overridden on reading:

1. **Item-link traversal is bounded by the override, not by a crawl
   budget.** Detection fetches an Item document *only* for item ids an
   override names. Without this, §1 as first drafted pointed at an
   unbounded fan-out: the registry already yields 3,158 mosaic candidates
   over 461 collections, many with 10^5 items, and the crawl fetches no
   item documents at all today. This also answers the per-quarter
   question below.
2. **Item-level detection therefore does not auto-publish the 144
   single-band per-quarter mosaics.** 36 quarters × 4 bands × 29,738 rows
   is ~4.3 M, over `MAX_MOSAIC_ITEMS_PER_RUN` (2,000,000) on this one
   collection. The user's "run only the latest quarter" is read as
   covering plain single-band per-quarter mosaics too, not only band
   groups.
3. **A stacked pixel is valid only where every band is valid**
   (intersection of masks), and first-wins then operates on the stacked
   item. Related and load-bearing: `_render_mosaic_tile` passes no
   `_part_args` today, so a preset's `"d"` nodata never reaches a mosaic
   read at all. With `-32768` sentinels that is the difference between
   partial coverage showing as black and showing as transparent, so
   wiring nodata through is part of this work, not a follow-up.
4. **An antimeridian-crossing row (`xmin > xmax`) is dropped with a
   counted warning.** The real mirror's first row is
   `[176.89, -72.97, -179.91, -72.01]`; `quadkeys_for_bbox` is not
   written for it. Dropping is safe and visible; clamping would index a
   band across the globe and poison first-wins for thousands of
   quadkeys. Proper wrap handling is a follow-up, not this work.
5. **The record is keyed in `lookup.json` under both the Item's mirror
   URL and the collection URL.** §8 keys a `cog-mosaic` on the
   *collection's* mirror URL, but here the mirror is on the Item, and the
   record's asset segment is the synthesized `B04-B03-B02`, which is no
   asset key the browser holds. Since the user's success condition is the
   layer appearing in the browser, the plan must *verify*
   `by_raster_href` / `preferredVisualAssets` against a real
   item-mirror-keyed, synthesized-asset-key record rather than assume the
   non-goal holds.

## 0. Prerequisites, in order

None of the design below is reachable until these land. They are
sequenced because each unblocks the next.

**0a. The registry index 404 (blocks every catalog, not just this one).**
`registry.portolan-sdi.org/v0.1/collections.parquet` has 404'd since
2026-12-25 because the registry's site build drops an index over 50 MiB
and the file is 64,793,607 bytes. Every nightly sync has hard-failed
since. Fixed on `fix/index-publish-gate` in portolan-registry (splits a
50 MB warn threshold from a 95 MB hard limit, under Pages' real 100 MB
ceiling); needs merging and deploying.

**0b. Publish the catalog that is already committed.** The `mosaics`
collection gained a collection-level `overview` asset in
`taylor-geospatial/sentinel-2-quarterly-mosaics` c67b266, merged
2026-12-18 with CI green — pointing at the newest quarter's
`overview.tif`, a Byte RGB COG already built on the **EPSG:3857 grid at
zoom 9** with blocks aligned to the Web Mercator tile grid. It was never
published: publishing is a manual `tools/publish.py` run, and the live
`collection.json` still carries only `thumbnail`.

This is the single highest-leverage action in the whole plan. Publishing
it turns the collection into an ordinary `kind: "cog"` raster record and
gives a working global imagery baselayer at **z0-z9 with no code
changes at all**. Everything else in this document is the z10-z14 tier
on top of it.

**0c. Republish the item mirror as conformant stac-geoparquet.** The
mirror's `bbox` is a `DOUBLE[]` list and its `assets` a VARCHAR holding
JSON — both deliberate in `tools/schema.py`, both unreadable by
`mosaic_for`'s scan, which does `SELECT id, bbox.xmin, …,
assets.{key}.href`. Measured against the real file:

```
Binder Error: Cannot extract field 'xmin' from expression "bbox"
because it is not a struct, union, map, or json
```

So this collection builds no mosaic today, single-asset or otherwise.

**The full defect list, from the validator.** Development Seed's
`stac-geoparquet-validator` (released November 2026,
`POST https://validate.stac-geoparquet.org/api/validate` with
`{"href": "..."}`) reports `summary.stac_geoparquet_valid: false` and
**4 errors** — two more than the scan failure alone reveals:

| id | what |
|----|------|
| `stac.column_type` | `bbox` is `List(Float64)`; must be a struct of floats named `xmin, ymin, [zmin,] xmax, ymax, [zmax]` |
| `stac.column_type` | `assets` is `Utf8`; must be a struct whose children are structs with an `href` field |
| `stac.column_missing` | the required column `stac_extensions` is missing |
| `stac.metadata_missing` | no `stac-geoparquet` footer metadata |

Three warnings are worth fixing in the same pass: 4 of 5 row groups fall
outside the 50,000–150,000 row best practice (`bp.row_group_size`), and
the file is ordered neither spatially nor spatio-temporally — the average
row group bbox covers 53% of the file's extent (`bp.spatial_order`,
`stacbp.spatiotemporal_order`). For a file read by quadkey lookup that
ordering is not cosmetic: it decides how much of it one tile has to
touch.

One `compat` note, not an error: the geometry column uses the native
Parquet `GEOMETRY` logical type (GeoParquet 2.0.0), which gpq and
arrow-go before v18 cannot read. DuckDB reads it, which is all this
service needs.

**For calibration, FTW's mirror is not clean either** — 1 error
(`stac.metadata_missing`, the same absent footer) plus a redundant `type`
column warning. So calling FTW "the conformant shape" earlier was too
strong: its `bbox` and `assets` structs are right, which is why the scan
works, but it is not spec-valid.

**Write it with `rustac`, not the `stac-geoparquet` Python library.**
Measured, not assumed:

- `gpio` cannot do this at all. Every STAC path runs the other way
  (`gpio publish stac` emits STAC JSON *from* GeoParquet, `gpio check
  stac` refuses a `.parquet` argument, `gpio extract` has no STAC
  source). `gpio add stac-metadata` writes the footer key but checks only
  that columns named `bbox`/`assets` *exist*, never their Arrow types,
  and only warns — so it would stamp this very file as stac-geoparquet
  with both defects intact.
- The `stac-geoparquet` Python library installed here is **0.7.0,
  released 2025-05-15** — 19 months old and three minor versions behind
  0.9.1 (2026-12-15).
- `rustac` 0.9.19 was verified end to end for this design: 200 items
  reconstructed from the current mirror, written with
  `await rustac.write(path, items)`, then uploaded to the validator. It
  produces `bbox` as a struct (`bbox.xmin` resolves), `assets` as a
  struct (`assets.B04.href` resolves — exactly what `mosaic_for` needs),
  `stac_extensions` present, and the footer key
  `stac-geoparquet: {"version":"1.0.0"}`. It writes GeoParquet 1.1.0 with
  WKB geometry rather than the native 2.0.0 type, which also clears the
  gpq/arrow-go compat note above. The only error left in that run was
  `links` typed `List(Null)`, an artifact of the test passing empty
  `links: []`; the real mirror carries real links. Note the API is async
  in this version (`asyncio.run`) and exposes no `write_sync`.

So reshaping in place is confirmed feasible: the existing file carries
everything each Item needs (`assets` as a JSON string, the flat
`{band}_href` columns, `bbox`, `geometry`, `links`, datetimes), so rows
can be reconstructed and rewritten through `rustac` without touching
source data or re-running the pipeline. `tools/schema.py` is where the
shape is decided today, and the `{band}_href` convenience columns are
deliberate there — whether to keep them alongside a conformant `assets`
struct is a question for that repo's PR, not this one.

## The design

### 1. Item-level mirror detection

`mosaics.candidates_for` reads a **collection's** `assets` for the item
mirror and `item_assets` for the COG keys. Sentinel-2 satisfies neither
at that level: the `mosaics` collection carries only a `thumbnail`, and
each of the 36 quarters is a STAC **Item** that carries both the mirror
(`items.parquet`, keyed `data`, roled `["data"]`) and the overview
(`overview.tif`, roled `["overview","visual"]`).

So detection gains a second, clearly separated source: a collection whose
own assets yield no mirror, but whose item links resolve to Items that
each carry a mirror **and** whose collection declares COG `item_assets`,
produces one candidate per such Item. The collection supplies the band
vocabulary (`item_assets`), each Item supplies its own mirror, overview
and bbox.

Raster id: `{catalog}/{collection path}/{item id}/mosaic/{asset key}`.
The item id goes through the §1 segment rule like any other path segment.
Measured against the real code rather than inferred:
`ids.sanitize_segment("2025.Q4") == "2025.Q4"` — the dot survives,
because §1 only rewrites a `.` that is *adjacent to another* `.`, and `.`
is in the permitted class. So the id segment is `2025.Q4`, not
`2025_Q4`. No quarter id in this catalog needs rewriting at all.

Which Items become candidates is a policy the override controls, and the
override is also what bounds the traversal: an Item document is fetched
only for an item id an override names (call 1 above). A collection with
no item-level override entry costs no item fetches at all, so this adds
nothing to the crawl for the other 460 collections.

### 2. The band group

A band group is an ordered list of `item_assets` keys. The synthesized
final id segment is the keys joined by `-` and passed through
`rasters.sanitize_asset_key`, which preserves case (measured:
`sanitize_asset_key("B04-B03-B02") == "B04-B03-B02"`). So the segment is
`B04-B03-B02`, matching the asset keys as the publisher spells them —
no lowercasing, which would only invite a mismatch with the override key
someone types. Ordered, because the order *is* the band order: first key
→ band 1 → red.

Two guards, both of which the builder must enforce:

- The synthesized segment must not equal any real `item_assets` key of
  that collection, or the §18 two-lookup route resolution becomes
  ambiguous. On collision, warn and drop the group — never rename.
- The joined segment must still match `^[A-Za-z0-9._~:@-]{1,64}$`. A
  group whose join exceeds 64 characters is dropped with a warning.

A group of one is just the existing single-asset mosaic and must keep
producing the existing id (`…/mosaic/B04`), not `…/mosaic/b04`.

### 3. The mosaic document

`items` becomes polymorphic, which keeps every already-published
document readable with no migration:

- a **JSON array** — today's shape, one href per item, single asset;
- a **JSON object** — `{"<asset key>": ["<href>", …], …}`, one parallel
  array per band, all of equal length, plus a sibling
  `"assets": ["B04","B03","B02"]` giving band order.

`tiles` is unchanged: the same integer indexes every band array at once.
This matters for size — `tiles` dominates the document, and three bands
add only two more href arrays, not three times the file.

The root document carries `assets` so a reader knows the band order
before fetching a shard. Shards carry the `items`/`tiles` pair in
whichever of the two shapes the root declares.

`prefix_len` selection (`shard_mosaic`) must account for the larger
per-shard `items` payload when choosing a length; it is already derived
by measurement, so this should fall out, but it needs a test at
Sentinel-2's own shape.

### 4. Rendering

In `engines/raster-data`:

- `mosaic.resolve_hrefs` returns item **groups**. The natural return
  type is `list[tuple[str, ...]]`: a single-asset document yields
  1-tuples, so the shape is uniform and the single-asset path keeps its
  behaviour.
- `MAX_MOSAIC_ASSETS_PER_TILE` (8) starts counting **items**, not
  hrefs. Rename it so the unit is unambiguous, and state in §17 that
  one item may cost N reads. 8 items × 3 bands = 24 range reads per
  tile worst case; if that proves too slow, the cap is the dial, and
  measurement comes before any change to it.
- The per-item read opens each href in the group through the existing
  `ReaderCache` and stacks the single-band results into one N-band
  `ImageData`, which `mosaic_reader` then merges first-wins exactly as
  now. Band count must equal `len(assets)`; a group that cannot produce
  every band degrades to the remaining items rather than aborting the
  tile, matching the existing per-asset failure rule (§17, and
  `app.py`'s comment on scoping that catch to one `mosaic_reader` call).
- `_overview_target` keeps its mechanism, but **the handoff zoom moves**.
  `"o"."z"` is the item index's own `minzoom`, which is
  `mosaic_minzoom(bbox)` clamped to at least `MOSAIC_QUADKEY_ZOOM` (8).
  The quarter Item's bbox is global, so today the items would serve from
  z8 — where a quadkey is ~1.4° ≈ 156 km and each item is ~100 km across,
  putting 4-9 items under one quadkey against an 8-item cap before the
  ×3 band reads. Per the user's decision the handoff moves to z9 or z10,
  which means touching `mosaic_minzoom` and/or `MOSAIC_QUADKEY_ZOOM`.

  **This is the riskiest change in the document**, because those two
  values are shared by every existing mosaic: the 101 records
  `global-data` serves, plus copernicus-dem, glc-fcs30d and gwl-fcs30d.
  Raising `MOSAIC_QUADKEY_ZOOM` re-shards every mosaic document and
  changes `prefix_len` selection for all of them. The builder should
  look hard at whether the floor can be raised **per mosaic** — a
  record-level minzoom override, leaving the global constant alone —
  before changing a constant that reaches everything. Either way, the
  existing mosaics' zoom ranges must be compared before and after, and
  any change to them called out rather than discovered.

  The overview itself is well suited to the new floor: it is built on the
  EPSG:3857 grid at zoom 9 with Web-Mercator-aligned blocks, so z9 is
  exactly where it stops having pixels. A z9 or z10 handoff aligns the
  switch with the overview's own native ceiling instead of cutting it
  short at z8.

An open question the builder must answer with a measurement, not a
guess: whether `_poison_timed_out_entries` needs to poison every href in
a group or only the one that timed out. `app.py`'s existing comment
explains why it re-derives the `resolve_hrefs` lookup for mosaics; the
group shape changes what "the same lookup" returns.

### 5. Presets and the override

The RGB preset is **not** automatic. §18's ladder has an rgb rung for a
3–4 band asset, but each of these assets is single-band, so no rung can
see a band group. The group is therefore declared, and
`sources/overrides.yaml` is where:

```yaml
rasters:
  sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02:
    assets: [B04, B03, B02]
    presets:
      natural:
        title: "Natural colour (2025 Q4)"
        rescale: [[0, 3000]]
```

`assets` is a new key on a raster override entry, and it is what both
creates the band group and fixes its order.

**`rescale` is derived, not typed.** The user's decision is that the two
sides of the handoff must agree by construction. The items are int16 DN
with `scale: 0.0001` and `nodata: -32768`; the overview is Byte RGB with
a 2nd-98th percentile stretch already baked in. §18's overview-preset
rule compares `band_count`/`dtype`/`nodata` between the overview probe
and a representative item probe, so it takes the "different shape" branch
and would otherwise hand the overview a neutral preset — leaving each side
stretched by an unrelated transform.

**No probe is needed: the publisher documented the transform.** The
collection-level overview asset's own `description` (committed in
c67b266, see 0b) states it: "Composited from the published B04, B03 and
B02 COGs, stretched 0..2500 reflectance units to 0..255 with exponent
0.55", on the EPSG:3857 grid at zoom 9, 305.75 m per pixel, with a mask
that is 0 where the quarter has no valid observation.

So the item side matches by using the same numbers — `rescale
[[0, 2500]]` per band with gamma 0.55 — read from the publisher's own
metadata rather than estimated. That removes the probe this section first
called for, and with it the risk that percentiles taken from a
JPEG-compressed overview disagree with the transform actually applied.

The builder should still check the claim against the pixels, since it is
prose. If it does not hold, fall back to probing the overview's per-band
statistics, and only then to `[[0, 3000]]` with a warning. A literal
`rescale` in the override always wins, so an admin can pin it either way.

One consequence for §4: the overview's mask is 0 over no-data and "a
reader that ignores masks shows those pixels black". That is the same
decision as call 3 on the item side, so either both sides honour masks or
both grow black seams.

Latest-only follows from the override being the only way to declare a
group: the machinery enumerates every quarter it can, and exactly one
quarter has an entry. Adding a quarter is adding four lines.

The compact preset shape needs no new letter — band order lives on the
record, not the preset. The **record** gains one field (the ordered
asset-key list) and §18's record shape must be amended for it in the
same commit.

### 6. Left to the builder

- Whether the record's new field reuses `"a"` (asset_key) as a list or
  takes a new letter. Either is defensible; pick one and document it in
  §18. Reusing `"a"` polymorphically mirrors the `items` decision and
  costs no manifest bytes.
- `prefix_len` behaviour at the three-band shape, with a measured test.
- The `_poison_timed_out_entries` question in §4.
- Whether the `assets` override key belongs in
  `schema/sources-overrides.schema.json` as a closed enum of that
  collection's `item_assets` keys (it cannot be — the schema does not see
  the STAC) or as a plain string array validated at load. Probably the
  latter, with a build warning naming any key the collection does not
  declare.
- Whether the raised mosaic floor (§4) is achievable per-record or needs
  the global constant. Prefer per-record; if the constant must move,
  bring the before/after zoom ranges of the existing mosaics back before
  committing to it.
- Whether to keep `tools/schema.py`'s flat `{band}_href` convenience
  columns alongside a conformant `assets` struct, and whether to fix the
  row-group sizing and spatial ordering warnings in the same PR.

## Budget for the read amplification

The anti-goal forbids amplification that times the Lambda out or costs
materially more, and the builder check rightly noted the draft named no
threshold. The bar: **p95 tile latency at the handoff zoom must stay
inside `TILE_TIMEOUT_S`, with the same headroom single-asset mosaics have
today**, measured at the raised floor against a populated area, not at
z8. Raising the handoff zoom is the first lever, since it is what the
user chose and it reduces items-per-quadkey directly.

Lowering the per-tile item cap is **not** an acceptable resolution on its
own: it is the document's own stated failure mode, because it thins
coverage silently. If the measurement misses the bar after the handoff
zoom has moved, that comes back for a decision rather than being absorbed
by turning the cap down.

## Verification

Per `AGENTS.md`, before any claim that this works:

- `cd sync && uv run pytest && uv run ruff check .`
- `cd edge && node --test`
- `cd infra && pnpm install --frozen-lockfile && pnpm test` — the only
  thing that checks the edge byte budget.
- `cd engines/raster-data && uv run pytest`
- Build the site and confirm a `/raster/…/natural/tilejson.json` lands in
  the output tree with the right content type, and that the route is
  genuinely routable.

End to end, the thing that actually settles it: fetch
`/raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/natural/{z}/{x}/{y}.png`
at z2, z8, z9, z10, z13 and z15 over a populated area and confirm 200,
200, 200, 200, 200, 204 — with the two zooms either side of the raised
handoff visually continuous in both resolution and colour. Per §5 the
colour match is by construction, so a visible step there is a defect in
the derived stretch, not something to tune away by hand afterwards.

Separately, and before any of the above can be believed: confirm the
layer actually appears in portolan-browser at
`#/external/data.source.coop/tge-labs/sentinel-2-quarterly-cloudless-mosaics/mosaics/collection.json`.
Call 5 above is a guess about `by_raster_href` that the plan must verify,
and the user's success condition is the layer on the page, not a 200 from
curl.

**This cannot be verified against production yet.** The sync job has
failed every night since 2026-12-25 because
`registry.portolan-sdi.org/v0.1/collections.parquet` 404s (the registry's
site build dropped an index over 50 MiB; the file is 64,793,607 bytes).
A fix is committed on `fix/index-publish-gate` in portolan-registry but
is not yet merged or deployed. Local builds can read the index from
`raw/bot/catalog-index/collections.parquet`, which serves 200.
