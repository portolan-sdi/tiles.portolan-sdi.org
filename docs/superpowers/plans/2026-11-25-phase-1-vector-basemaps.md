# Phase 0–1 implementation tasks: vector tiles and basemaps

Spec: `docs/plan.md` (approved design) and `docs/contracts.md` (binding interfaces).
This file breaks phases 0 and 1 of the spec into tasks executed one at a time.
Phases 2–4 get their own task files later.

## Global Constraints

- `docs/contracts.md` is binding. Use its exact routes, field names, header
  values, status codes and thresholds. If a task seems to need something that
  contradicts it, stop and report instead of improvising.
- Work only inside this repository. Never modify, commit to, or push any other
  repository under `~/repos`; they are read-only references. Never open, comment
  on or push pull requests or issues anywhere. Never `git push`.
- No AWS call that changes state and no deployment. Read-only public HTTP(S)
  fetches are fine while developing; unit tests must not touch the network
  (use fixtures committed under the component's `tests/fixtures/`). Tests that
  need the network are marked (pytest marker `network`, Rust `#[ignore]`) and
  excluded from the default run.
- Write tests first for behaviour, then the code. Every task ends with its
  default test suite passing and its linter clean.
- Toolchain on this machine: Rust 1.100 (`cargo`), Node 22 + `pnpm`, Python via
  `uv` (target `>=3.11`), DuckDB CLI 1.4, `gh`. Docker, `cdk` and
  `cargo-lambda` are not installed; do not make the default test run depend on them.
- Licence Apache-2.0. Code ported from another project keeps a comment naming
  its origin.
- Commit on the current branch only, in small conventional commits
  (`feat(gateway): …`), each message ending with the two trailer lines:
  `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>` and
  `Claude-Session: https://claude.ai/code/session_01NCUyfaDpQNbrf2p4LErCQL`.
- Keep it as small as the task allows: no speculative options, no features from
  later phases (rendered tiles, WMTS, OGC documents, COG/Zarr are out of scope here).
- Repository layout (create only what your task owns):

```
edge/                      CloudFront Function + tests            (Task 1)
engines/pmtiles-gateway/   Rust crate                              (Task 2)
sync/                      Python package `portolan_tiles_sync`    (Tasks 3–9)
  src/portolan_tiles_sync/{models,ids,crawl}.py                    (Task 3)
  src/portolan_tiles_sync/{pmtiles,probe,manifest,cli}.py          (Task 4)
  src/portolan_tiles_sync/styles.py                                (Task 5)
  src/portolan_tiles_sync/{documents,pages}.py + templates/        (Task 6)
  src/portolan_tiles_sync/sources.py                               (Task 7)
  src/portolan_tiles_sync/basemaps.py                              (Task 8)
  src/portolan_tiles_sync/publish.py                               (Task 9)
sources/                   admin allowlist YAML                    (Tasks 7, 8)
schema/                    JSON Schemas for sources/ and manifests (Tasks 4, 7)
basemaps/                  style build script + vendored styles    (Task 8)
infra/                     AWS CDK app (TypeScript)                (Task 10)
.github/workflows/, docs/runbook/, scripts/                        (Task 11)
```

- The sync CLI is `uv run --project sync portolan-tiles-sync <command>`. Task 4
  creates it with the `build` command; later tasks add to it. `build` writes a
  directory tree whose relative paths equal site-bucket keys (contracts §2),
  default `build/site/`.

---

### Task 1: Edge function

Implement contracts §5 (and the route table of §2) as a CloudFront Functions
viewer-request handler.

Files: `edge/viewer-request.js`, `edge/test/*.test.js`, `edge/package.json`.

Requirements
- CloudFront Functions JavaScript runtime 2.0: a single file defining
  `function handler(event)` (may be `async`), no imports, no `export`
  statements, no Node APIs. Tests load the file's source and evaluate it (for
  example with `node:vm`) to obtain `handler`; do not add a build step.
- Returns either the (possibly rewritten) `event.request` or a response object
  `{statusCode, statusDescription, headers, body}`.
- Implements every rule of contracts §5 and exactly the routes of §2. Tile
  routes validate coordinates as §2 states. Tileset-ID segments are not checked
  against any list (the origin does that); only their characters are.
- The 404 body is `{"error":"not found"}` with `content-type: application/json`
  and `cache-control: public, max-age=300`. The 405 carries `allow: GET, HEAD, OPTIONS`.
