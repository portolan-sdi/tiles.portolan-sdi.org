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

## Other files in here

`sources/basemaps.yaml` is a different admin file: it allowlists the
service's own basemaps (Protomaps and Overture). It has its own schema,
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
