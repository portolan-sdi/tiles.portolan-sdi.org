# `sources/`: the admin allowlist

By default the tiles service serves every catalog in the [Portolan
registry](https://registry.portolan-sdi.org/). The files in this directory
let an administrator **add** a source that isn't in the registry, **deny**
one that is, and **override** a few fields of an already-published
tileset. Changes arrive as pull requests, so every file here is validated
strictly: a malformed file is reported and ignored rather than crashing
the build, and the `validate-sources` CLI command gives a pull request a
pass/fail report before anything is merged.

Run the validator locally with:

```sh
uv run --project sync portolan-tiles-sync validate-sources --sources sources --probe
```

`--probe` also checks that every URL you added is reachable and serves
range requests; drop it for a quick schema-only check. The exit code is
non-zero only on a schema or ID error -- an unreachable URL is reported
but never fails the check by itself.

Every file is parsed with a restricted YAML loader: a duplicate key in
any one mapping is a load error (never silently resolved to the last
occurrence), and YAML merge keys (`<<: *anchor`) are not supported at
all -- a file using one fails to load, the same as any other YAML
feature this loader doesn't implement.

## Adding a source: `sources/extra/{name}.yaml`

Create one file per source, named `{name}.yaml` where `name` is lowercase
letters, digits and hyphens only (e.g. `my-cool-maps.yaml`, never starting
with `x-`). Its catalog ID on the site is `x-{name}`.

Every file needs the same header fields: `title`, `catalog_url` (must end
in `catalog.json`; used for attribution and, for `kind: catalog`, to find
your data), `added_by`, `added` (a date), and `reason` (at least 20
characters -- why this belongs on the service). `attribution` and
`license` are optional.

There are two kinds:

- **`kind: catalog`**: your `catalog_url` is a real STAC catalog. The sync
  job walks it (following `rel: child` links) exactly the way it walks the
  Portolan registry, and finds every collection's PMTiles archives and
  styles on its own.
- **`kind: tilesets`**: you list each PMTiles archive directly -- useful
  for a handful of files with no STAC catalog of their own. Only
  `kind: vector` tilesets are accepted in this phase.

Example, `sources/extra/example-roads.yaml`:

```yaml
kind: tilesets
title: Example Roads
catalog_url: https://example.com/example-roads/catalog.json
added_by: jdoe
added: "2026-11-25"
reason: "Regional road network not yet in the Portolan registry."
attribution: Example Department of Transportation
license: CC-BY-4.0
tilesets:
  - id: roads
    kind: vector
    href: https://example.com/example-roads/roads.pmtiles
    styles:
      - id: default
        href: https://example.com/example-roads/roads-style.json
        default: true
```

This produces catalog `x-example-roads` and tileset
`x-example-roads/roads`.

Every URL in this file must be `https://`, with no embedded credentials,
no explicit port, and a hostname that looks like a real public domain
name (at least two labels, a letters-only top-level label -- this rules
out every numeric/IP-literal spelling on its own). The hostname's
top-level label (the last one, i.e. what you'd normally call the TLD)
also can't be one of a fixed set of reserved/internal-looking names --
`localhost`, `local`, `internal`, `lan`, `home`, `corp`, `intranet`,
`private`, `test`, `invalid`, `onion`, `arpa` -- so `x.internal` and
`a.b.local` are refused, but a reserved word anywhere *else* in the
hostname is fine: `tiles.local.example.com`, `home.example.org` and
`test.example.com` are all ordinary, acceptable hosts. The sync job also
resolves the hostname before fetching it and refuses to proceed unless
every address it gets back is public (including one embedded in an
IPv4-mapped, 6to4, Teredo, or NAT64 IPv6 address). This narrows, but
can't fully eliminate, the risk of a URL that's designed to point
somewhere internal by the time it's actually fetched (DNS-rebinding) --
see `urlsafety.py`'s module docstring for the exact limits.

## Denying a source: `sources/deny.yaml`

Hide a whole catalog, one collection, one tileset, or every tileset and
style from a given host (matched by exact hostname, case-insensitively --
never as a suffix, so denying `example.com` does not also deny
`mirror.example.com`). See the comments in `sources/deny.yaml` for all
four forms; one example:

```yaml
tilesets:
  - id: some-catalog/some/collection
    reason: "archive is corrupt; publisher notified 2026-11-20"
```

Denying a tileset that is already live doesn't remove it instantly: it is
marked `retired` and dropped from the site after 30 days, the same as a
tileset that simply disappeared from its source. A denied host also
blocks that host as an `overrides.yaml` `read_url` mirror -- see below.

## Overriding a tileset: `sources/overrides.yaml`

Replace a published tileset's `title` or `attribution`, or point the
gateway at a mirror instead of the publisher's own URL. See
`sources/overrides.yaml` for the full shape; one example:

```yaml
tilesets:
  some-catalog/some/collection:
    title: "Nicer Display Title"
```

A `read_url` override is **not independently verified** -- it is an
operator-trusted mirror. The one check the sync job does make is narrow:
it probes `read_url` and compares the version token computed from the
PMTiles archive's fixed 127-byte header against the publisher archive's
own header; only on a match does the gateway start reading from the
mirror. Identical header bytes are not proof the rest of the archive is
identical, so only point `read_url` at a mirror you already trust to
actually be a copy of the same data. A mismatch is ignored (the build
logs a warning naming it, and the publisher's own URL keeps being used),
and a mirror on a host `deny.yaml` denies is refused outright, without
ever being probed.

## Overriding a raster: `sources/overrides.yaml`

Replace a published raster record's `title` or `attribution`, or -- the
reason most entries here exist -- supply `presets` by hand for a record
the automatic ladder (`docs/contracts.md` §18) could never match on its
own. See `sources/overrides.yaml`'s own comments for the full field list;
keyed by the raster ID shown on its catalog page's `rasters_unrenderable`
entry, or under `manifest/raster.json`'s own `"rasters"` object
(`docs/runbook/operations.md`, "A raster has no preset", walks the
end-to-end diagnosis).

An override's `presets` entry is a map of preset id -> fields: `title`,
`bidx`, `rescale`, `colormap`, `colormap_name`, `nodata`, `resampling`,
and -- for a Zarr record only -- `sel` (the non-spatial dimension pins,
e.g. `{time: "2024-01-01", band: "field"}`). **Every preset on a
multi-dimensional Zarr variable must pin every non-spatial dimension of
size greater than 1** via `sel`; the ladder can never do this for you,
which is exactly why a Zarr record with more than one such dimension
reaches "override-only" in its own unrenderable reason.

Worked example -- the FTW features store (`global-data/
s2-planting-harvest-composites-zarr`), the one Zarr store among the
three live stores this phase whose presets can **only** ever come from
here: it has no `cube:variables` at all, so the ladder's automatic rungs
have nothing to read, and `sel` supports exactly one value per dimension,
so a multi-band composite can't be expressed as one preset -- this
override picks a single band (Sentinel-2 NIR, `B08`, at one date) and
the stretch that suits it:

```yaml
rasters:
  global-data/s2-planting-harvest-composites-zarr:
    presets:
      planting-nir:
        sel: { time: "2025-01-01", band: "s2med_planting:B08" }
        rescale: [[0, 3000]]
        colormap_name: "ylgn"
```

(`.superpowers/sdd/2026-12-06-phase-3-raster/ftw-overrides-report.md` has
the live-measured rationale for exactly these values -- the band name,
date, and rescale range -- and the sibling `fields`/`boundaries` presets
for the FTW predictions store, whose two non-spatial dimensions both need
a `sel` pin for the identical "override-only" reason.)

As with a tileset override, a preset id must be a legal path segment
(`docs/contracts.md` §1: `. _ ~ : @ -`, 1-64 characters) and may not be
`tilejson` or `info` (reserved route segments) -- `validate-sources`
checks this the same way it checks every other field here.

## Mosaics and their item hosts: `sources/overrides.yaml`

A collection whose real raster data is many per-item COGs gets an
item-level mosaic at `{catalog}/{collection path}/mosaic/{asset key}`
(`docs/contracts.md` §18). Since #39 that needs **no entry here at all**:
a collection carrying a `collection-mirror`-role
`application/vnd.apache.parquet` item mirror and at least one
`item_assets` entry with a COG media type is detected automatically, one
candidate per such key. Two knobs remain:

```yaml
rasters:
  some-catalog/some/collection/mosaic/data:
    mosaic: true    # build this id even though auto-detection missed it
  some-catalog/other/collection/mosaic/data:
    mosaic: false   # suppress this id even though auto-detection found it
```

`mosaic: true` is the escape hatch for a collection whose metadata the
detector cannot read -- a mirror with neither the role nor one of the
known keys (`geoparquet-items`, `items`, `quads`), or `item_assets`
entries with no media type at all, which is why the five
`copernicus-dem`/`glc-fcs30d`/`gwl-fcs30d` entries in `overrides.yaml`
are still written out. `mosaic: false` suppresses one candidate;
leaving the key out entirely says nothing either way, and a `false` that
matches nothing this run is reported as a build warning.

A mosaic's item hrefs come from the publisher's own `items.parquet` --
up to 50,000 rows no admin ever reads -- so they are restricted to an
**allowlist** of hosts, not merely checked against `deny.yaml`'s
denylist. The allowed set is derived from the registry itself: every
`https` host the crawled catalogs, collections and their assets already
use, which already covers the common case of items served from the same
place as the mirror that indexes them. When a publisher's items live
somewhere their own catalog never points at (a cloud-provider imagery
bucket, say), add that host:

```yaml
mosaic_hosts:
  - host: naipeuwest.blob.core.windows.net
    reason: "the publisher's own upstream imagery host"
```

Same `{host, reason}` shape as `deny.yaml`'s `hosts`, matched as an exact
hostname (never a suffix), opposite polarity. Listing one host twice --
including twice in different cases, since the match ignores case -- is an
error `validate-sources` reports, not a silent last-wins. A refused row is skipped
rather than failing the mosaic, and the build warning names the hosts it
refused, so an unmosaiced imagery collection is diagnosable from the run
warnings alone.

## Other files in here

`sources/basemaps.yaml` is a different admin file: it allowlists the
service's own basemaps (Protomaps today; see `basemaps/README.md`). It has
its own schema,
`schema/sources-basemaps.schema.json`, and its own loader in
`sync/src/portolan_tiles_sync/basemaps.py`, but `validate-sources` checks
it too and prints its errors in the same list as the files above. A set
name must match `^[a-z0-9][a-z0-9-]{0,31}$` (it becomes a URL path segment
and a `gateway.json` key) and a style name `^[A-Za-z0-9._~-]{1,64}$`;
duplicates, unknown keys, wrong types and non-`https` URLs are errors. If
the file has any error at all, `build` leaves the basemaps exactly as the
previous run published them and reports the errors as run warnings — it
never publishes from a half-read allowlist and never aborts.
`sources/extra/`
holds nothing but `*.yaml` source files (plus the `.gitkeep` that keeps
the empty directory in git); any other file anywhere in `sources/` is
reported as an error by `validate-sources`.