- Query string is emptied on every forwarded request.

Tests (`node --test`, no dependencies beyond Node):
- a table of at least 60 cases covering: every route in §2 (accept), each
  rejection rule, coordinate edge cases (`z=30`, `x=2^z` rejected, leading
  zeros rejected, negative, non-numeric), nested tileset IDs four levels deep,
  an ID with `:` segments (`geoconnex/epa:wqp`), numeric ID segments
  (`unosat/tropical-cyclones/2018/…`), page rewrites to `index.html`, fonts
  aliasing (single face, comma-separated stack, percent-encoded spaces, bold,
  italic, unknown face, bad range), `/manifest/gateway.json` → 404, query
  string removal, `POST` → 405.
- a test asserting the source file is under 10,240 bytes.
`pnpm test` (script `node --test`) passes from `edge/`.

### Task 2: pmtiles-gateway

A Rust crate that serves tiles from remote PMTiles archives per contracts §3–4.

Files: `engines/pmtiles-gateway/` (`Cargo.toml`, `src/`, `tests/`, `README.md`).

Requirements
- Library + two binaries:
  - library: `async fn handle(req: http::Request<…>, state: &State) -> http::Response<…>`
    over plain `http` types, containing all behaviour;
  - `src/bin/lambda.rs`: wraps `handle` with `lambda_http` (function URL
    payloads), arm64 target expected;
  - `src/bin/local.rs`: wraps the same `handle` in a small local HTTP server
    (`PORT`, default 8080) for development.
- Port the portable (non-wasm) parts of the user's pull request
  `source-cooperative/data.source.coop#228`: read it with
  `gh pr diff 228 --repo source-cooperative/data.source.coop` (read-only).
  Reuse its URL parsing ideas, `tile_etag`, `if_none_match_matches`, error
  classification and the native tests in its `tests/tiles.rs` where they still
  apply. Drop everything Workers-, `multistore`- or Source-API-specific. Check
  that repository's licence and name the origin in a header comment.
- Archive access: HTTPS range requests only (the manifest's `u` is always an
  HTTPS URL). Use the `pmtiles` crate with an async HTTP backend (`reqwest`,
  rustls) or `object_store`'s HTTP store, whichever is simpler; one shared
  client with connection pooling and sane timeouts (connect 3 s, request 8 s).
- Routes: `/vector/{key}/{z}/{x}/{y}.{ext}` looks `key` up in manifest `vector`;
  `/basemaps/tiles/{key}/{z}/{x}/{y}.{ext}` in manifest `basemaps`. Parse from
  the right as contracts §2 states. Everything in the contracts §4 table,
  including headers, the two cache policies, extension ↔ tile type, 204, 304,
  404, 502, 503 and `OPTIONS`.
- Tiles are returned decompressed (gzip, brotli, zstd archive compressions
  handled; unknown compression → 502). Never set `Content-Encoding`.
- Manifest: load per contracts §3 from `MANIFEST_PATH` (file) or
  `MANIFEST_BUCKET` + `MANIFEST_KEY` (S3 `GetObject` with the default
  credential chain, region from `AWS_REGION`). Background refresh at most every
  60 s using a conditional request (ETag / mtime); a failed refresh keeps the
  old manifest. With no manifest ever loaded every request is 503 `no-store`.
- Directory cache bounded by bytes (`DIRECTORY_CACHE_MB`, default 64), keyed by
  `(u, v)`.
- Logging: one JSON line per error and per cache miss that reaches an origin;
  nothing per successful warm request.

Tests (default `cargo test`, no network beyond localhost)
- Build small PMTiles fixtures in test code or commit them under
  `tests/fixtures/` (a gzip-compressed MVT archive with a handful of tiles
  over zooms 0–3 with at least one missing tile, and a PNG archive). Serve them
  from a localhost range-capable HTTP server started by the test.
- Cover: present tile (bytes equal the uncompressed fixture tile, first byte
  not `0x1f`, correct headers and both cache policies), `.pbf` alias, absent
  tile → 204, unknown key → 404 with `max-age=300`, bad coordinates, wrong
  extension, `If-None-Match` → 304 (strong, weak-prefixed and `*`), `HEAD`,
  `OPTIONS`, a nested key four segments deep and one with `:`, numeric key
  segments directly before `z/x/y`, upstream down → 502, manifest reload
  picking up a changed `v`, version mismatch → 503 then recovery, schema
  number too high ignored.
