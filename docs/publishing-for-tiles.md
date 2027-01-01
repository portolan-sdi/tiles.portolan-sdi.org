# Publishing a collection that tiles well

This is for **publishers of Portolan catalogs** who want their raster data to
show up as map layers on `tiles.portolan-sdi.org`. It explains what the tile
service actually looks at, in the order it looks, and what it does when
something is missing.

Nothing here is a Portolan requirement. The spec's `SHOULD`s are what make a
catalog good; this document says what each of them *buys you here*, so you can
tell which ones matter for your data and which do not apply. If your collection
gets no layer, or a worse one than you expected, the answer is almost always in
"Why a collection gets skipped" below.

This is the service's own behaviour, not the spec. The spec lives at
[portolan-spec](https://github.com/portolan-sdi/portolan-spec); where the two
disagree, the spec is right and this service has a bug worth filing.

## How a raster collection becomes a layer

Two routes, and a collection can use either or both.

### 1. A collection-level COG asset

The simple case. A collection with an asset whose media type starts with
`image/tiff` becomes one raster layer reading that file directly. Give it the
`visual` and `overview` roles if it is an overview of something larger.

This is the only route that works without an item mirror, and it is the route
that makes a single-raster collection servable. **A collection whose rasters
live only in `item_assets`, with no collection-level COG, has no simple
route** — it depends entirely on route 2.

### 2. Items, through an item mirror

For a collection that models rasters as items, the service reads the
**item mirror** — a stac-geoparquet copy of the items — and builds a mosaic
index over the item COGs.

It finds the mirror by looking for a collection-level asset with the role
`collection-mirror`, or failing that an asset keyed `geoparquet-items`,
`items`, or `quads`. If none of those is present, **no mosaic is built**, no
matter how good the items are. This is the single most common reason a
scene collection gets nothing.

The mirror must be readable over plain HTTPS, and its columns must include
`bbox` as a struct (`bbox.xmin` and friends) and `assets` as a struct of
structs carrying `href`. That is what a conformant stac-geoparquet mirror
already is; a hand-rolled Parquet file with flat `bbox_xmin` columns will not
be read.

## What earns a good layer

### Presets: how your data gets drawn

A raster record with no preset serves **nothing** — no tiles, no TileJSON, no
WMTS layer, no OGC collection. Earning at least one preset is therefore the
difference between a layer and silence.

The service tries six rungs in order and stops at the first that yields a
preset:

| rung | what it reads |
|---|---|
| `override` | an operator entry in this service's own config — not something you can publish |
| `renders` | the STAC [render extension](https://github.com/stac-extensions/render) on your collection |
| `classes` | `classification:classes` on the asset's first band |
| `classes_sidecar` | a `*.classes.parquet` metadata asset |
| `rgb` | a 3- or 4-band 8-bit asset |
| `statistics` | a single band carrying `raster:bands`/`bands` statistics |

**The highest-value thing you can publish is `renders`.** It is the only rung
where you decide how your data looks rather than having a default inferred. A
`renders` block with a rescale range and a colormap gets your intended
cartography; without one, a single-band dataset falls through to `statistics`
and gets a generic stretch.

For **classified** rasters, publish `classification:classes`. The colours and
labels come straight from it, and without it a land-cover raster is rendered as
a meaningless continuous ramp.

For **continuous single-band** rasters with no `renders`, publish per-band
statistics (`raster:bands` with min/max or percentiles). That is what the
`statistics` rung stretches against. A band with no statistics and no `renders`
usually earns nothing.

A **2-band** asset is refused before anything is read, because no rung can
serve it: it is not RGB, and there is no way to choose which band to show.
Declare a `renders` block naming the band you want drawn, and it is served.
A **5-or-more-band** asset is refused the same way and for the same reason —
the `rgb` rung takes 3 or 4 uint8 bands and the `statistics` rung takes a
single band — so it too needs a `renders` block (or
`classification:classes`, or a classes sidecar) to be served. Only 1, 3 and
4-band assets are never refused on band count alone.

### Zoom range: how far in and out your layer goes

The **maximum zoom** comes from `gsd`. A 10 m collection ceilings at z14, a 1 km
collection at z7. If your items carry no `gsd`, the service cannot tell how far
to let a client zoom, and you get a conservative default rather than your data's
real resolution. Publishing `gsd` on items is cheap and directly widens the
usable zoom range. The hard ceiling is z22.

The **minimum zoom** of a mosaic is set by its item index, which means a mosaic
of high-resolution tiles does not draw at all when zoomed out — there is no
single file covering the view. Publishing a **collection-level `overview` COG**
fixes exactly this: the service uses it below the mosaic's own floor, so the
layer draws from z0. This is the spec's
[collection overview](https://github.com/portolan-sdi/portolan-spec/blob/main/specs/portolan/formats.md)
`SHOULD`, and on this service it is the difference between a layer that appears
at world view and one that is blank until you zoom in.

Make the overview 8-bit RGB in Web Mercator (EPSG:3857) as the spec asks. A
mismatched overview still works, but a reprojection happens per tile.

### Imagery

Declare `nodata`, or include an alpha band. Without it, the empty corners of a
reprojected scene are drawn as opaque black, which looks like data.

Use each scene's **valid-data footprint** as its item geometry rather than its
full rectangle. The mosaic index is built from item bounding boxes, so a scene
whose bbox covers far more than its valid pixels claims tiles it cannot fill.

## Collections whose items are time steps

If your items cover **the same area at different dates**, they are a time
series, not a spatial mosaic. Compositing them would render one arbitrary date
and hide the rest.

Declare this with `cube:dimensions` carrying a temporal dimension, per the
proposed spec guidance (portolan-spec#341). Include `sampling` and either
`values`, or `step` with `count`:

```json
"cube:dimensions": {
  "time": {
    "type": "temporal",
    "extent": ["2000-01-01T00:00:00Z", "2022-01-01T00:00:00Z"],
    "sampling": "area",
    "step": "P1M",
    "count": 264,
    "values": ["2000-01", "2000-02", "2000-03"]
  }
}
```

`values` must list **the partition's own label strings, oldest first** — the
exact segment this service will put in a URL, and the exact value your
partition key holds. The last entry becomes the default step, so a list in the
wrong order makes the wrong date the default. Strings, not JSON numbers:
`[2020, 2021]` is dropped with a warning, because nothing can tell whether
your partitions are spelled `2020` or `2020.0`. The partition your mirror URL
itself names is served whether or not `values` lists it, inserted in sorted
position among your declared labels — so a mirror pointing at an older
partition than the ones you declare does not become the default step.

What each shape gets:

- **A time series** (one footprint, one COG per date — no item index at all):
  each item's COG is served directly, one per step. This is the cheapest
  shape, and the one to aim for.
- **A stepped mosaic** (many footprints per date, whether the steps are values
  of a partition column or one `items.parquet` per partition): a separate
  per-step mosaic, each served under its own step segment.
- **One derived step.** An axis of one step is no axis: it is served as a
  plain mosaic, with a warning saying so.
- **A scene archive** (many footprints at many timestamps inside one temporal
  partition): **declined**, with a warning. A mirror that carries the
  partition key as a column — the whole-collection glob,
  `.../quarter=*/items.parquet` — is judged one partition at a time, so a glob
  holding every quarter of a stepped mosaic is a stepped mosaic, not a scene
  archive; only a partition that itself spans several dates is one. There is
  no single correct
  composite of overlapping scenes at different dates, and first-wins would
  publish an arbitrary patchwork. Scene search belongs to a client reading
  the collection's own STAC-GeoParquet. The one thing that still draws for
  such a collection is a collection-level `overview` COG served through the
  preset path above — "show something" comes from there, never from the
  mosaic.

Keep publishing item-level `datetime`, or `start_datetime` and `end_datetime`,
either way. `datetime: null` with a start/end pair is correct for an item
covering an interval, and this service reads start/end.

## Why a collection gets skipped

In rough order of how often each one bites:

- **No item mirror.** Items exist, no `collection-mirror` asset. Nothing is
  built from route 2 at all.
- **No preset could match.** The asset earns no rung, so the record would serve
  nothing, and it is refused before its mirror is even scanned. Fix by
  publishing `renders`, `classification:classes`, or band statistics.
- **No collection-level COG and no mirror.** The collection is invisible to
  both routes.
- **A 2-band asset with no `renders`.** See above.
- **A scene archive.** Many footprints at many timestamps inside one temporal
  partition — a whole-collection glob is judged per partition, so only a
  partition that itself spans several dates counts: no mosaic is built, with a
  warning saying why (above). A
  collection-level `overview` COG is what still draws.
- **`http://` hrefs.** Refused, not downgraded. Serve over HTTPS.
- **Per-catalog ceiling.** One catalog may hold at most 1000 raster records.
  Past that, its remaining mosaic candidates are dropped with a warning. A
  catalog with thousands of single-raster collections will hit this.
- **Run-wide item budget.** The service admits at most 2,000,000 mosaic items
  per run across all catalogs, and at most 1,000,000 items in any one mosaic.
  Already-served and operator-opted mosaics are admitted ahead of new ones, so
  a new very large collection may wait a run.

Every one of these produces a warning naming the collection in the sync run's
output. If your collection is missing and you cannot tell why, that warning is
the thing to ask about.

## A short checklist

For a collection of raster items:

- [ ] A `collection-mirror` item mirror at `items.parquet`.
- [ ] `gsd` on items, so the zoom ceiling matches your resolution.
- [ ] A `renders` block, or `classification:classes`, or band statistics.
- [ ] A collection-level `overview` COG with roles `visual` and `overview`, so
      the layer draws when zoomed out.
- [ ] `nodata` or an alpha band, for imagery.
- [ ] Valid-data footprints as item geometries, for scenes.
- [ ] `cube:dimensions` with a temporal dimension, if the items are time steps.

For a single-raster collection:

- [ ] The COG as a collection-level asset with media type `image/tiff;
      application=geotiff; profile=cloud-optimized`.
- [ ] Internal overviews in the COG itself.
- [ ] A `renders` block, or `classification:classes`, or band statistics.
