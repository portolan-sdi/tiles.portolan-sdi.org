# Interface contracts

Binding for every component. `docs/plan.md` explains why; this file says what.
If code and this file disagree, this file wins until it is changed in the same
commit as the code.

Public base URL: `https://tiles.portolan-sdi.org` (config name `PUBLIC_BASE`).

## 1. Identifiers

- **catalog**: the registry ID (`portolan_registry:id`), unchanged. Sources added
  by an admin under `sources/extra/{stem}.yaml` get catalog ID `x-{stem}`.
  A registry ID is accepted only if it matches the registry's own entry schema,
  `^[a-z0-9]+(-[a-z0-9]+)*$`, is at most 100 characters long and does not start
  with `x-`; otherwise the catalog is left out entirely (no tilesets, styles,
  documents or pages) and a run-level warning is recorded that does not echo
  the raw ID.
- **collection path**: the STAC collection `id`, slashes kept. Each
  `/`-separated segment must match `[A-Za-z0-9._~:-]{1,200}`; any other
  character is replaced by `-`. Empty segments are dropped. A sanitized segment
  longer than 200 characters is cut to its first 191 characters followed by `-`
  and the first 8 hex characters of the SHA-256 of the full sanitized segment.
  A segment made only of dots (`.`, `..`, `...`) has each dot replaced by `_`,
  and inside any segment every `.` that is adjacent to another `.` is replaced
  by `_` (`roads..2024` → `roads__2024`), so no identifier ever contains a `.`
  or `..` path segment or the substring `..` (the edge answers 404 for any URI
  containing `..`). A collection id with no usable segment at all becomes the
  single segment `_`. A collection whose sanitized path is longer than 600
  characters in total is left out with a warning (every site-bucket key must
  stay within 1,024 characters).
- Every pattern in this section is matched against the whole string (a
  trailing newline never passes).
- **archive stem**: file name of the PMTiles archive without `.pmtiles`,
  sanitized with the same rule.
- **tileset ID**:
  - `{catalog}/{collection path}` when the collection has exactly one PMTiles archive;
  - `{catalog}/{collection path}/{archive stem}` when it has more than one.
- **style ID**: the style asset key with a leading `styles/` removed, sanitized
  with the same rule (one segment; `/` becomes `-`). Two style assets of one
  collection that sanitize to the same ID are ordered by asset key; the first
  keeps the ID, later ones get `-2`, `-3`, … with a note on their records.
- IDs are **sticky**: the natural key of a tileset is
  `(catalog, original collection id, absolute archive URL)`. If the previous
  manifest has that key, its tileset ID is reused, unconditionally. Every ID in
  the previous manifest is reserved for its natural key: a different natural
  key can never be given it, even when the previous owner is absent from this
  run's inputs (it may be `retired` and still served).
- Collisions among natural keys that have no previous ID (two keys wanting one
  ID, or a key wanting a reserved or already assigned ID) are resolved
  deterministically: process fresh keys ordered by (desired ID, absolute
  archive URL, catalog, original collection id); the first contender for a free
  ID keeps it, others get `-2`, `-3`, … appended to the last segment until the
  ID is free. **Every** case where the assigned ID differs from the desired ID
  is recorded as a warning naming the natural key, the desired ID and the
  assigned ID. A tileset ID never ends in three all-digit segments, and (PR
  #19 review finding 2, so the versioned-route disambiguation in §2 stays
  structurally safe) never ends in a segment matching the version-token
  shape `^[0-9a-f]{12}$` either (append `-t` to the last segment if it
  would do either).
- The same archive URL reachable from several collections yields one tileset
  entry per collection (each with its own ID) that share `read_url` and `version`.
- **An ID follows its collection's archive when the file moves or is renamed.**
  After exact natural-key matches, a key with no previous ID takes over the ID
  of a previous record of the same `(catalog, original collection id)` that no
  current key matched, in this order: (a) *moved* — the previous record's
  archive file name (last URL path segment) equals this one's, and exactly one
  such unmatched record and one such unmatched key exist; (b) *replaced* — the
  collection has exactly one archive in this run and exactly one unmatched
  previous record. The record's `href` is updated, its natural key becomes the
  new one, and a warning names the old and new URLs. The same two rules apply
  to entries in `retired_ids`. Anything else is a fresh key.