- `cargo clippy --all-targets -- -D warnings` and `cargo fmt --check` clean.
- README: how to run `local` against a manifest file, and the build command
  for Lambda (`cargo lambda build --release --arm64 --bin lambda`), stated as
  not run here.

### Task 3: Sync — crawl and identifiers

Turn the registry index into tileset and style candidates with stable IDs.

Files: `sync/pyproject.toml` (uv project, `ruff`, `pytest`), 
`sync/src/portolan_tiles_sync/{__init__,models,ids,crawl}.py`, `sync/tests/`.

Inputs
- `collections.parquet` (live: `https://registry.portolan-sdi.org/v0.1/collections.parquet`).
  Columns: `type`, `id`, `href`, `links`, `parents`, `bbox`, `description`,
  `license`, `original` (the whole STAC document as JSON), `title`, `keywords`,
  `portolan_registry:id`. Rows are catalogs and collections; use `type = 'Collection'`.
- `catalogs.json` (live: `https://registry.portolan-sdi.org/v0.1/catalogs.json`):
  a STAC catalog whose `links` with `rel: child` carry `portolan_registry:id`,
  `portolan_registry:status`, `portolan_registry:deprecated`,
  `portolan_registry:stac_valid`, `title`, `href`.

Requirements
- `ids.py`: pure functions implementing contracts §1 exactly — segment
  sanitizing, collection path, archive stem, style ID, tileset-ID assignment
  for a whole run including stickiness against a previous manifest's tilesets
  and deterministic collision resolution with warnings.
- `crawl.py`:
  - admitted catalogs = child links with status `valid` and not deprecated
    (`stac_valid` is recorded, never a filter);
  - per collection, from `original`: PMTiles from `links[rel == "pmtiles"]`
    (keep `pmtiles:layers`) **and** from assets whose `type` is
    `application/vnd.pmtiles` or whose `href` ends in `.pmtiles`; every href
    resolved with `urllib.parse.urljoin(collection href, href)`; union and
    de-duplicate on the absolute URL;
  - style assets: `roles` contains `style`; resolve href the same way; record
    asset key, title, whether `default` is in roles;
  - also record, without further processing, raster assets (`type` starting
    `image/tiff`) and Zarr assets (`type` containing `zarr`) per collection —
    later phases use them;
  - read parquet through the `duckdb` Python package from a local path or an
    HTTPS URL.
- `models.py`: frozen dataclasses for catalog, collection, tileset candidate
  (catalog, original collection id, collection href, archive URL, default
  layers, title, description, license, attribution from `providers` when
  present), style candidate.
- A committed fixture `sync/tests/fixtures/collections-sample.parquet` and
  `catalogs-sample.json`, cut from the live files with DuckDB: about 60
  collections chosen to include a single-archive collection, the 12-archive
  `hydroatlas-mirror` collection `hydroatlas/basinatlas`, a four-level
  `unosat` ID, a `geoconnex` ID containing `:`, a collection with several
  styles and one with styles but no `default`, a collection with relative and
  one with absolute PMTiles hrefs, a collection with a COG asset, one with a
  Zarr asset, a PMTiles asset without a link, and a catalog that is not `valid`.
  Document the exact DuckDB command that produced it in `sync/tests/fixtures/README.md`.

Tests: unit tests for every rule in contracts §1 (including stickiness,
collisions, the three-numeric-segments rule), href resolution, link/asset
union, style discovery, catalog admission. `uv run --project sync pytest` and
`uv run --project sync ruff check sync` pass.

### Task 4: Sync — probe, manifest, status

Probe archives and write the two manifests.

Files: `sync/src/portolan_tiles_sync/{pmtiles,probe,manifest,cli}.py`,
`schema/manifest-full.schema.json`, `schema/manifest-gateway.schema.json`, tests.

Requirements
- `pmtiles.py`: parse a PMTiles v3 header from its first 127 bytes (magic,
  version, offsets and lengths, tile type, tile and internal compression,
  zooms, bounds, center); compute the version token of contracts §3; decode the
  metadata JSON (handling gzip internal compression) into `vector_layers`.
  `~/repos/portolan-registry-qgis/portolan_registry_qgis/core/pmtiles.py` is a
  correct reference to port from (read-only).
- `probe.py`: async (`httpx`) probe of one archive = range `0-16383` then the
  metadata range; captures status, `Accept-Ranges`, `ETag`, `Last-Modified`,
  total size from `Content-Range`. Concurrency: 8 in flight per host, 64
  overall; per-request timeout 20 s; a wall-clock deadline for the whole
  probing step (default 20 minutes) after which unfinished probes count as
  failed; retries on 429/5xx honouring `Retry-After` (cap 30 s); the User-Agent
  `portolan-tiles-sync (+https://tiles.portolan-sdi.org)`.
  Incremental: skip an archive whose previous record is `ok`, was probed less
  than 7 days ago, and `--full-probe` is not set.
- `read_url`: when the publisher URL is `https://data.source.coop/{rest}` and a
  HEAD/range probe of
  `https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/{rest}`
  returns the identical header bytes, use that S3 URL; otherwise the publisher URL.
- `manifest.py`: build `full.json` (contracts §6; `styles` and `basemaps` are
  written empty by this task and filled by later tasks through functions this
  module exposes) and `gateway.json` (§3); apply the status rules and circuit
  breaker of §7 against a previous `full.json` (path or `None`); JSON written
  with sorted keys and a trailing newline so diffs are stable. Both JSON
  Schemas are checked in tests with `jsonschema`.
- `cli.py`: `build --out DIR [--registry-parquet PATH_OR_URL]
  [--registry-catalogs PATH_OR_URL] [--previous PATH] [--catalog ID]…
  [--full-probe] [--force] [--probe-deadline SECONDS]`. `--catalog` limits the
  run to the named catalogs (for development). Exit code 2 when the circuit
  breaker trips. Prints a short summary (counts by status, warnings).

Tests: header parsing against small fixture archives (generate with the
`pmtiles` Python package as a dev dependency, or commit bytes); probe logic
against `httpx.MockTransport` (success, no range support, timeout, retry,
deadline, per-host limit respected); read_url selection; every §7 rule
including carry-forward, thresholds 3 and 7, retirement at 30 days, the
breaker with and without `--force`; schema validation of produced manifests;
a golden test building manifests from the Task 3 fixture with mocked probes.

### Task 5: Sync — style resolution and sanitizing

Publish safe, rewritten copies of publishers' MapLibre styles.

Files: `sync/src/portolan_tiles_sync/styles.py`, tests, fixtures of real styles.

Requirements
- Fetch each style candidate (one GET, 10 s timeout, 2 MB cap, same
  concurrency limits as probing).
- Resolve every `sources.*` entry of `type: "vector"` to an archive URL,
  handling all five forms: `url: "pmtiles://../x.pmtiles"`;
  `url: "../x.pmtiles"` (bare relative, resolved against the style URL);
  `url: "pmtiles://https://host/x.pmtiles"`; `tiles: ["pmtiles://…/{z}/{x}/{y}"]`;
  neither `url` nor `tiles` (falls back to the collection's single archive;
  rejected when the collection has several). Port the logic of
  `~/repos/portolan-registry-qgis/portolan_registry_qgis/core/style.py`
  (`_archive_url`, `_tiles_archive`, `match_archive`, `pmtiles_sources`) — read-only reference.
- A resolved archive is allowed only if it is a tileset of the **same catalog**
  in this run. Rewrite the source to
  `{"type":"vector","tiles":["{PUBLIC_BASE}/vector/{tileset ID}/{z}/{x}/{y}.mvt"],"minzoom":…,"maxzoom":…,"attribution":…}`
  (zooms from the header), keeping the source key.
- Any other source (other hosts, raster sources, unresolvable) is removed
  together with every layer that uses it, with a note.
- `glyphs` is always set to `{PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`
  (note when it replaced a different value). `sprite` is removed with a note
  and layers keep their `icon-image` (sprite mirroring is a later task).
- Source keys and `source-layer` values are never changed. A `source-layer`
  absent from the tileset's `vector_layers` adds a note.
- Add `metadata.portolan:source` (original style URL), `portolan:tilesets`,
  `portolan:notes`.
- Result per contracts §6: `ok`, `ok_with_notes`, or `rejected` (not JSON, not
  `version: 8`, no layers left, no vector source resolved). Rejected styles are
  not written. Written styles go to `styles/{catalog}/{collection path}/{style ID}.json`.
- A final assertion walks the output and fails the style (`rejected`) if any
  string value that looks like a URL does not start with `PUBLIC_BASE`.
- Fill the `styles` section of `full.json` and each tileset's `styles` list.