- **Suffixes and reserved IDs.** A collision suffix (`-2`, `-3`, …) is added
  to the last segment and the result is passed through the segment rule again,
  so a suffixed segment never exceeds 200 characters. An ID that has ever been
  published stays reserved for ever: when a retired tileset's record is
  removed after its 30 days, its ID moves to `retired_ids` in the full
  manifest with its natural key, is never given to a different archive, and
  is given back if the same natural key reappears. A style's collection path
  is resolved with the same ordering as tileset IDs (desired path, the
  collection's first archive URL, catalog, collection id) and is sticky
  through the style record's `collection_id`; a collection with no archive
  sorts after every collection that has one.

- **Preset and asset-key grammar (phase 3).** A **preset id** matches
  `^[A-Za-z0-9._~:@-]{1,64}$` — the same character class the edge's
  `SEG_RE` allows, so a preset is always one legal path segment. A publisher
  `renders` key that does not match is **dropped with a warning**, never
  rewritten: a silently slugified preset id would not match the one the
  browser uses, and `docs/plan.md`'s whole point is that our rendering
  matches the browser's. An **asset key** in a `/raster` path obeys the
  same character class, but — unlike a preset id — it names one more
  segment of a raster ID rather than being validated on its own, so it is
  *sanitized* into that segment (`rasters.sanitize_asset_key`) rather than
  dropped when it strays outside the class: every character outside the
  class becomes `-`, and, exactly like a collection-path segment
  (`ids.sanitize_segment`'s own `ids.collapse_dot_runs`), every run of
  adjacent `.` is collapsed to the same number of `_` — a publisher's own
  depth-band naming (`b0cm..20cm`) sanitizes to `b0cm__20cm`, never to a
  segment carrying the substring `..`, which §2's edge 404s unconditionally
  regardless of where in the URI it falls. The reserved preset id is
  `default` -- narrowed by the final
review's I5 ruling: no rung/override may **invent** the id `default`, but
a publisher's own `renders` key that happens to be spelled `default` is
real render-extension data, not a fabricated id, and keeps it (§18 point
2).

## 2. URL routes (phase 0–1)

| Route | Origin | Notes |
|---|---|---|
| `/` | site bucket `index.html` | |
| `/index.json`, `/lookup.json`, `/robots.txt`, `/favicon.ico` | site bucket | |
| `/llms.txt` | site bucket | the agent-facing entry point (`llmstxt.build_llms_txt`, called from pages.py): a terse, generated map of this service's own routes and gotchas, in the [llms.txt](https://llmstxt.org/) shape (H1, one-line blockquote, H2 link lists), with every URL read from `documents.ENDPOINTS` rather than retyped. `headers_for_key` serves it `text/plain; charset=utf-8` via the ordinary `.txt` row (§9). Not to be confused with the repository-root `AGENTS.md`, a different convention for a coding agent working on this codebase -- that file lives in source control and is never written into the site tree. This service is not a Portolan catalog, so it does not serve a catalog's own `AGENTS.md` either -- see "For agents" in README.md |
| `/assets/{file}` | site bucket | CSS/JS/images for the pages |

| `/assets/{file}` | site bucket | CSS/JS/images for the pages. `{file}` is a **single** segment (`routeAssets`), so every asset is a flat name: `site.css`, `site.js`, `stats.js`, and one `tokenmap-{style name}.json` per committed basemap style (`cli._copy_basemap_tokenmaps`, from `basemaps/tokenmaps/*.json`) -- the colour/font token maps `/basemaps/customize/` fetches. A nested `assets/tokenmaps/{name}.json` would 404 in production however correct the local tree looked, which is why the prefix is in the filename |
| `/catalogs/`, `/catalogs/{catalog}/` | site bucket `…/index.html` | catalog pages live under `/catalogs/` so a catalog ID can never collide with a route prefix |
| `/catalogs/{catalog}/index.json` | site bucket | |
| `/vector/{tileset ID}/{z}/{x}/{y}.mvt` and `.pbf` | gateway | the unversioned route; the edge also accepts `.png`, `.jpg`, `.jpeg`, `.webp`, `.avif` here (raster PMTiles); the gateway checks the extension against the archive's tile type; headers and status unchanged by issue #18, byte-for-byte |
| `/vector/{tileset ID}/{v}/{z}/{x}/{y}.mvt` and `.pbf` (issue #18) | gateway | the versioned route; same extension rules as the unversioned route. The gateway alone decides whether `v` is current (§4): an exact match serves with the immutable policy (200 and the empty-tile 204 alike); a mismatch or unknown `v` (PR #19 review ruling A) serves the tileset's CURRENT tile under the exact same mutable policy the unversioned route uses -- never a 404. The edge forwards this path to the gateway **unchanged** -- it never checks `v` itself, so a stale or wrong `v` still reaches the gateway and is served, rather than 404ing at the edge |
| `/vector/{tileset ID}/tilejson.json` | site bucket | `tiles[]` is the versioned template (§8) |
| `/styles/{catalog}/{collection path}/{style ID}.json` | site bucket | |
| `/thumbnails/index` | site bucket | the endpoint's **self-describing discovery document** (JSON, written by the sync job's thumbnails stage every run it executes): what the endpoint is, the URL template, how to fill it, an example, and what a 404 means -- so a client or agent pointed at this URL needs no other context. Suffixless on purpose: a `thumbnails/*.json` key would be hoisted to the `*.json` behaviour, whose viewer-request function has no `/thumbnails` route (and no byte headroom to gain one) -- the same behaviour-order reasoning that made `/raster/…/info` suffixless. **Under the prefix, never the bare key `thumbnails`**: S3 keys are flat, but the sync job writes a local tree first, where a file named `thumbnails` makes every `thumbnails/…` write fail with NotADirectory (the 2026-12-16 sync lost all 3,302 thumbnail keys to exactly that). `Content-Type: application/json` via `headers_for_key`'s exact-key rule (§9). The bare `/thumbnails` and trailing-slash `/thumbnails/` paths are S3-mapped 404s |
| `/thumbnails/{catalog}/{collection path}/thumbnail.png` | site bucket | the collection's publisher thumbnail, mirrored by the sync job's thumbnails stage (one GET per crawled collection that declares a PNG asset with role `thumbnail`; body must start with the PNG magic bytes). `{collection path}` is the same sticky slot the collection's styles publish under. Served by its **own CloudFront behaviour (`/thumbnails*`) with no viewer-request function** (§5): the shared function has no size headroom left, and these static keys need no rewriting -- an unpublished path is S3's 403, mapped to the 404 document |
| `/basemaps/`, `/basemaps/{name}/` | site bucket `…/index.html` | the basemaps landing page, always written, and one page per published, route-safe style name -- `{name}` matches `pages.BASEMAP_STYLE_NAME_RE` and is none of this table's four reserved `/basemaps/` segments below (`tiles`, `styles`, `fonts`, `sprites`), nor `openlayers` or `customize` (the next two rows' pages own those segments), nor a name ending `.json`; either of those last two gets no page and no link, plus a build warning, rather than a link that 404s against the reserved-segment rows below, or a local-tree write at `basemaps/{name}/index.html` that collides with the sibling file `basemaps/{set}.json` (same failure mode as the `/thumbnails/index` note above). Neither path has a CloudFront behaviour of its own -- `infra/lib/cdn-stack.ts` declares `*.json` first and no `/basemaps/*` behaviour, only `/basemaps/tiles/*` below -- so both fall to the **default** behaviour, which carries both the viewer-request function (this row) and the viewer-response CORS function (§5) |
| `/basemaps/openlayers/` | site bucket `basemaps/openlayers/index.html` | always written, like the landing page above: the same published styles rendered in **OpenLayers** via `ol-mapbox-style` (pinned CDN versions with SRI hashes, `pages.OL_VERSION`/`OLMS_VERSION`), so a reader can check for themselves that these styles are not MapLibre-only. Needs no edge change -- `openlayers` is not one of `routeBasemaps`'s reserved prefixes, so it falls to the same default behaviour as every `/basemaps/{name}/` page; it is reserved only against a *style* of that name, whose detail page would otherwise overwrite it. Keeps the strict `CSP_CONTENT` unwidened (the overlay styles are shown over a plain dark panel, not third-party imagery). Browser-level check: `tests/openlayers/` |
| `/basemaps/customize/` | site bucket `basemaps/customize/index.html` | always written, like the two pages above: a full-viewport **customizer** app -- one MapLibre map, a side panel with a style picker, a typeface picker over `pages.HOSTED_FONT_FAMILIES`, and eight guided colour groups. All client-side: it fetches the committed `/basemaps/styles/{name}.json` and the matching `/assets/tokenmap-{name}.json` (the row near the top of this table), rewrites the style in the browser -- colours transformed in OKLCH so each group's internal ladder survives, fonts rewritten through the token map's font tokens so per-script arms do not -- and offers the result as a download. Keeps the strict `CSP_CONTENT` unwidened: both fetches are same-origin, so `connect-src 'self'` already covers them. Needs no edge change for the page itself -- `customize` is not one of `routeBasemaps`'s reserved prefixes, so it falls to the same default behaviour as every `/basemaps/{name}/` page; it is reserved only against a *style* of that name, whose detail page would otherwise overwrite it. Also carries a ready-to-paste prompt for a coding agent, for the edits the page deliberately cannot make (zoom ramps, layer visibility, filters) |
| `/basemaps/tiles/{set}/{build}/{z}/{x}/{y}.mvt` and `.pbf` | gateway | immutable |
| `/basemaps/{set}.json` | site bucket | TileJSON pointing at the current build |
| `/basemaps/styles/{name}.json` | site bucket | |
| `/basemaps/fonts/{fontstack}/{range}.pbf` | site bucket | fontstack is aliased at the edge (section 5) |
| `/basemaps/sprites/{path}` | site bucket | `{path}` may have several segments (for example `v4/light@2x.png`) |
| `/lookup/{prefix}.json` | site bucket | `{prefix}` is exactly 2 lowercase hex characters (`[0-9a-f]{2}`); never a tile route, never `GATEWAY_KEY`-bearing |
| `/stats/`, `/stats/index.html` | site bucket `stats/index.html` | the usage-stats dashboard page (§13) |
| `/stats/{doc}.json` | site bucket | `{doc}` is exactly one of `summary`, `datasets`, `map`, `edges` (§13) |
| `/rendered/{catalog}/{collection path}/{style ID}/{z}/{x}/{y}.{ext}` and `…/{y}@2x.{ext}` | rasterizer | `{ext}` is exactly one of `png`, `webp`, `jpg` (never `jpeg`: one cache key per image). Parsed from the right: last three segments are `{z}/{x}/{y}[@2x].{ext}`, the one before is the style ID, everything between `/rendered/` and that is `{catalog}/{collection path}` — at least two segments. `0 ≤ z ≤ 22` (tighter than §2's 30: no style is rendered past 22), `0 ≤ x,y < 2^z` |
| `/rendered/basemaps/{name}/{z}/{x}/{y}[@2x].{ext}` | rasterizer | `basemaps` is a **reserved first segment** under `/rendered/`: a registry catalog whose ID is literally `basemaps` gets no `/rendered` route, no WMTS layer and no OGC document, and the sync run records a warning (its `/vector`, TileJSON, styles and pages are unaffected) |
| `/raster/{catalog}/{collection path}[/{asset or variable}]/{preset}[/{step}]/{z}/{x}/{y}.{ext}` | raster-data | `{ext}` is exactly one of `png`, `webp` (no `jpg`, no `jpeg`, no `@2x`: a raster coverage has no label-legibility reason for a 2× tile, and one cache key per image). Parsed from the right: last three segments are `{z}/{x}/{y}.{ext}`, the one before is the preset, and everything between `/raster/` and that is `{catalog}/{collection path}[/{asset or variable}]` — at least two segments. `0 ≤ z ≤ 22`, `0 ≤ x,y < 2^z`. Whether the last of those segments is an asset/variable or part of the collection path is decided **only** by exact lookup in `manifest/raster.json` (§17's two-lookup rule), never by counting segments. The optional `{step}` segment, when present, sits immediately before `{z}/{x}/{y}` (§17's step resolution) and is decided the same way — by exact lookup against the record's compact `"t"` time axis (§18) — never by counting segments either; a record with no time axis, or a step that is not one of its own `steps`, 404s (§17) |
| `/raster/{…}/{preset}/tilejson.json` | site bucket | static, generated by the sync job (§8); the key is `raster/{catalog}/{collection path}[/{asset or variable}]/{preset}/tilejson.json` |
| `/raster/{catalog}/{collection path}[/{asset or variable}]/info` | raster-data | **suffixless** (fix round 1, C1): the ordinary `*.json` cache behaviour below is evaluated before `/raster/*` and matches any path ending in `.json` regardless of prefix or depth, so a `/raster/…/info.json` path would be intercepted and sent to the site bucket, which holds no such object — the document is renamed to drop the suffix rather than reordering CloudFront behaviours (cheaper, and the `*.json` → site-bucket rule is load-bearing since Phase 1). Dataset-level, not preset-level: no `{preset}` segment. `Content-Type: application/json`. The one dynamic non-tile route; `statistics`, `crop`, `preview`, `part`, `point`, `feature` and `bbox` are **404 at the edge** and not registered on the factory (§17) |
| `/wmts/{catalog}/1.0.0/WMTSCapabilities.xml` | site bucket | |
| `/wmts/{catalog}/{first collection segment}/1.0.0/WMTSCapabilities.xml` | site bucket | only for a catalog over `MAX_WMTS_LAYERS_PER_DOCUMENT` (500) layers (§15) |
| `/wmts/basemaps/1.0.0/WMTSCapabilities.xml` | site bucket | |
| `/ogc/`, `/ogc/tileMatrixSets`, `/ogc/tileMatrixSets/WebMercatorQuad`, `/ogc/{catalog}/`, `/ogc/{catalog}/conformance`, `/ogc/{catalog}/api`, `/ogc/{catalog}/collections`, `/ogc/{catalog}/collections/{collectionId}`, `/ogc/{catalog}/collections/{collectionId}/tiles`, `/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad` | site bucket | every one maps to the site-bucket key `{path without leading slash, without trailing slash}/index.json`; a trailing slash is accepted and means the same document (§16) |
| anything else | 404 generated at the edge | includes `/manifest/*` |

Site-bucket keys equal the URL path without the leading slash
(`vector/{id}/tilejson.json`, `catalogs/{catalog}/index.html`, …).

`basemaps` is **not** a reserved first segment under `/raster/` (there are no
raster basemaps): a catalog literally named `basemaps` is served on `/raster`
normally. Raster **PMTiles** archives stay on `/vector/{id}/{z}/{x}/{y}.png`
(the existing row above) and never appear under `/raster` — `/raster` is for
COG and Zarr only, so a PNG found on one route is never the same thing as a
PNG found on the other.

Tile routes are parsed **from the right**: the last three segments are
`{z}/{x}/{y}.{ext}`; everything between the route prefix and those three is the
lookup key. Valid coordinates: `0 ≤ z ≤ 30`, `0 ≤ x,y < 2^z`, decimal digits
only, no leading zeros except `0` itself.

**Versioned-route disambiguation (issue #18).** A tileset ID can itself
contain `/`, so the version segment is recognized by position AND shape, not
by a delimiter: it is the segment immediately before `{z}/{x}/{y}.{ext}`
*and* it matches the version-token shape confirmed from the sync pipeline
(`pmtiles.version_token`, §3): exactly 12 lowercase hex characters
(`^[0-9a-f]{12}$`), with at least one tileset-ID segment remaining before it
(a bare version-shaped segment with nothing ahead of it is just an ordinary
one-segment tileset ID, never a version). This shape is syntactically
possible for an ordinary ID segment too (the ID grammar in §1 allows a
12-character lowercase-hex-looking collection-path or archive-stem segment),
so the **gateway**, which alone decides correctness, never trusts the shape
match on its own: it looks up the candidate id (the key with that segment
stripped) in its manifest first, and only commits to the versioned
interpretation if that candidate actually names a live tileset. If it does
not, the gateway falls back to the full, unstripped path as an ordinary
unversioned key -- exactly as if the version-shaped segment had never been
there -- so a live tileset whose own final ID segment happens to look like a
version token is never misrouted into an incorrect 404; it would take a
tileset that coincidentally has *both* a shorter sibling ID (the stripped
prefix) and a version-shaped final segment on this ID to be shadowed. §1's ID
assignment rule now makes this STRUCTURALLY impossible rather than merely "no
naming produces this today" (PR #19 review finding 2): a tileset ID's final
segment can never match the version-token shape at all (the same mechanism,
and the same `-t` suffix, that already keeps one from ending in three
all-digit segments), and a sync-time hard check fails the build outright if
one somehow still reaches the manifest being published. The **edge** cannot
perform that manifest lookup (it has none), so it
uses the shape-and-position rule alone, purely to derive the KeyValueStore
routing key (§11) for region selection -- never to decide whether to forward
the request, and never to alter the URI, which it always forwards to the
gateway byte-for-byte unchanged. The edge does **not** know whether `v` is
current: a request with a stale or wrong `v` is still forwarded to the
gateway, which is the only place that decides -- and, since PR #19 review
ruling A, serves it under the mutable policy rather than 404ing (§4).

CloudFront cache behaviors, in order: `*.json` → site bucket;
`/thumbnails*` → site bucket (no viewer-request function -- §5; no slash before the star, so the bare `/thumbnails` path gets the same S3-mapped 404 as any unpublished key);
`/vector/*` → gateway; `/basemaps/tiles/*` → gateway; `/rendered/*` →
rasterizer; **`/raster/*` → raster-data**; default → site bucket. The cache key is
the path only: no query strings, headers or cookies anywhere, except the
normalised `Accept-Encoding` the CachingOptimized policy adds (needed for
compression). `/raster/…/tilejson.json` is caught by the earlier `*.json`
behaviour and therefore served from the site bucket, which is deliberate and
is why that TileJSON is static.

The distribution also declares one `/__origin/{region}/*` behaviour per
non-home `gatewayRegions` entry, appended after the six behaviours above.
These exist only so CloudFront declares the per-region gateway origin at all
(`cf.selectRequestOriginById()`, §11, requires the target origin to already be
declared on the distribution, and CloudFront only declares an origin a
behaviour actually references) -- the edge allowlist has no `/__origin/`
route, so the viewer-request function answers 404 for these paths exactly
like anything else outside the table, before CloudFront ever routes to them.

## 3. Gateway manifest (`manifest/gateway.json` in the site bucket)

Loaded by the gateway at cold start and refreshed in the background at most
every 60 s with a conditional GET. Never on the request path. Missed refresh
ticks are skipped, never replayed (a Lambda thawed after an idle hour performs
one refresh, not sixty).

```json
{
  "schema": 1,
  "generated": "2026-11-25T04:31:07Z",
  "vector": {
    "<tileset ID>": {
      "u": "https://… archive URL the gateway reads",
      "v": "9c1b4f0a72de",
      "t": "mvt",
      "z": [0, 12]
    }
  },
  "basemaps": {
    "<set>/<build>": { "u": "https://…", "v": "…", "t": "mvt", "z": [0, 15] }
  }
}
```

- `u`: HTTPS URL supporting range requests. For an archive published behind
  Source Cooperative's proxy (`https://data.source.coop/{account}/{product}/...`),
  the sync job tries, in order: (1) the direct-to-storage URL read from Source
  Cooperative's own public API (`sourcecoop.SourceCoopLookup`) for the
  product's primary mirror, when that mirror is a plain S3 connection in a
  real AWS region **and its bucket is one of Source Cooperative's own
  managed buckets** (`{region}.opendata.source.coop` exactly -- see below);
  (2) the legacy guess that the product is mirrored in
  `us-west-2.opendata.source.coop` (`https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/{account}/{product}/...`,
  kept as a permanent fallback). The first of these that serves the identical
  archive (same `v`) wins; otherwise `u` is the publisher's (proxy) URL
  unchanged. Any other archive's `u` is simply the publisher's URL.
  Serving the identical version token only proves a candidate's bytes are
  *shaped* like the right archive, never that Source Cooperative (or
  anyone else) actually controls where those bytes live -- any Source
  Cooperative account holder can register a data connection to a bucket
  they themselves control. So an API-derived candidate is only ever
  trusted when its bucket matches Source Cooperative's own fixed
  `{region}.opendata.source.coop` naming convention; a well-formed S3
  connection pointing anywhere else gets no candidate at all. An operator
  can disable the API lookup entirely with the `PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP`
  environment variable (`1`/`true`), which restores exactly the
  legacy-guess-only behaviour, including not force-probing an archive
  still on the proxy ahead of the 7-day rule.
- `v`: version token = first 12 lowercase hex characters of SHA-256 over bytes 0–126 of
  the PMTiles archive (its fixed header).
- `t`: tile type from the header: 1 → `mvt`, 2 → `png`, 3 → `jpg`, 4 → `webp`,
  5 → `avif`. An archive with any other type fails its probe and is never
  written here. In `full.json`, `kind` is `vector` for `mvt` and `raster` otherwise.
- `z`: `[minzoom, maxzoom]` from the header.
- Unknown top-level or entry keys must be ignored by readers (forward compatible).
  A reader that sees `schema` greater than it supports keeps its previous
  manifest and logs an error.

Location is configured by `MANIFEST_BUCKET` + `MANIFEST_KEY` (S3 API, used in
Lambda) or `MANIFEST_PATH` (local file, used in development and tests).
`MANIFEST_REGION` names the AWS region `MANIFEST_BUCKET` itself lives in and
defaults to `AWS_REGION`; a gateway running outside the bucket's region must
set it explicitly, or every manifest read fails. `PORTOLAN_GATEWAY_REGION`
is a separate setting (multi-region gateway plan, D1): the AWS region THIS
gateway instance itself runs in, used only for `X-Portolan-Gateway-Region`
(§4) -- it defaults to `AWS_REGION` too, but the two can differ (e.g. a
regional gateway that reads the home region's manifest cross-region sets
`MANIFEST_REGION` to the home region while `PORTOLAN_GATEWAY_REGION`, or
its own `AWS_REGION`, names the region it is actually running in).

## 4. Gateway HTTP behaviour

Methods: `GET`, `HEAD`, `OPTIONS`. Anything else → 405.

| Case | Status | Body | `Cache-Control` |
|---|---|---|---|
| tile present | 200 | tile bytes, **decompressed** (no `Content-Encoding`) | mutable or immutable policy below |
| tile absent but coordinates valid | 204 | empty | same policy |
| `If-None-Match` matches | 304 | empty | same policy |
| key not in manifest, bad coordinates, or extension not matching the archive's tile type | 404 | short JSON | `public, max-age=300` |
| archive unreadable / upstream error / upstream work exceeding 8 s in total | 502 | short JSON | `no-store` |
| tile larger than the size limits below | 502 | short JSON | `no-store` |
| archive changed underneath (header hash ≠ manifest `v`, or header tile type ≠ manifest `t`) | 503 | short JSON | `no-store`, after dropping the cached directory |
| no manifest has ever been loaded, for any well-formed tile route | 503 | short JSON | `no-store` |

CloudFront may serve a gateway 5xx from its error cache for up to 5 s (its
error-caching minimum TTL), whatever the response's own Cache-Control says.
With Origin Shield enabled, an error response is cached at the shield for
those 5 s too, so it can be served to several edge locations rather than
re-fetched by each.

- Mutable policy (`/vector/*`'s unversioned route, AND its versioned route
  whenever the path's `v` does not exactly equal the manifest's -- PR #19
  review ruling A, replacing issue #18's original "404 with a short TTL"):
  `public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800`.
  A mismatched or unknown `v` on the versioned route is served exactly like
  this -- the tileset's CURRENT tile, never a 404 -- so a pasted URL keeps
  working across a resync (it degrades from immutable to mutable caching
  rather than breaking), and the unavoidable timing windows between a
  resync and an edge invalidation landing never surface as an error either.
  Unknown-tileset fallback (§2's disambiguation rule) is unchanged by this:
  it is still an ordinary unknown-key 404 above.
- Immutable policy (`/basemaps/tiles/*`, and `/vector/*`'s versioned route
  ONLY when its `v` exactly matches -- issue #18, narrowed by ruling A
  above): `public, max-age=31536000, immutable`.
  Applies to a matching 200 and the matching empty-tile 204 alike.
- Extension ↔ tile type: `mvt` accepts `.mvt` and `.pbf`; `png` → `.png`;
  `jpg` → `.jpg` and `.jpeg`; `webp` → `.webp`; `avif` → `.avif`.
- `Content-Type`: `application/vnd.mapbox-vector-tile`, `image/png`,
  `image/jpeg`, `image/webp`, `image/avif`. `Content-Length` is set on every
  response that has a body and omitted on 204 and 304.
- The extension is checked against the manifest's `t` before any upstream read
  (cheap 404), and the archive header's tile type must equal `t` once read.
- Size limits (the function URL caps a response at 6 MB after base64): any
  single upstream read is refused above 8 MiB, and a decompressed tile above
  4 MiB is refused; decompression stops at the limit rather than after it.
- Upstream timeouts: connect 3 s, 4 s per read, 8 s for all upstream work of one request.
- `ETag`: strong, quoted, first 128 bits of SHA-256 of the response body, hex.
- Every response carries `Access-Control-Allow-Origin: *`,
  `Access-Control-Expose-Headers: ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region`,
  `Timing-Allow-Origin: *`, `X-Content-Type-Options: nosniff`,
  `X-Portolan-Build: {manifest generated}` and
  `X-Portolan-Gateway-Region: {the region the gateway runs in, read from
  PORTOLAN_GATEWAY_REGION, falling back to AWS_REGION -- §3}`. CloudFront
  caches this header with the response under one
  cache key shared by all regions, so on a cache hit it names the region
  that produced the cached copy, not necessarily a region that handled this
  request; it identifies the serving region only on a cache miss. A tile
  response (success or a
  gateway-generated error with timings to report) also carries
  `Server-Timing` with `hdr`, `leaf`, `tile` (when a tile-data read
  happened), `dec` (when decompression happened), `total`, and `retry`
  (only when a cache-served initial read was discarded as unvalidated and
  the response was decided by one uncached retry instead — see below)
  entries, fixed tokens and numbers only (never a URL, host name, tileset
  ID or error text): it describes the origin fetch that produced the
  response, and CloudFront returns it only on a response it served from the
  origin -- a cache hit carries no `Server-Timing` at all (measured
  2026-12-02; corrected from an earlier, wrong claim that a cache hit still
  showed the original miss's timings).
- `OPTIONS` → 204 with `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: Range, If-None-Match, If-Modified-Since`,
  `Access-Control-Max-Age: 86400`.
- Two in-process caches, both keyed by `(u, v)`, an entry whose `v` no
  longer matches the manifest never used from either: the directory cache
  (leaf directories only, bounded by bytes, default 64 MB) and the initial-
  read cache (the header + root directory bytes `AsyncPmTilesReader`'s
  constructor reads, plus the upstream validator captured with them;
  bounded by entry count — moka's TinyLFU admission/eviction, not a strict
  LRU — default 512, clamped to at most 65,536, `HEADER_CACHE_ENTRIES=0`
  disables it). An initial read is stored only once an attempt completes
  without error with its header-hash and tile-type checks passing, the
  initial read itself carried a validator, at least one later upstream
  read happened, and EVERY later read in that attempt also carried a
  validator — an attempt with no later read at all does not store either
  way. A response is built from a cache-served initial read only if it
  completed without error and was validated the same way: a later upstream
  read in the same request both carried a validator and the crate found it
  equal to the stored one. Otherwise — any error at all (a detected
  mid-request archive change, an upstream status, a read limit,
  decompression, a tile-type mismatch) just as much as a successful but
  unvalidated read — that attempt is discarded and the gateway retries
  once with the initial-read cache bypassed, and only the retry's outcome
  is the response. An error on the cache-served attempt drops both caches'
  entries for that archive and gets the retry a fresh directory-cache
  handle, never the one taken before the discarded attempt. A successful
  but unvalidated attempt is one of two cases: a later read happened but
  without a validator, in which case only the initial-read cache entry is
  dropped (the directory cache and its handle are left alone) and the
  archive is not re-cached until a later attempt's every later read carries
  a validator; or no later read happened at all, in which case neither
  cache is touched, since the retry's own fresh initial read re-validates
  the header for real.

## 5. Edge functions (CloudFront Functions, viewer request and viewer response)

- Line 1 of `edge/viewer-request.js` is exactly `import cf from 'cloudfront';`
  (CloudFront requires the import on the function's first line); the
  handler is `async function handler(event)`.
- Method not in `GET`, `HEAD`, `OPTIONS` → 405.
- URI longer than 1,024 characters, containing `//`, `..`, a backslash or a
  control character → 404.
- Percent-encoding is rejected (404) everywhere except in the `{fontstack}`
  segment of the fonts route and `%2F`/`%2f` inside the `{collectionId}`
  segment of an `/ogc/` path, which is decoded to `/` before the segment
  character check and before the key is built. No other percent sequence is
  accepted on an `/ogc/` path.
- An `/ogc/` path's `{collectionId}` may therefore contain `/`; the path is
  parsed **from the left** against §16's fixed grammar, and `/tiles` is
  recognised at its **last** occurrence. A tileset whose collection path
  contains a segment equal to `tiles` or `tileMatrixSets` is left out of the
  OGC documents entirely (§16), so the ambiguous form is never advertised.
- Every segment must match `[A-Za-z0-9._~:@-]+` (after decoding, for fontstack:
  letters, digits, space, comma, `.`, `_`, `-`).
- The route table of section 2 is the allowlist. No match → 404 response from
  the edge with `cache-control: public, max-age=300` and a short JSON body.
- A path ending in `/` that matches a page route is rewritten to
  `…/index.html`, except an `/ogc/` path, whose own trailing-slash rule is
  given in §2: it resolves to `…/index.json` per §16, trailing slash accepted
  and equivalent to the same path without one.
- The viewer's query string is always removed.
- Fonts: `{range}` must be `{start}-{end}` with `start` a multiple of 256,
  `end = start + 255`, `end ≤ 65535`. The fontstack is split on `,`; the first
  face decides, in two parts. Family: if the face (lowercased) starts with a
  hosted family name from `edge/viewer-request.js`'s `FONT_FAMILIES` list,
  that family; else `Noto Sans`. Cut: contains `italic` or `oblique`
  (case-insensitive) → `Italic`; else contains `bold`, `medium`, `semibold`,
  `black` or `heavy` → `Medium`; else `Regular`. The result is
  `{family} {cut}` — every hosted family is published as exactly those three
  directories, with `Medium` holding the family's emphasis cut whatever its
  true weight — and an unrecognised family always lands on a Noto directory,
  so no well-formed glyph request 404s. The URI is rewritten to
  `/basemaps/fonts/{face, percent-encoded}/{range}.pbf`.
- Source file `edge/viewer-request.js` must stay under 10,240 bytes; the
  generated code (§11's region set injected into the committed source)
  must also stay under 10,240 bytes, checked at the maximum region count.
- `/rendered/*` is validated and forwarded **unchanged**; the edge builds no
  style URL and performs no rewrite on it (see the deviation note in §14 on
  why the shim, not the edge, constructs the style URL). The query string is
  discarded here exactly as everywhere else.
- `/wmts/*` accepts only the exact shapes in §2 and is forwarded unchanged.
- For `/vector/*` and `/basemaps/tiles/*` only, and only when routing is
  enabled, the function looks the gateway-manifest key up in the
  KeyValueStore (§11) and calls `cf.selectRequestOriginById("gateway-" +
  region)` when the stored value names a non-home region the distribution
  has an origin for. A missing key, a lookup error, an unknown or
  non-string value, or any exception means the default (home-region)
  origin is used instead; the routing code never turns a request into an
  error. Every other route does no store lookup at all. The set of valid
  regions is generated at synth time from `gatewayRegions` and never
  hand-edited.

### No viewer-request function for `/thumbnails*`

`/thumbnails*` is the one behaviour with **no viewer-request function at
all**: the shared function sits at its size floor (the generated-code
test's headroom gate -- the same wall that pushed `/raster` onto a second
function), and these are static site-bucket PNGs that need no URI
rewriting, no region routing and no synthetic 404 (an unpublished path is
S3's 403, which `errorResponses` maps to the 404 document; path traversal
is normalized away by CloudFront before the origin request, and
`manifest/*` is denied to CloudFront by the bucket policy regardless). The
viewer-response function and the SimpleCORS response-headers policy do
attach, so responses carry the same CORS headers as every other
site-bucket document.

### A second viewer-request function for `/raster/*` (phase 3)

Every rule above describes `edge/viewer-request.js`, attached to every
cache behaviour except `/raster/*` and `/thumbnails*` (which has none --
see above). Phase 3 retires this section's implicit
"one function pair" assumption: `/raster/*` is attached to its **own**,
independent CloudFront viewer-request function (own source file, own
10,240-byte budget, checked by its own generated-code size test), because
Task 1's measurement found no `/raster` branch small enough to fit inside
`edge/viewer-request.js`'s own 896-byte headroom gate (30 B of slack
measured at six worst-case regions; the leanest candidate tried came within
78 B and still missed it). `/raster/*` gets no viewer-response function —
raster-data sets its own CORS headers on every response (§17) — so this
stays a function **pair short of two**: one new viewer-request function,
zero new viewer-response functions, no extra invocation and no extra
CloudFront Function cost (one function still runs per request either way).

- This is a second, independent function, so nothing above is inherited by
  shared code; it reimplements exactly this closed list of the baseline
  checks the main function enforces, and no others: method not in `GET`,
  `HEAD`, `OPTIONS` → 405; URI longer than 1,024 characters, containing
  `//`, `..`, a backslash or a control character → 404; every segment must
  match `[A-Za-z0-9._~:@-]+` (fix round 1, I2 — the `/raster` grammar is the
  same character class as the main function's, not a looser or stricter
  one).
- `/raster/*` is validated and forwarded **unchanged**: the edge builds no
  dataset URL, performs no rewrite, and does no KeyValueStore lookup
  (`GATEWAY_KEY` stays `null`). The query string is discarded here exactly
  as everywhere else.
- The edge accepts only `.png`, `.webp` and the literal final segments
  `tilejson.json` and `info` under `/raster/` (fix round 1, C1: `info`, not
  `info.json` — see §2 and §17). Percent-encoding stays rejected (404) on
  `/raster` paths, with no exception.
- The edge does **not** know which presets or datasets exist: it is a
  grammar check only, and an unknown dataset is raster-data's 404 (§17).
  The manifest is thousands of entries and the edge has 30 bytes of room.

### Viewer response: CORS on static documents (`edge/viewer-response.js`, issue #13)

Every static document the edge serves (`/index.json`, `/lookup.json`,
`/vector/{id}/tilejson.json`, `/basemaps/{set}.json`, `/styles/...json`,
catalog documents, the HTML pages) carries `Access-Control-Allow-Origin: *`
and `Access-Control-Expose-Headers: ETag, Content-Length, Content-Type,
X-Portolan-Build` on **every** response, regardless of whether the request
carried an `Origin` header.

This is enforced by a second CloudFront Function, `edge/viewer-response.js`,
associated as `viewer-response` on exactly the two site behaviours (default
and `*.json` -- never on `/vector/*`, `/basemaps/tiles/*` or `/__origin/*`,
where the gateway already sets these headers on every response, §4). It sets
both headers unconditionally and overwrites whatever is already there,
leaving every other header (status, `Cache-Control`, `ETag`,
`Content-Encoding`, `Vary`, body) untouched.

Why this is needed in addition to the managed `CORS_ALLOW_ALL_ORIGINS`
(SimpleCORS) response-headers policy still attached to those behaviours:
CloudFront only has that policy add `Access-Control-Allow-Origin` when the
*request* itself carries an `Origin` header, and the site bucket has no CORS
rule, so the response carries no `Vary: Origin` either. A response fetched
without `Origin` (a navigation, a same-origin read, a `<link>`/no-cors
fetch) is therefore stored by the browser's HTTP cache *without* the header,
and can then be reused to satisfy a later cross-origin `fetch()`, which
fails with "No 'Access-Control-Allow-Origin' header". CloudFront also
rejects `Access-Control-Allow-Origin` as a custom response-headers-policy
header ("is a CORS header and cannot be set as custom header"), so the
policy alone cannot make the header unconditional -- hence the function.

A response the viewer-request function generates itself (its 404 and 405
responses, above) never reaches `viewer-response` -- a CloudFront
viewer-response function does not run for a response a viewer-request
function generated -- so `notFoundResponse()` and
`methodNotAllowedResponse()` set `access-control-allow-origin: *` directly.

## 6. Full manifest (`manifest/full.json`)

Authority for generated documents; never read by a Lambda.

```json
{
  "schema": 1,
  "generated": "…",
  "registry_generated": "…",
  "catalogs": {
    "<catalog>": { "title": "…", "source": "registry|extra", "catalog_url": "…",
                   "stac_valid": true, "tileset_count": 0, "warnings": [] }
  },
  "tilesets": {
    "<tileset ID>": {
      "catalog": "…", "collection_id": "original STAC id",
      "collection_href": "…", "title": "…", "description": "…",
      "kind": "vector|raster",
      "href": "publisher's absolute archive URL",
      "read_url": "URL written to gateway.json as u",
      "version": "12 hex", "size": 0, "etag": "…", "last_modified": "…",
      "header": { "tile_type": "mvt", "tile_compression": "gzip", "minzoom": 0,
                  "maxzoom": 12, "bounds": [w, s, e, n], "center": [lon, lat, zoom] },
      "vector_layers": [ { "id": "…", "fields": {}, "minzoom": 0, "maxzoom": 12 } ],
      "default_layers": ["…"],
      "attribution": "…", "license": "…",
      "status": "ok|degraded|unavailable|retired",
      "first_seen": "…", "last_ok": "…", "last_probed": "…",
      "fail_count": 0, "fail_reason": null, "retired_since": null,
      "styles": ["<style ID>"]
    }
  },
  "styles": {
    "<catalog>/<collection path>/<style ID>": {
      "collection_id": "original STAC id",
      "tileset_ids": ["…"], "source_href": "…", "title": "…", "is_default": true,
      "result": "ok|ok_with_notes|rejected", "notes": []
    }
  },
  "retired_ids": { "<tileset ID>": { "catalog": "…", "collection_id": "…",
                                     "href": "…", "removed": "…" } },
  "basemaps": { "<set>": { "build": "…", "read_url": "…", "version": "…", "header": {},
                           "vector_layers": [], "attribution": "…", "license": "…",
                           "styles": ["…"],
                           "previous_build": "…", "previous_read_url": "…",
                           "previous_version": "…", "previous_header": {},
                           "previous_since": "…", "previous_vector_layers": [] } },
  "rasters": {
    "<raster ID>": {
      "catalog": "…", "collection_id": "original STAC id", "collection_href": "…",
      "title": "…", "description": "…",
      "kind": "cog|zarr|cog-mosaic",
      "asset_key": "data", "variable": null,
      "href": "publisher's absolute URL", "read_url": "URL raster.json carries",
      "items_url": "cog-mosaic only: the collection's item-mirror URL",
      "size": 0, "etag": "…", "last_modified": "…",
      "crs": "EPSG:3857", "bounds": [w, s, e, n],
      "minzoom": 7, "maxzoom": 18,
      "steps": ["2025.Q3", "2025.Q4"],
      "default_step": "2025.Q4",
      "step_urls": {"2025.Q4": "that step's own read URL (series only)"},
      "mosaic_minzoom": "cog-mosaic only: the item index's own minzoom",
      "overview_href": "cog-mosaic only: the collection's overview COG, or null",
      "overview_preset": "cog-mosaic only: that COG's own preset, or null",
      "band_count": 4, "dtype": "uint8", "nodata": null,
      "overview_count": 11,
      "levels": [{"path": "0", "factor": 1, "zoom": 18}],
      "presets": { "<preset id>": { "title": "…", "source": "renders|classes|classes_sidecar|rgb|statistics|override",
                                    "bidx": [1,2,3], "rescale": [[0,255]],
                                    "colormap": {}, "colormap_name": null,
                                    "nodata": null, "resampling": "nearest",
                                    "sel": {"time": "2024-01-01", "band": "field"},
                                    "color_formula": null } },
      "attribution": "…", "license": "…",
      "status": "ok|degraded|unavailable|retired",
      "first_seen": "…", "last_ok": "…", "last_probed": "…",
      "fail_count": 0, "fail_reason": null,
      "warnings": []
    }
  },
  "raster_warnings": [],
  "partial": false,
  "skipped": [], "skipped_count": 0,
  "incomplete_compat_catalogs": { "wmts": [], "ogc": [] },
  "warnings": [],
  "gateway_routing": {
    "schema": 1,
    "measured": "…",
    "regions": ["us-west-2", "eu-central-1"],
    "groups": {
      "<storage group key>": {
        "region": "eu-central-1",
        "pending_region": null,
        "pending_runs": 0,
        "medians_ms": { "us-west-2": 398.0, "eu-central-1": 41.0 },
        "samples": 2,
        "tilesets": 7,
        "reason": "new group"
      }
    }
  }
}
```

`rasters` is keyed by **raster ID** (`{catalog}/{collection path}[/{asset or
variable}]`) and is **not** counted by §7's circuit breaker, which counts
*tilesets* only: a raster record changing status or disappearing can never
trip or weaken that breaker. A raster record with no preset is written with
`"presets": {}` and is excluded from `/raster`, WMTS, OGC and TileJSON — it
still appears on the catalog page under "rasters we could not render",
naming the missing field (`docs/plan.md` component 5). `raster_warnings` is
the raster-discovery run's own warning list, parallel to the top-level
`warnings` tilesets and styles already share.

**`bounds` is WGS84 degrees, whatever `crs` says (issue #112).** The two
fields answer different questions and are never in the same units:
`crs` is the dataset's own projection, which the engine writes back onto
every Zarr group it opens (`app._zarr_opener`), while `bounds` is
`[w, s, e, n]` in degrees — because every consumer of it wants degrees
(TileJSON 3.0's `bounds`/`center`, the catalog index entry, WMTS's
`TileMatrixSetLimits`, OGC API's `bbox`). A Zarr store states its own
bbox in its own units (the Italy store declares `EPSG:3857` and a
`spatial:bbox` in metres), so `probe.wgs84_bounds` converts at the
probe, the one place the declared bbox and the declared CRS are both in
hand: a geographic CRS passes through, Web Mercator is inverted
closed-form (no projection library in this package), and any other CRS
yields `null` — no bounds rather than wrong bounds, exactly what every
`kind: "cog"` record already carries and what `DEFAULT_RASTER_BOUNDS`
already covers downstream. Before this rule, AGEA's metres reached
TileJSON unconverted and every client that frames a layer from `bounds`
framed empty ocean.

**Either spelling of the CRS, and `crs` is always an openable string.** A
store may declare its projection as `proj:code` (`"EPSG:3857"`) or as an
Esri `spatial_reference` object (`{"wkid": 102100, "latestWkid": 3857}`);
both state the same thing, and both feed the rule above. `latestWkid`
wins over `wkid` when they disagree, because that is where Esri puts the
modern EPSG code. The recorded `crs` is always a string a CRS parser can
open — an Esri object becomes `EPSG:<code>`, never the `str()` of a
dict, which rasterio refuses as invalid JSON and which would therefore
502 every tile of a store whose `bounds` had converted perfectly well.
Esri's own Web Mercator aliases (`102100`, `900913`) resolve to
`EPSG:3857`, the code they alias, since neither names anything in the
EPSG database.

`items_url` (issue #41) is present on a `kind: "cog-mosaic"` record, and
on the **one** `kind: "cog"` record that carries a `step_urls` time axis
(a time series — see below, and the exception stated there), and only once
its `mosaic.json` was actually built: the collection's own
item-mirror URL (`mosaics.items_asset_href`'s own role-first, key-fallback
resolution, joined against the collection's href — the same URL
`mosaic.json` was scanned from), whether that mosaic was auto-detected or
opted in through `overrides.yaml` (§18). It is
absent from every `cog`/`zarr` record, which carry their own `href`
instead, and it is a **discovery** field, never a read path: it is the
record's `lookup.json` `by_raster_href` key and its TileJSON's
`portolan:source` (§8), and it never reaches `manifest/raster.json`, whose
reader resolves a mosaic through `read_url` alone (§18). A `--catalog` run
carries it forward with the rest of the record.

`steps`, `default_step` and `step_urls` are a record's **time axis**
(`docs/superpowers/specs/2026-12-30-temporal-raster-support-design.md`).
Unlike `items_url` and the three mosaic zoom fields below, these three are
present on **every** raster record and are `null` when it has no time
axis — which is every record this service published before steps existed.
A time axis is kind-agnostic (a pure time series is a `kind: "cog"`
record, one COG per step), so a reader asks the same question of every
record rather than branching on `kind` first.

- `steps`: the step labels this record serves, **oldest first**, at most
  `rasters.MAX_STEPS_PER_RASTER` of them (the newest are kept). Each label
  is a legal path segment (§1's grammar) and is the publisher's own
  partition value where one exists, else a `YYYY-MM` month. A label is
  never also one of the record's own preset ids: that would make
  `/raster/{id}/{segment}/…` ambiguous, so such a record is published with
  its whole axis refused (`null`) and a warning naming both sides.
- `default_step`: the last of `steps` — what a request carrying no step
  segment serves.
- `step_urls`: `{label: that step's own read URL}`, on a time **series**
  only, whose per-step URLs are the publisher's own COG hrefs and so can
  be derived from nothing. `null` on a stepped mosaic, whose per-step
  document key *is* derivable: `raster/{raster ID}/{step}/mosaic.json`
  (`mosaics.step_document_key`) — `root_document_key` computed as though
  `{raster ID}/{step}` were itself a plain record's whole id, with that
  step's shards derived from it exactly as a plain mosaic's are from its
  root. This is **not** "the
  record's actual root document key with a segment appended": a stepped
  mosaic publishes no document at its own bare root key at all (below),
  so there is no root key to deepen.

A record with a time axis names its DEFAULT step in `read_url` — a series
the publisher's newest COG, a stepped mosaic that step's own root document
— so a no-step request renders the newest step through the existing path
with no special case, and a step swap only ever replaces that one URL. A
stepped mosaic therefore publishes no document at its bare root key.

**The one exception to "`items_url` is `cog-mosaic` only".** A time series
is a `kind: "cog"` record (one publisher COG per step, no item index at
all) that was nevertheless *discovered* through a collection's item
mirror, and it keeps that mirror in `items_url`. So a series is the single
record kind identified by **two** hrefs, and `by_raster_href` keys it
under both: its `href` (the default step's COG, exactly like any other
`cog` record) and its `items_url` (the mirror, exactly like a mosaic) —
a client holding either resolves the same record. Every *other*
"`cog-mosaic` only" field is **absent** from a series, exactly as it is
from any other `cog` record — `mosaic_minzoom`, `overview_href` and
`overview_preset` included: there is no item index for a floor to belong
to, and `_attach_mosaic_overviews` never visits a non-mosaic record, so no
overview fallback exists for one either.

`mosaic_minzoom`, `overview_href` and `overview_preset` (issue #40, #36
G3) are the zoom-range fields of a `kind: "cog-mosaic"` record: the item
index's own minzoom (which is where the engine switches from the overview
COG to the item mosaic), the collection's `overview`-role COG, and the
preset to render that COG with when the record's own presets cannot apply
to it. Like `items_url` and `mosaic`, they are **absent** from every
`cog`/`zarr` record rather than written `null` there — a reader asks
`kind` first, exactly as it already must for those two. On a mosaic they
are always present once its `mosaic.json` was built: `mosaic_minzoom`
equals `minzoom` and the other two are `null` when the collection carries
no usable overview. §18 ("A mosaic's zoom range") states the gates, the
preset rule and what `minzoom` then means.

`gateway_routing` (spec D4) is not required, so a manifest written before this
field existed still validates. `regions` is the full configured `gatewayRegions`
list, home region first. A "storage group" is `scheme://host`, plus `/` + the
first path segment for a multi-tenant host (`storage.googleapis.com`,
`*.blob.core.windows.net`, `*.r2.cloudflarestorage.com`, path-style S3); all
tilesets and basemap builds sharing a group's archives share its region. A
group changes region only when another region's median is better by at least
25% and at least 20 ms on two consecutive runs; a new group with no history
goes to the best region immediately when that margin is met, otherwise it
stays in the home region; a group whose measurement fails, whose CURRENT
region did not report, or whose current region or pending region has been
removed from `gatewayRegions` since the last run, keeps its existing
assignment (a removed pending region is simply cleared; a removed current
region is treated as no history at all, so the new-group rule decides it
fresh). A measurement that is not a finite, non-negative number (`NaN`,
infinite, negative, or any non-numeric value) counts as that region not
having reported. A per-URL reading from the region probe (§10) only counts
as usable when its `status` is exactly `206` (the range was honoured);
any other status -- including a plain `200`, a redirect, or an error entry
-- is dropped, never treated as a zero-millisecond read, since a host
answering 403/404/416 quickly would otherwise look like the fastest region.
Beyond that, a region counts as having reported *for a given group* only
when it produced a usable reading for at least half (rounded up) of that
group's sampled URLs this run -- a region whose reads mostly fail can never
win a group on one lucky fast read. `medians_ms` holds milliseconds, one
entry per region that cleared both bars AND is still in `regions` this run;
`samples` is how many archive URLs were sampled (sent to every region) for
the group this run -- not how many of them answered usably, and not how
many regions reported; `tilesets` is how many gateway-manifest keys (tileset
IDs and `<set>/<build>` basemap keys together) share the group. `reason` is a
short operator-facing sentence naming which branch of the rule decided this
run's assignment.

The `previous_*` members of a basemap entry are present only while the set's
previous build is still served (it stays in `gateway.json` next to the current
one, so a TileJSON cached for up to an hour still resolves).

`partial` is `true` when the run was limited or incomplete on purpose
(`--catalog`, `--skip-styles`, `--skip-basemaps`, `--skip-pages`). A limited
run carries forward, from the previous manifest, the style records and
basemap entries it did not process, exactly as tileset records are carried.
`publish` refuses a tree whose manifest does not state `partial` as the
boolean `false`, and a tree that lacks any of `manifest/full.json`,
`manifest/gateway.json`, `index.json` or `lookup.json`, unless
`--allow-partial` is given (the reasons are then printed as warnings).

A built tree is complete or it is not publishable: `build` refuses an output
directory that is not empty (`--overwrite` empties it first, and only when it
holds a previous build), and writes the two `manifest/` files last, after
every style, document and page has been written. A run that stops early
therefore leaves no manifest and cannot be published.

Catalog IDs, tileset IDs and style keys read from a previous manifest are
re-checked against §1 before they are carried forward, and every record's
shape is checked (an object with the members and types this section shows);
an entry that fails either check is dropped with a warning. A previous
manifest that cannot be parsed, or is not an object, is an error: the run
stops before writing anything (it is never treated as "no previous manifest",
which would discard every sticky and reserved ID).

`retired_ids` only grows; it is the one section with no bound.

Files the run could not write (an item skipped under §8's "no single item may
abort the run") are listed by site-bucket key in `"skipped": []` (at most
1,000, with the true total in `"skipped_count"`), and their warnings are part
of `warnings`. `publish` never deletes a key listed in `skipped`. If more than
50 keys, or more than 1% of the keys the run set out to write, were skipped,
the run fails without writing the manifests.

A catalog whose WMTS or OGC API - Tiles document *build* fails (§8, §15, §16
-- as opposed to a single document's write, which is an exact key and is
listed in `skipped` as above) is named, by catalog and family, in
`"incomplete_compat_catalogs": {"wmts": [], "ogc": []}`. There is no exact
previously-written key list for a catalog-level build failure to put in
`skipped`, so `publish` instead keeps that catalog's whole `wmts/{catalog}/`
and/or `ogc/{catalog}/` key prefix out of deletion candidates -- otherwise a
guarded build failure would look, to `publish --delete`, exactly like the
catalog's genuine removal, and delete its still-live documents the same
night.

`build` exit codes: 0 complete; 2 circuit breaker tripped; 3 previous manifest
unusable; 4 `lookup.json` or `index.json` over its hard limit; 5 too many
items skipped; 6 output directory not empty. Command-line usage errors are
argparse's own.

Record budgets, measured as the bytes written (`json.dumps(…, ensure_ascii=True)`):
a tileset record or basemap entry ≤ 400,000 B, a style record ≤ 64,000 B, a
catalog record ≤ 16,000 B. A record over budget is shrunk deterministically
(layer `fields`, then layer descriptions, then layers from the end; `notes` /
`warnings` for the other two) with one warning; if it still cannot fit, the
warning says by how much. The manifests themselves are never truncated and
have no hard size limit; a run warning is raised when either exceeds 64 MiB
(the operator's remedy for a catalog that inflates them is `sources/deny.yaml`).

`vector_layers` comes from the archive's metadata JSON. `default_layers` comes
from the link's `pmtiles:layers` (it is the default-visible list, not the full list).

## 7. Status rules

- A failed probe never changes a tileset's `header`, `version`, or
  `vector_layers`; the previous good values are carried forward, `fail_count`
  is incremented and `fail_reason` set.
- A probe also fails, with a `fail_reason` saying so, when the archive's root
  directory does not lie within its first 16,384 bytes or cannot be decoded,
  when its header's zoom range is not within 0–30 with minzoom ≤ maxzoom,
  or when the root directory names a single read — a leaf directory or a
  tile — longer than §4's 8 MiB single-read limit: the gateway could not
  serve it. Leaf directories are not themselves read, so an oversize
  directory or tile below the first level is not detected, and neither is a
  tile over §4's 4 MiB decompressed limit.
- `fail_count ≥ 3` → `degraded`. `fail_count ≥ 7` → `unavailable`. A successful
  probe resets `fail_count` to 0 and status to `ok`.
- `gateway.json` contains tilesets with status `ok`, `degraded`, `unavailable`
  and `retired` (they keep answering). A tileset that has never been probed
  successfully is not written anywhere.
- A tileset whose natural key disappears from the inputs becomes `retired`,
  keeps its entry for 30 days counted from the first run that missed it
  (`retired_since`), then is removed. If the key reappears it returns to
  normal probing with the same ID.
- Circuit breaker: compared with the previous manifest, if more than 5% of
  tilesets (minimum 20) would change status or be removed, or more than 200
  would be removed, the run fails and writes nothing — no manifest, document,
  page, style or basemap file. `--force` overrides.
- **Freshness check.** An archive the 7-day incremental rule would skip (its
  previous record's status is `ok` and it was probed less than 7 days ago)
  instead gets one `HEAD` compared against that record's stored `etag`,
  `last_modified` and `size`. A validator present on both sides that differs
  means the archive changed and it is fully probed this run; when every
  comparable validator agrees it is unchanged and the record is carried
  forward exactly as today (including `last_probed`); when nothing is
  comparable (neither side has a usable validator) that is inconclusive and
  it is fully probed too. The `HEAD` failing outright (network error,
  timeout, any non-2xx status, a refused redirect) is treated the same as
  inconclusive. A failed or inconclusive freshness check is never itself a
  probe failure: it never changes `fail_count` or `status` on its own — the
  full probe it triggers decides that, under the rules above. Freshness
  checks run inside the same wall-clock deadline as probing, scheduled after
  every archive that must be probed regardless, so they can never delay one
  of those; one left unchecked when the deadline passes is carried forward
  unchanged and counted in the run summary, not treated as a failure. The
  same holds when the full probe a freshness check TRIGGERED is itself cut
  off by that deadline before finishing: that, too, is scheduling pressure
  rather than a probe result, so the record is carried forward unchanged
  exactly as an unchecked archive is, and it is counted in the same fourth
  number — "not completed before the deadline" — never in `fail_count`. A
  probe the freshness check triggered that fails for any other reason is an
  ordinary probe failure. `--no-freshness-check` restores the
  pre-freshness-check behaviour (no `HEAD`s at all); `--full-probe` already
  probes everything, so it sends none either.

## 8. Generated documents (phase 1)

- TileJSON 3.0.0 at `vector/{tileset ID}/tilejson.json` (its own, tighter
  cache-control row as of issue #18 -- §9 -- rather than the generic
  `.json` row: a stale cached copy now hands out a dead `v`, which used to
  be a hard 404; PR #19 review ruling A changed that to a degrade -- the
  gateway now serves the current tile under the mutable policy instead --
  but the tighter row is kept anyway, since TileJSON is the one place this
  service still hands out the versioned template and the immutable caching
  it can earn is worth keeping fresh):
  `tilejson`, `name`, `description`, `attribution`, `scheme: "xyz"`,
  `tiles: ["{PUBLIC_BASE}/vector/{tileset ID}/{v}/{z}/{x}/{y}.mvt"]` (issue
  #18: the **versioned** route, §2 -- `{v}` is this record's own `version`,
  the same value written to `portolan:version` below, and the extension
  follows the tile type), `minzoom`, `maxzoom`, `bounds`, `center`,
  `vector_layers`, plus `portolan:source` (publisher's archive URL) and
  `portolan:version`.

  **PR #19 review ruling B.** This versioned template is handed out HERE
  ONLY. Every human-paste surface -- the page's "Tile URL" display, the
  "Use in OpenLayers"/QGIS snippets, and the
  `catalogs/{catalog}/index.json` entry's own `tiles_url` -- uses the
  PLAIN UNVERSIONED template instead (`documents.unversioned_tiles_url`),
  never the versioned one. The reasoning: TileJSON is refetched
  mechanically by a client, so a cached copy going stale is self-healing
  and, since ruling A, even a stale fetch now degrades (mutable caching)
  rather than breaking; a URL a human pasted into QGIS or bookmarked is
  refetched by nothing and must keep working indefinitely, resync after
  resync, however long it sits unused. The "Use in MapLibre" snippet is
  the one exception that still reaches the versioned template
  indirectly -- it points at the TileJSON URL itself (`tilejson_url`)
  rather than inlining a tile template, so it inherits ruling B's
  reasoning along with it, not ruling A's. The unversioned route still
  exists and still works for a direct XYZ client that constructs its own
  URL from `{tileset ID}` alone (§2).
- **(phase 3)** `raster/{raster ID}/{preset}/tilejson.json` per published
  preset of every raster record that has at least one (§6, §18); a static
  TileJSON, unversioned (a raster preset has no version token to go stale),
  served from the site bucket exactly as §2's `/raster/…/tilejson.json`
  route says. Exact shape (issue #41, #36 G4 -- this bullet previously
  named the document without saying what is in it):
  `{"tilejson":"3.0.0","name","tiles":["{PUBLIC_BASE}/raster/{raster ID}/{preset}/{z}/{x}/{y}.png"],"minzoom","maxzoom","bounds":[w,s,e,n],"center":[lon,lat,zoom],"tileSize":256,"attribution","scheme":"xyz"}`,
  plus `portolan:source` when the record has one, plus `steps` and
  `default_step` (§6's time axis, `documents.build_raster_tilejson`) when
  the record has one -- `steps` oldest first, `default_step` the last of
  them -- both omitted entirely, never written `null`, on a record with no
  time axis (finding 5, 2027-01-01 adversarial review: this bullet's own
  "and nothing more" previously read as exhaustive without naming them;
  it is not a correction of behavior, only of this sentence). Everything
  else a MapLibre `{type: "raster"}` source needs and nothing more:
  `tileSize` is **always the integer 256**, stating §17's own fixed tile
  size in the one document a raster source is built from (a vector
  TileJSON has no such field, and a raster one has no `vector_layers` --
  §18's "no presets, no tiles, no TileJSON" means a document only ever
  exists for a servable preset).
  `minzoom`/`maxzoom` are the record's own (§18: `minzoom` is a hard
  floor, so a client that honours it never asks for the 204 below it --
  which is also why a mosaic with an overview fallback advertises
  `minzoom: 0` here, #40: the record genuinely serves that zoom, from a
  different dataset, and `maxzoom` is that mosaic's GSD-derived ceiling
  rather than a flat 22). **Known limitation, a STEPPED mosaic that also
  has an overview**: `minzoom` is ONE scalar shared by every step the
  record advertises, and TileJSON, WMTS `<TileMatrixSetLimits>` and OGC
  `tileMatrixSetLimits` each have room for exactly one -- none has a
  per-step floor to spend. Since issue #108 the non-default steps are no
  longer uniformly empty below it: the build resolves an overview per
  step where the publisher's Items each declare one, writes them to the
  compact record's `o.s` (§18), and R10(b) (§17, "A step and the
  overview fallback") then serves each step its OWN overview below the
  mosaic's item floor. So `minzoom: 0` is true of the default step and
  of every other step the build resolved an overview for. What stays a
  limitation is that the scalar cannot say WHICH: a step the build
  resolved none for -- an Item declaring no overview, an Item that could
  not be read, an overview whose own probe failed, an overview on a
  refused host or scheme, or an overview that is not that step's ALONE
  (two steps resolving one identical href cannot both be their own
  date's pixels, so both are refused rather than one date's answering
  for several) -- still answers 204 between z0 and the record's own
  floor while the advertised `minzoom` claims 0, so a client that builds
  a time slider from `steps` and honours `minzoom` can still get empty
  tiles for those steps. **And one whole shape of stepped mosaic is
  never attempted at all**: per-step resolution is ITEM-LEVEL only
  (`manifest.py` gates it on `target.item_id is not None`), so an
  ordinary auto-detected stepped mosaic, whose overview is the one
  COLLECTION-level asset, gets no per-step map however many overviews
  its Items declare. The fix below is therefore narrower than "every
  stepped mosaic now renders below its floor": it covers the item-level
  override shape, which is the one the live record uses.
  The scalar is kept at 0 deliberately: the engine ENFORCES the
  advertised floor before it considers the overview at all
  (`app.py`'s `if parsed.z < zmin` gate precedes `_overview_target`), so
  raising it to the mosaic floor would stop the default step -- and the
  step-less URL, the common path -- getting its overview, trading a
  wrong advertisement for a real loss of coverage. `sentinel-2-quarterly-
  cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02` is a live record
  both multi-step and overviewed (task-11): its quarters are published
  one Item each, and the default step's overview is already resolved from
  that Item's own `overview`-role COG, so each OTHER quarter declaring
  the same asset gets its own `o.s` entry and `minzoom: 0` becomes true
  of it too. This is the production case the per-step map was built for;
  what the limitation above now covers is a quarter whose own overview
  the build could not resolve or probe.
  `bounds` is the record's own `bounds` when it has one, else
  web-mercator's full extent (`DEFAULT_RASTER_BOUNDS`), and `center` is
  derived from `bounds` and the zoom pair, the only derived numbers in the
  document. `name` falls back to the raster ID, `attribution` is plain
  text under this section's last-bullet rule, and `tiles[]` holds exactly
  one `PUBLIC_BASE` URL -- never a `lambda-url` hostname (§17), and never
  a versioned template (there is no version token to version it with).
  `portolan:source` is the publisher URL the service read, the SAME
  string `lookup.json`'s `by_raster_href` keys this record under (below):
  the COG/Zarr asset URL for a `kind: "cog"`/`"zarr"` record, the
  item-mirror URL for a `cog-mosaic`. It is omitted entirely, never
  written `null`, for a record that has neither, which is the same
  "omit rather than write null" rule a style's empty `attribution`
  already follows.
- **(phase 3)** `manifest/raster.json` -- the private, compact runtime
  manifest raster-data loads (§17, §18); never routed by the edge, exactly
  like `manifest/gateway.json` and `manifest/full.json`.
- **(phase 3, Task 17)** `raster/{raster ID}/mosaic.json` for an opted-in
  item-level COG mosaic -- engine-internal like `manifest/raster.json`
  just above: never routed by the edge, read by raster-data via S3 only
  (final review, C3; §18).
  Every one of these three goes through the existing bounded per-item
  writer, so this section's "no single item may abort the run" and
  `MAX_DOCUMENT_BYTES` (8 MiB) apply to them unchanged: one unreadable COG,
  one oversized mosaic, or one raster record with a write error costs only
  its own document.
- `lookup.json`: `{"schema":1,"generated":"…","by_href":{"<publisher archive URL>":["<tileset ID>", …]},"by_raster_href":{"<publisher COG/Zarr or item-mirror URL>":[{"id":"<raster ID>","kind":"cog|zarr|cog-mosaic","asset_key":"…"|["…", …],"presets":["<preset id>", …]}, …]},"by_collection":{"<catalog>|<original collection id>":["<tileset ID>", …]}}`.
  `asset_key` is a bare string for every record that predates band
  groups (task-7 brief) and an ORDERED `list[str]` -- the band order,
  verbatim from `mosaics.band_group_segment`'s own input -- for a band
  group; a client tells the two apart by the JSON type, never by
  re-parsing the raster ID's own joined segment.
  `by_href` is keyed on the tileset record's `href` field: the absolute
  URL `crawl._resolve` produced (`urllib.parse.urljoin` of a relative
  STAC asset href against its collection's own href), then
  `sanitize.bounded_url`'s length/character check, which only ever
  rejects outright, never rewrites.
  **Version anchor:** `urljoin`'s own normalization is part of this
  contract's key derivation, and it is NOT stable across CPython
  versions -- confirmed by measurement: one of the four transformations
  below differs between 3.11 and 3.14. `sync/.python-version` pins
  CPython **3.14** for exactly this reason (CI and the production
  nightly sync both resolve whatever `uv` reads from that file), and the
  list below is measured against that exact pinned line. Changing the
  pin requires re-running `sync/tests/test_crawl.py`'s `_resolve`
  normalization battery under the new version and rewriting this
  paragraph to match whatever it actually does -- never assuming the
  old list still holds.
  Under the pinned CPython 3.14, before `bounded_url` ever sees the
  result, `urljoin` applies exactly four transformations, all silent --
  none of them is a rejection:
  (a) the scheme component is lower-cased (`HTTPS://` → `https://`;
  the host and path are untouched);
  (b) an empty trailing `?` or `#` with nothing after it is PRESERVED
  (the one transformation that changed under measurement: CPython 3.11
  dropped it, the pinned 3.14 keeps it);
  (c) every ASCII tab (`\t`), CR (`\r`) and LF (`\n`) character is
  removed from the string -- start, middle or end -- which is why such
  a character is never seen or rejected by `bounded_url`'s own
  whitespace check;
  (d) ASCII C0 control characters (`U+0000`-`U+001F`) and space are
  stripped from the very START of the string only -- never the end
  (CPython's own `urlsplit` only ever `lstrip`s, "as some applications
  rely on preserving trailing space"), so a trailing control character
  or space survives to reach, and is rejected by, `bounded_url`.
  No other normalization happens, here or upstream: no percent-encoding
  case change, no IDN/punycode, no default-port removal, no dot-segment
  removal on an already-absolute URL, no case-folding of the host or
  path, no trimming of anything but the leading run described in (d).
  **Client rule:** a client that already holds a `by_href`/shard key
  (read from `lookup.json` or a shard) hashes that string exactly as
  received -- no further normalization of any kind. A client starting
  instead from a raw STAC asset `href` (not yet resolved) must resolve
  it against its collection's own href with the pinned CPython 3.14
  `urllib.parse.urljoin` semantics (a)-(d) above -- NOT assumed
  equivalent to a browser's URL parser, another language's URL library,
  or any other CPython version, each of which may normalize
  differently -- and hash the result; skipping (a)-(d), or implementing
  them differently, lands on the wrong shard.
  **`by_raster_href` -- the raster branch (issue #41, #36 G4).** The same
  href-keyed resolution for `/raster`, as a **parallel map** rather than
  extra entries in `by_href`: `by_href`'s values are bare tileset-ID
  strings a client turns straight into `/vector/{tileset ID}/tilejson.json`
  (portolan-browser's `tileServer.js` does exactly that), so a raster id
  mixed into that map would send every existing client to a 404. A
  separate key is purely additive -- an old client never reads it, a new
  one does -- and it answers "which namespace is this id in?" from the
  document's shape rather than from the value, which matters because the
  two namespaces genuinely overlap: §18 makes a raster ID equal to a
  tileset ID a collision, and the tileset wins.
  Keyed on **the href a client actually holds**, one rule per kind:
  for `kind: "cog"` and `kind: "zarr"`, the record's own `href` -- the
  absolute COG/Zarr asset URL, derived exactly as `by_href`'s own keys
  are, so (a)-(d) and the client rule above apply to it unchanged; for
  `kind: "cog-mosaic"`, the collection's **item-mirror** URL (its
  `collection-mirror` GeoParquet, resolved against the collection's own
  href), carried on the record as `items_url` (§6). A mosaic's own `href`
  is `null` by construction and its `read_url` is a private site-bucket
  key the edge never serves (§18), so the mirror is the only URL a client
  can hold for one.
  Beyond that one-rule-per-kind primary href, a record is ALSO keyed
  under every other href a client can discover for it in STAC: its
  declared `overview_href` when set (§18's below-`minzoom` overview COG
  -- resolving that href here is the actual gap issue #41's widget hit,
  2026-12-15: nine scene hrefs checked, all absent), and, for a temporal
  SERIES (§6's one exception, already identified by two hrefs), every
  value of its `step_urls`, since each is itself a declared per-step item
  href. Never keyed: a STEPPED mosaic's per-step overview COGs -- a
  publisher's own STAC Items can and do declare one per step
  (`sentinel-2-quarterly-cloudless-mosaics`'s quarters each carry their
  own `overview`-role asset, task-11), and since issue #108 the build
  RESOLVES every one of them, publishing the non-default steps' as §18's
  `o.s`. They are still not keyed here, and the reason is no longer "the
  build never reads them" -- that premise stopped being true the moment
  it started resolving them. The reason that survives is the shard
  budget: keying N steps x one overview apiece per stepped record buys a
  lookup nothing asks for, since the engine reaches a step's overview
  through `o.s` by step label, never by href. Nor are the
  per-step `items.parquet` URLs of a **partition-per-file** STEPPED
  record (one parquet per partition, the steps being separate item
  mirrors rather than values of one column): a stepped record's
  `step_urls` is `null` by §6, so those URLs exist only in the build's own
  plan and never reach the record at all. Only the ONE mirror the record
  was discovered through -- its `items_url`, keyed as its primary href
  above -- resolves. So `step_urls` is the lookup's only per-step source,
  and it belongs to a SERIES alone.
  **A band group (task-7 brief) is ALSO keyed under its collection's own
  href.** A band group's raster ID ends in a synthesized segment
  (`mosaics.band_group_segment`, e.g. `B04-B03-B02`) that names no real
  STAC asset key, so -- unlike a single-asset mosaic, whose item-mirror
  URL is discoverable from the collection's own `collection-mirror`
  asset the ordinary way -- there is nothing in STAC naming this
  record's mirror AS this record's. The collection's own href (spec call
  5) is the one handle a client holding only the collection (never the
  raster ID, never the mirror) can still resolve the record through.
  Every single-asset mosaic keeps exactly the hrefs it already had.
  Each value is a LIST of typed entries, sorted by `id`, never bare id
  strings: `id` (the raster ID), `kind`, `asset_key` (present when the
  record has one -- load-bearing for a mosaic, since one item mirror
  carries one mosaic per COG item asset key, and informational for a
  plain COG; omitted entirely, never `null`, when the record has none;
  an ORDERED `list[str]`, never re-joined into a string, for a band
  group -- the only way a client can tell apart several band-group
  records that share one mirror/collection href) and `presets`, the
  preset ids that record publishes. `presets` is the
  part a client cannot derive: a raster TileJSON URL names a preset
  (`/raster/{raster ID}/{preset}/tilejson.json`) where a vector one does
  not, so a resolver that stopped at the raster ID would leave the client
  one unanswerable question and a second document to fetch. It is bounded
  by count and total written bytes exactly like a catalog-index raster
  entry's own `presets` (at most 50 ids, ≤ 4,096 B); a truncated list is
  still a working handle, since every id in it resolves to a real
  TileJSON and `catalogs/{catalog}/index.json` carries the full set.
  Only **renderable** records appear -- a record with no preset has no
  tiles, no TileJSON, no WMTS layer and no OGC collection (§18), so
  listing it would resolve an href to a dead end; it stays visible as
  that catalog index's own `rasters_unrenderable` entry, with the reason.
  The branch is built from the manifest's raster records whatever
  `--skip-raster` did this run, exactly as `by_href` is built from
  tileset records whatever `--skip-styles` did: such a run carries every
  raster record forward unchanged (§6) and leaves the previous build's
  raster documents in place, so emptying the branch would break
  resolution for documents that are still served.
- `lookup/{prefix}.json` (issue #3): 256 shard files, one per 2-lowercase-hex-
  character `{prefix}` (`00`–`ff`), written every build, even a `{prefix}`
  no href hashes to that build (`{"by_href":{},"by_raster_href":{}}`, never
  a missing file or a 404). Each is `{"schema":1,"generated":"…","by_href":
  {"<publisher archive URL>":["<tileset ID>", …]},"by_raster_href":{"<publisher
  COG/Zarr or item-mirror URL>":[{…}, …]}}` — the same shape as
  `lookup.json`'s own two href maps, each restricted to the hrefs whose
  shard a client would compute for them, and **both keys always present**,
  even when one or both are empty. `{prefix}` is the first 2 hex characters
  (lowercase) of the SHA-256 digest of the href's UTF-8 bytes, taken
  EXACTLY as it is stored in
  `by_href`/`by_raster_href` above — see the client rule above for exactly
  which string to hash. The union of every shard's `by_href`, with no href
  duplicated across two shards, is exactly `lookup.json`'s `by_href`, and
  the same holds for `by_raster_href`: one fetch of one shard resolves
  either kind of href, since both are sharded by the same digest of the
  same kind of key (issue #41). Written through
  the ordinary bounded per-item writer (contracts.md §8, like a tileset
  TileJSON or catalog index), not the critical all-or-nothing path
  `lookup.json`/`index.json` use — a client that already has `lookup.json`
  loses nothing a shard would have added, so one oversized/hostile shard
  costs only that shard. Never a deletion candidate
  (`publish.NEVER_DELETE_PREFIXES`), and its Cache-Control carries a
  longer `s-maxage` than `lookup.json`'s own (contracts.md §9) since a
  shard is immutable for one build's lifetime. Each shard keeps its own
  `generated` timestamp (deliberately NOT dropped, unlike a per-tileset
  TileJSON or a catalog index) exactly so a client can tell a shard is
  stale against the rest of the site: compare it with `/index.json`'s own
  `generated` — a mismatch means the shard was fetched from a different
  build (for example, an edge cache still serving the previous one).
- `index.json`: `{"schema":1,"service":"tiles.portolan-sdi.org","generated":"…","counts":{…},"endpoints":{…URL templates…},"catalogs":[{"id","title","tilesets","index","page"}]}`.
  `endpoints.href_lookup_shard` is
  `"https://tiles.portolan-sdi.org/lookup/{prefix}.json"` — a client fills
  in `{prefix}` itself from `href_shard_prefix`, the same way it fills in
  the other URL templates. `endpoints` (task-15 brief, §15/§16) also
  carries three Phase 2 templates the same way: `wmts_capabilities`
  (`"https://tiles.portolan-sdi.org/wmts/{catalog}/1.0.0/WMTSCapabilities.xml"`),
  `ogc_landing` (`"https://tiles.portolan-sdi.org/ogc/{catalog}/"`), and
  `rendered_tiles`
  (`"https://tiles.portolan-sdi.org/rendered/{catalog}/{collection_path}/{style_id}/{z}/{x}/{y}.png"`).
- `catalogs/{catalog}/index.json`: every tileset and style of the catalog with
  its ready-to-paste URLs and the publisher's source URL. The document
  itself also carries `wmts_url` (that catalog's WMTS capabilities
  document, `endpoints.wmts_capabilities` with `{catalog}` filled in) and
  `ogc_url` (its OGC API - Tiles landing page, `endpoints.ogc_landing`
  filled in the same way) — task-15 brief, §15/§16. Its `rasters` array
  carries one entry per **renderable** raster record of that catalog
  (§18) — `id`, `title`, `kind`, `presets` (that record's preset ids),
  the two ready-to-paste `{preset}` templates `tilejson_url` and
  `tiles_url`, and `bounds`: the same `[w, s, e, n]` every one of that
  record's own per-preset TileJSONs carries (the record's own bounds,
  else `DEFAULT_RASTER_BOUNDS`), so a client — the catalog page's own
  preview map first of all — can frame a record from this document
  alone, exactly as a tileset entry's own `bounds` already let it. It
  also carries `assets`: which part of its collection that record
  renders, as a list of one or more keys — a COG's `asset_key` (a band
  GROUP is already a list of them), else a Zarr record's `variable`,
  which answers the same question for a store. Always a list, so a
  client needs no type check, and **absent** rather than empty when the
  record names neither, the same rule `temporal` follows below. This
  field is load-bearing for naming: every raster record of one
  collection inherits that collection's title verbatim
  (`rasters.candidates`), so a collection published as several band
  records — the Sentinel-2 quarterly mosaics publish a natural-colour
  group and a single blue band — is otherwise indistinguishable
  wherever that title is shown. The keys are the publisher's own and
  are never translated into band names: `B04` is red on Sentinel-2 and
  near-infrared on Landsat, so no key-to-colour map of ours could be
  right on both. A human-readable title remains available per record
  through `sources/overrides.yaml`. An
  entry whose record carries a time axis (§18) also carries
  `"temporal": true`; an entry whose record has none carries no
  `temporal` member at all, never `false`, so one fetch of this document
  says which of a catalog's rasters are temporal without a TileJSON per
  (record, preset). The step labels themselves stay in the per-preset
  TileJSON's `steps`/`default_step` (§8), which is their one exhaustive
  list.
  `rasters_unrenderable` carries the records with no preset at all, each
  with the reason.
- `browser_url` (phase-1 pages brief part 2): an OPTIONAL string on the
  catalog index document itself and on each tileset entry — a deep link to
  that catalog/collection in Portolan Browser
  (`https://browser.portolan-sdi.org`, one named constant in the Python
  package). Built by one function (`documents.browser_url`) from the
  catalog's `catalog_url` or the tileset's `collection_href`, used by both
  the document writer and the server-rendered page; `assets/site.js` only
  ever reads the field from the catalog index document, it never builds
  the URL itself. Present only when that source href is `https://`,
  passes `urlsafety.unsafe_url_reasons` (empty list), is at most 2,048
  characters, and contains no backslash, ASCII control character or
  whitespace anywhere (`browser_url`'s own extra, more conservative rule
  — fix round 1, F4 — since the link is optional and
  `unsafe_url_reasons` itself rejects a backslash only inside the
  authority; this does not change `unsafe_url_reasons`'s behaviour for
  its other callers); otherwise the key is omitted entirely (never
  written `null`) and no link is rendered. The link form mirrors
  Portolan Browser's own router for an `https` URL: no protocol segment,
  then the href's authority, then its path with exactly one leading
  slash dropped, then `?` + its query when it has one; the href's own
  fragment (if any) is never reassembled, so the result always begins
  with `https://browser.portolan-sdi.org/` and contains exactly one `#`.
- Sanitized styles are **rebuilt from an allowlist**, never copied and patched.
  A published style contains only:
  - top level: `version` (8), `name`, `center`, `zoom`, `bearing`, `pitch`,
    `light`, `transition`, `sources`, `layers`, `glyphs`, `metadata`;
    every other publisher key (`sprite`, `terrain`, `sky`, `projection`,
    unknown keys) is dropped, with a note for `sprite`, `terrain`, `sky`, `projection`;
  - `sources`: only sources the service rewrote, each exactly
    `{"type", "tiles": ["{PUBLIC_BASE}/vector/{tileset ID}/{z}/{x}/{y}.{ext}"], "minzoom", "maxzoom"}`
    plus `attribution` (omitted when empty) and, for raster, `tileSize`;
  - `layers`: only layers whose `source` survived, each reduced to the keys
    `id`, `type`, `source`, `source-layer`, `minzoom`, `maxzoom`, `filter`,
    `layout`, `paint` (a `background` layer has no source and is kept);
  - `glyphs`: always `{PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`;
  - `metadata`: only `portolan:source` (the publisher's style URL),
    `portolan:tilesets` and `portolan:notes`; notes never quote publisher URLs.
- A style is accepted when at least one source (vector or raster PMTiles of the
  same catalog) was rewritten and at least one layer remains.
- A style is only processed when its own URL is `https`; non-finite numbers
  (including overflow literals such as `1e999`) anywhere in it reject it; the
  serialized result may not exceed 2 MB. No publisher input may abort the run:
  any unexpected error while handling one style rejects that style only.
- Backstop after rebuilding: every string in the document — **object keys as
  well as values**; a key longer than 200 characters rejects the style — except
  the values of `metadata.portolan:source` and `sources.*.attribution` is normalized (ASCII
  whitespace and control characters stripped, `\` → `/`, lower-cased scheme)
  and the style is rejected if any string then starts with `//`, or matches
  `^[a-z][a-z0-9+.-]*:/`, or starts with `data:`, `javascript:` or `blob:`,
  unless it is one of the service's own URLs. A service URL is recognised by
  parsing, never by string prefix: scheme `https`, host exactly the host of
  `PUBLIC_BASE`, no userinfo, no port.
- Attribution text everywhere (style sources, TileJSON, pages, manifest
  records) is plain text: HTML tags removed, then `&`, `<`, `>`, `"` escaped,
  whitespace collapsed, cut to 2,000 written bytes (never inside an entity).
- Bounds. Every publisher-supplied string is cut at intake and again where it
  is displayed, measured in written bytes: title 800, description 4,000,
  licence 400, attribution 2,000, a note 1,200 (≤ 20 notes), a layer id, field
  key or field value 800. Control characters and lone surrogates
  (U+D800–U+DFFF) are stripped; characters outside the BMP (emoji) are kept.
  A style document containing a lone surrogate in any string is rejected.
  JSON written to the tree never decodes to a lone surrogate. A URL (archive,
  style, catalog, collection) longer than 2,048 written bytes is refused.
  `vector_layers` as a whole ≤ 262,144 B. At most 20 styles are processed per
  collection — the default style first, then by asset key; further ones are
  skipped with a warning.
- No single item may abort the run: a registry row, collection, archive or
  style that cannot be parsed, and any site-bucket key the writer refuses, is
  skipped with a warning and the run continues.
- A tileset entry in `catalogs/{catalog}/index.json` lists at most 100
  `layers`, 100 `default_layers` and 50 `styles` (each list also ≤ 16,384 B)
  and carries the true totals as `layer_count`, `default_layer_count` and
  `style_count`. The same entry's `rendered_urls` dict (task-15 brief,
  §15/§16) — one `{PUBLIC_BASE}/rendered/...` URL per style already named
  in that entry's own `styles` list, so it can never advertise a style
  `styles` itself dropped — is bounded at the same count as `styles` (at
  most 50 entries) but its own, separate byte budget: ≤ 12,000 B, not
  16,384, since one rendered-tile URL (`PUBLIC_BASE` + catalog +
  collection path + style id) runs far longer than a bare style key. A
  raster tileset publishes no style record at all (§15: its own route
  serves real bytes directly, never through `/rendered/`), so both
  `styles` and `rendered_urls` are empty for one. The catalog-level
  `styles` list holds at most 500 entries with the true `style_count`.
  `browser_url`, where present, counts toward a tileset entry's/the
  document's existing size budgets like any other field; it is not
  separately bounded beyond the `collection_href`/`catalog_url` it is
  built from.
- `catalogs/{catalog}/index.json` is always written. Over 8 MiB it is cut to
  the first entries that fit (possibly none) and carries `"truncated": true`
  with the true `tileset_count` / `style_count`; the catalog page and the
  page script show the same notice. Other documents over 8 MiB are not
  written and a run warning names them — except `lookup.json` and
  `index.json`, which are always written whole: above 64 MiB each the
  documents step fails (exit 4) before writing anything.
- A catalog page renders tileset sections server-side until 50 sections or
  250,000 B of section HTML, whichever comes first (possibly none); style
  links and the rejected-styles list count toward that budget; the rest is
  rendered in the browser from the catalog index. Any page over 2 MiB is
  replaced by a short page that links to the catalog's `index.json`.
- `publish` never deletes `lookup.json`, `index.json`, `errors/404.json`,
  `robots.txt`, `llms.txt`, any `lookup/{prefix}.json` shard, or its own
  two `manifest/` bookkeeping objects.

- `errors/404.json`: `{"error":"not found"}` — served by CloudFront when the
  site bucket has no object for a routed path.
- Everything the sync job writes into the output tree goes through one writer
  that takes a site-bucket key and refuses a key that is absolute, has an empty,
  `.` or `..` segment, a backslash or a control character, or would resolve
  outside the output directory.
- Every value placed in an HTML page is escaped (template auto-escaping on);
  pages load scripts only from the service itself and one pinned CDN URL.
- A catalog page's "Use in MapLibre" snippet is joined by a "Use in
  OpenLayers" one, for every tileset that gets a MapLibre snippet, in both
  render paths (server template and `assets/site.js`). Every interpolated
  value is a JSON-encoded string/number literal (never string
  concatenation of raw metadata); the two snippets for one tileset are
  byte-identical.
- The preview map on a catalog page draws the tileset over the service's
  own basemap style when one has been built (`protomaps-light`, named
  once; read from `manifest/full.json`'s `basemaps` section, never a
  second constant) — the tileset's layers on top of the basemap's,
  sharing the basemap's `glyphs`. A missing/unbuildable/unfetchable
  basemap leaves the preview exactly as it was before this feature; no
  new external origin is added to the page's CSP (the basemap's tiles,
  fonts, sprites and style are all served from this same origin already).
- The **overlay basemap styles** (`portolan-hybrid`,
  `portolan-paper-hybrid`) carry no background and no imagery of their
  own, so every page that can show one — each style's own detail page,
  `/basemaps/`, and `/basemaps/customize/` — draws imagery beneath it:
  this service's own Sentinel-2 quarterly cloudless mosaic record
  (`pages.HYBRID_IMAGERY`, pinned by a `sources/overrides.yaml` entry).
  Its tile URL carries **no time step**, which is what keeps it current:
  a step-less raster URL serves the record's default step (§17 R10(a)),
  and the default step is the newest, so the pages track the latest
  published quarter without naming a quarter anywhere. Consequences that
  are binding, not incidental: **no basemap page widens its CSP** — the
  imagery is same-origin, so `connect-src 'self'` already covers it, and
  every one of these pages serves the strict `CSP_CONTENT`, naming no
  third-party host at all; and the imagery is openly licensed
  (Copernicus Sentinel data, commercial use allowed), so these pages
  **state its attribution** and must not tell a reader the imagery is
  non-commercial or that they have to supply their own. Every fact a
  page shows about the imagery — tile URL, tile size, max zoom,
  attribution, licence — comes from that one dict; nothing in the
  templates or `assets/site.js` hard-codes any of it. Before 2027-01-02
  this imagery was EOX's EOxCloudless service, a third-party stopgap
  that required a widened `connect-src` and a non-commercial warning;
  both are gone.
- The same preview map also draws this catalog's own **raster records**
  (§18), not tilesets alone: one entry in the one picker per renderable
  record, over the one map, with the record's `kind`, preset and the
  asset keys it renders in the entry's own text ("bands" for a group of
  them, "asset" for one; §6's `assets`) — so two band records of one
  collection, which share that collection's title verbatim, do not read
  identically. A raster entry loads a MapLibre `{type: "raster"}`
  source straight from that record's TileJSON — the catalog index
  entry's `{preset}` template with a CONCRETE preset substituted, the
  first of that entry's own (sorted) `presets` list, since a raster
  TileJSON URL names a preset where a vector one does not (§18) and a
  URL with a literal `{preset}` left in it fetches nothing — and frames
  the map on the entry's `bounds`. A record with no preset has no tiles
  and no TileJSON (§18), so it is never in the picker; it stays listed
  under "Rasters we could not render". When a catalog has both, the
  picker groups its tileset entries ("Tilesets") ahead of its raster
  ones ("Rasters"), and a tileset `assets/site.js` later fetches from the
  catalog index joins that first group rather than landing after the
  rasters; the picker's label names what is in it ("Tileset", "Raster",
  or "Tileset or raster"). The Preview section's empty state ("No
  published tilesets or rasters to preview in this catalog yet") is
  shown only when the catalog has NEITHER a tileset NOR a previewable
  raster record.
- A raster entry whose record carries a **time axis** (§17/§18) also
  carries `data-temporal="1"` and a `data-step-tiles-url` pattern: its
  own `tiles_url` with the concrete preset substituted and a literal
  `{step}` in the one position §17 accepts one, immediately before
  `{z}/{x}/{y}`. Selecting such an entry reveals a **time-step picker**
  and an explainer naming that pattern, both hidden for every record
  without an axis, so a catalog with no temporal raster renders exactly
  as it did. The step labels are NOT baked into the page and NOT copied
  into the catalog index: `assets/site.js` fills the picker from the
  entry's own per-preset TileJSON (`steps`/`default_step`, their one
  exhaustive list, above), which is fetched **after** the map is already
  showing — a preview is never delayed by a fetch of any kind, and the
  default step it opens on is correct with or without a picker. The
  picker opens on `default_step` and carries it as **no step segment at
  all** rather than as its own label, since a default step and a
  step-less URL are the same tiles (§17 R10(a)); only another step
  switches the source to a `tiles` array, which restates the record's
  `minzoom`/`maxzoom` because that form gives MapLibre no document to
  read them from. Changing the step **must not move the map**: the view
  is reframed on a change of record, never on a change of step.
- The picker's raster entries are bounded like everything else a page
  renders: at most **50 entries and 25,000 B** of rendered `<option>`
  HTML, whichever comes first — a budget of its own, NOT carved out of
  the 250,000 B tileset-section one, so a catalog with 50 fat tilesets
  still previews its rasters and a catalog with the full 500 raster
  entries still renders its tileset sections. Unlike a tileset
  section, the first raster entry is always kept even if it alone
  exceeds the budget: a dropped tileset is still rendered in the browser
  from the catalog index, where a raster entry has no such second path,
  and one entry is itself bounded by the index entry's own title/URL/
  preset caps. Any record past the budget is counted in a notice under
  the map and stays listed, with its tile and TileJSON URLs, in the
  page's Rasters section.
- Wherever a visible link's text is the bare string `index.json` for a
  catalog index — never the root `/index.json` API index, and never a
  mention of the filename inside a sentence — the text reads `catalog
  index (JSON)` instead; the URL and the route are unchanged.

## 9. Content types written to the site bucket

| Suffix | Content-Type | Cache-Control |
|---|---|---|
| `.json` | `application/json` | `public, max-age=300, s-maxage=3600, stale-while-revalidate=86400` |
| key matching `vector/.../tilejson.json` (`headers_for_key` requires BOTH the `vector/` prefix and the `/tilejson.json` suffix, so a style key sharing that filename, or any key merely ending in the substring without a path-segment boundary before it, never matches -- PR #19 review finding E1) (issue #18) | `application/json` | `public, max-age=300, s-maxage=300` -- no `stale-while-revalidate`: unlike other generated JSON, a stale cached `tilejson.json` hands out a stale `v`, which PR #19 review ruling A changed from a hard 404 on the gateway's versioned route to a degrade (the gateway now serves the current tile under the mutable policy instead) -- but the short TTL is kept anyway, since this is the one surface that still hands out the versioned template (ruling B) and the immutable caching it can earn is worth keeping fresh, so SWR (serve-stale-while-fetching-fresh) still works against that goal and stays dropped. Worst-case staleness window after a re-sync: browser `max-age` 300 s + CDN `s-maxage` 300 s + the gateway's own manifest refresh ≤60 s ≈ 11 minutes (the nightly publish also invalidates every changed `tilejson.json` path directly -- an exact path per key, never a catalog-level wildcard, since PR #19 review finding 5 found the wildcard unnecessary -- so this bound mostly matters for a mirror or a client that ignores that invalidation) |
| prefix `lookup/` (any suffix `headers_for_key` recognizes, in practice always `.json`) | `application/json` | `public, max-age=300, s-maxage=86400, stale-while-revalidate=86400` (longer `s-maxage`: a shard is immutable for one build's lifetime) |
| prefix `stats/` (the four documents of §13) | `application/json` | the ordinary `.json` row above (`s-maxage=3600`) -- no prefix override; stats documents are rewritten nightly and are replaceable, unlike a `lookup/` shard |
| `.html` | `text/html; charset=utf-8` | same |
| `.txt` | `text/plain; charset=utf-8` | the ordinary `.json` row's cache-control above (same TTL as any other generated document). Covers both `robots.txt` and `llms.txt` (the agent-facing entry point, §2; `llmstxt.build_llms_txt`, called from `pages.py`) -- a plain `_CONTENT_TYPES` suffix row, not an exact-key special case: that table also decides which third-party files under `basemaps/fonts/`/`basemaps/sprites/` count as a recognized suffix (`partition_uploads_for_unknown_basemap_assets`, review I3), and `.txt` was already a generic row there before `llms.txt` existed, so adding `llms.txt` introduced no new risk there the way a global `.md` row would have |
| `.pbf` (fonts) | `application/protobuf` | `public, max-age=31536000, immutable` |
| `.png` | `image/png` | `public, max-age=86400` (a site-bucket object only -- a `/raster` or `/rendered` tile's `.png` comes from a Lambda, never the bucket, and is governed instead by §17's or §14's own table) |
| exact key `thumbnails/index` (suffixless) | `application/json` | the ordinary `.json` row -- the `/thumbnails/index` discovery document (§2); the one suffixless key `headers_for_key` accepts, by exact match, everything else without a recognized suffix still refuses to publish |
| `.css`, `.js` | `text/css`, `text/javascript` | `public, max-age=86400` |
| `.xml` (prefix `wmts/`) | `application/xml` | `public, max-age=300, s-maxage=3600, stale-while-revalidate=86400` (the ordinary generated-document row) |
| prefix `ogc/` (always `.json`) | `application/json` | the ordinary `.json` row |
| prefix `raster/` (always `.json`) | `application/json` | the ordinary `.json` row (never the `vector/.../tilejson.json` row above: that row's prefix is `vector/`, not `raster/`) |

`manifest/*` objects are private (the edge never routes to them).

## 10. Region probe function

A stdlib-only Lambda (`engines/region-probe/handler.py`), deployed once per
entry in `gatewayRegions` (including the home region) by
`infra/lib/region-probe-stack.ts`, function name `portolan-region-probe`
in every region. It times short HTTPS range reads of archive URLs so the
sync job can measure which region reads a given storage group fastest.
**Invocable only by the sync job's `gha-sync` role** -- no other principal
is granted `lambda:InvokeFunction` on it.

Input (the Lambda event):

| Field | Type | Default | Bounds |
|---|---|---|---|
| `urls` | array of string | required | 1-64 entries, each `https://`, default port only, no userinfo, an ASCII hostname that is neither a literal IP address nor a legacy numeric encoding of one (`2130706433`, `127.1`, `0x7f.1`, `0177.0.0.1`) nor has a trailing dot, at most 2048 characters -- any violation rejects the whole invocation |
| `length` | integer | `16384` | clamped to 1-1,048,576; also the hard cap on bytes ever read from one response |
| `timeout_ms` | number | `5000` | clamped to 1-10,000; the per-request socket timeout |
| `attempts` | integer | `2` | clamped to 1-3; timed reads per URL, fastest kept |
| `deadline_ms` | number | `20000` | clamped to 1,000-25,000 (below the function's 30s Lambda timeout); overall wall-clock budget, enforced during a read as well as between requests |

`length`, `timeout_ms`, `attempts` and `deadline_ms` are never rejected for
being out of bounds -- each is clamped into its range instead. Any field
not listed above, a malformed/empty/oversized `urls`, or a wrong-shaped
value for any field, is a `ValueError` for the whole invocation, raised
before any network access.

Output:

```json
{
  "region": "us-west-2",
  "results": [
    {"url": "https://example.com/a.pmtiles", "ms": 41.2, "status": 206},
    {"url": "https://unreachable.example/x", "error": "connect: ConnectionRefusedError"}
  ]
}
```

`results` is in input order; each entry is either `{"url", "ms", "status"}`
(the fastest attempt that completed, whatever status code it got) or
`{"url", "error"}` (that URL's failure, recorded rather than raised -- it
never aborts the rest of the batch). An `error` value is built only from a
fixed set of category tokens (`invalid-url`, `dns`, `refused-address`,
`connect`, `tls`, `timeout`, `http-read`, `deadline`), optionally followed
by `": " + <the failing exception's class name>` -- never an exception's
message and never anything read from a response -- capped at 120
characters. The probe never retries a URL beyond `attempts`, never follows
a redirect, and never echoes anything from a response beyond its status
code and the timing. Nothing about one invocation is observable in the
next: every connection it opens is closed before it returns, on every
path, and nothing is cached between invocations.

## 11. Routing table

The CloudFront KeyValueStore the edge function (§5) consults to pick a
gateway request's origin region.

- Key: the first 32 lowercase hex characters of the SHA-256 hash of the
  gateway-manifest key -- the tileset ID for `/vector/*`, or
  `<set>/<build>` for `/basemaps/tiles/*`. Hashed and truncated because
  tileset IDs can exceed the store's 512-byte key limit. For `/vector/*`,
  the tileset ID used here always **excludes** a versioned route's version
  segment (§2's disambiguation rule): the versioned and unversioned forms
  of one tileset hash to the same key, so a client that switches between
  them never changes which region it is routed to. The edge derives this
  purely from the URL's shape and position, with no manifest to confirm it
  against -- unlike the gateway's own version check (§4), a wrong
  disambiguation here only risks picking a less-optimal region, never an
  incorrect response, since the forwarded request still reaches a real
  gateway that re-validates everything itself.
- Value: the AWS region name. Only non-home assignments are stored; an
  empty store means everything stays in the home region.

## 12. `manifest/routing.json`

A private `manifest/` object (never routed by the edge; nothing here is added
to any public per-catalog document) that mirrors the desired KeyValueStore
routing table the sync job computed this run (spec D4, D5), so operators and
`publish` can see and diff it without reading the KeyValueStore itself:

```json
{
  "schema": 1,
  "generated": "…",
  "keys": {
    "<first 32 hex chars of sha256(gateway-manifest key)>": "<AWS region>"
  }
}
```

- `keys`: only non-home-region assignments (contracts.md §6 `gateway_routing`
  groups whose `region` is the home region contribute nothing); an empty
  `keys` object means every tileset and basemap build is served from the
  home region.
- Each key is `hashlib.sha256(gateway_key.encode()).hexdigest()[:32]`, where
  `gateway_key` is a `vector` tileset ID or a `basemaps` `<set>/<build>` key
  (contracts.md §3) -- the same derivation the KeyValueStore entry for that
  key uses, so the two stay comparable.

## 13. Usage stats (`stats/`)

A nightly, aggregated-only view of CloudFront's own standard access logs
(`sync/src/portolan_tiles_sync/usagestats.py`), published under `stats/`
in the site bucket and rendered at `/stats/` (§2, §9). Off unless the
`STATS_ENABLED` repository variable is `true` (`.github/workflows/sync.yml`'s
`Stats` step, run after `Publish`).

**PRIVACY LINE (hard, test-enforced in `tests/test_usagestats.py`):**
`c-ip`, `x-forwarded-for`, `cs(User-Agent)`, `cs(Referer)` and
`cs(Cookie)` are never read into any aggregate, and therefore never
appear in `stats/summary.json`, `stats/datasets.json`, `stats/map.json`
or `stats/edges.json`, or anywhere else this service writes. There is no
per-IP or per-session metric of any kind: a CDN access log cannot tell
one visitor from another, and this feature does not pretend otherwise.
The published numbers include this service's own operator testing and
automated checks (the `/stats/` page says so in plain words) -- v1 does
not try to filter them out.

Every document is `{"schema": 1, "generated": "<ISO-8601 UTC, trailing Z>",
…}` and deterministic (sorted keys, stable array ordering) given the same
input log lines, same as every other generated document (§8).

- `stats/summary.json`: `totals` (`requests`, `tile_requests`, `bytes`,
  `cache_hit_rate`, `error_rate` over the full retained window, up to 90
  days), `windows` (`"7d"`, `"30d"`, `"90d"`, each shaped like `totals`)
  and `daily` (one entry per date seen, same fields plus `date`, sorted
  ascending). `cache_hit_rate` is the fraction of requests whose
  `x-edge-result-type` is `Hit` or `RefreshHit` (numerator) over every
  request in the window (denominator) -- never just tile requests.
  `bytes` is the sum of CloudFront's own `sc-bytes` (response bytes sent
  to the viewer, including headers; not the archive's on-disk size).
- `stats/datasets.json`: `tilesets` (at most `TOP_DATASETS` (200)
  entries -- `id`, `requests`, `requests_30d`, `days_seen`, `bytes`,
  `cache_hit_rate` -- sorted by `requests_30d` descending, tileset ID
  breaking ties) and `catalogs` (at most `TOP_CATALOGS` (200) entries --
  `catalog`, `requests`, `bytes` -- sorted by `requests` descending,
  catalog name breaking ties). Review finding 1: `cs-uri-stem` (and so a
  tileset/catalog id derived from it) is attacker-controlled; a sync run
  invoked with `--manifest` (the usual case -- see `cli.py`'s `stats`
  command) filters `tilesets`/the in-memory aggregate to the build's own
  known tileset ids, and an id outside that set still counts toward
  `stats/summary.json`'s totals but never gets its own `tilesets` row, map
  cell attribution, or (via its catalog) a `catalogs` row. The `catalogs`
  cap applies either way, independent of that filter.
- `stats/map.json`: a GeoJSON `FeatureCollection` of `/vector/*` and
  `/basemaps/tiles/*` tile requests binned to zoom-6 web-mercator cells
  (§3's `z`/`x`/`y` folded with `>> (z - 6)`, or the representative
  top-left cell when `z < 6`), capped at the 5,000 highest-count cells.
  Each feature is a `Point` at its cell's center with properties
  `count`, `kind` (`"vector"` or `"basemap"`) and, for a vector cell,
  `tilesets` (its top 3 tileset IDs by request count).
- `stats/edges.json`: `edges`, keyed by the 3-letter prefix of
  `x-edge-location` (CloudFront's own edge-location code), each entry
  `{"requests", "city", "lat", "lon"}`. A code in
  `usagestats.EDGE_CITY_TABLE` gets real coordinates and a city name; an
  unrecognized code still appears, with `city`/`lat`/`lon` all `null`
  (never dropped, only un-plotted).

Publishing reuses §8/§9's own machinery (`publish.upload_object`,
`headers_for_key`): `stats/` gets the ordinary `.json`
content-type/cache-control (§9), and a changed stats document collapses
to the single invalidation path `/stats/*` (`publish.compute_invalidation_paths`),
sharing the same monthly invalidation cap as an ordinary site publish.

**The four `stats/*.json` documents are outside the published tree and
are never auto-deleted; `stats/index.html` is NOT -- it is an ordinary
published document.** The `stats` subcommand writes its four JSON
documents straight to the site bucket; they are never written into the
local build tree `publish`'s `run_publish` hashes, so they never enter
`manifest/published.json` (§ "publish" machinery above) either way.
`stats/index.html` (the `/stats/` dashboard page itself, `pages.py`) is
different: it IS written into the local build tree and goes through the
ordinary `run_publish`/`manifest/published.json` path like any other
generated document, just like `stats/*.json`'s own content-type/
cache-control (`headers_for_key`) is shared with every other published
document (below) -- only the four JSON documents are stats-step-only.
`stats/` (the whole prefix, including `stats/index.html`) is in
`publish.NEVER_DELETE_PREFIXES` precisely because the four JSON documents
are not in the local tree to begin with: `publish`'s ordinary delete path
never considers them, but its FALLBACK path -- taken whenever
`manifest/published.json` is missing or unreadable -- lists the whole
bucket and would otherwise treat every `stats/*.json` key as stale and
delete it, only for the Stats step to recreate it hours later (or not,
if that same run's log-bucket access also failed) -- a nightly 404
window by construction, every time the two steps' outcomes didn't
align. Disabling `STATS_ENABLED`, or a Stats-step failure, therefore
leaves the *last-published* `stats/*.json` documents in place
indefinitely; each still carries its own `generated` timestamp, so a
reader can tell they have gone stale. Removing them requires a manual
step that deletes exactly those four keys, never the whole `stats/`
prefix -- a recursive delete of `stats/` also deletes `stats/index.html`,
which (being in `NEVER_DELETE_PREFIXES` and otherwise content-unchanged)
is never re-planned or re-uploaded by a later `publish` run, leaving a
permanent 404 behind the site's own `/stats/` nav link
(docs/runbook/operations.md, "Remove stale stats/ documents").

The `/stats/` page (`pages.py`'s `stats.html`, `static/stats.js`) fetches
all four documents client-side and renders them as a full-bleed dark map
hero -- a log-weighted MapLibre heat layer with per-cell circles, an
optional edge-location bubble overlay, and four totals tiles floating on
the canvas -- over a ranked datasets table, a daily column chart and a
ranked edge list. Unlike the catalog preview, the hero asks for a *dark*
basemap style (`pages.py`'s `STATS_BASEMAP_STYLE_NAMES`, in order of
preference); when none of those has been built it keeps a plain dark
canvas and draws its own graticule rather than falling back to the light
style. The privacy/operator-testing note above stays on the page, as a
footnote under the charts.

## 14. Rasterizer HTTP behaviour

Methods `GET`, `HEAD`, `OPTIONS`; anything else 405.

The style URL is `{PUBLIC_BASE}/styles/{catalog}/{collection path}/{style ID}.json`,
or `{PUBLIC_BASE}/basemaps/styles/{name}.json` for the reserved `basemaps`
segment, built **from the request path only**. The shim never reads the request's
query string, never forwards it, and re-checks the constructed URL by parsing:
scheme `https`, host exactly the host of `PUBLIC_BASE`, no userinfo, no port,
path starting `/styles/` or `/basemaps/styles/`, no `%`, no `..`. (Deviation
D1: the shim, not the CloudFront Function, builds this URL -- see
`docs/plan.md`'s Phase 2 as-built note.)

| Case | Status | Body | `Cache-Control` |
|---|---|---|---|
| rendered | 200 | image bytes | `public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800` |
| `If-None-Match` matches | 304 | empty | same |
| path not matching §2, `z > 22`, bad coordinates, unsupported extension, constructed style URL failing the re-check, or the style URL answering 403/404 | 404 | short JSON | `public, max-age=300` |
| style fetch error, chiitiler error, render exceeding `RENDER_TIMEOUT_MS` (20,000), image over `MAX_IMAGE_BYTES` (4 MiB) | 502 | short JSON | `no-store` |
| chiitiler not ready | 503 | short JSON | `no-store` |

- `Content-Type`: `image/png`, `image/webp`, `image/jpeg`. `Content-Length` on
  every response with a body; omitted on the `OPTIONS` 204 below and on 304
  (the rasterizer has no other 204 case: it either renders bytes or errors).
- `ETag`: strong, quoted, first 128 bits of SHA-256 of the body, hex (as §4).
- Every response carries `Access-Control-Allow-Origin: *`,
  `Access-Control-Expose-Headers: ETag, Content-Length, Content-Type, X-Portolan-Renderer`,
  `Timing-Allow-Origin: *`, `X-Content-Type-Options: nosniff`,
  `X-Portolan-Renderer: chiitiler/{version}`, and `Server-Timing` with `style`,
  `render` and `total` entries -- fixed tokens and numbers only, never a URL, host,
  style ID or error text.
- `OPTIONS` → 204 with `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: If-None-Match`, `Access-Control-Max-Age: 86400`.
- Base tile size is 256; `@2x` doubles it. PNG and WebP are transparent; JPEG
  tiles composite transparent areas onto black (a chiitiler limitation);
  styles with a background layer -- all basemaps -- are unaffected; clients
  wanting transparency use png or webp (`docs/plan.md` decision 6, amended by
  deviation D5).
- The rasterizer holds no manifest and emits no `X-Portolan-Build`.
- **Security invariant (container image, Task 6):** chiitiler has no
  bind-address option (confirmed against chiitiler 2.0.5) -- inside the
  container it listens on every interface, not loopback only. What keeps
  it unreachable from anything but the shim is not a bind address: it is
  that the Lambda execution environment's own network sandbox exposes no
  inbound path to chiitiler's port from outside that sandbox. Lambda Web
  Adapter is the only thing AWS ever hands a request to, and it is
  configured to forward to the shim's port, never chiitiler's.

## 15. WMTS capabilities documents

One `<Layer>` per tileset that has at least one published style (`result` in
`ok`/`ok_with_notes`), or that is a raster PMTiles tileset (`kind: raster`,
which gets the single style `default` and a `ResourceURL` pointing at
`/vector/{id}/{z}/{x}/{y}.{ext}`). `ows:Identifier` is the tileset ID
verbatim, slashes kept. Each published style is one `<Style>`, whose
`ResourceURL` `template` is the absolute
`{PUBLIC_BASE}/rendered/{catalog}/{collection path}/{style ID}/{TileMatrix}/{TileCol}/{TileRow}.png`
(column before row -- the placeholders are named, so the order in the URL is
ours). Two `<TileMatrixSet>`s with identical geometry, `GoogleMapsCompatible`
(`urn:ogc:def:crs:EPSG::3857`) and `WebMercatorQuad`, levels 0–22, with a
per-layer `<TileMatrixSetLimits>` from the archive header's bounds and zooms.
`MAX_WMTS_LAYERS_PER_DOCUMENT = 500`: a catalog over that gets one document per
first collection-path segment **and** a catalog-level document truncated to 500
layers with an XML comment saying so, plus a run warning naming what it left out
(bounded by `MAX_NAMED_TRUNCATED_LAYERS`). The per-segment documents are never
truncated, so a layer missing from the catalog-level document is still
advertised in its own segment's -- that document is an overview, and truncating
it costs no advertisement. **Which 500 it keeps is decided by tier, not by raw
alphabet** (`wmts.LAYER_TIER_*`, issue #50): a PMTiles tileset first
(`LAYER_TIER_TILESET`), then a raster record that is not an auto-detected mosaic
(`LAYER_TIER_EXPLICIT_RASTER`), then a `kind: "cog-mosaic"` record
(`LAYER_TIER_AUTO_MOSAIC`), with the tileset ID breaking every tie.
**The two admin-published tiers each reserve what they need, up to half the
document, before the other fills the rest** (2026-12-18): tier order alone let
whichever sorted first take every slot. `global-data` grew to 611 tilesets, so
tier 0 filled all 500 and *none* of its 101 explicitly-published rasters
reached the catalog-level document -- `global-data/ftw-raster-2024` included,
which is the layer `scripts/phase3-check.sh` asserts is advertised there. The
reserve is an equal share of the document, divided among
`wmts.RESERVING_LAYER_TIERS`, so the guarantee cannot invert and starve the
tilesets instead, and adding a tier re-divides the shares rather than
silently squeezing the first tier out; auto-detected mosaics reserve nothing
and still come last. The reserve guarantees a tier REPRESENTATION, never any
particular layer's membership: once a published tier runs past its share, the
layers beyond it drop out of the overview again (still advertised in their own
per-segment documents), so a check that asserts one named layer is in the
catalog-level document will eventually fail again as that tier grows. Before #50
truncation was purely alphabetical, which was harmless while every layer was
something an admin had published; item-level mosaic auto-detection (#36 G2a,
PR #46) then proposed mosaics in bulk from third-party registry metadata and
they displaced layers an admin HAD published -- measured live on 2026-12-14,
`global-data`'s catalog-level document held 369 `.../mosaic/...` layers of its
500 and `global-data/ftw-raster-2024` (rank 869 of 1169 overall, but 322 of 622
once mosaics are tiered last) had dropped out of it entirely. That "322 of 622"
held while the catalog had roughly 500 tilesets and stopped holding as it grew
past the cap, which is what the reservation above now covers. The tier decides
MEMBERSHIP only: every document still lists its layers in tileset-ID order. A
document over
`documents.MAX_DOCUMENT_BYTES` (8 MiB) is not written and the run warns. A KVP
`GetCapabilities`/`GetTile` rewrite is **explicitly deferred** (Task 19 decides).

**Raster layers (phase 3).** One `<Layer>` per raster record (§18) that has
at least one preset; `ows:Identifier` is the raster ID verbatim, slashes
kept, exactly like a tileset's. **One `<Style>` per preset** (`docs/plan.md`
component 6: "raster coverages appear with their presets as styles"), each
`ResourceURL` `template` the absolute
`{PUBLIC_BASE}/raster/{raster ID}/{preset}/{TileMatrix}/{TileCol}/{TileRow}.png`
(column before row, as above), `format` `image/png`. `<TileMatrixSetLimits>`
come from the raster record's own bounds and `minzoom`/`maxzoom` (§18), not
from a PMTiles archive header, so a Zarr store with no pyramid advertises
only the zooms it can actually serve (the WMTS half of §17's 204 rule). A
raster record counts toward `MAX_WMTS_LAYERS_PER_DOCUMENT` like any other
layer and is excluded, with a reason, when it has no preset, when its ID
has a reserved path segment (`tiles`, `tileMatrixSets`, `tilejson`, `info`),
when Task 3's collision detector dropped it, when its `status` is
`unavailable` or `retired`, or when its `catalog` is literally `basemaps`
(task-16 fix round 1, I1: mirrors the vector-tileset precedent two
paragraphs up, since `wmts/basemaps/...`/`ogc/basemaps/...` are owned by
the basemaps document family -- unaffected by, and not in tension with,
§2's separate statement that `basemaps` is **not** reserved under
`/raster/` itself: tile serving is unaffected, only WMTS/OGC document
generation for a `basemaps`-catalog raster record is excluded).

**A temporal raster layer's `<Dimension>` and `ResourceURL` (Task 8).** A
raster record carrying a time axis (§6's `steps`/`default_step`) gets one
`<Dimension>` per layer, placed between `<Format>` and
`<TileMatrixSetLink>` per the WMTS 1.0.0 `LayerType` schema:
`ows:Identifier` `TIME`, `Default` the record's own `default_step`
verbatim, and one `<Value>` per `steps` entry, oldest first — the same
labels the record's own `step_urls`/compact `"t"` already carry (§6, §18).
Each preset's `ResourceURL` `template` then carries a literal `{TIME}`
placeholder in the step slot, immediately before `{TileMatrix}`:
`{PUBLIC_BASE}/raster/{raster ID}/{preset}/{TIME}/{TileMatrix}/{TileCol}/{TileRow}.png`
(`wmts.raster_resource_url`, reshaping `documents.raster_tile_url`'s one
shared template — the same function §2's `[/{step}]` segment and §18's
derivation both go through). This service is RESTful-WMTS only — no KVP
`GetTile?TIME=...` is offered — so the templated `ResourceURL` is the only
place a client ever substitutes a step; a request naming the `Default`
value is identical to the step-less request (§17 rule (a)). A
non-temporal record's layer carries no `<Dimension>` and its
`ResourceURL` is unchanged, byte-identical to before Task 8.

## 16. OGC API - Tiles documents

The document set and key mapping given in §2; `WebMercatorQuad` only; one
*collection* per **tileset** (`collectionId` is the tileset ID, advertised
with `/` percent-encoded as `%2F`); conformance classes declared, exactly:
`http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/{core,tileset,tilesets-list,geodata-tilesets,mvt,png,oas30}`
and `http://www.opengis.net/spec/tms/2.0/conf/{tilematrixset,tilematrixsetlimits,tilesetmetadata,json-tilematrixset,json-tilematrixsetlimits,json-tilesetmetadata}`
(URIs verified 2026-12-05 against the OGC reference implementation at
`https://maps.gnosis.earth/ogcapi/conformance`). `dataset-tilesets` is **not**
declared (deviation D4, `docs/plan.md`). `/ogc/` itself is a convenience
index, not a conformant landing page; the conformant entry point is
`/ogc/{catalog}/`. Tileset metadata carries `title`, `tileMatrixSetURI`
(`http://www.opengis.net/def/tilematrixset/OGC/1.0/WebMercatorQuad`), `crs`
(`http://www.opengis.net/def/crs/EPSG/0/3857`), `dataType` (`vector` or `map`),
`tileMatrixSetLimits`, `layers`, `centerPoint`, and templated `item` links with
`type` `application/vnd.mapbox-vector-tile` → `/vector/{id}/{tileMatrix}/{tileCol}/{tileRow}.mvt`
and `image/png` → `/rendered/…/{tileMatrix}/{tileCol}/{tileRow}.png`. **HTML
representations are not generated in Phase 2** (deviation D3, `docs/plan.md`):
the query string is discarded at the edge, so `?f=json` and `?f=html` both
return the JSON document, no `html` conformance class is declared, and the
catalog's existing `/catalogs/{catalog}/` page is linked from the landing
document as its human-readable companion.

**Raster collections (phase 3).** A raster record (§18) with at least one
preset gets one *collection*, `collectionId` the raster ID (percent-encoded
`/` as above), `dataType` `"map"` (never `"vector"` or a mix), and one
templated `item` link per preset, `type` `image/png` →
`/raster/{raster ID}/{preset}/{tileMatrix}/{tileCol}/{tileRow}.png` — never
an `application/vnd.mapbox-vector-tile` item link, since a raster collection
carries no MVT. `tileMatrixSetLimits` come from the record's bounds and
`minzoom`/`maxzoom` (§18), the same values §15's raster layers use. The same
reserved-segment, collision, status and `basemaps`-catalog exclusions as
§15's raster layers apply here, so a raster record either appears in both
document families or in neither.

**A temporal raster collection's item link, and the deliberately absent
`extent.temporal` (Task 8; R13).** A raster collection with a time axis
(§6's `steps`) gains a matching `{datetime}` placeholder in its templated
`item` link's step slot —
`/raster/{raster ID}/{preset}/{datetime}/{tileMatrix}/{tileCol}/{tileRow}.png`
— a legal RFC 6570 template (`ogcapi._raster_item_links`), so the one href
a client already holds also covers every declared step, not just the
default. **The values valid to substitute for `{datetime}` are this
record's own step labels, exactly as its per-preset TileJSON's `steps`
array lists them (§8) — never an RFC 3339 instant, despite the
placeholder's name** (finding 7b, 2027-01-01 adversarial review): a
client that builds `2025-10-01T00:00:00Z` from the name alone 404s; one
built from a `steps` entry like `"2025.Q4"` resolves. Unlike §15's WMTS
`<Dimension>`, this collection's `extent`
carries **no** `temporal` member: a declared step label (`"2025.Q4"`) is a
publisher partition, not a verified RFC 3339 date-time, and
`extent.temporal.interval` is a position strict OGC API clients parse as
one, so advertising a pseudo-date there risks breaking them for no gain
(Task 8 review, ruling R13 — an earlier draft of this change did add it,
then dropped it). The step list stays discoverable through §15's
`<Dimension>`, this `{datetime}`-templated link, and the `describedby`
link below instead; a true `extent.temporal` interval is added only once a
record carries real per-step instants, not before. A non-temporal
record's item link and extent are unchanged, byte-identical to before
Task 8.

**A raster collection's per-preset `describedby` link (finding 7a, 2027-01-01
adversarial review).** Every raster collection (temporal or not) also
carries one `describedby` link per preset, `type` `application/json`, `href`
`raster/{raster ID}/{preset}/tilejson.json` (§8's per-preset TileJSON), and
`title` `"TileJSON for preset '{preset}'"`, with the parenthetical `"(lists
steps and default_step)"` appended only when the record carries a time axis
(§6) — a non-temporal preset's TileJSON carries neither field, so the
parenthetical would overclaim (`ogcapi._raster_collection_entry`).

## 17. raster-data HTTP behaviour

raster-data ships as a single **container image** Lambda (arm64; FastAPI +
`titiler.core` + `titiler.xarray`), on the Phase 2 rasterizer's pattern —
**not** the "Python zip Lambda" `docs/plan.md` component 5 originally named.
Task 1 R2 measured the installed `titiler.core` + `titiler.xarray`
dependency tree at 278 MB stripped on `linux/aarch64`, over Lambda's 250 MB
unzipped limit (COG-only, without `titiler.xarray`, fits a zip at 214 MB
stripped, but Zarr does not), confirming the deviation `docs/plan.md`'s
Phase 3 as-built note records.

Methods `GET`, `HEAD`, `OPTIONS`; anything else 405.

**Resolution, in this order, and never any other:** parse the path from the
right (§2) → take the segments between `/raster/` and the preset (for a
tile or `tilejson.json` request) or the literal final segment `info` (for
an `info` request, which names no preset — fix round 1, C1) as a candidate
raster ID → look it up in `manifest/raster.json` **exactly**; if it misses,
drop the last segment, call it `{asset or variable}`, and look up the
remainder **exactly**, once; two lookups, no more, no prefix matching, no
joins, no case folding → for a tile request only, look the preset up in
that record's `presets` → only now open the dataset at the record's
`read_url`. An `info` request stops after the raster-ID lookup: it
describes the dataset itself, not any one preset's rendering of it. A miss
at any step is a 404 with no I/O.

**Mosaic resolution (final review, I4 -- this section was previously
silent on `kind: "cog-mosaic"`; amended by #42 for sharded documents).**
The two lookups above and the preset lookup are identical for a mosaic
record; only what happens at "open the dataset" differs. A mosaic
record's own `read_url` ("u") names its ROOT `mosaic.json` document
(§18), not a single COG -- `mosaic.resolve_hrefs` is the whole lookup:

1. the root document, fetched and cached by `MosaicCache` (§18's "last
   good copy wins" rule, same as the manifest);
2. the requested tile's `(x, y)` shifted right by `z - quadkey_zoom`
   bits to find its ANCESTOR quadkey (a request below the item index's
   own floor, which is always `≥ quadkey_zoom`, never reaches this
   lookup at all -- either the kind-agnostic minzoom gate above already
   answered 204, or the overview fallback below already took the request
   onto a different dataset entirely; nor does one above the record's
   own `maxzoom`, which the zoom ceiling below refuses before any fetch,
   root or shard — #40);
3. that quadkey's first `prefix_len` characters, which name the one
   SHARD holding it (#42, issue #36 G5) -- fetched from the root URL's
   own `.json` replaced by `/{prefix}.json`
   (`mosaic.shard_url`; `raster/{id}/mosaic/{prefix}.json`, §18), cached
   per shard with the same last-good-copy rule, and skipped entirely
   when the root's own `shards` list does not name that prefix. That
   list is **required** on the sharded path: it is the only thing that
   tells "no shard was ever written for this prefix" (204) apart from
   "the shard that should exist did not load" (502), so a root with a
   usable `prefix_len` and no usable `shards` list — a document this
   build never writes — answers 502 without attempting a shard fetch,
   rather than inventing emptiness. A root whose `prefix_len` is absent
   or is not a positive integer is a pre-#42 monolithic document and is
   read directly, which is what keeps already-published documents
   serving until the next sync rewrites them.

The resolved quadkey's own item list, truncated to
`MAX_MOSAIC_ITEMS_PER_TILE` (8) **items** in the document's own first-wins
order, is what `rio_tiler.mosaic.mosaic_reader` opens and composites --
never the whole item list, never re-sorted. The cap counts **items, not
hrefs**: for a single-asset mosaic the two are the same number, but for a
band group (§8's object-shaped `items`) one item is an ordered TUPLE of
one href per band, and one such item therefore costs N ranged reads
rather than one. The bound is on how many distinct ITEMS a tile may
fan out to, because an 8-href cap over a three-band group would admit
2.67 items and thin a tile's coverage silently. raster-data resolves a
band group by indexing every band array of `items` at the one shared
index its `tiles` entry names, in the order the document's own `assets`
declares (never re-sorted, never re-derived from the `items` dict's key
order) — and a document whose arrays are ragged, whose `assets` is
absent, repeats a band key, or does not name arrays the document
carries, or which crosses the two shapes answers 204 (the "loaded, no
coverage" row), never an error and never a group whose bands belong to
different items. A resolved group of more than one band is then
**stacked**: each band's href is read on its own (its own `ReaderCache`
entry, keyed by its own URL, read serially — no inner concurrency, for
the same reason `threads=1` adds none across items), and the N
single-band reads become ONE N-band image whose mask is the **union** of
the bands' invalidity, so **a pixel is valid only where every band is
valid**. Two-thirds of a colour is not a colour: leaving the per-band
masks independent would let first-wins treat such a pixel as covered and
paint it from whichever bands happened to read, where unioning makes the
stacked item honestly not-covering there and hands the pixel to the next
item. A constituent that does not answer with exactly one band (a
multi-band COG, or a preset whose `bidx` selects several bands out of
one) fails the whole **item**, not the tile: a two-band stack rendered as
RGB would silently recolour the world, and a four-band one is not the
group the document declared either. Everything else is unchanged by the
width — `mosaic_reader` sees one item per entry either way, so first-wins
across items, the per-asset failure rule (a 404 or a timeout on ANY band
drops that item and the tile degrades to the items after it) and timeout
poisoning (every href of every candidate group) all apply to the stacked
image exactly as they do to a single-band one.

A mosaic read — single-asset or band group — receives the resolved
preset's **read-time** arguments (`nodata`, `bidx`, `resampling`), passed
to every constituent read exactly as a single-dataset record's are passed
to its one read. This is what makes a declared fill (Sentinel-2 L2A's
`-32768`) transparent rather than black. **This is a render change for
already-published single-asset mosaics too** (task-9 review, Important
2): before it, a `cog-mosaic` record's preset was applied at render time
only, so its `nodata`, `bidx` and `resampling` were silently *ignored* at
read time — a `bidx` preset over a multi-band item mosaic reached the
colormap step with more bands than it could map (an error, not a wrong
picture), and a `nodata` preset could only render the fill as data. Both
now behave as the same preset does on a single-dataset record, so a
mosaic preset carrying any of the three renders differently (correctly)
from the next sync run's tiles onward. Three
outcomes, layered onto
the table below: the root document, or the one shard this tile needs, was
never fetched successfully (no "last good copy" exists yet) → 502, the
same "dataset read error" row a plain COG open-failure gets, for the same
reason (nothing renderable is reachable); the tile's prefix names no
shard at all (no fetch made), or its quadkey has no entry in the shard,
or every constituent asset in that list raises `TileOutsideBounds` (none
of them actually covers this descendant tile, even though the coarser
quadkey they are indexed under does) OR `rio_tiler.errors.EmptyMosaicError`
(the list itself is empty, or every open attempt failed) → 204, the same
"tile outside the dataset's bounds" row a plain COG miss gets (fix round
1, C4); at least one constituent renders → 200, composited first-wins
exactly like any other `mosaic_reader` call.

**Overview fallback below `minzoom` (#40, issue #36 G3).** A `cog-mosaic`
record whose collection carries an `overview`-role COG (`formats.md`'s
"Collection overviews") renders **that dataset** for every zoom below the
item index's own floor, instead of the 204 the row below would otherwise
answer — which is what makes one XYZ URL span z0 to native resolution. The
record's compact `"o"` sub-object (§18) carries the overview's URL, the
zoom the switch happens at, and optionally the preset to render it with;
raster-data substitutes both the dataset and the preset *before* anything
else in the render path runs, so the overview is read exactly like an
ordinary `kind: "cog"` record (its own `ReaderCache` entry keyed by its
own URL, its own timeout poisoning, the same status table). Resolution and
the preset lookup are unchanged and still happen first: an unknown preset
is a 404 below the switch zoom exactly as above it. A record with no `"o"`
keeps §18's hard floor exactly as before — the fallback is strictly
additive, and the rule is never "resample whatever the mosaic itself has".

**A step and the overview fallback (Task 7 review, R10).** A step-bearing
tile path (§2) resolves against the record's compact `"t"` (§18): the step
is the segment immediately before `{z}/{x}/{y}`, and raster-data tries the
step-less reading first, so no existing URL costs an extra manifest lookup.
Three rules govern what a resolved step then renders. (a) The **default**
step is the step-less URL — that URL's own document already *is* the
default step's — so naming it behaves identically at every zoom, overview
substitution included. (b) Any **other** step is served **its own**
overview or none at all. Where the publisher's Items each declare an
overview, the build resolves one per step and writes them to the compact
record's `o.s` (§18), and below the switch zoom that step's request
renders that step's own pixels. Where the build resolved none for a step
— a collection declaring only the one collection-level overview, an Item
that could not be read, an Item declaring no overview — the request
answers **204**. What a non-default step must never get is the DEFAULT
step's overview: that is one date's pixels answering for another under a
confident 200, which would make every quarter of a quarterly mosaic
byte-identical below the switch zoom. (Issue #108 closed the gap this
rule originally described, when the build resolved only the default
step's overview and every other step therefore answered 204.) (c) A
known step whose derived document carries no coverage for the tile answers
204, like any other empty mosaic read; a derived document that does not
load **at all** is the table's "dataset read error" 502, exactly as a
step-less record's missing root document is — the manifest advertised a
step whose document is absent, which is an upstream inconsistency worth
seeing, not a silent empty tile. An
**unknown** step, a step on a record with no `"t"`, and a path with no step
reading at all are each a 404 with the fixed body (never the step label:
this section's "never request-derived text" rule applies unchanged).

**Zoom ceiling (#40, issue #36 G3).** Above a `cog-mosaic` record's own
`maxzoom` — derived from the items' real ground sample distance (§18) —
raster-data answers 204 without opening anything. Over-zoom there is not a
rendering question but an egress one: one such tile is up to
`MAX_MOSAIC_ITEMS_PER_TILE` (8) items' worth of fresh ranged reads into
third-party COGs — one read per band of each, so up to 24 for a
three-band group — purely to upsample pixels the previous zoom already
carried. The ceiling
is enforced for `cog-mosaic` records **only**: a single-dataset COG
record's `maxzoom` stays advertised-but-not-enforced (one upsampling read
of a dataset this service already resolved, with no fan-out), and a Zarr
record's own level ladder already refuses anything its levels cannot
cover. `z > 22` remains a parse failure (404) for every kind.

The dataset URL is **never** taken from the request, and the app has no
`url`, `expression`, `bidx`, `rescale`, `colormap`, `colormap_name`,
`nodata`, `resampling`, `sel`, `sel_method`, `variable`, `group` or
`decode_times` parameter: the factories are constructed with
`layer_dependency=BidxParams` and with our own fixed dependencies.
`GET /api` must list no parameter outside `{z}`, `{x}`, `{y}` and the path
parameters.

| Case | Status | Body | `Cache-Control` |
|---|---|---|---|
| tile rendered | 200 | image bytes | `public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800` |
| `If-None-Match` matches | 304 | empty | same |
| tile outside the dataset's bounds, or wholly nodata | 204 | empty | same (the gateway's rule, §4). "Wholly nodata" is read AFTER a 4-band Zarr RGBA read is folded down to 3 bands plus a mask (issue #113, `app._drop_zarr_rgba_alpha_band`): such a store encodes absence as `alpha == 0` and declares no nodata value, so a tile that is 100% transparent has an all-false raw mask and would otherwise be encoded and answered 200 as a 334-byte blank PNG |
| zoom below the record's `minzoom` | 204 | empty | same (kind-agnostic, fix round 1, I4: a hard floor for COG and Zarr alike, never an over-zoom-out fallback for either — §18. The one documented exception is a `cog-mosaic` record carrying an overview COG, above: that is a *different dataset*, not a resampled one) |
| zoom above a `cog-mosaic` record's `maxzoom` | 204 | empty | same (#40, issue #36 G3 — mosaic records only; see "Zoom ceiling" above) |
| path not matching §2, `z > 22`, bad coordinates, unsupported extension, unknown raster ID, unknown preset, unknown step (Task 7, above) | 404 | short JSON | `public, max-age=300` |
| dataset read error, render error, read exceeding `TILE_TIMEOUT_S` (25), image over `MAX_IMAGE_BYTES` (4 MiB) | 502 | short JSON | `no-store` |
| manifest not yet loaded | 503 | short JSON | `no-store` |

A dataset whose detected CRS or band layout cannot be rendered under this
contract is a 502 like any other render error, never a contract exception:
Task 1 measured two such cases on the Italy Zarr store specifically (a
pyramid group whose CRS is wrongly auto-detected, and an RGBA array whose
render step adds a fifth band that PNG/WEBP refuse), and closing both is
Task 8/10's job, not a change to this table.

- `Content-Type`: `image/png`, `image/webp`, `application/json` (for
  `info`, the suffixless document, §2). `Content-Length` on every response with a body; omitted on
  204/304. `ETag`: strong, quoted, first 128 bits of SHA-256 of the body,
  hex (as §4 and §14).
- Every response carries `Access-Control-Allow-Origin: *`,
  `Access-Control-Expose-Headers: ETag, Content-Length, Content-Type, X-Portolan-Raster`,
  `Timing-Allow-Origin: *`, `X-Content-Type-Options: nosniff`,
  `X-Portolan-Raster: titiler/{version}`, and `Server-Timing` with
  `manifest`, `open`, `read` and `total` entries — fixed tokens and numbers
  only, never a URL, host, dataset path, preset id or upstream error text.
- `OPTIONS` → 204 with `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: If-None-Match`, `Access-Control-Max-Age: 86400`.
- Tile size is **256×256**; `info`'s self-links are built from
  `PUBLIC_BASE`, never from the function URL host (`docs/plan.md`
  component 5, and the Phase 3 check's "no `lambda-url` hostnames").
- The dataset cache is a **bounded LRU** of `DATASET_CACHE_SIZE`
  (default 32 — one band-group tile opens up to
  `MAX_MOSAIC_ITEMS_PER_TILE` x 3 = 24 readers, and at the former 8 such a
  tile evicted its own readers as it opened them; review of #111)
  open readers, never rio-tiler's or titiler's own unbounded cache; it is
  keyed by `(read_url, group, sel)` and evicts on both count and a byte
  estimate.
- raster-data holds the raster manifest only, and emits no `X-Portolan-Build`.
- **A raster 5xx can be replayed from CloudFront's error cache for up to
  5 s**, whatever `Cache-Control: no-store` says, exactly as 4 records for
  the gateway: `errorResponses` maps `500/502/503/504` to a 5 s TTL at the
  DISTRIBUTION level, so it covers every origin behind it, raster-data
  included. A tile that 502s once can therefore answer 502 to other
  requesters for the same path for those 5 s (review of #111 -- the
  mechanism predates this change; only its absence from this section
  did).

**Latency honesty (Task 1 R3/R5).** This phase's binding bound is the Phase
3 check's hard ceiling, `TILE_TIMEOUT_S` (25 s): every advertised tile must
answer inside it, and Task 1 measured the slowest real one (the no-pyramid
FTW features store at its only legal zoom) at 22.5 s — inside the ceiling,
but by under 3 s. The spikes table's `Zarr ≤ 4 s p95` figure is
**aspirational, not binding**: every FTW store measurement missed it (6.6 s
best case), because `zarr`'s sharded chunks are read close to whole-shard
rather than partially (64 MiB–1 GiB per tile, Review Focus 4); only the
Italy store, once warm, meets the 4 s figure. Treat `TILE_TIMEOUT_S` as the
contract; treat 4 s as a target this phase does not yet hit for every store.

## 18. Raster records, presets and `manifest/raster.json`

`manifest/raster.json` is the runtime manifest, written by the sync job,
read by raster-data at cold start and refreshed every `MANIFEST_REFRESH_S`
(60) in the background — the same contract `gateway.json` has (§3), with the
same "a refresh failure keeps the last good copy" rule.

**Published last, never before the documents it references.** Like
`manifest/gateway.json` (§3), `manifest/raster.json` is uploaded in
`publish.py`'s late manifest phase — after every ordinary object of the run,
in the order `manifest/full.json`, `manifest/raster.json`,
`manifest/published.json`, `manifest/gateway.json` — so the engine's 60-second
refresh can never pick up a manifest that advertises a mosaic shard, per-step
root or per-preset TileJSON this run had not finished uploading. A refused
delete guard does not change this: it withholds the deletions and nothing
else, so the late manifests are still published and the invalidation for
what was uploaded is still created (exit code 3 plus a warning naming
`--force` still report the refusal, and the withheld keys stay deletion
candidates for the next run).

**Read via S3, never through the public edge (final review, C1).**
`manifest/raster.json` is not reachable at `PUBLIC_BASE` -- the edge's own
route allowlist (§2/§5) never forwards `/manifest/*`, and the site bucket's
own policy denies CloudFront too, the same closed posture `manifest/
gateway.json` already has (§3). raster-data therefore reads it with a
plain `s3:GetObject`, SigV4-signed by boto3's default credential chain,
through the execution role's own narrowly-scoped grant (`infra/lib/
raster-data-stack.ts`: exactly this one key, never `grantRead`, never
`s3:*`, never a wildcard resource) -- `RASTER_DOCUMENTS_BUCKET` +
`RASTER_MANIFEST_KEY` configure this in production; `RASTER_MANIFEST_URL`
(a `file://` or `https://` URL) is the dev/test-only alternative (`bin/
local.py`, this engine's own test suite), the two access modes mutually
exclusive. Per C3 below, a `cog-mosaic` record's own mosaic documents are read
the SAME way, from the SAME bucket, through the SAME execution role's
grant, extended to cover them (`raster/{id}/mosaic.json` and, since #42's
quadkey-prefix sharding, `raster/{id}/mosaic/{prefix}.json` -- two S3
`Resource` globs, since a shard key never ends in the literal
`mosaic.json`) -- engine-internal exactly like the manifest, never
documents the public edge forwards either. Shape:
`{"schema": 1, "generated": "…", "rasters": {"<raster ID>": {"u": read_url,
"k": kind, "a": asset_key, "v": variable, "c": crs, "b": bounds,
"z": [minzoom, maxzoom], "l": levels, "o": overview, "t": time axis,
"p": {preset id: compact preset}}}}`, short keys for size as §3 does. Budget: **≤ 2 MB uncompressed for 1,000
raster records** (measured in Task 3 step 5; 600 records is the expected
Phase 3 number).

**`"a"` is polymorphic (task-7 brief).** For every record that predates
band groups it is `asset_key` verbatim, a bare string. For a band-group
record it is the ordered `list[str]` of the group's asset keys, in the
same composite order (`mosaics.mosaic_for`'s own `asset_keys`) the
mosaic document's root `assets` array names -- reused rather than given
its own short key, since it costs no manifest bytes beyond what the key
already held for a single asset, and a reader already has to branch on
its JSON type to read `items`/`assets` the same way.

**Compact preset shape (fix round 1, I1; `"f"` added by task-10 brief).**
Each value of `"p"` above is a single-letter-keyed object, exhaustively:
`"i"` bidx (the band-index list), `"r"` rescale, `"m"` colormap (the
explicit map), `"n"` colormap_name (a named colormap), `"d"` nodata, `"s"`
resampling, `"e"` sel (the Zarr `time`/`band` pin dict, `null` for a COG
preset), `"f"` color_formula (rio-tiler's render-time colour stretch,
e.g. `"gamma rgb 0.55"` -- applied by the engine AFTER `"r"` rescale; a
non-empty string or the field is dropped entirely, never a guess at the
formula's own grammar, which stays rio-tiler's). A key with an empty/null
value is omitted rather than written `null`, as §8's style `sources`
entries already omit an empty `attribution` rather than write it. `title`
and `source` do **not** survive into the compact form:
both are display-only (the catalog page and `full.json` already carry
them), raster-data never reads either to render a tile, and the 2 MB/1,000-
record budget is tighter without them.

**Compact overview shape (#40, issue #36 G3).** `"o"` is present only on a
`cog-mosaic` record that has an overview fallback, and is
`{"u": the overview COG's own URL, "z": the zoom raster-data switches from
the overview to the item mosaic at, "p": the compact preset to render the
overview with instead of the request's own, "s": a STEPPED mosaic's per-step
overview map}`. `"p"` is omitted when the
record's own presets apply to the overview unchanged (the rule below).
`"s"` (issue #108) maps a step label to THAT step's own overview URL, and is
present only on a record whose time axis has at least one non-default step
the build resolved and probed an overview for — omitted entirely, never
written `{}`, exactly as `"p"` and `"t"` are. `"u"` is the DEFAULT step's
own overview (the dataset a step-less URL renders, R10(a)), so the default
step never appears in `"s"`; `"z"` and `"p"` are shared by every step. A
non-default step with no `"s"` entry answers R10(b)'s 204 below the switch
zoom rather than the default step's pixels. Every URL in `"s"` is
**distinct**, and distinct from `"u"`: a step whose resolved overview
repeats another step's, or the default's, is refused its entry at build
time, because one COG cannot be two dates' own pixels and answering
several steps from it is the stale-pixels failure R10 exists to prevent.
A publisher's Items declaring a relative `overview.tif` while sitting as
flat siblings is the layout that produces it. `"z"`
is the item index's own `minzoom` — which is *not* the record's `"z"[0]`
for such a record: with an overview behind it, the record's own `minzoom`
is **0** (§18's kind-agnostic meaning, "the lowest zoom this record serves
anything at"), so every document built from it — its static per-preset
TileJSON (§8), its WMTS `TileMatrixLimits` (§15), its OGC collection (§16)
and the engine's own `tilejson.json`/`info` (§17) — advertises the whole
range from z0 without any of them needing to know about overviews.

**Compact time axis shape (Task 4).** `"t"` is present on a record that
carries a time axis (§6's `steps`/`default_step`/`step_urls`, kind-
agnostic exactly as there) and is **omitted entirely** from a record with
no axis — never written `null`, the same rule `"o"` and every presence-
gated key in this shape already follow. Its shape is
`{"s": steps, "d": default_step, "m": step_urls}`: `"s"` and `"d"` are
`steps` and `default_step` verbatim (the same step labels, oldest first,
and the same default), and `"m"` is `step_urls` — present only on a time
**SERIES** (whose record is `kind: "cog"`, per §6's one exception), and
omitted on a stepped `cog-mosaic`, whose per-step URL raster-data derives
from the record's own `"u"` instead of a url map (`mosaics.
step_document_key`). Precisely (Task 7 review, R12 — the looser earlier
wording, "one path segment deeper than the root document key `"u"` already
names", read as though `"u"` were a bare root and cost a task a wrong
derivation): a stepped record's `"u"` is **the default step's own
document**, `raster/{id}/{default}/mosaic.json`, because §6 publishes no
document at such a record's bare root key. So raster-data derives a
requested step's document by **substituting the step for that trailing
default segment** — which makes naming the default step the identity — and
a `"u"` that does not end in `/{default}/mosaic.json` (naming `"d"`, the
record's own compact `default_step`) resolves to no step at all (a 404,
never an invented URL).

**The per-record byte bound, and how a time axis meets it (ruling R14).**
One compact record is capped at `documents.MAX_RASTER_RECORD_BYTES`
(65,536) so that no single record can make `manifest/raster.json` itself
unwritable against §8's per-document limit. A time **series** is the shape
that reaches it: `"m"` carries one publisher href per step, so a few
hundred steps of real-world URL lengths is past the cap on the url map
alone. Such a record is **trimmed, never skipped**
(`documents.trim_raster_time_axes`, run on the FULL record before
`full.json`, the per-preset TileJSONs (§8), WMTS (§15) and OGC (§16) are
written from it, so that all four and the engine see one axis): steps are
dropped from the **oldest** end, `steps`, `step_urls`, a stepped
mosaic's `step_mosaics` (the per-step documents §6 publishes) and its
`step_overview_hrefs` (§18's `o.s`) in lockstep, until the compact form
fits — so everything still advertised is still servable. `o.s` is in that
list for a sharper reason than coherence: its entries are pure compact
weight, so omitting it would leave the loop shedding each label while
keeping that step's ~200-byte overview URL. A wide axis of long hrefs
would then be ground step by step to nothing, STILL not fit, and be
removed whole — a record lost for bytes no reader could ever have
requested. `default_step` is the newest step (§6) and therefore never
moves, nor does the `read_url` that names it. One warning names the
record and how many steps were dropped. Skipping the record instead was
the bug this rule fixes: the compact record vanished while the full one
stayed, and TileJSON, WMTS and OGC went on advertising a record and an
axis the engine had never loaded — advertise-then-404. An axis of one step
is never trimmed away (the record's own `read_url` names it), which is
where the loop stops when trimming cannot close the gap — a label costs a
few bytes while steps remain, so an oversize that is not step-driven (an
oversized classification colormap in `presets` is the live cause) is
ground down to that one step first, and then removed whole.

A **renderable** record (§6/§18: one with at least one preset) that is
still over the cap when there is nothing left to trim is **removed from
`full["rasters"]` in that same pass**, with one warning naming the record,
its byte size and how many steps the trim dropped on the way. So
`full.json`, that record's per-preset TileJSONs
(§8), its WMTS layer (§15), its OGC collection (§16) and
`manifest/raster.json` stop advertising it together: the alternative —
skipping it from the runtime manifest alone — is the same
advertise-then-404, made permanent, since the record does not shrink on
its own and every nightly sync repeats it. A record with no preset is not
removed: nothing advertises it anyway, and the catalog index's
`rasters_unrenderable` array still has to name it and why — it keeps
whatever axis the trim left it, and that trim is warned about exactly as a
record that ended up under the cap would be, since dropping steps without
saying so is the same unrecorded mutation.
`build_raster_manifest`'s own per-record cap check therefore becomes a
pure assertion — it can only fire on a `full` that never went through this
pass, and its warning says so.

**Raster ID collisions.** Task 3's `collisions()` (Review Focus 3) detects
two independent cases, both resolved before any document is written,
neither ever a tie-break: (a) raster-vs-raster — a raster ID that is also
another raster record's ID plus one more segment (the optional
asset/variable segment makes two different manifest keys look alike);
both losers are excluded with a warning. A raster ID whose own last
segment happens to equal one of its own presets' ids is **not** a
collision (ledger ruling 2026-12-07 (self-collision)): §17's two-lookup
rule always resolves the full id on lookup 1 before any shorter-prefix
reading is even tried, and the route's shape (tile vs tilejson vs info)
keeps that resolution unambiguous regardless of the coincidence — so
only the genuine two-record prefix case above ever excludes. (b)
raster-vs-**tileset** (fix round 1, C2; broadened,
final polish) — **any** raster ID, at any segment depth and with or
without an asset/variable suffix, whose full string equals any **tileset**
ID's full string (§1) — including when the tileset side of the match is
itself archive-stem-suffixed (§1's multi-archive case) — is a collision:
the collection carries both a PMTiles archive and a COG/Zarr asset that
happen to stringify identically, and the **tileset wins** — the raster
record is excluded with the §8 warning. A tileset already owns that key's
`/vector/...` route and, more pressingly, the shared
`ogc/{catalog}/collections/{collectionId}/index.json` site-bucket key
(§16) that an uncaught collision would have both document families write
to, one silently overwriting the other. §8's one-item write semantics
apply: either exclusion costs only that one raster record, never the run.

**The preset ladder, in order** (ported from
`portolan-browser/src/utils/renders.js`, so the service and the browser
agree):
1. `sources/overrides.yaml` → `rasters.{raster ID}.presets` (admin, wins
   over everything);
2. STAC `renders` on the collection (the key becomes the preset id verbatim;
   measured ids in the live registry today: `classes`, `years`, `fwi`,
   `overview`, `classification`, `forest-class`, `forest-cover`,
   `forest-types`, `profundidad`, `frp`, `band-1`…`band-7`,
   `probability-1`…`probability-7`, `semantic_2class_mask`,
   `semantic_3class_mask`, `instance_mask`, `decode_boundary_mask`,
   `decode_distance_mask`, `field_density`, `confidence`, `default` -- the
   last of these is exactly why §1's reservation is narrowed (final
   review, I5): this measured id is a real publisher `renders` key, not
   an invented one, so this rung keeps it rather than dropping it);
3. `classification:classes` → one `classes` preset with a colormap built
   from the class list;
4. a `*.classes.parquet` sidecar asset (role `metadata`) → one
   `classes` preset with a class table and an RGB colour map read from the
   sidecar's `Value`/`CLASSNAME`/`Red`/`Green`/`Blue` columns (confirmed
   against the one sample file Task 1 R6 measured; amend this bullet if
   Task 4's full survey of the 512 sidecar assets finds a varying column
   schema — fix round 1, M1). This **extends the ladder from five rungs to
   six** (fix round 1, M2: it runs fourth, immediately after `classes` —
   not literally the sixth try), ranked ahead of the generic 8-bit-RGB and
   statistics-colormap rungs below, and is not a non-goal: Task 1 R6
   measured it as the only path that reaches `california-state-geoportal`'s
   512 collections (90% of the 572 total COG collections), against 29–39
   reachable through STAC `renders`/`classification:classes` alone, and
   confirmed the sidecar is cheaply and reliably readable with `duckdb`
   over HTTPS (one small range read, sub-second). `LADDER = ("override",
   "renders", "classes", "classes_sidecar", "rgb", "statistics")`.
5. a 3- or 4-band 8-bit dataset → one `natural` preset with `bidx [1, 2, 3]`
   (final review, nit: matches `presets.py`'s own docstring/literal value
   exactly -- a 4-band dataset's own 4th/alpha band is never included);
6. a single band with `statistics` → one `default` preset with `rescale`
   from the statistics and `colormap_name: viridis`.

**A band group's `asset_key` (task-7 brief/review) is its FIRST key for
every rung above that reads one** (`renders`, `classes`, `statistics`,
and `no_rung_can_match`'s own metadata check below) — never the whole
group, and never per-band. The bands of a group share one grid/
resolution by design (Task 2 validates every key against the
collection's own `item_assets` before a group is ever built), and a
band group earns a preset almost exclusively through its own
`overrides.yaml` entry (`no_rung_can_match`'s gate already requires a
non-empty override for one to be built at all) — the `override` rung,
which never reads `asset_key`, is what actually renders it. So the
first-key entry only ever feeds validation metadata for the other
rungs; it is not, and must not become, per-band preset inference (that
would be new scope, left to a later task).

No rung matching means **no presets, no tiles, no TileJSON, no WMTS layer
and no OGC collection**, and the catalog page says which field is missing.
Note the gap this leaves between points 5 and 6: `rgb` takes 3 or 4 bands
and `statistics` takes exactly one, so an asset with **2 bands** — or 5 or
more — matches neither at any dtype. `ftw-global-data-2e`'s nine year
collections are exactly that (2-band uint8 field-interior/field-boundary
probability, no `renders`, no `classification:classes`, no sidecar), so
each built a 14,593-item mosaic that could never serve a tile. Two rules
follow, neither of them a new rung:

- an item-level mosaic candidate whose collection METADATA proves no rung
  can match (`presets.no_rung_can_match`) is refused **before its scan**,
  with one warning naming the collection, the asset and the band count.
  Deliberately conservative — a **non-empty** `presets` override, a
  classes sidecar, `renders`, `classification:classes`, or a declared band
  count of 1, 3, 4 or none at all all keep it buildable — so wrong
  metadata costs a build, never a servable mosaic. Two things that look
  like they should and do **not**: `mosaic: true` opts an id into being
  BUILT and says nothing about how to render it, and `presets: {}` earns
  nothing from `from_override`, so neither buys a scan that still serves
  nothing (the warning names the `rasters.{raster ID}.presets` key that
  would). Per-band `statistics` does not either, on an unservable count:
  `from_statistics` requires `band_count == 1`, so it cannot earn that
  rung on a 2-band or 5+-band asset however complete it is;
- a mosaic that was built and still earns nothing produces one warning
  carrying its item count and the ladder's own missing-field reason, and
  every run logs `raster records catalog=... built=N written=M` per
  catalog (`manifest.log_raster_record_invariant`), at WARNING when the
  two differ. The reason used to live only on the record, so a run could
  publish nine unservable mosaics and report nothing at all.

**Item-level COG mosaics (`kind: "cog-mosaic"`, Task 17 of the plan).**
Opt-in through overrides (`rasters.{catalog}/{collection path}/mosaic/
{asset key}.mosaic: true` in `sources/overrides.yaml` — the literal
`mosaic` segment is required, not decorative: without it, a mosaic's id
would be exactly that collection's own ordinary raster id plus one
segment, which the §18 raster-ID collision rule below rejects as
ambiguous for the engine's own two-lookup route resolution; measured live
against `copernicus-dem/glo-30-2024-1`, whose own top-level `overview`
COG asset — its collection's only other raster candidate — gets exactly
that bare id), for the large grid catalogs whose collection-level asset is
a national/continental overview rather than per-item COGs.
`copernicus-dem/glo-30-2024-1`, `glc-fcs30d` and `gwl-fcs30d` get item-level
mosaics this phase. NAIP (`nthh-data-publications`, 245,554 items) does
**not**: it is refused by `mosaics.MAX_MOSAIC_ITEMS` before a
document is even built — NAIP serves its collection's own national
overview COG only (`kind: "cog"`), with item-level NAIP depth an explicit
opt-in follow-up for a later phase.

**That last sentence no longer holds (#42, issue #36 G5).** Document size
stopped being NAIP's gate when `mosaic.json` was sharded by quadkey
prefix: the same 245,554 items measure 24,788,168 bytes as one document
(2.95x the 8 MiB cap) and at most 3,136,777 bytes per shard at
`prefix_len` 5 — 20 shards, a 354-byte root (measured against the real
`naip.parquet`, `tests/test_mosaics.py`'s marked `network` test).
`MAX_MOSAIC_ITEMS` is accordingly now a tunable policy ceiling
(1,000,000) about what one sync RUN can afford — scan time and transfer
over a remote mirror, this process's own memory for one scan's rows, and
the bytes each payload adds to `manifest/full.json` — not about what one
document can hold. What still keeps a national NAIP mosaic from being
advertised is everything else: its collection declares no `item_assets`
entry with a COG media type, so auto-detection (G2a) proposes no
candidate at all; its time dimension needs per-slice mosaics (#43); and
at `MOSAIC_QUADKEY_ZOOM` 8 a 0.0625° scene grid indexes roughly 380 items
per quadkey against a `MAX_MOSAIC_ITEMS_PER_TILE` of 8, so per-tile
item SELECTION — not document size — is the next real limit for a
collection that dense.

**Collection-declared mosaics (#39, issue #36 G2a — amends the paragraph
above's "opt-in through overrides" to "opt-in through the collection's own
metadata, with overrides as the escape hatch").** A mosaic candidate is now
auto-detected from signals `portolan-spec` already mandates, so a
spec-conformant imagery catalog needs no entry in this repo's `sources/` at
all. A collection qualifies when it carries both:

- an **item mirror** — `mosaics.items_asset_href`, which resolves an asset
  with role `collection-mirror` **and** type
  `application/vnd.apache.parquet` first (`formats.md`'s own "Item mirror"
  MUST, whatever the asset is keyed), and only then falls back to the first
  of `mosaics.ITEMS_ASSET_KEYS` present by key, regardless of role or type
  (the pre-#39 lookup, kept: 3 of the 5 catalogs surveyed for #36 key their
  mirror correctly but role it wrongly, `nthh-data-publications/naip`'s own
  `quads`-keyed mirror among them); and
- at least one `item_assets` entry whose `type` starts with
  `rasters.COG_TYPE_PREFIX` (`image/tiff`).

Each such `item_assets` key becomes one candidate at the same
`{catalog}/{collection path}/mosaic/{asset key}` id the override form
already used (`mosaics.candidates_for` × `manifest._mosaic_targets`), with
the key sanitized by `rasters.sanitize_asset_key` exactly as every other
raster ID's asset segment is — §1's asset-key-grammar bullet's dot-collapse
clause included, so a depth-band key like `b0cm..20cm` lands at
`b0cm__20cm`, never at a segment the edge 404s on. Nothing here reads a
catalog or collection id, so no catalog is ever special-cased. Two
`item_assets` keys that sanitize to the same segment (`my data` and
`my-data`, or a `b0cm..20cm`/`b0cm__20cm` pair) are one id: `manifest.
_mosaic_targets` keeps whichever sanitizes to it first in collection order
and warns naming the loser's own catalog/collection/asset key, never
dropping either silently.

Every existing gate still applies, and one is extended: an items table over
`mosaics.MAX_MOSAIC_ITEMS` is refused inside `mosaic_for`; `deny.yaml`'s
catalogs/collections are gone before detection runs and its `hosts` gate
each resolved item href; and `rasters.MAX_RASTERS_PER_CATALOG` (1,000) now
caps mosaics too, counting the catalog's ordinary probed records as
`rasters.cap_per_catalog` does — auto-detection can propose far more
mosaics than an admin ever typed by hand. Over the cap, a catalog's
remaining candidates are dropped in raster-ID order with one warning.

`sources/overrides.yaml`'s `rasters.{id}.mosaic` becomes **three-state**:
`true` still builds an id auto-detection could not find (the escape hatch —
a mirror with neither the role nor a known key, `item_assets` with no media
types), `false` **suppresses** one it did find, and the key's absence means
neither. A `mosaic: false` that matches nothing this run is reported, the
same way `deny.yaml`'s own unmatched entries are.

**Item-level mirror detection (multi-asset RGB mosaics, task 3).** A
`mosaic: true` override id takes one of two forms, and
`manifest._override_mosaic_target` tries them in this order:

- `{catalog}/{collection path}/mosaic/{asset segment}` — the
  collection-level form above, scanning the collection's own item mirror
  (`mosaics.items_asset_href`);
- `{catalog}/{collection path}/{item id}/mosaic/{asset segment}` — the
  **item-level** form, for a collection whose real unit of publication is
  a period (`sentinel-2-quarterly-cloudless-mosaics`' quarters): each
  period's own `items.parquet` and overview COG are declared on that
  period's **Item**, not on the collection. The item id is one segment,
  sits before the literal `mosaic` segment, and must already satisfy this
  section's own segment grammar — `ids.is_valid_segment` and at most
  `rasters.MAX_ASSET_KEY_LENGTH` (64) characters, checked before any
  lookup or request, because that segment reaches the raster ID and so
  every URL the catalog index advertises. (An id is never *sanitized*
  into shape here: `mosaics.item_hrefs` keys items by their JSON's
  filename stem — `name.rsplit(".", 1)[0]`, the LAST dot only — so a
  hive-named `quarter=2025.Q4.json` offers the stem `quarter=2025.Q4`,
  which is refused with a warning (the `=` is outside
  `ids.is_valid_segment`) rather than silently renamed to something the
  publisher does not link.) The longest matching
  collection path wins, so one collection cannot claim another's ids.
  The item id in the override's own id names this target's **anchor**
  Item only — it never moves once declared — while the record's derived
  step axis (below, and task-11) can extend past it as the publisher
  adds periods, so `default_step` and the anchor segment are two
  different things that usually, but not always, agree.
  Such a target scans the mirror that Item declares
  (`mosaics.item_mirror_assets` — role `collection-mirror` with the
  parquet type first, then `mosaics.ITEMS_ASSET_KEYS` or the key `data`,
  every one of those key fallbacks *requiring* the parquet type, unlike a
  collection's key-only fallback), never the collection's, which for
  this shape holds some other period's table or none. The **same** Item's
  overview COG (role `overview`, an `image/tiff` type) is read from that
  one document at the same time and carried on the target, so attaching a
  per-item coarse-zoom fallback never fetches the Item twice. A
  collection-level target carries neither, and resolves the collection's
  own mirror and overview exactly as before.

**An Item document is fetched only for an item id an override names.**
Detection reads the collection JSON the crawl already holds and nothing
else; the item-level form adds one `rel="item"` lookup
(`mosaics.item_hrefs`) and **one GET per Item named by at least one
override id**, through the same https-only, timeout, size-capped reader
as the crawl (`manifest._fetch_item_document`). Both the link map and the
document are memoized for the length of one `_mosaic_targets` call
(`manifest._ItemDocuments`), so two band groups on one quarter are two
records and one request, and a failed read is not retried — never across
runs, since a publisher may have changed the document. An id whose item
the collection does not link, or whose item segment is not a legal one,
is skipped before any request; an unreachable, non-mapping, or
mirror-less Item is skipped with a warning and costs that id alone, each
id getting its own warning (§8).

An override's `assets:` (the ordered band group) is checked against the
collection's declared `item_assets` **before**
`mosaics.band_group_segment` runs, and the group must synthesize
precisely the id's own last segment — a band the collection does not
declare, a segment collision, an over-long join, or a mismatch between
the synthesized segment and the id drops the group with a warning rather
than serving a band group at a path nobody wrote. This applies to both id
forms.

**Host allowlist for mosaic item hrefs (#39, issue #36 "Host safety").**
`deny.yaml`'s `hosts` is a denylist, which is the right shape for a
collection-level asset an admin has seen; up to `MAX_MOSAIC_ITEMS`
(1,000,000 since #42) rows of
third-party parquet no admin reads are different in kind, so they also get
an **allowlist** (`mosaics.item_host_allowlist`, applied in `mosaic_for`
alongside — never instead of — the existing https/denied-host gate). The
allowed set is derived from this run's own crawl, never hardcoded: every
`https` host of a catalog entry's own href, of a collection's own href, and
of every href those collections already hand to the probe or the gateway
(their PMTiles archives, styles, COG/Zarr/metadata assets and their STAC
documents' own `assets` — which is where the item mirror and the collection
overview live, so a publisher whose items sit beside their own mirror needs
no override). An operator adds a host with a top-level `mosaic_hosts:`
entry (`{host, reason}`, `deny.yaml`'s own entry shape and the same exact,
never-suffix hostname matching). A refused row is skipped exactly like a
denied one and folded into one summary warning per `mosaic_for` call,
naming at most `mosaics._MAX_REPORTED_HOSTS` (5) of the distinct hosts it
refused. The allowlist is derived from the **whole** crawl even under
`build --catalog x`, so a partial build publishes the same mosaic documents
a full one would.

**A mosaic's preset probe (#39, issue #36 G2b).** A `cog-mosaic` record is
not one probed dataset, so the preset ladder used to run against
`manifest._NEUTRAL_MOSAIC_PROBE`, which can never match the probe-shaped
rungs (`rgb`/`statistics`, points 5/6 above) — and plain RGB aerial imagery
has no `renders`, no `classification:classes` and no sidecar for the
earlier rungs to read, so its mosaic reached `presets: {}`, which this
section reads as "no presets, no tiles, no TileJSON, no WMTS layer and no
OGC collection". The ladder now runs against the `CogProbe` of ONE
**representative item COG** instead: the first href of the built
`mosaic.json`'s own `items` (so, the `ORDER BY id` scan's first surviving
row — as deterministic as the document itself), probed in its own
`probe.probe_many_rasters` batch after the mosaic documents exist, sharing
this run's one `Limiter` and wall-clock deadline. For a **band group**
— `items` a dict of per-band arrays rather than a flat list — the
representative is the FIRST BAND's first href instead: `items[assets[0]][0]`,
read from the mosaic DOCUMENT's own declared `assets` (band order), never
the record's own `asset_keys`, which is the `overrides.yaml` entry's
spelling and is not guaranteed to agree on order. One item is assumed
representative of a uniform scene grid; a missing or failed probe falls
back to `_NEUTRAL_MOSAIC_PROBE` (the pre-#39 behaviour), and rungs 1 and 2
(`overrides.yaml`, then the collection's own `renders`) still outrank
whatever it finds.

**A mosaic's zoom range: the overview fallback and the GSD-derived
ceiling (#40, issue #36 G3).** A mosaic used to serve z(item floor)–z22:
nothing at all below its floor (§17's 204) and pure upsampling above its
items' real resolution. Both ends are now real. Three fields on the
`full.json` record carry it — `mosaic_minzoom` (the item index's own
floor, which `minzoom` used to be and which is now where the engine
switches datasets), `overview_href` and `overview_preset` — plus, on a
STEPPED item-level mosaic, a fourth: `step_overview_hrefs`, the
non-default steps' own overviews keyed by step label (issue #108, §18's
`o.s`). §18's compact `"o"` above is their serialized form.

*The overview dataset.* `mosaics.overview_asset_href` resolves the
collection's own overview COG by **role** (`overview`) and media type
(`rasters.COG_TYPE_PREFIX`), never by key: of the two registry
collections that carry one today, `glc-fcs30d` keys it `overview` and
`gwl-fcs30d` keys it `overview-2022` (both roled `["visual",
"overview"]`). Several conformant overviews resolve deterministically —
the canonical key `overview` first, then the lexicographically greatest,
which for the real `overview-{year}` convention is the most recent. The
resolved href passes the SAME `rasters._cog_skip_reason` gate (https,
`deny.yaml` hosts) a collection-level COG asset gets; the mosaic host
*allowlist* is not applied to it, because `mosaics.item_host_allowlist`
reads the collection's own `assets` to build that allowlist, so an
overview href is a member of it by construction.

*The item-level branch (task-11).* A collection whose real unit of
publication is a period — `sentinel-2-quarterly-cloudless-mosaics`'
quarters — declares no collection-level overview at all; each quarter's
own Item carries its own `overview`-role COG instead
(`mosaics.item_mirror_assets`). For such a mosaic the overview is
resolved from an Item, never `overview_asset_href`, and it MUST be the
record's own `default_step`'s Item, not the `overrides.yaml` id's own
anchor segment: `default_step` is `steps[-1]`, which moves with the
publisher (a newer quarter declared, or a transient build failure
shifting it), while the anchor is frozen to whatever Item the override
happened to name. Once the two diverge, the overview is re-resolved from
the default step's own Item document; if that Item is not linked, cannot
be read, or declares no overview, the record gets none at all rather
than the anchor's mismatched one — serving a stale quarter's pixels under
a step-less 200 is exactly what R10 (§17) exists to prevent. The same
`_cog_skip_reason` gate and allowlist-by-construction rule above apply
to either branch identically.

*When it is used at all.* Only when its own probe succeeded AND it is a
real cloud-optimized COG — internal tiling and at least one overview
level, `rasters.records`' own `is_confirmed_cog` rule. That gate is not
ceremony: this dataset's whole job is being read at z0–z8, and a
pyramid-less GeoTIFF read there is the whole-file fetch §17 exists never
to issue. Any failure leaves the record with no `overview_href` at all,
one §8 warning, and §17's hard floor exactly as before.

*The overview preset rule (the band-mismatch case).* An overview is not
the same raster as the items it stands in for: measured live
(2026-12-14), `gwl-fcs30d`'s items are single-band uint8 classification
COGs while its `overview-2022.tif` is 4-band uint8 RGBA in EPSG:3857, so
that record's own `classes` preset — a 256-entry colormap on band 1 —
applied to the overview would render its red channel through a land-cover
palette. So, decided once per record at sync time from the two probes
(never per request, and never by the engine reading a dataset's
properties — §17's "a named preset, never a query string"):

- **same shape → same preset.** When the overview's probe reports the
  same `band_count`, `dtype` and `nodata` as the mosaic's own
  representative item COG (the one G2b already probes — for a band
  group, the FIRST BAND's first href, never a whole-group probe, so a
  multi-band overview is compared against a single-band item and
  practically never matches), every preset parameter (`bidx`, `rescale`,
  `colormap`, `nodata`) means the same thing on both datasets, and
  raster-data renders the overview with whichever preset the request
  named. `nodata` is part of the test because a preset's own `nodata` is
  a pixel VALUE: an override tuned to the items would punch holes in an
  overview that uses a different sentinel, or paint that sentinel as
  data. `overview_preset` stays `null` and `"o"` carries no `"p"`, so a
  colormapped DEM or land-cover mosaic looks the same above and below the
  switch zoom.
- **different shape → one neutral treatment.** Otherwise the record
  carries a single preset derived from the overview's OWN probe through
  this ladder's existing `rgb` rung (point 5: `natural`, `bidx [1, 2,
  3]`, for a 3-/4-band 8-bit overview — which is what a `visual`-roled
  overview is), and every preset's below-floor tile renders with that. A
  4-band overview's own alpha/NIR band is never read as a fourth tile
  band, exactly as point 5 already says.
- **neither → no fallback.** An overview that is neither
  band-compatible nor RGB-renderable (a single-band float overview of a
  3-band mosaic, say) gets none: the hard floor stands, with a warning
  naming both band counts.

*One overview per collection, not per asset key (known consequence).* An
overview is a **collection**-level asset, and nothing in `formats.md`
says which `item_assets` key it depicts, so every one of a collection's
per-asset-key mosaics shares it. For a collection with one COG item
asset — `glc-fcs30d`, `gwl-fcs30d`, `st-louis-naip`, i.e. every imagery
case #36 is about — that is unambiguous. For `copernicus-dem/
glo-30-2024-1` (five item asset keys: `dem`, `hem`, `edm`, `flm`, `wbm`,
and one 4-band uint8 `overview` that visibly renders the DEM) it means
the `wbm` mosaic's own below-floor tiles show that same DEM rendering,
under the neutral treatment above, rather than a coarse water mask. The
alternative — blank below the floor — is what #36 G3 exists to remove,
and no publisher-visible signal distinguishes the two cases today;
naming the item asset an overview depicts is spec vocabulary that does
not exist yet (#36's own "Portolan-spec implications"). Revisit here if
that field lands.

*The ceiling.* `maxzoom` is `mosaics.mosaic_maxzoom` of the finest zoom
any **surviving** row of the item mirror resolves at, clamped exactly
as `mosaic_minzoom` clamps its own value (never above
`rasters.MAX_RASTER_ZOOM`, never below the record's own `minzoom`, which
would leave an empty range). Per row, `mosaics.zoom_for_gsd` reads
`gsd` — which STAC defines in **metres**, whatever the item's CRS — else
`proj:transform[0]`, a pixel width in the item's own CRS units, paired
with `proj:code`; `probe.zoom_from_gsd` then converts it, at that row's
own centre **latitude**, since a WebMercator tile's ground resolution is
`circumference · cos(latitude) / (256 · 2**zoom)` and a collection
spanning -60°–80° has no single latitude.

That latitude enters in **both** places or neither (review of #40): the
ground resolution above, *and* the degrees→metres conversion of a
geographic `gsd`, because a degree of longitude shrinks with the same
cosine. So a **metre** gsd resolves one zoom earlier the further from the
equator it sits (30 cm at 38.6°N → z19, where a z19 pixel covers 23 cm —
#36's own table), while a **degree** gsd resolves at one
latitude-independent zoom, `round(log2(360 / (256 · gsd)))`, because a
degree pixel and a WebMercator pixel are stretched by the same factor
everywhere. Applying the cosine only to the resolution — the first cut of
#40 — gave `gwl-fcs30d`'s 0.000269° items z11 above ~60°N instead of the
z12 they resolve at, and the engine's own ceiling would then have refused
real pixels across the northern half of that collection.

The *finest* surviving row
sets the ceiling (the mosaic can genuinely show it, so refusing above
the coarsest would hide real pixels), and a row refused by the href gate
never raises it. Whichever of the three columns the mirror actually
carries is added to the one `ORDER BY id` scan `mosaic_for` already runs
(`mosaics._present_columns`, since naming an absent column would fail
the whole scan) — no extra query, no extra request. A mirror with none
of them, or nothing usable in them (null, non-numeric, zero, negative),
keeps the pre-#40 `MAX_RASTER_ZOOM`. Measured live (2026-12-14):
`gwl-fcs30d`'s mirror carries `proj:code`/`proj:transform` (0.000269°,
i.e. 30 m → z12); `glc-fcs30d`'s carries neither and so keeps 22;
`nthh-data-publications/naip`'s carries all three.

**`mosaic.json`'s exact shape** (review round 1, I1 — byte-exact, in
`lookup.json`'s own §8 house style, from `sync/src/portolan_tiles_sync/
mosaics.py::mosaic_for`, SPLIT into a root and its shards by
`mosaics.shard_mosaic` since #42 — the field list below describes the
payload `mosaic_for` builds, and the split that publishes it follows
it):
```
{"quadkey_zoom": int, "minzoom": int, "maxzoom": int,
 "bounds": [west, south, east, north],
 "items": ["<resolved href>", …],
 "tiles": {"<quadkey>": [<index into items>, …]},
 "item_count": int}
```
`items` is **polymorphic**, and `assets` appears only in its second
form. A mosaic of ONE asset key — every mosaic that predates band
groups — holds the flat array above and carries no `assets` key at all.
A mosaic of a BAND GROUP (several keys, in composite order) holds
instead one equal-length array per band, keyed by the RAW STAC asset
key, plus a sibling `assets` naming the band order:
```
 "items": {"<asset key>": ["<resolved href>", …], …},
 "assets": ["<asset key>", …],
```
- `quadkey_zoom`: `mosaic_for`'s own `quadkey_zoom` argument, written
  verbatim — the zoom every `tiles` key's quadkey string is ACTUALLY
  encoded at (never the request zoom; §17's "Mosaic resolution"
  paragraph's ancestor-quadkey lookup at serve time is unaffected by
  this), so this field is never merely descriptive of a global
  constant. A collection- or item-level target `_mosaic_targets` builds
  with no override, and every call site that predates task 6, still
  gets `mosaics.MOSAIC_QUADKEY_ZOOM` (8) — unchanged. An
  `overrides.yaml` `rasters.{id}.quadkey_zoom` entry (8–14, validated at
  parse time) instead raises THIS ONE record's own floor, both here and
  in `minzoom` below (`mosaic_minzoom`'s own `floor` keyword, same
  default): the global constant itself never moves, and every other
  record's document is unaffected (task 6).
- `minzoom`/`maxzoom`: `mosaic_minzoom(item_bbox)` / `mosaic_maxzoom`
  of the finest surviving row's own GSD-derived zoom (the paragraph
  above; `rasters.MAX_RASTER_ZOOM`, 22, when the mirror carries no
  usable resolution column) — the same `z` pair shape a non-mosaic COG
  record carries, nothing mosaic-specific — where `item_bbox` is the
  FIRST surviving row's own bbox hit during the `ORDER BY id` scan
  below, never the whole collection's bbox. This document's own
  `minzoom` is always the item index's floor, even for a record whose
  `"z"[0]` is 0 because it has an overview: `mosaic.json` describes the
  item index, not the record's advertised reach.
- `bounds`: `[west, south, east, north]`, four floats straight from the
  parquet columns with no derived arithmetic (no float-drift surface,
  unlike `lookup.json`'s `urljoin`-version-pin concern) — the caller's
  own collection bbox when one was passed, else that same first-row
  `item_bbox` used for `minzoom`.
- `items`: every DISTINCT resolved href that carries this asset key, in
  FIRST-APPEARANCE order under
  `SELECT id, bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax,
  assets.{asset_key}.href FROM read_parquet({items_url}) ORDER BY id`
  (one such `assets.{asset_key}.href` column per key of a band group, in
  the group's own order, on this same single statement — see the
  `assets` bullet below)
  — walk those `id`-sorted rows once; append a row's resolved href
  string to `items` only the FIRST time that exact string is seen (a
  `dict[str, int]` of resolved href → its own index in `items` is the
  de-dup map every later occurrence looks up instead of appending
  again). A row with a null `id`, any null bbox corner, or a null
  `href` for this asset key is skipped entirely — it contributes to
  `items`, `tiles` AND `item_count` nowhere. A row whose bbox crosses
  the **antimeridian** (`xmin > xmax`) is skipped the same way, counted,
  and reported in one summary warning: `quadkeys_for_bbox` answers such
  a bbox by swapping the two corners, which indexes the item across the
  whole globe and poisons §17's first-wins composite for every tile in
  between, so a row no honest index can place is dropped rather than
  clamped.
- `assets` and a **band group** (several asset keys, in the order they
  composite — first key is band 1). The scan selects one
  `assets.{key}.href` column per key, in that order, on the SAME single
  `ORDER BY id` scan (never one scan per band), and a row is admitted
  only when EVERY band's href survives every gate below — the
  intersection, applied at INDEX time. A partial row is dropped from
  every band array, counted per band, and reported in ONE warning naming
  the band, because a short band array would mis-align the shared
  `tiles` index and serve one item's red with another item's green. Band
  arrays are therefore always equal in length, and de-duplication is on
  the whole group (two rows are the same item only when every band's
  resolved href matches), so `items[assets[n]][i]` is band `n` of item
  `i` for every `n`. `assets` is omitted entirely for a group of one,
  whose `items` stays the flat array — byte for byte what the live
  single-asset mosaics already hold. A group that **repeats** a key is
  refused outright, with a warning naming the repeat, at both layers:
  where the override is read (`manifest._override_band_group_keys`, so
  the warning can name the raster id carrying the typo) and in
  `mosaic_for` itself. Keying the arrays by the asset key means a repeat
  collapses into one array holding the item twice under an `assets` list
  claiming two bands — not a shape this section permits — and
  de-duplicating it silently instead would publish a two-band group
  under a three-band id. `mosaics.shard_mosaic`/`_shards_at` carry
  `assets` through the split (task-5 brief) — see the "Sharded by
  quadkey prefix" paragraphs below, which this used to note as a gap.
- Href resolution — the one step a client cannot skip or substitute
  another URL join for. A STAC item's asset href is relative to the
  **item**, and `items.parquet` does not say where the item is, so the
  base comes from the collection's own `rel="item"` links
  (`mosaics.item_bases`): each, resolved against the collection's href,
  names one item's JSON, and its directory is that item's own directory.
  An asset href that carries its own scheme needs no base and is used
  as-is. A relative one whose item id no `rel="item"` link names is
  **skipped**, never resolved against a guessed base, and folded into one
  summary warning naming the href and the reason. This is the exact
  string stored in `items`; no `tiles` entry ever repeats it.

  Before this rule the base was assumed to be
  `{items_url's own directory}/{item_id}/` — the item one level below the
  collection. That is true for many publishers and false for others, and
  when it is false every resolved href 404s while the run reports nothing:
  `planet-disasterdata`'s `colombia-earthquake-2026-08-10` collections
  published mosaics of URLs nobody serves (its items live under
  `items/<item id>/`, two levels down) while the sibling `nepal-flash-
  flood-2026-08-26` ones worked only because their mirror stores absolute
  hrefs. Measured across all 472 live mirrors on 2026-12-14: 414 carry
  absolute hrefs and never reach this at all; of the 58 carrying relative
  ones, resolving through `rel="item"` links reproduces the old answer for
  all 37 that already served and corrects all 19 that 404ed (each verified
  `206` after), with 0 regressions; the remaining 2 have no such links and
  are now refused with a warning instead of silently serving 404s.
  Relative hrefs are **legal** — stac-geoparquet says of an asset href
  "Relative and absolute URI are both allowed", and neither it nor
  `portolan-spec` requires absolute — so the warning names the missing
  item links, never a spec violation.
- **Href gate (final review, I1).** `items.parquet` is third-party,
  publisher-supplied data, up to `MAX_MOSAIC_ITEMS` (1,000,000) rows of it
  per collection — the single most attacker-influenced input this phase
  reads. Every RESOLVED href (after the join above — including one a
  hostile row forged as an absolute URL specifically to override
  `urljoin`'s own base, which the join above does not defend against by
  itself) is checked with the SAME `rasters._is_https`/
  `_denied_host_reason` gate `rasters.candidates()`'s own
  `_cog_skip_reason` already applies to collection-level COG/Zarr
  assets: not-https, or a host in `deny.yaml`'s `hosts` set, and the row
  is skipped — never added to `items`/`tiles`, never counted in
  `item_count`, never handed to GDAL at request time. Unlike
  `_cog_skip_reason`'s one-warning-per-asset, skipped mosaic rows are
  folded into ONE summary warning per `mosaic_for` call (`"N item
  href(s) skipped (not https, or a denied host)"`) — a handful of
  collection-level assets can afford one warning each, but up to
  `MAX_MOSAIC_ITEMS` attacker-controlled parquet rows cannot. If every row for an asset key
  is skipped this way, `mosaic_for` returns `None` with that same "no
  item carries that asset" warning used for an all-null asset key.
- `tiles`: one entry per quadkey (at `quadkey_zoom`) any surviving
  row's bbox overlaps (`quadkeys_for_bbox`, the standard Bing/
  MosaicJSON quadkey encoding — `quadkey(x, y, z)` turns each bit pair
  of `(x, y)` from bit `z` down to bit `1` into one base-4 digit,
  most-significant first), each value a list of INTEGER INDICES into
  `items` — one index addresses the same position of EVERY band array at
  once when `items` is a band group's object, so `tiles` is identical in
  both shapes and nothing about it is per-band — never hrefs directly
  (a live-verification finding during
  Task 17, not anticipated by this plan's original ≈3 MB-per-collection
  estimate: a grid item's bbox routinely spans more than one
  `MOSAIC_QUADKEY_ZOOM` tile, since a WebMercator z8 tile is
  `360/256 ≈ 1.406°` wide, never aligned to a 1° or 5° item grid, and
  writing its href out once per overlapping quadkey — rather than once
  in `items`, referenced by index from every quadkey that needs it —
  measured 4-10x over `MAX_DOCUMENT_BYTES` for every one of this
  phase's three real collections, not only a hypothetical NAIP-scale
  one). One index is appended per overlapping row in the same
  `id`-ordered scan, so a quadkey's own index list is itself
  first-seen/insertion order, never re-sorted at the Python level — the
  `tiles` MAPPING's keys ARE pre-sorted (`{key: tiles[key] for key in
  sorted(tiles)}`) before this already-redundant step is superseded by
  the encoder's own `sort_keys=True` below.
- `item_count`: the count of rows that survived the null-checks above
  and were actually folded into `items`/`tiles` — never `count(*)` over
  the whole table, which may be larger if some rows are null for this
  asset key.

**Sharded by quadkey prefix (#42, issue #36 G5 Option A).** That payload
is never published as one document. `mosaics.documents_for` writes, per
mosaic record:

- `raster/{id}/mosaic.json` — the **root**, exactly these eight keys for
  a single-asset mosaic and nothing else: `quadkey_zoom`, `prefix_len`,
  `minzoom`, `maxzoom`, `bounds`, `item_count` (all carried straight from
  the payload above) plus `shard_count` and `shards` (the sorted list of
  prefixes that were actually written). For a **band group** it carries
  one ninth key, `assets` (the payload's own band order, task-5 brief) —
  so a client can learn the composite order before fetching a single
  shard. No `items`, no `tiles`: this is the document every request
  fetches first, and it stays small — 354 bytes for national NAIP, under
  4 KiB for anything measured.
- `raster/{id}/mosaic/{prefix}.json` — one **shard** per quadkey prefix
  present, exactly three keys for a single-asset mosaic: `quadkey_zoom`
  (the root's own value, repeated so a shard reads standalone), `items`
  and `tiles`. `items` is the same polymorphic shape the unsharded
  payload carries (the `assets` bullet above): a flat array for a
  single-asset mosaic, or, for a band group, a `dict[str, list[str]]` of
  equal-length per-band arrays — and such a shard carries a fourth key,
  `assets`, the root's own band order repeated (`mosaics._shards_at`),
  so one shard is readable on its own with no round trip to the root to
  learn which array is which band. A shard's `tiles` holds only the
  quadkeys under its prefix; its `items` (every band's array alike) holds
  only the hrefs those quadkeys reference, indexed **shard-locally** —
  ONE index shared across every band array, so `items[assets[n]][i]` is
  still band `n` of item `i` after the split exactly as it was before it.
  An href referenced from two shards is written once in each, and for a
  band group that de-duplication is on the whole band TUPLE at an index,
  never on one band's href alone — two rows are the same item in one
  shard only when every band's resolved href matches, the unsharded
  payload's own rule. Within one quadkey the payload's own first-wins
  index order is preserved exactly, so §17's `MAX_MOSAIC_ITEMS_PER_TILE`
  truncation sees the same first 8 items (hrefs, or band-tuples) it saw
  before sharding. A prefix is base-4 digits only, so it needs no escaping and
  has no case convention (unlike `lookup/{prefix}.json`'s two hex
  characters, whose pattern this otherwise mirrors).

`prefix_len` is chosen **per mosaic**, not fixed: the smallest length
from 1 up to `quadkey_zoom` whose largest shard fits
`mosaics.MOSAIC_SHARD_TARGET_BYTES` (4 MiB — deliberately half
`documents.MAX_DOCUMENT_BYTES`, because a shard is a per-request latency
budget before it is a write-time one), measured with the real
`compact_json_body` encoder rather than estimated, and recorded in the
root so no reader ever re-derives it. At `prefix_len == quadkey_zoom`
(one shard per indexed quadkey) the search stops whether or not the
target was met: there is no finer split, and the §8 writer then measures
the result against the real 8 MiB cap like any other document (one
quadkey whose own item list exceeds the cap is a per-tile-selection
problem, not one more shard can fix it). Measured: national NAIP
(245,554 items, 648 quadkeys) → `prefix_len` 5, 20 shards, largest
3,136,777 bytes, against 24,788,168 bytes for the unsharded payload;
`prefix_len` 4 would be 7,347,780 bytes, inside the hard cap but 88% of
it, which is the position `glc-fcs30d` was already in.

Only prefixes that have content are written — a mosaic does not emit
`4^prefix_len` empty shards the way `lookup/{prefix}.json` emits all 256.
The root's own `shards` list is what makes that safe and is the reason it
exists: a tile whose prefix is absent is answered 204 with **no** second
fetch, which for a continental mosaic is most of the world's tiles. A
sharded root therefore always carries it, and §17 reads a sharded root
without it as unreadable (502) rather than as empty (204) — the two
cannot be told apart once the list is gone.

**Reading a pre-#42 document (rollout compatibility, #42).** A root
document whose `prefix_len` is absent, or is anything other than a
positive integer, IS the index: the engine reads its own `items`/`tiles`
directly and never constructs a shard URL. An engine
image ships ahead of the sync run that rewrites documents, so without
this the three live mosaics would serve 502s for a day. The path is
expected to go cold after the first full sync and can be deleted once no
monolithic document remains in the bucket.

**Encoder.** Written through `siteio.compact_json_body`, NOT the usual
two-space-indented `json_body` every other generated document uses —
`json.dumps(data, sort_keys=True, separators=(",", ":"),
allow_nan=False)`, then the same lone-surrogate-to-U+FFFD replacement
`json_body` applies, with NO trailing newline (unlike `json_body`'s
own). Same determinism guarantees as `json_body` (sorted keys,
`allow_nan=False`, no lone surrogates) — a document whose size is
dominated by one giant array of small integers is up to ~1.7x smaller
compact than pretty-printed, and no human is meant to read it directly.
The root and every shard go through that same encoder, through the same
bounded per-item writer, so one oversized shard is skipped with a warning
naming its own key and costs only itself (§8) — the root, and every other
shard, are still written. A re-sync against unchanged source data is
byte-identical: the `ORDER BY id` scan is deterministic, the shard split
walks quadkeys in sorted order, and `sort_keys=True` makes the pre-sorted
`tiles` dict's own key ordering redundant, not a second source of
nondeterminism. Measured, real, compact sizes:
`copernicus-dem/glo-30-2024-1` ≈3.75 MB per asset key (`dem`/`hem`/
`edm`/`flm`/`wbm`, ×5 documents); `gwl-fcs30d` ≈6.73 MB; `glc-fcs30d`
≈7.42 MB (the closest of the three to the 8 MiB cap — worth
re-measuring if either collection's item count grows materially). Those
are **payload** sizes; sharded, each of the three publishes a sub-KiB
root plus shards no larger than the 4 MiB target, so none of them sits
near the cap any more.

**`minzoom` is a hard floor, kind-agnostic (fix round 1, I4).** Every raster
record's `minzoom` means the same thing for a COG and a Zarr record alike:
below it, raster-data answers 204 (§17's table), never an over-zoom-out
fallback (resampling a coarser overview or pyramid level to cover more
ground than the requested tile asks for) for either kind. A COG's
`minzoom` is as firm a floor as a no-pyramid Zarr store's — the Phase 3
check's "matching the browser's rendering" is about tile *content* at a
zoom both render, not about a COG answering below the zoom its own
overview pyramid actually covers.

The mosaic overview fallback above does **not** weaken that rule, and is
worth stating in its own terms: below a mosaic's `mosaic_minzoom`
raster-data reads a *different, real dataset* the publisher wrote for
exactly those zooms, never a resampling of the mosaic's own items. A
record that has no such dataset still answers 204, and the floor it
answers below is still its own `minzoom` — which for a record with an
overview is 0, so there is nothing below it to refuse.

Zarr level selection: `levels` is the record's ordered list of
`{path, factor, zoom}`; raster-data picks the level whose `zoom` is the
smallest value ≥ the requested `z` (i.e. the coarsest level that still has
enough resolution), clamps to the list, and answers 204 below the record's
`minzoom` exactly as above. The three stores' measured mappings: Italy
`level = 18 − z` over z7–z18; FTW predictions `.`→z14, `2x`→z13 … `8192x`→z1;
FTW features one level only, z14 and deeper, 204 below.