Tests: one fixture per source form (cut from real registry styles, origin
noted in a fixtures README), foreign raster source dropped, missing glyphs
added, sprite removed, multi-archive collection, `source-layer` drift note,
rejection cases, the URL-allowlist assertion, style ID derivation from asset keys.

### Task 6: Sync — documents and pages

Generate the public JSON documents and HTML pages of contracts §8.

Files: `sync/src/portolan_tiles_sync/{documents,pages}.py`,
`sync/src/portolan_tiles_sync/templates/`, `sync/src/portolan_tiles_sync/static/`, tests.

Requirements
- `documents.py`: TileJSON per tileset, `lookup.json`, `index.json`,
  `catalogs/{catalog}/index.json`, exactly as contracts §8. Only tilesets with
  status `ok` or `degraded` appear in `index.json`, catalog indexes and pages;
  `lookup.json` and TileJSON are written for every tileset in `gateway.json`.
- `pages.py` (Jinja2): `index.html` (what the service is, counts, link to the
  catalog list and to basemaps), `catalogs/index.html` (searchable table of
  catalogs), `catalogs/{catalog}/index.html` (one section per tileset: title,
  status, zoom range, layers, the XYZ template, TileJSON URL, each style URL,
  a "use in QGIS" and a "use in MapLibre" snippet, and **the publisher's
  original archive URL shown next to ours**; notes for styles that were
  rejected or changed; a flag when the catalog is `stac_valid: false`).
- A small MapLibre preview on the catalog page: one map, a tileset picker,
  loading the published style when one exists and a generated outline style
  otherwise. MapLibre GL JS is loaded from a pinned version URL on unpkg or
  jsDelivr. Plain CSS in `assets/site.css`; no build step, no framework.
- Pages must be readable without JavaScript apart from the map and the search box.
- All output paths equal site-bucket keys (contracts §2).

Tests: document shape tests against the Task 4 golden manifest (TileJSON
fields and tile URL extension by tile type, lookup both maps, index counts),
HTML smoke tests (every tileset ID present, publisher URL present, valid
relative links, no `lambda-url` or other host than `PUBLIC_BASE`, the
publisher hosts and the pinned CDN in `src`/`href`).

### Task 7: Sync — admin allowlist

Merge `sources/` into the run and validate changes to it.

Files: `sync/src/portolan_tiles_sync/sources.py`, `schema/sources-*.schema.json`,
`sources/deny.yaml`, `sources/overrides.yaml`, `sources/extra/.gitkeep`,
`sources/README.md`, tests.

Requirements
- Closed JSON Schemas (`additionalProperties: false`) for:
  - `sources/extra/{stem}.yaml`, `kind: catalog` (fields: `title`,
    `catalog_url` ending in `catalog.json`, `added_by`, `added`, `reason`
    ≥ 20 chars, `attribution`, `license`) or `kind: tilesets` (same header
    fields plus `tilesets: [{id, kind: vector, href, styles: [{id, href, default}]}]`);
    only `kind: vector` entries are accepted in this phase;
  - `sources/deny.yaml`: `catalogs[{id, reason, added}]`,
    `collections[{catalog, collection, reason}]`, `tilesets[{id, reason}]`,
    `hosts[{host, reason}]`;
  - `sources/overrides.yaml`: `tilesets{<tileset ID>: {read_url, title, attribution}}`.
- Loader: stem must match `^[a-z0-9]+(-[a-z0-9]+)*$`, must not start with `x-`,
  and yields catalog ID `x-{stem}`. `kind: catalog` entries are crawled by
  walking the STAC tree from `catalog_url` (follow `rel: child`, depth cap 6,
  document cap 5,000, 10 s per request) into the same collection records Task 3
  produces from parquet, so the rest of the pipeline is unchanged.
  `kind: tilesets` entries become candidates directly with collection path = `id`.
- Deny rules remove catalogs, collections, tilesets or whole hosts before
  probing. Overrides are applied after probing (`read_url` is itself probed
  and must return the same version token, otherwise ignored with a warning).
- `build` gains `--sources DIR` (default `sources/`).
- CLI `validate-sources [--sources DIR] [--probe]`: schema validation, ID
  rules, and with `--probe` a reachability report per new `href`/`catalog_url`
  (status, `Accept-Ranges`, readable PMTiles header,
  `Access-Control-Allow-Origin`) printed as a Markdown table. Exit non-zero on
  schema or ID errors only.
- `sources/README.md`: how to add, deny and override, with one example each.

Tests: schema acceptance and rejection, ID rules, deny at each granularity,
override accepted and rejected, catalog walking against a mocked STAC tree,
`validate-sources` output.

### Task 8: Basemaps

Protomaps and Overture basemap tiles, TileJSON, styles, fonts and sprites.

Files: `sources/basemaps.yaml`, `schema/sources-basemaps.schema.json`,
`sync/src/portolan_tiles_sync/basemaps.py`, `basemaps/` (Node script +
vendored Overture styles), tests.

Requirements
- `sources/basemaps.yaml`:
  - `protomaps`: `kind: single`,
    `href: https://data.source.coop/protomaps/openstreetmap/v4.pmtiles`,
    `read_url: https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/protomaps/openstreetmap/v4.pmtiles`,
    licence ODbL, attribution
    `© OpenStreetMap contributors, Protomaps`, flavors
    `light, dark, white, grayscale, black`.
  - `overture`: `kind: releases`, listing URL
    `https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/?list-type=2&prefix=tiles/&delimiter=/`,
    URL template
    `https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/{release}/{theme}.pmtiles`,
    themes `base, buildings, divisions, transportation, places, addresses`,
    attribution `© OpenStreetMap contributors, Overture Maps Foundation`.
- `basemaps.py`:
  - `single`: probe `read_url`; build = the version token; gateway key
    `protomaps/{build}`; TileJSON at `basemaps/protomaps.json` whose `tiles` is
    `{PUBLIC_BASE}/basemaps/tiles/protomaps/{build}/{z}/{x}/{y}.mvt`.
  - `releases`: parse the S3 XML listing, pick the lexically greatest release
    prefix, probe each theme; set = `overture-{theme}`, build = the release
    string; TileJSON at `basemaps/overture-{theme}.json`.
  - Fill `basemaps` in `full.json` and `gateway.json`; a failed probe keeps the
    previous build (never publishes a basemap pointing at an unprobed archive).
- Protomaps styles: `basemaps/build-styles.mjs` using the npm package
  `@protomaps/basemaps` (pin the version) writes one style per flavor to
  `basemaps/styles/protomaps-{flavor}.json` with source
  `{"type":"vector","url":"{PUBLIC_BASE}/basemaps/protomaps.json","attribution":…}`,
  `glyphs` = `{PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`, and
  `sprite` = `{PUBLIC_BASE}/basemaps/sprites/v4/{flavor}`. Language `en`.
- Overture styles: copy `style.json`, `style-dark.json`, `style-positron.json`
  from `~/repos/overture-basemap` (read-only source; do not copy
  `style-satellite.json`) into `basemaps/vendor/overture/` with a README naming
  the origin, and write rewritten versions to
  `basemaps/styles/overture-{default,dark,positron}.json`: each
  `pmtiles://https://tiles.overturemaps.org/{release}/{theme}.pmtiles` source
  becomes `{"type":"vector","url":"{PUBLIC_BASE}/basemaps/overture-{theme}.json"}`;
  `glyphs` as above; any other external URL removed with its layers.
- `basemaps/fetch-assets.sh`: downloads the glyph PBFs and v4 sprites from a
  pinned commit of `github.com/protomaps/basemaps-assets` into
  `build/site/basemaps/fonts/` and `build/site/basemaps/sprites/v4/` (not
  committed), and writes a licence note file alongside.
- `build` copies `basemaps/styles/*.json` to `basemaps/styles/` in the output
  and runs the basemap resolution. `build --skip-basemaps` exists for tests.

Tests: S3 listing parsing (fixture XML), latest-release choice, build keys and
TileJSON shape, failed probe keeps previous build, the style rewrite for
Overture (fixture = the vendored files) leaves no URL outside `PUBLIC_BASE`,
generated Protomaps styles are valid JSON with the three URLs set (run the Node
script in the test only if `node_modules` exists, otherwise test committed output).

### Task 9: Sync — publish

Upload the built tree to the site bucket, changing only what changed.

Files: `sync/src/portolan_tiles_sync/publish.py`, tests.

Requirements
- CLI `publish --site DIR --bucket NAME [--distribution ID] [--dry-run]
  [--delete]`.
- Compare each local file's SHA-256 with the object's `x-amz-meta-sha256`
  (from a single paginated `ListObjectsV2` plus `HeadObject` only for objects
  whose size matches, or from a manifest of hashes stored at
  `manifest/published.json` — choose the cheaper one and say why in the module
  docstring). Upload only changed or new files, with `Content-Type` and
  `Cache-Control` from contracts §9 and the hash as metadata.
- Upload order: everything else first, `manifest/gateway.json` last, so the
  gateway never sees a manifest that references documents not yet uploaded.
- `--delete` removes objects not in the tree, except under `basemaps/fonts/`
  and `basemaps/sprites/`; refuse to delete more than 10% of objects unless `--force`.
- Invalidation when `--distribution` is given: paths derived from the diff,
  collapsed to at most 15 paths per run (per-catalog wildcards
  `/vector/{catalog}/*`, `/styles/{catalog}/*`, `/catalogs/{catalog}/*`, plus
  exact root documents and `/basemaps/*.json`, `/basemaps/styles/*`); when more
  than 15 would be needed use `/*`. A monthly counter kept in
  `manifest/invalidations.json` stops issuing invalidations beyond 800 paths in
  a calendar month and logs that it did.
- `--dry-run` prints the plan (uploads, deletes, invalidation paths) and
  changes nothing.

Tests: with `moto` or `botocore.stub.Stubber` (no network): unchanged tree
uploads nothing, changed file uploads once with right headers, ordering,
delete guard, invalidation collapsing, monthly cap, dry run.

### Task 10: Infrastructure (AWS CDK, TypeScript)

Everything in AWS for phases 0–1, synthesizable and tested, **not deployed**.

Files: `infra/` (`package.json`, `cdk.json`, `bin/app.ts`, `lib/*.ts`, `test/*.test.ts`, `README.md`).

Requirements
- Context/config (in `cdk.json` context with overrides by `-c`): `account`,
  `domainName` (`tiles.portolan-sdi.org`), `alertEmail`, `githubRepo`
  (`portolan-sdi/tiles.portolan-sdi.org`), `gatewayReservedConcurrency`
  (optional; omitted by default), `monthlyBudgetUsd` (300),
  `gatewayAssetPath` (default
  `../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip`; when the
  file is missing, synth uses a placeholder inline zip and prints a warning so
  tests run without a Rust build).
- Stacks:
  - `OidcStack` (us-west-2): GitHub OIDC provider and three roles with the
    trust conditions of the spec — `gha-deploy` (may only assume the CDK
    bootstrap roles), `gha-sync` (`s3:PutObject`, `s3:DeleteObject`,
    `s3:GetObject`, `s3:ListBucket` on the site bucket,
    `cloudfront:CreateInvalidation` + `GetInvalidation` on the one
    distribution), `gha-plan` (read-only, pull-request subjects only).
  - `EdgeStack` (us-east-1): ACM certificate for `domainName` and
    `*.{domainName}` validated in the hosted zone; WAFv2 web ACL (scope
    CLOUDFRONT) with a per-IP rate rule 3,000 per 5 minutes in **count** mode
    and the Amazon IP reputation managed rule.
  - `DnsStack` (us-west-2): public hosted zone for `domainName` with
    `RemovalPolicy.RETAIN`; CAA records for the four Amazon CA names
    (`issue` and `issuewild`); A and AAAA aliases to the distribution; an
    output listing the four NS values.
  - `DataStack` (us-west-2): site bucket (private, block public access,
    versioned, `RETAIN`, lifecycle expiring non-current versions after 30
    days); log bucket for CloudFront access logs (90-day expiry).
  - `ComputeStack` (us-west-2): `pmtiles-gateway` Lambda (`provided.al2023`,
    arm64, 256 MB, timeout 9 s, env `MANIFEST_BUCKET`, `MANIFEST_KEY`,
    `DIRECTORY_CACHE_MB`), execution role limited to `s3:GetObject` on
    `manifest/gateway.json`; function URL `AuthType AWS_IAM`, invoke mode
    BUFFERED; log group retention 14 days; alarms on errors, throttles and
    p99 duration.
  - `CdnStack` (us-west-2): one distribution — origins: site bucket with OAC,
    gateway function URL with OAC; **both** `lambda:InvokeFunctionUrl` and
    `lambda:InvokeFunction` permissions for `cloudfront.amazonaws.com` scoped
    to the distribution ARN; behaviors in the order of contracts §2 all on the
    managed `CachingOptimized` policy, allowed methods GET/HEAD/OPTIONS with
    OPTIONS cached, viewer protocol redirect-to-https, HTTP/2+3, IPv6,
    compression on; managed `SimpleCORS` response headers policy on the two
    site-bucket behaviors; the CloudFront Function from
    `../edge/viewer-request.js` on viewer-request for every behavior; origin
    response timeout 10 s for the gateway; custom error TTL 5 s for 5xx;
    the WAF ACL and certificate from `EdgeStack` (cross-region references);
    standard logging to the log bucket; price class All.
  - `OpsStack` (us-west-2): SNS topic subscribed by `alertEmail`; AWS Budget
    `monthlyBudgetUsd` with alerts at 50/80/100% actual and 100% forecast;
    CloudWatch alarms on the distribution's `5xxErrorRate` (> 1% for 10 min),
    hourly `Requests` > 2,000,000 and hourly `BytesDownloaded` > 100 GB.
- Every resource tagged `project=portolan-tiles`.
- `infra/README.md`: bootstrap and deploy commands (both regions), the context
  values, the manual steps (NS records at the registrar; subscribing a
  flat-rate plan) and the deploy order.

Tests (`pnpm test`, jest + `aws-cdk-lib/assertions`): function URL auth type;
both Lambda permissions present and scoped; no cache behavior forwards query
strings, cookies or headers; behavior order; buckets block public access;
hosted zone and buckets retained; budget amount; log retention; CAA records;
WAF rule in count mode; the CloudFront Function code equals the file in
`edge/`; every Lambda role has no `*` resource. `pnpm exec cdk synth -c account=111111111111`
succeeds offline.

### Task 11: Workflows and runbook

CI, the sync and deploy pipelines, and the phase 0 runbook.

Files: `.github/workflows/{ci,sync,deploy,validate-sources}.yml`,
`.github/CODEOWNERS`, `docs/runbook/phase-0-account.md`,
`docs/runbook/operations.md`, `scripts/bootstrap-account.sh`, `README.md`.

Requirements
- All actions pinned to full commit SHAs with the version in a comment;
  `permissions:` minimal per job; `id-token: write` only on jobs that assume a role.
- `ci.yml` (pull_request, push to main): edge tests; gateway `cargo test`,
  clippy, fmt; sync pytest + ruff; infra jest + `cdk synth`. Path filters per
  component are fine but a required summary job must always report.
- `sync.yml` (`repository_dispatch` type `registry-export-updated`, nightly
  cron `23 5 * * *`, push to main touching `sources/**` or `sync/**`,
  `workflow_dispatch` with a `force` input): assume `gha-sync` by OIDC
  (role ARN and bucket/distribution from repository variables), download the
  previous `manifest/full.json`, run `build`, `basemaps/fetch-assets.sh`,
  `publish`. Concurrency group so runs never overlap. Timeout 45 minutes.
- `deploy.yml` (push to main touching `infra/**`, `edge/**`, `engines/**`;
  `workflow_dispatch`): build the gateway with `cargo lambda build --release
  --arm64`, then `cdk deploy` stacks in the order of the infra README, using
  `gha-deploy` and the `production` environment.
- `validate-sources.yml` (pull_request touching `sources/**`): run
  `validate-sources --probe` and write the report to the job summary; no
  secrets, no role assumption, no `pull_request_target`.
- `CODEOWNERS`: `sources/ @cholmes`, `infra/ @cholmes`, `.github/ @cholmes`.
- `scripts/bootstrap-account.sh`: the one-time commands of the spec's phase 0
  (create account, OU, move, permission set and assignment, quota check and
  increase request, `cdk bootstrap` both regions) as a script that **prints**
  each command and runs it only with `--execute`, takes the root email as a
  required argument, and stops after each step for confirmation.
- `docs/runbook/phase-0-account.md`: the same steps in prose, including the
  organization guard policies (deny function URLs with `AuthType NONE`, deny
  leaving the organization, region restriction), the `~/.aws/config` profile
  block, DNS delegation with the four NS records, and the checks that prove
  phase 0 is done.
- `docs/runbook/operations.md`: how to add/deny a source, force a sync, read
  the circuit-breaker failure, roll back a bad publish (S3 versions), the kill
  switch (reserved concurrency 0), and where costs show up.
- `README.md`: what the service is, the URL scheme table, how to run each
  component locally, and links to the runbooks.

Tests: `actionlint` if available (otherwise a YAML parse check in CI);
`bash -n scripts/bootstrap-account.sh` and `shellcheck` if available; the
script run without `--execute` prints commands and changes nothing.
