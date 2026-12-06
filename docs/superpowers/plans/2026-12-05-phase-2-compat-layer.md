# Phase 2 — Compatibility layer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every tileset this service already serves usable from a client that
cannot read a PMTiles archive or an XYZ vector tile — raster tiles at
`/rendered/*`, static WMTS capabilities at `/wmts/*`, and static OGC API - Tiles
documents at `/ogc/*` — without adding a query string, a second cache key
dimension, or a request path on which a viewer can make our renderer fetch a URL
of their choosing.

**Architecture:** One new Lambda (`engines/rasterizer`): a chiitiler 2.x process
bound to `127.0.0.1` inside a container, fronted in the same container by a small
Node **shim** that is the only thing AWS Lambda Web Adapter talks to. The shim
derives the style URL **from the request path alone**, re-checks it is one of our
own `https://tiles.portolan-sdi.org/styles/…` / `/basemaps/styles/…` URLs, and
only then calls chiitiler on loopback. Nothing a viewer sends — query string,
headers, body — reaches chiitiler. WMTS and OGC API - Tiles add no compute at
all: the sync job generates static XML/JSON documents into the site bucket, whose
tile templates point straight at the existing `/vector/*` route and the new
`/rendered/*` route, so a tile fetched through a WMTS `ResourceURL` or an OGC
`item` template is byte-for-byte the same object as the XYZ fetch.

**Tech Stack:** Node 22 (shim, `node --test`, zero runtime dependencies beyond
chiitiler itself), chiitiler 2.x (`ghcr.io/kanahiro/chiitiler`, ml2drender — pure
Rust, no GPU), AWS Lambda Web Adapter (container layer), AWS CDK 2.278.0
(TypeScript, jest + `aws-cdk-lib/assertions`), Python 3.14 (`portolan_tiles_sync`,
stdlib + jinja2 already present), GitHub Actions, bash 3.2, Java 17 in CI only
(the OGC ETS all-in-one JAR).

**Spec:** `docs/plan.md` — Phase 2 (`2a` rasterizer and `/rendered`, `2b` static
WMTS, `2c` static OGC API - Tiles), components **4** (Rasterizer), **6** (Static
OGC API - Tiles and WMTS) and **8** (Edge and spend controls). `docs/contracts.md`
is the binding interface file; Task 2 extends it before any Phase 2 code is
written.

## Success criteria (copied verbatim from docs/plan.md's Phase 2 check)

> Check: QGIS 3.44 and ArcGIS Pro add the WMTS capabilities URL and draw aligned
> layers over their own basemap; OpenLayers `OGCVectorTile` / `OGCMapTile` draw
> from the OGC documents; a CI test fetches one tile through the XYZ, WMTS and OGC
> templates and asserts identical bytes; a labelled style renders with labels; a
> request carrying a foreign style URL never reaches chiitiler.

Owned by: QGIS/ArcGIS/OpenLayers → Task 19 (user-assisted, non-blocking);
identical bytes + labels → Task 16; foreign style URL → Tasks 3, 4, 7, 16.

## Global Constraints

- `docs/contracts.md` is binding. Use its exact routes, keys, header values,
  status codes and thresholds. **Every task below names the contract sections it
  touches**; amend them in the same commit as the code. If a task seems to need
  something that contradicts the file, stop and report instead of improvising.
- **Edge code-size budget.** `edge/viewer-request.js` source must stay under
  10,240 bytes and the *generated* code (`infra/lib/edge-code.ts`:
  `viewerRequestCode`, comments and blank lines stripped, ROUTING injected) must
  stay under `EDGE_CODE_LIMIT_BYTES = 10240` **at `MAX_GATEWAY_REGIONS = 6`
  regions**. Measured 2026-12-05 on `a444d3c`: source 10,997 B (the source limit
  is enforced on a compacted form — see `edge/test/viewer-request.test.js`),
  generated at 6 worst-case region names **8,788 B — 1,452 B of headroom for all
  of Phase 2**. Tasks 7 and 8 each print the measured number; Task 8 is the hard
  gate with the documented fallback ladder.
- **No query-string cache keys, anywhere.** The cache key stays the path only
  (`CachingOptimized`, `contracts.md` §2). `/rendered` takes no parameters but
  `@2x` and the extension, both in the path. The viewer's query string is
  discarded by the edge on every route, as today, and no new origin-request
  policy forwards query strings to any origin.
- **Security invariants (binding, from `docs/plan.md` component 4).** chiitiler
  has no host allowlist and its own README says not to expose it to the public
  internet, so: (a) the style URL is built from the request path only and the
  viewer's query string is discarded; (b) the shim re-checks the constructed
  style URL is `https://{host of PUBLIC_BASE}/styles/…` or
  `…/basemaps/styles/…` by **parsing**, never by string prefix; (c) chiitiler
  listens on `127.0.0.1` only and is never the container's Lambda Web Adapter
  target; (d) the function URL is `AuthType AWS_IAM`, reachable only through
  CloudFront OAC; (e) the execution role can read nothing of value (basic
  logging only — no S3, no Secrets Manager, no ECR read beyond the platform's
  own); (f) no AWS credentials or S3/GCS cache settings are put in chiitiler's
  environment. **A request carrying a foreign style URL must never reach
  chiitiler.**
- **The sync job's existing guarantees stay intact.** The circuit breaker
  (`contracts.md` §7: publishes nothing if more than 5% of tilesets, minimum 20,
  would change status or be removed, or more than 200 removed) is unchanged and
  counts *tilesets*, never documents — Phase 2's ~22,000 new document keys can
  never trip or weaken it. "No single item may abort the run" (§8) applies to
  every new document: one bad collection costs its own WMTS layer / OGC document
  and nothing else. `publish`'s delete guard, invalidation cap
  (`INVALIDATION_MONTHLY_CAP = 800`, `MAX_INVALIDATION_PATHS = 15`) and
  all-or-nothing rules for `index.json`/`lookup.json` are unchanged.
- **Cost ceilings** (design ceiling $300/month, `docs/plan.md`): the rasterizer
  ships with `reservedConcurrentExecutions = 6` at 1,536 MB, so a saturated
  renderer running flat out for a whole month is ≈ 6 × 1.5 GB × 2.59 Ms ×
  $0.0000133/GB-s ≈ **$310** — i.e. the breaker *is* the ceiling. WAF carries a
  second, tighter rate rule scoped to `/rendered` on top of the existing per-IP
  rule, and OpsStack gets an hourly rasterizer-invocation alarm. Pulling
  `reservedConcurrentExecutions` to 0 is the documented panic switch.
- Work only inside this repository, on the current branch (`phase-2-compat`).
  Never modify, commit to, or push any other repository. Never open or comment on
  a pull request or issue anywhere. If chiitiler needs patching, vendor the patch
  under `engines/rasterizer/patches/` with a `README.md` entry recording it as an
  upstream-contribution candidate — never a PR.
- **No AWS call that changes state, and no deployment, except in Tasks 12 and 19
  (both controller-run).** Read-only public HTTPS fetches are fine while
  developing. Unit tests must not touch the network (loopback fixture servers and
  injected fetch stubs only); a test that needs the network is marked (`pytest
  -m network`, `node --test` under an `e2e` script that CI invokes explicitly)
  and excluded from the default run.
- **This machine has no Docker and no Java runtime** (verified 2026-12-05:
  `docker`/`podman`/`colima`/`finch` absent, `java -version` fails). So: the
  chiitiler spike and the local render demo run chiitiler from npm, not a
  container; the container build and the OGC ETS run **in CI only**, and those
  tasks' verification steps say so explicitly.
- Write the failing test first, run it, show it fail (RED), then write the code
  and show it pass (GREEN). Every task ends with its component's default suite
  passing and its linter clean.
- No new dependency without a justification comment at the declaration saying why
  and what was ruled out. Exactly one is planned (Task 5: `chiitiler` pinned to an
  exact 2.x version in `engines/rasterizer/package.json`); the shim itself uses
  only `node:` builtins. Anything else needs the controller.
- No secrets, AWS account IDs or email addresses anywhere in the repository
  (tests, docs and commit messages included). Infra tests use the dummy account
  `111111111111` and `alerts@example.org`.
- Shell scripts are bash 3.2 compatible (no associative arrays, no
  `mapfile`/`readarray`, no `eval`) and shellcheck-clean.
- Test and lint commands, per component:
  - edge: `cd edge && npm test`
  - rasterizer: `cd engines/rasterizer && npm test`
  - gateway: `cd engines/pmtiles-gateway && cargo test && cargo clippy --all-targets --all-features -- -D warnings && cargo fmt --check`
  - sync: `cd sync && uv run pytest && uv run ruff check .` (**CI runs the sync
    tests with `sync/` as the working directory** — derive paths from `__file__`,
    never from the repo-root cwd)
  - infra: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
  - scripts: `bash -n`, `shellcheck`, and the suites under `scripts/tests/`
  - workflows: `actionlint .github/workflows/*.yml`
- The rasterizer is **dark** until Task 12: `renderedRouting` defaults to `"off"`
  and `rasterizerImageTag` defaults to empty, so no task before Task 12 changes
  what a viewer receives.
- Licence Apache-2.0. Code ported from elsewhere keeps a comment naming its
  origin (Task 13/14 port nothing; Task 3's style-matching helpers port
  `~/repos/portolan-registry-qgis/portolan_registry_qgis/core/style.py` ideas only
  — copy, never depend at runtime).
- Small conventional commits (`feat(rasterizer): …`, `feat(sync): …`,
  `docs(contracts): …`), each message ending with:
  `Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>`.
- Names fixed once, used everywhere (do not invent variants): route prefixes
  `/rendered/`, `/wmts/`, `/ogc/`; reserved first segment under `/rendered/` is
  `basemaps`; CDK context `rasterizerImageTag`, `renderedRouting`,
  `rasterizerReservedConcurrency`, `rasterizerMemoryMb`; ECR repository
  `portolan-rasterizer`; Lambda function `portolan-rasterizer`; CloudFront origin
  id `rasterizer`; env vars `PUBLIC_BASE`, `CHIITILER_BASE`, `TILE_SIZE`,
  `RENDER_TIMEOUT_MS`, `STYLE_FETCH_TIMEOUT_MS`, `MAX_IMAGE_BYTES`; response
  header `X-Portolan-Renderer`; sync modules `wmts.py`, `ogcapi.py`; matrix set
  ids `WebMercatorQuad` and `GoogleMapsCompatible`.

## Review Focus

1. **A request engineered to make chiitiler fetch somebody else's URL** — a query
   string (`?url=http://169.254.169.254/…`), a percent-encoded host in a path
   segment, `@` userinfo inside the style segment, a `\` or `..`, an absolute URL
   pasted as the style id. Every one must 404 at the edge or 404 in the shim, and
   chiitiler must never be called. → Tasks 3, 4, 7, 16.
2. **The generated edge function outgrowing 10,240 bytes**, which fails *every*
   request on the distribution, not just the new routes. Measured in a test at the
   maximum region count, printed in both edge tasks. → Tasks 7, 8.
3. **An identifier that makes a Phase 2 path ambiguous** — a catalog literally
   named `basemaps` (legal under §1's catalog grammar) colliding with
   `/rendered/basemaps/…`; a collection path with a segment equal to `tiles` or
   `tileMatrixSets` colliding with the OGC path grammar. Each must be detected at
   sync time and left out of the affected documents with a warning, never
   silently mis-served. → Tasks 2, 8, 14.
4. **A render that "succeeds" but is useless** — a fully transparent tile, or a
   labelled style rendered without labels because a glyph range 404'd. Both are
   200s today; the checks must catch them. → Tasks 4, 6, 16.
5. **A crawler discovering `/rendered`** — every tile is a cold render, the cache
   hit ratio collapses and the month's budget goes in a day. Reserved concurrency,
   a `/rendered`-scoped WAF rate rule and an hourly invocation alarm must all be
   in place *before* the route is wired. → Tasks 9, 10, 12.

---

### Task 1: SPIKE — chiitiler 2.x on this machine, against live published styles (CONTROLLER-ONLY)

No AWS, no Docker (neither is available here): chiitiler is run from npm with
Node 22. Nothing else in this plan starts until this task's result file exists and
answer **R1** is YES.

**Files:**
- Create: `.superpowers/sdd/2026-12-05-phase-2-compat/spike-chiitiler.md` (the only file this task commits)

**Interfaces:**
- Produces the measured answers later tasks cite: **R1** chiitiler 2.x installs
  and renders on this machine (darwin-arm64 prebuilt for ml2drender present?);
  **R2** the exact tile request form that works (`/tiles/{z}/{x}/{y}{@2x}.{ext}?url=…`
  — confirm path, confirm which of `tileSize`, `quality`, `bgcolor`/background
  parameters exist and their spellings); **R3** warm and cold render times and peak
  RSS for a basemap style and a registry style; **R4** label legibility at
  `tileSize=256` vs `512` (decides the base tile size — see the decision rule
  below); **R5** how to get JPEG on white and PNG/WebP transparent (plan.md
  decision 6); **R6** what chiitiler does when a glyph range 404s and when the
  style URL 404s (status, body, whether the process survives); **R7** whether
  chiitiler can be *imported* in-process or must be spawned as a child process;
  **R8** the exact npm version and the container tag/digest to pin
  (`ghcr.io/kanahiro/chiitiler:v<version>`).

- [ ] **Step 1: Install chiitiler 2.x in a scratch directory**

In `/tmp`, not in the repo: `npm init -y && npm i chiitiler@2` with Node 22.
Record the resolved version, the install log's native-addon lines, and whether
ml2drender needed a build from source.

- [ ] **Step 2: STOP CONDITION**

If chiitiler 2.x cannot run here at all, write the result file with the evidence
and **stop the plan**: Tasks 3–6 would then have to be developed blind against a
CI-only renderer, which is a different plan. Do not start Task 2.

- [ ] **Step 3: Answer R2, R5, R6 — render real tiles through the live service**

Start chiitiler on `127.0.0.1:3000` and fetch, recording the full response
headers, byte size and a saved PNG for each:

```
/tiles/5/16/10.png?url=https://tiles.portolan-sdi.org/basemaps/styles/protomaps-light.json
/tiles/5/16/10@2x.png?url=https://tiles.portolan-sdi.org/basemaps/styles/protomaps-light.json
/tiles/4/8/5.png?url=https://tiles.portolan-sdi.org/styles/gaul-geoparquet/l1/style.json
/tiles/4/8/5.webp?url=…   /tiles/4/8/5.jpg?url=…
/tiles/4/8/5.png?url=https://tiles.portolan-sdi.org/styles/does/not/exist.json
```

For R6, also serve a local style whose `glyphs` points at a 404ing host and
record whether the render still returns and whether the process stays up.

- [ ] **Step 4: Answer R4 — the tile-size decision**

Render `/tiles/5/16/10.png` of `protomaps-light` at `tileSize=256` and
`tileSize=512` and compare label legibility by eye at 1:1.
**Decision rule, recorded in the result file:** if 256 px labels are legible, the
base tile is **256×256** (`@2x` → 512×512), which is what `GoogleMapsCompatible`
and `WebMercatorQuad` declare (256) and what a plain XYZ raster client expects.
If they are not, the base tile is **512×512**, `@2x` → 1024, and Task 13 must
declare a 512-px matrix set instead of `GoogleMapsCompatible` — a scope change the
controller approves before Task 13 starts.

- [ ] **Step 5: Answer R3 — timings and memory**

20 sequential renders of each style, then 20 after a 5-minute idle. Report p50/p95
and peak RSS. Compare against `docs/plan.md`'s spike thresholds (warm ≤ 1.2 s p95,
cold ≤ 6 s). A p95 over 2.5 s warm means Task 9's memory default must rise and the
cost ceiling be recomputed — say so explicitly.

- [ ] **Step 6: Answer R7 and R8, write the result file and commit**

```bash
git add .superpowers/sdd/2026-12-05-phase-2-compat/spike-chiitiler.md
git commit -m "docs(spike): measured chiitiler 2.x answers for the Phase 2 rasterizer"
```

One section per answer R1–R8, each with the command and its literal output, and a
final GO / NO-GO line.

---

### Task 2: Extend docs/contracts.md with every Phase 2 interface

Pure documentation, and the review gate for all of Phase 2's interfaces: no code
in this task. Cites Task 1's R2/R4/R5 for the parameters and tile size it pins.

**Files:**
- Modify: `docs/contracts.md` — §2 (route table), §5 (edge rules), §9 (content types), and three new sections §14, §15, §16

**Interfaces:**
- Produces the names every later task uses. Write these entries, exactly:

**§2 route table additions** (appended in this order, before the `anything else`
row):

| Route | Origin | Notes |
|---|---|---|
| `/rendered/{catalog}/{collection path}/{style ID}/{z}/{x}/{y}.{ext}` and `…/{y}@2x.{ext}` | rasterizer | `{ext}` is exactly one of `png`, `webp`, `jpg` (never `jpeg`: one cache key per image). Parsed from the right: last three segments are `{z}/{x}/{y}[@2x].{ext}`, the one before is the style ID, everything between `/rendered/` and that is `{catalog}/{collection path}` — at least two segments. `0 ≤ z ≤ 22` (tighter than §2's 30: no style is rendered past 22), `0 ≤ x,y < 2^z` |
| `/rendered/basemaps/{name}/{z}/{x}/{y}[@2x].{ext}` | rasterizer | `basemaps` is a **reserved first segment** under `/rendered/`: a registry catalog whose ID is literally `basemaps` gets no `/rendered` route, no WMTS layer and no OGC document, and the sync run records a warning (its `/vector`, TileJSON, styles and pages are unaffected) |
| `/wmts/{catalog}/1.0.0/WMTSCapabilities.xml` | site bucket | |
| `/wmts/{catalog}/{first collection segment}/1.0.0/WMTSCapabilities.xml` | site bucket | only for a catalog over `MAX_WMTS_LAYERS_PER_DOCUMENT` (500) layers (§15) |
| `/wmts/basemaps/1.0.0/WMTSCapabilities.xml` | site bucket | |
| `/ogc/`, `/ogc/tileMatrixSets`, `/ogc/tileMatrixSets/WebMercatorQuad`, `/ogc/{catalog}/`, `/ogc/{catalog}/conformance`, `/ogc/{catalog}/api`, `/ogc/{catalog}/collections`, `/ogc/{catalog}/collections/{collectionId}`, `/ogc/{catalog}/collections/{collectionId}/tiles`, `/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad` | site bucket | every one maps to the site-bucket key `{path without leading slash, without trailing slash}/index.json`; a trailing slash is accepted and means the same document (§16) |

**§5 edge rule additions:**
- `/rendered/*` is validated and forwarded **unchanged**; the edge builds no style
  URL and performs no rewrite on it (see the deviation note in §14 on why the
  shim, not the edge, constructs the style URL). The query string is discarded
  here exactly as everywhere else.
- Percent-encoding stays rejected (404) everywhere except the `{fontstack}`
  segment of the fonts route **and** `%2F`/`%2f` inside the `{collectionId}`
  segment of an `/ogc/` path, which is decoded to `/` before the segment
  character check and before the key is built. No other percent sequence is
  accepted on an `/ogc/` path.
- An `/ogc/` path's `{collectionId}` may therefore contain `/`; the path is parsed
  **from the left** against §16's fixed grammar, and `/tiles` is recognised at its
  **last** occurrence. A tileset whose collection path contains a segment equal to
  `tiles` or `tileMatrixSets` is left out of the OGC documents entirely (§16), so
  the ambiguous form is never advertised.
- `/wmts/*` accepts only the exact shapes in §2 and is forwarded unchanged.

**§9 content-type additions:**

| Suffix / prefix | Content-Type | Cache-Control |
|---|---|---|
| `.xml` (prefix `wmts/`) | `application/xml` | `public, max-age=300, s-maxage=3600, stale-while-revalidate=86400` (the ordinary generated-document row) |
| prefix `ogc/` (always `.json`) | `application/json` | the ordinary `.json` row |

**New §14 "Rasterizer HTTP behaviour"** — write it in §4's shape:
- Methods `GET`, `HEAD`, `OPTIONS`; anything else 405.
- The style URL is `{PUBLIC_BASE}/styles/{catalog}/{collection path}/{style ID}.json`,
  or `{PUBLIC_BASE}/basemaps/styles/{name}.json` for the reserved `basemaps`
  segment, built **from the request path only**. The shim never reads the request's
  query string, never forwards it, and re-checks the constructed URL by parsing:
  scheme `https`, host exactly the host of `PUBLIC_BASE`, no userinfo, no port,
  path starting `/styles/` or `/basemaps/styles/`, no `%`, no `..`.

| Case | Status | Body | `Cache-Control` |
|---|---|---|---|
| rendered | 200 | image bytes | `public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800` |
| `If-None-Match` matches | 304 | empty | same |
| path not matching §2, `z > 22`, bad coordinates, unsupported extension, constructed style URL failing the re-check, or the style URL answering 403/404 | 404 | short JSON | `public, max-age=300` |
| style fetch error, chiitiler error, render exceeding `RENDER_TIMEOUT_MS` (20,000), image over `MAX_IMAGE_BYTES` (4 MiB) | 502 | short JSON | `no-store` |
| chiitiler not ready | 503 | short JSON | `no-store` |

- `Content-Type`: `image/png`, `image/webp`, `image/jpeg`. `Content-Length` on
  every response with a body; omitted on 204/304.
- `ETag`: strong, quoted, first 128 bits of SHA-256 of the body, hex (as §4).
- Every response carries `Access-Control-Allow-Origin: *`,
  `Access-Control-Expose-Headers: ETag, Content-Length, Content-Type, X-Portolan-Renderer`,
  `Timing-Allow-Origin: *`, `X-Content-Type-Options: nosniff`,
  `X-Portolan-Renderer: chiitiler/{version}`, and `Server-Timing` with `style`,
  `render` and `total` entries — fixed tokens and numbers only, never a URL, host,
  style ID or error text.
- `OPTIONS` → 204 with `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: If-None-Match`, `Access-Control-Max-Age: 86400`.
- Base tile size is Task 1 R4's answer (256 unless that spike says otherwise);
  `@2x` doubles it. PNG and WebP are transparent, JPEG is drawn on white
  (`docs/plan.md` decision 6).
- The rasterizer holds no manifest and emits no `X-Portolan-Build`.

**New §15 "WMTS capabilities documents"** — one `<Layer>` per tileset that has at
least one published style (`result` in `ok`/`ok_with_notes`), or that is a raster
PMTiles tileset (`kind: raster`, which gets the single style `default` and a
`ResourceURL` pointing at `/vector/{id}/{z}/{x}/{y}.{ext}`). `ows:Identifier` is
the tileset ID verbatim, slashes kept. Each published style is one `<Style>`,
whose `ResourceURL` `template` is the absolute
`{PUBLIC_BASE}/rendered/{catalog}/{collection path}/{style ID}/{TileMatrix}/{TileCol}/{TileRow}.png`
(column before row — the placeholders are named, so the order in the URL is ours).
Two `<TileMatrixSet>`s with identical geometry, `GoogleMapsCompatible`
(`urn:ogc:def:crs:EPSG::3857`) and `WebMercatorQuad`, levels 0–22, with a
per-layer `<TileMatrixSetLimits>` from the archive header's bounds and zooms.
`MAX_WMTS_LAYERS_PER_DOCUMENT = 500`: a catalog over that gets one document per
first collection-path segment **and** a catalog-level document truncated to the
first 500 layers by tileset ID with an XML comment saying so. A document over
`documents.MAX_DOCUMENT_BYTES` (8 MiB) is not written and the run warns. A KVP
`GetCapabilities`/`GetTile` rewrite is **explicitly deferred** (Task 19 decides).

**New §16 "OGC API - Tiles documents"** — the document set and key mapping above;
`WebMercatorQuad` only; one *collection* per **tileset** (`collectionId` is the
tileset ID, advertised with `/` percent-encoded as `%2F`); conformance classes
declared, exactly:
`http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/{core,tileset,tilesets-list,geodata-tilesets,mvt,png,oas30}`
and `http://www.opengis.net/spec/tms/2.0/conf/{tilematrixset,tilematrixsetlimits,tilesetmetadata,json-tilematrixset,json-tilematrixsetlimits,json-tilesetmetadata}`
(URIs verified 2026-12-05 against the OGC reference implementation at
`https://maps.gnosis.earth/ogcapi/conformance`). `dataset-tilesets` is **not**
declared (deviation D4 below). `/ogc/` itself is a convenience index, not a
conformant landing page; the conformant entry point is `/ogc/{catalog}/`.
Tileset metadata carries `title`, `tileMatrixSetURI`
(`http://www.opengis.net/def/tilematrixset/OGC/1.0/WebMercatorQuad`), `crs`
(`http://www.opengis.net/def/crs/EPSG/0/3857`), `dataType` (`vector` or `map`),
`tileMatrixSetLimits`, `layers`, `centerPoint`, and templated `item` links with
`type` `application/vnd.mapbox-vector-tile` → `/vector/{id}/{tileMatrix}/{tileCol}/{tileRow}.mvt`
and `image/png` → `/rendered/…/{tileMatrix}/{tileCol}/{tileRow}.png`. **HTML
representations are not generated in Phase 2** (deviation D3): the query string is
discarded at the edge, so `?f=json` and `?f=html` both return the JSON document,
no `html` conformance class is declared, and the catalog's existing
`/catalogs/{catalog}/` page is linked from the landing document as its
human-readable companion.

- [ ] **Step 1: Write the four amended sections and the three new ones**

Keep the file's voice: say what, not why, with the reason in one clause where a
reader would otherwise "fix" it.

- [ ] **Step 2: Record the four deviations from `docs/plan.md` in `docs/plan.md`'s Phase 2 section**

Append a short "Phase 2 as built" note under Phase 2 naming:
**D1** the shim, not the CloudFront Function, constructs the style URL (the
invariant is kept — the URL still comes from the path alone and the viewer's query
string is still discarded — but the edge byte budget and `/rendered`'s lack of any
rewrite make the shim the right place, and it is the layer that must re-check
anyway);
**D2** `/rendered` has no named presets because there are no raster parameters to
name: `@2x` and the extension are the whole parameter space (named presets remain
Phase 3's `/raster` mechanism);
**D3** no HTML representations of OGC documents in Phase 2, and no `Accept`-based
negotiation at all — `Accept` in the cache key would break the path-only cache key
that the flat-rate CloudFront plan depends on, and ~22,000 extra HTML objects buy
nothing the catalog pages do not already give;
**D4** `dataset-tilesets` is not declared: a dataset-level tileset means rendering
a whole catalog's collections into one tile, which this architecture does not do.

- [ ] **Step 3: Check nothing already in the file contradicts the additions**

Run: `grep -n "rendered\|wmts\|ogc\|f=json\|Accept" docs/contracts.md`
Expected: no surviving statement that conflicts with §14–§16 (in particular §5's
blanket percent-encoding rule now names the `%2F` exception).

- [ ] **Step 4: Commit**

```bash
git add docs/contracts.md docs/plan.md
git commit -m "docs(contracts): Phase 2 routes, rasterizer behaviour, WMTS and OGC documents"
```

---

### Task 3: Rasterizer — path parsing and style-URL construction

Pure functions, no I/O, no network. Contract sections: **§2** (`/rendered` rows),
**§14**.

**Files:**
- Create: `engines/rasterizer/src/route.js`
- Create: `engines/rasterizer/src/styleurl.js`
- Create: `engines/rasterizer/package.json` (private, `"type": "module"`, `"test": "node --test"`, no dependencies yet)
- Test: `engines/rasterizer/test/route.test.js`, `engines/rasterizer/test/styleurl.test.js`

**Interfaces:**
- Produces:
  - `route.js`: `export function parseRenderedPath(pathname)` →
    `{ kind: "collection", catalog, collectionPath, styleId, z, x, y, scale, ext }`
    or `{ kind: "basemap", name, z, x, y, scale, ext }`, else `null`.
    `z/x/y` are numbers, `scale` is `1` or `2`, `ext` is `"png" | "webp" | "jpg"`.
    `export const MAX_RENDER_ZOOM = 22;`
    `export const RENDER_EXTENSIONS = ["png", "webp", "jpg"];`
    `export const BASEMAP_SEGMENT = "basemaps";`
  - `styleurl.js`: `export function styleUrlFor(parsed, publicBase)` → absolute
    URL string (never `null` for a `parsed` that `parseRenderedPath` returned);
    `export function isOurStyleUrl(url, publicBase)` → boolean, by parsing with
    `new URL()`, never by string prefix.

- [ ] **Step 1: Write the failing tests**

```js
// route.test.js
test('parses a collection tile', …)        // '/rendered/gaul-geoparquet/l1/style/4/8/5.png'
                                            // -> {kind:'collection', catalog:'gaul-geoparquet',
                                            //     collectionPath:'l1', styleId:'style',
                                            //     z:4,x:8,y:5,scale:1,ext:'png'}
test('parses a deep collection path', …)   // '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp'
                                            // -> collectionPath 'cc0/humanitarian/adm0-polygons'
test('parses @2x', …)                      // '…/5@2x.png' -> scale 2
test('parses a basemap tile', …)           // '/rendered/basemaps/protomaps-light/5/16/10.png'
test.each([...])('rejects %s', …)          // every one must return null:
//  '/rendered/gaul-geoparquet/l1/style/4/8/5.jpeg'   (jpeg not accepted)
//  '/rendered/gaul-geoparquet/l1/style/4/8/5.svg'
//  '/rendered/gaul-geoparquet/style/4/8/5.png'       (only one segment before the style)
//  '/rendered/gaul-geoparquet/l1/style/23/8/5.png'   (z > 22)
//  '/rendered/gaul-geoparquet/l1/style/4/16/5.png'   (x >= 2^4)
//  '/rendered/gaul-geoparquet/l1/style/04/8/5.png'   (leading zero)
//  '/rendered/gaul-geoparquet/l1/style/4/8/5@3x.png'
//  '/rendered/gaul-geoparquet/l1/st%2Fyle/4/8/5.png' (percent-encoding)
//  '/rendered/gaul-geoparquet/l1/../style/4/8/5.png'
//  '/rendered/gaul-geoparquet/l1//style/4/8/5.png'
//  '/rendered/gaul-geoparquet/l1/sty\\le/4/8/5.png'
//  '/rendered/basemaps/protomaps-light/extra/5/16/10.png'  (basemap name is one segment)
//  '/rendered/'  '/rendered'  ''  '/vector/a/b/4/8/5.png'
//  a 1,100-character path, and a path with a control character

// styleurl.test.js
test('builds a collection style URL', …)
  // -> 'https://tiles.portolan-sdi.org/styles/fieldmaps-international/cc0/humanitarian/adm0-polygons/default.json'
test('builds a basemap style URL', …)
  // -> 'https://tiles.portolan-sdi.org/basemaps/styles/protomaps-light.json'
test.each([...])('isOurStyleUrl rejects %s', …)   // REVIEW FOCUS 1
//  'http://tiles.portolan-sdi.org/styles/a/b.json'           (scheme)
//  'https://tiles.portolan-sdi.org:8443/styles/a/b.json'     (port)
//  'https://user@tiles.portolan-sdi.org/styles/a/b.json'     (userinfo)
//  'https://tiles.portolan-sdi.org.evil.test/styles/a/b.json'
//  'https://evil.test/?x=https://tiles.portolan-sdi.org/styles/a/b.json'
//  'https://tiles.portolan-sdi.org/manifest/full.json'
//  'https://tiles.portolan-sdi.org/styles/../manifest/full.json'
//  'https://tiles.portolan-sdi.org/styles/a/b.json?url=http://169.254.169.254/'
//  'file:///etc/passwd', 'http://169.254.169.254/latest/meta-data/', 'not a url'
test('accepts exactly the two forms styleUrlFor produces', …)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd engines/rasterizer && npm test`
Expected: FAIL — `src/route.js` does not exist.

- [ ] **Step 3: Implement `parseRenderedPath` and the two `styleurl.js` functions**

Parse from the right, as `contracts.md` §2 requires, with the same segment
character class the edge uses (`[A-Za-z0-9._~:@-]+`) and the same coordinate rule
(decimal, no leading zeros except `0`). Reject the whole path on `%`, `..`, `//`,
`\`, a control character, or a length over 1,024 — the shim must stand alone even
if the edge in front of it ever changed.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd engines/rasterizer && npm test`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add engines/rasterizer
git commit -m "feat(rasterizer): parse /rendered paths and build only our own style URLs"
```

---

### Task 4: Rasterizer — the shim HTTP server

The one place Lambda Web Adapter talks to. Contract sections: **§14**.

**Files:**
- Create: `engines/rasterizer/src/respond.js`
- Create: `engines/rasterizer/src/server.js`
- Create: `engines/rasterizer/src/config.js`
- Test: `engines/rasterizer/test/respond.test.js`, `engines/rasterizer/test/server.test.js`

**Interfaces:**
- Consumes: `parseRenderedPath`, `styleUrlFor`, `isOurStyleUrl`, `MAX_RENDER_ZOOM` (Task 3).
- Produces:
  - `config.js`: `export function loadConfig(env)` →
    `{ publicBase, chiitilerBase, tileSize, renderTimeoutMs, styleFetchTimeoutMs, maxImageBytes, rendererVersion }`,
    reading `PUBLIC_BASE` (default `https://tiles.portolan-sdi.org`),
    `CHIITILER_BASE` (default `http://127.0.0.1:3000`), `TILE_SIZE` (default from
    Task 1 R4), `RENDER_TIMEOUT_MS` (20000), `STYLE_FETCH_TIMEOUT_MS` (4000),
    `MAX_IMAGE_BYTES` (4194304); throws naming the variable on a non-numeric or
    out-of-range value.
  - `respond.js`: `export function imageResponse({body, ext, rendererVersion, timings})`,
    `export function errorResponse(status, message, {rendererVersion})`,
    `export function optionsResponse({rendererVersion})`,
    `export function etagOf(buffer)` (first 128 bits of SHA-256, hex, quoted),
    `export const EXPOSE_HEADERS`. Each returns
    `{ status, headers: Record<string,string>, body: Buffer|string }`.
  - `server.js`: `export function createHandler({config, fetchImpl = fetch})` →
    `async (req, res) => void` suitable for `node:http`;
    `export function createServer(opts)` → `http.Server`.

- [ ] **Step 1: Write the failing tests**

`respond.test.js` pins the exact header values of §14 (CORS, expose list,
`X-Content-Type-Options`, `Timing-Allow-Origin`, `X-Portolan-Renderer`,
`Server-Timing` token names, both `Cache-Control` strings, the ETag of a known
buffer).

`server.test.js` runs the handler against two loopback fixture servers — a fake
style host and a fake chiitiler — injected through `fetchImpl` and
`config.chiitilerBase`:

```js
test('200 with the rendered bytes, mutable cache-control and an ETag', …)
test('HEAD returns the same headers with no body', …)
test('OPTIONS returns 204 and the allow headers', …)
test('POST returns 405', …)
test('304 when If-None-Match matches the ETag', …)
test('404 when the path does not parse', …)                       // REVIEW FOCUS 1
test('404 when the style URL answers 404', …)
test('404 when the style URL answers 403', …)
test('502 when the style fetch errors', …)
test('502 when chiitiler answers 500', …)
test('502 when the render exceeds RENDER_TIMEOUT_MS', …)          // fake chiitiler sleeps
test('502 when the image exceeds MAX_IMAGE_BYTES', …)             // and the read stops at the limit
test('503 when chiitiler is unreachable', …)
test('the chiitiler request is built only from the parsed path', …)
  // the fake chiitiler asserts: method GET, path '/tiles/4/8/5.png',
  // query exactly {url: '<our style URL>', tileSize: '<config>'}
  // (plus Task 1 R5's jpeg-background parameter for .jpg), and NOTHING else
test('a viewer query string never reaches chiitiler', …)           // REVIEW FOCUS 1
  // GET '/rendered/a/b/c/4/8/5.png?url=http://169.254.169.254/&f=html'
  // -> the fake chiitiler saw only our own style URL
test('a viewer Host/X-Forwarded-Host header never reaches chiitiler', …)
test('no response body ever contains the style URL or the upstream error text', …)
test('a fully transparent render is still a 200', …)               // REVIEW FOCUS 4
  // documented: blankness is a *check* concern (Task 16), not a status
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd engines/rasterizer && npm test`
Expected: FAIL — `src/server.js` does not exist.

- [ ] **Step 3: Implement `config.js`, `respond.js` and `server.js`**

The handler's order is fixed: method gate → parse the path → build the style URL →
`isOurStyleUrl` re-check (a failure here is a 404 and a `console.log` of a fixed
token, never the URL) → `HEAD` the style URL with
`STYLE_FETCH_TIMEOUT_MS` to turn an unknown style into a cheap 404 → call
chiitiler on loopback with an `AbortSignal` at `RENDER_TIMEOUT_MS`, reading at
most `MAX_IMAGE_BYTES` and stopping *at* the limit → respond. The chiitiler URL is
assembled with `new URL()` and `URLSearchParams`, never string concatenation of
anything path-derived.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd engines/rasterizer && npm test`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add engines/rasterizer
git commit -m "feat(rasterizer): the shim server, its status table and its headers"
```

---

### Task 5: Rasterizer — runs locally against the live published styles (demo milestone)

The first point at which Phase 2 is visible: a real tile of a real published
style, rendered on this machine, no AWS and no Docker. Pins the chiitiler
dependency at Task 1 R8's exact version.

**Files:**
- Modify: `engines/rasterizer/package.json` (add `chiitiler` at the exact version, with the justification comment; add `"start"` and `"e2e"` scripts)
- Create: `engines/rasterizer/src/bin/local.js` (spawns chiitiler on `127.0.0.1:3000`, starts the shim on `127.0.0.1:8080`, shuts both down on `SIGINT`)
- Create: `engines/rasterizer/scripts/local-render.sh` (bash 3.2, shellcheck-clean)
- Create: `engines/rasterizer/README.md`
- Test: `engines/rasterizer/test/local-bin.test.js` (process wiring only, chiitiler stubbed by `CHIITILER_CMD`)

**Interfaces:**
- Consumes: `createServer`, `loadConfig` (Task 4).
- Produces: `local.js` honours `CHIITILER_CMD` (default `npx chiitiler serve`) so
  tests can substitute a stub; `scripts/local-render.sh [style-path] [z] [x] [y]`
  writes `*.png` into a temp directory and prints the sizes.

- [ ] **Step 1: Write the failing test**

```js
test('local.js starts the shim only after the stub chiitiler is listening', …)
test('local.js exits non-zero when chiitiler exits', …)
test('local.js kills chiitiler on SIGINT', …)
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd engines/rasterizer && npm test`
Expected: FAIL — `src/bin/local.js` does not exist.

- [ ] **Step 3: Implement `local.js` and `scripts/local-render.sh`**

The script renders, against the live service and with no credentials of any kind:
`/rendered/basemaps/protomaps-light/5/16/10.png`,
`…/protomaps-light/5/16/10@2x.png`,
`/rendered/gaul-geoparquet/l1/style/4/8/5.png`,
`/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp`,
then the two that must fail: `…/5.jpeg` and
`/rendered/gaul-geoparquet/l1/style/4/8/5.png?url=http://169.254.169.254/`.
It asserts each image is over 1,000 bytes, has the right magic bytes, and is not
uniform (more than one distinct pixel value), and that the two failures are 404s
with no chiitiler invocation logged.

- [ ] **Step 4: Run the demo and the unit suite**

Run: `cd engines/rasterizer && npm test && bash scripts/local-render.sh`
Expected: PASS; the script prints four images with sizes and "2 expected 404s".
Paste its output into the commit message body.

- [ ] **Step 5: Write `README.md`**

What the shim is, why chiitiler never faces the internet, the env vars, how to run
it locally, and the sentence that this directory holds no AWS credentials and
needs none.

- [ ] **Step 6: Commit**

```bash
git add engines/rasterizer
git commit -m "feat(rasterizer): run locally and render live published styles"
```

---

### Task 6: Rasterizer — container image, Lambda Web Adapter, and the CI job that proves it

Authored here, **verified in CI** (no Docker on this machine). Contract sections:
none new.

**Files:**
- Create: `engines/rasterizer/Dockerfile`
- Create: `engines/rasterizer/entrypoint.sh`
- Create: `engines/rasterizer/.dockerignore`
- Create: `engines/rasterizer/test/e2e.test.js` (the in-container end-to-end suite CI runs)
- Modify: `.github/workflows/ci.yml` (new `rasterizer` and `rasterizer-image` jobs; add both to `summary`)
- Modify: `engines/rasterizer/README.md`

**Interfaces:**
- Produces: an image whose `CMD` is `entrypoint.sh`, which starts chiitiler on
  `127.0.0.1:3000` and the shim on `0.0.0.0:${AWS_LWA_PORT:-8080}`, with the
  adapter copied from `public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1` (pin the
  digest) into `/opt/extensions/lambda-adapter`, and
  `AWS_LWA_READINESS_CHECK_PATH=/healthz`, `AWS_LWA_READINESS_CHECK_PROTOCOL=http`,
  `AWS_LWA_INVOKE_MODE=buffered`, `AWS_LWA_PORT=8080`. The shim serves `/healthz`
  (200 only once chiitiler answers on loopback; 503 before).

- [ ] **Step 1: Write the failing `/healthz` test**

In `engines/rasterizer/test/server.test.js` (Task 4's file):
`test('GET /healthz is 503 before chiitiler answers and 200 after', …)`.
Run `cd engines/rasterizer && npm test` — FAIL, then implement `/healthz` in
`server.js` and see it PASS.

- [ ] **Step 2: Write the e2e suite**

`test/e2e.test.js` (run only by `npm run e2e`, never by `npm test`): fetches the
six URLs of Task 5's script against `E2E_BASE` (the container's mapped port),
plus — REVIEW FOCUS 4 — renders `protomaps-light` twice, once through a locally
served copy of the style with its `symbol` layers removed, and asserts the two
images differ and the labelled one has strictly more distinct colours.

- [ ] **Step 3: Write the Dockerfile and entrypoint**

Base `public.ecr.aws/docker/library/node:22-slim` (pinned by digest), copy only
`package.json`, the lockfile and `src/`, `npm ci --omit=dev`, non-root user,
`ENV` defaults from the Interfaces block, and a comment recording that chiitiler
2.x needs no GPU, Xvfb or sharp (Task 1 R1) so no system packages are installed.
`entrypoint.sh` is bash, `set -euo pipefail`, starts chiitiler in the background
bound to `127.0.0.1`, `exec`s the shim, and traps to kill the child.

- [ ] **Step 4: Add the two CI jobs**

`rasterizer`: Node 22, `cd engines/rasterizer && npm ci && npm test`.
`rasterizer-image`: `docker build engines/rasterizer`, run the container with
`-p 8080:8080`, wait for `/healthz`, then `E2E_BASE=http://127.0.0.1:8080 npm run e2e`.
Add both to the `summary` job's `needs` and its table.

- [ ] **Step 5: Verify**

Run locally: `cd engines/rasterizer && npm test`, `bash -n entrypoint.sh`,
`shellcheck entrypoint.sh`, `actionlint .github/workflows/*.yml` — all clean.
**CONTROLLER-RUN:** push the branch and confirm the `rasterizer-image` job passes;
paste the job URL into the review note. (If the controller is not pushing yet,
this task's gate is deferred to Task 12's rollout, which must then include it.)

- [ ] **Step 6: Commit**

```bash
git add engines/rasterizer .github/workflows/ci.yml
git commit -m "feat(rasterizer): container image on Lambda Web Adapter, with a CI end-to-end job"
```

---

### Task 7: Edge — the `/rendered` route, and the first size measurement

Contract sections: **§2** (`/rendered` rows), **§5**.

**Files:**
- Modify: `edge/viewer-request.js`
- Test: `edge/test/viewer-request.test.js`, `edge/test/cases.js`
- Test: `infra/test/edge-code.test.ts` (the generated-size assertion)

**Interfaces:**
- Consumes: nothing from earlier tasks (the edge shares no code with the shim — by
  design: two independent implementations of the same grammar, and the shim is the
  one that must stand alone).
- Produces: `route()` gains `if (uri.indexOf('/rendered/') === 0) return routeRendered(uri);`,
  returning the URI **unchanged** on a match and `null` otherwise; `GATEWAY_KEY`
  stays `null` for `/rendered` (no KeyValueStore lookup on this route).

- [ ] **Step 1: Write the failing tests**

Add to `edge/test/cases.js` the accept/reject table — the same inputs as Task 3's
`route.test.js`, plus the edge-specific ones:

```js
// accepted, URI unchanged, querystring emptied:
'/rendered/gaul-geoparquet/l1/style/4/8/5.png'
'/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5@2x.webp'
'/rendered/basemaps/protomaps-light/5/16/10.jpg'
// 404:
'/rendered/gaul-geoparquet/l1/style/4/8/5.jpeg'
'/rendered/gaul-geoparquet/l1/style/23/8/5.png'
'/rendered/gaul-geoparquet/style/4/8/5.png'
'/rendered/basemaps/protomaps-light/extra/5/16/10.png'
'/rendered/a/b/c/4/8/5.png%00'
'/rendered/'
```

```js
test('a /rendered request does no KeyValueStore lookup', …)   // kvs stub call count 0
test('the viewer query string is removed on /rendered', …)    // REVIEW FOCUS 1
test('the committed source stays under its size limit', …)    // existing test, kept
```

In `infra/test/edge-code.test.ts`:

```ts
it("prints and bounds the generated size at the maximum region count", () => {
  const code = viewerRequestCode({ regions: sixWorstCaseRegions, routing: "on" });
  console.log(`generated edge bytes: ${Buffer.byteLength(code, "utf8")}`);
  expect(Buffer.byteLength(code, "utf8")).toBeLessThan(EDGE_CODE_LIMIT_BYTES);
});
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd edge && npm test`
Expected: FAIL — `/rendered/...` returns the edge's 404.

- [ ] **Step 3: Implement `routeRendered(uri)`**

Reuse `allValid`, `stripExt`, `isValidCoord` and `validTile`; add only what is new
— the `@2x` suffix and the `z ≤ 22` ceiling — and keep the function under 25
lines. Do not add a rewrite: §14/D1 puts style-URL construction in the shim.

- [ ] **Step 4: Run both suites and record the measured size**

Run: `cd edge && npm test && cd ../infra && pnpm test -- edge-code`
Expected: PASS. **Paste the printed `generated edge bytes` number into the commit
message body** — Task 8 compares against it.

- [ ] **Step 5: Commit**

```bash
git add edge infra/test/edge-code.test.ts
git commit -m "feat(edge): accept and forward the /rendered route"
```

---

### Task 8: Edge — the `/wmts` and `/ogc` routes, and the hard size gate

Contract sections: **§2** (WMTS and OGC rows), **§5** (the `%2F` exception and the
left-to-right OGC grammar).

**Files:**
- Modify: `edge/viewer-request.js`
- Test: `edge/test/viewer-request.test.js`, `edge/test/cases.js`
- Test: `infra/test/edge-code.test.ts`

**Interfaces:**
- Produces: `routeWmts(uri)` → the URI unchanged or `null`; `routeOgc(uri)` → the
  site-bucket path `…/index.json` or `null`.

- [ ] **Step 1: Write the failing tests**

```js
// WMTS, accepted unchanged:
'/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml'
'/wmts/berlin-geoportal/wfs/1.0.0/WMTSCapabilities.xml'
'/wmts/basemaps/1.0.0/WMTSCapabilities.xml'
// WMTS, 404:
'/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.XML'
'/wmts/gaul-geoparquet/WMTSCapabilities.xml'
'/wmts/gaul-geoparquet/1.0.0/GetCapabilities.xml'
'/wmts/gaul-geoparquet/a/b/1.0.0/WMTSCapabilities.xml'   // at most one extra segment

// OGC, rewritten:
'/ogc/'                                   -> '/ogc/index.json'
'/ogc'                                    -> '/ogc/index.json'
'/ogc/tileMatrixSets'                     -> '/ogc/tileMatrixSets/index.json'
'/ogc/tileMatrixSets/WebMercatorQuad'     -> '/ogc/tileMatrixSets/WebMercatorQuad/index.json'
'/ogc/gaul-geoparquet/'                   -> '/ogc/gaul-geoparquet/index.json'
'/ogc/gaul-geoparquet/conformance'        -> '…/conformance/index.json'
'/ogc/gaul-geoparquet/api'                -> '…/api/index.json'
'/ogc/gaul-geoparquet/collections'        -> '…/collections/index.json'
'/ogc/gaul-geoparquet/collections/l1'     -> '…/collections/l1/index.json'
'/ogc/gaul-geoparquet/collections/l1/tiles'                  -> '…/l1/tiles/index.json'
'/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad'  -> '…/WebMercatorQuad/index.json'
// %2F decoding (REVIEW FOCUS 3):
'/ogc/fieldmaps-international/collections/cc0%2Fhumanitarian%2Fadm0-polygons/tiles/WebMercatorQuad'
   -> '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/tiles/WebMercatorQuad/index.json'
'/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/tiles'   // literal slashes also work
// OGC, 404:
'/ogc/gaul-geoparquet/collections/l1/tiles/GoogleMapsCompatible'  // WebMercatorQuad only
'/ogc/gaul-geoparquet/collections/l1/items'
'/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad/1/2/3.mvt'  // tiles are /vector only
'/ogc/gaul-geoparquet/collections/a%20b/tiles'   // any percent sequence but %2F
'/ogc/gaul-geoparquet/collections/%2F/tiles'     // decodes to an empty segment
'/ogc/index.json'                                 // the key, not the route
```

```js
test('?f=html and ?f=json are both discarded and serve the JSON document', …)  // D3
test('an /ogc request does no KeyValueStore lookup', …)
```

In `infra/test/edge-code.test.ts`: the same printed-and-bounded size assertion,
now the **hard gate**.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd edge && npm test`
Expected: FAIL.

- [ ] **Step 3: Implement `routeWmts` and `routeOgc`**

`routeOgc` decodes only `%2F`/`%2f` (a literal scan, not `decodeURIComponent` —
which would accept everything), rejects any remaining `%`, splits, checks every
segment with `SEG_RE`, matches the grammar from the left with `/tiles` recognised
at its **last** occurrence, and appends `/index.html`-style `/index.json`. Keep
both functions as small as the test table allows; byte count is the gate.

- [ ] **Step 4: Run every suite and compare the size against Task 7's number**

Run: `cd edge && npm test && cd ../infra && pnpm test -- edge-code && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
Expected: PASS, and `generated edge bytes` under 10,240 at six regions.

- [ ] **Step 5: If the gate fails, walk the fallback ladder in order — and stop for the controller before step (c)**

(a) Tighten the new code only (shared helpers, shorter tables) and re-measure.
(b) Extend `infra/lib/edge-code.ts`'s `compact()` with a whitespace pass — strip
leading indentation and collapse runs of spaces outside string and regex literals
— guarded by `infra/test/edge-code-generated.test.ts`'s existing behavioural
equivalence suite plus a new case per route; measured gain must be reported.
(c) **Controller decision:** either move the static route tables
(`SIMPLE_FILES`, the stats/lookup patterns) into the KeyValueStore — which only
helps for *data*, costs an async lookup on routes that do none today, and needs a
`contracts.md` §11 amendment — or attach a **second** viewer-request function to
the `/rendered/*`, `/wmts/*` and `/ogc/*` behaviours only, each function with its
own 10,240-byte budget, which needs a `contracts.md` §5 amendment retiring the
"one function pair" rule. Do not pick one without the controller.

- [ ] **Step 6: Commit**

```bash
git add edge infra docs/contracts.md
git commit -m "feat(edge): route /wmts and /ogc, decoding %2F in collection ids"
```

---

### Task 9: Infra — ECR repository and the rasterizer stack (synth only, nothing deployed)

Contract sections: none (infrastructure).

**Files:**
- Create: `infra/lib/rasterizer-stack.ts`
- Modify: `infra/lib/config.ts`, `infra/cdk.json` (context defaults)
- Modify: `infra/lib/build-app.ts`
- Test: `infra/test/rasterizer-stack.test.ts`, `infra/test/config.test.ts`, `infra/test/tagging.test.ts`

**Interfaces:**
- Consumes: `AppConfig`, `COMPUTE_REGION`.
- Produces:
  - `config.ts`: `readonly rasterizerImageTag?: string` (context
    `rasterizerImageTag`; empty/absent means "repository only, no function"),
    `readonly renderedRouting: "on" | "off"` (default `"off"`),
    `readonly rasterizerReservedConcurrency: number` (default `6`),
    `readonly rasterizerMemoryMb: number` (default `1536`), each validated with a
    message naming the offending value, in `gatewayOriginShield`'s existing style.
  - `rasterizer-stack.ts`: `RASTERIZER_FUNCTION_NAME = "portolan-rasterizer"`,
    `RASTERIZER_REPOSITORY_NAME = "portolan-rasterizer"`,
    `class RasterizerStack extends Stack` with props `{ config: AppConfig }` and
    public `readonly repository: ecr.Repository` and
    `readonly functionUrl?: lambda.IFunctionUrl` (undefined when no image tag).
  - `buildApp` returns `rasterizer: RasterizerStack`.

- [ ] **Step 1: Write the failing tests**

```ts
// config.test.ts
it("defaults renderedRouting to off and the breaker to 6 at 1536 MB", …)
it.each([["-1"],["abc"],["0.5"]])("rejects rasterizerReservedConcurrency %p", …)
it("rejects an unknown renderedRouting value", …)
it("rejects a rasterizerImageTag that is not [A-Za-z0-9._-]{1,128}", …)

// rasterizer-stack.test.ts
it("creates the ECR repository with image scanning and a keep-last-10 rule", …)
it("creates no Lambda at all when rasterizerImageTag is unset", …)      // dark by default
it("creates a container-image Lambda from the tagged image when it is set", …)
  // AWS::Lambda::Function: FunctionName portolan-rasterizer, PackageType Image,
  // ImageUri ending ':abc123', MemorySize 1536, Timeout 25,
  // ReservedConcurrentExecutions 6, Architectures from Task 1 R1
it("sets the environment from contracts §14", …)
  // PUBLIC_BASE, CHIITILER_BASE http://127.0.0.1:3000, TILE_SIZE, RENDER_TIMEOUT_MS 20000,
  // STYLE_FETCH_TIMEOUT_MS 4000, MAX_IMAGE_BYTES 4194304 -- and NO AWS_* or CHIITILER_S3_* key
it("gives the execution role basic logging and nothing else", …)        // REVIEW FOCUS 1
  // only service-role/AWSLambdaBasicExecutionRole; no inline policy, no s3:*, no '*' resource
it("sets the function URL to AWS_IAM / BUFFERED", …)
it("lets CloudFront invoke the function URL", …)                        // both invoke actions
it("retains rasterizer logs for 14 days", …)
it("alarms on errors, throttles and p99 duration", …)                   // same shape as ComputeStack
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd infra && pnpm test`
Expected: FAIL — `rasterizer-stack` not found.

- [ ] **Step 3: Implement the config additions and `RasterizerStack`**

Model the function on `infra/lib/compute-stack.ts:60-128` (role, log group,
alarms, function URL). Use `lambda.DockerImageFunction` with
`lambda.DockerImageCode.fromEcr(this.repository, { tagOrDigest })` — **never**
`DockerImageAsset`, which would need Docker at synth time (not available here or
in the deploy job's synth step). Comment that the two-switch shape
(`rasterizerImageTag` creates the function, `renderedRouting` wires the route) is
what makes the staged rollout of Task 12 possible.

- [ ] **Step 4: Wire into `build-app.ts` and the tagging test**

After `compute`, before `cdn`. Add `RasterizerStack` to
`infra/test/tagging.test.ts`.

- [ ] **Step 5: Run the suite and the offline synth**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
then once more with `-c rasterizerImageTag=abc123` and confirm the function
appears.
Expected: PASS both.

- [ ] **Step 6: Commit**

```bash
git add infra
git commit -m "feat(infra): ECR repository and the rasterizer stack, dark by default"
```

---

### Task 10: Infra — the `/rendered/*` behaviour, its WAF rate rule, and its spend alarm

Contract sections: **§2** (the behaviour list gains `/rendered/*`).

**Files:**
- Modify: `infra/lib/cdn-stack.ts`
- Modify: `infra/lib/edge-stack.ts` (the `/rendered`-scoped rate rule)
- Modify: `infra/lib/ops-stack.ts` (hourly rasterizer-invocation alarm)
- Modify: `infra/lib/build-app.ts`
- Modify: `docs/contracts.md` §2 (behaviour order)
- Test: `infra/test/cdn-stack.test.ts`, `infra/test/edge-stack.test.ts`, `infra/test/ops-stack.test.ts`

**Interfaces:**
- Consumes: `RasterizerStack.functionUrl` (Task 9), `config.renderedRouting`.
- Produces: `CdnStackProps.rasterizerFunctionUrl?: lambda.IFunctionUrl`; the
  behaviour `/rendered/*` on origin id `rasterizer`, appended **after**
  `/basemaps/tiles/*` and **before** the `/__origin/*` declarations, present only
  when `renderedRouting === "on"` and the function URL exists.

- [ ] **Step 1: Write the failing tests**

```ts
// cdn-stack.test.ts
it("adds no rasterizer origin or behaviour when renderedRouting is off", …)   // default
it("keeps today's origin ids unchanged when it is on", …)
  // the two site/gateway ids and 'gateway-eu-central-1' are untouched; 'rasterizer' is appended
it("declares the /rendered/* behaviour after /basemaps/tiles/*", …)
  // CacheBehaviors order: *.json, /vector/*, /basemaps/tiles/*, /rendered/*, /__origin/...
it("uses CachingOptimized and forwards no query string to the rasterizer", …)
  // CachePolicyId is the managed CachingOptimized id; no OriginRequestPolicyId
it("signs the rasterizer origin with OAC and a 25s read timeout", …)
it("attaches the viewer-request function but not the viewer-response function", …)
  // the rasterizer sets its own CORS headers (contracts §14), like the gateway

// edge-stack.test.ts
it("adds a /rendered-scoped rate rule at priority 2, tighter than the global one", …)
  // RateBasedStatement limit 600, evaluationWindowSec 300, aggregateKeyType IP,
  // scopeDownStatement byteMatchStatement on UriPath STARTS_WITH '/rendered/',
  // the same rateLimitAction switch as RateLimitPerIp, metricName RenderedRateLimitPerIp
it("leaves the two existing rules and their priorities unchanged", …)

// ops-stack.test.ts
it("alarms when the rasterizer exceeds 20000 invocations in an hour", …)      // REVIEW FOCUS 5
it("alarms on rasterizer throttling, with the SNS action", …)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd infra && pnpm test`
Expected: FAIL.

- [ ] **Step 3: Implement the three stack changes**

In `CdnStack`, build the origin with
`origins.FunctionUrlOrigin.withOriginAccessControl(rasterizerFunctionUrl, { readTimeout: Duration.seconds(25), keepaliveTimeout: Duration.seconds(60) })`
— same-region function, so the helper's in-stack permissions are correct (see the
module comment at `cdn-stack.ts:43-88`); give it `commonBehaviorOptions`, not
`siteBehaviorOptions`. In `EdgeStack`, insert the new rule at priority 2 and shift
nothing. In `OpsStack`, take the function name from
`RASTERIZER_FUNCTION_NAME` rather than a stack reference, so no new cross-stack
dependency appears.

- [ ] **Step 4: Run the suite and both synths**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
and again with `-c rasterizerImageTag=abc123 -c renderedRouting=on`.
Expected: PASS both; the second shows the `/rendered/*` behaviour.

- [ ] **Step 5: Amend `docs/contracts.md` §2's behaviour sentence and commit**

```bash
git add infra docs/contracts.md
git commit -m "feat(infra): /rendered behaviour, its WAF rate rule and its spend alarm"
```

---

### Task 11: Deploy pipeline — build and push the image, then deploy the stacks in order

Workflow only; no deployment happens in this task (`deploy.yml` runs on pushes to
`main`, which this branch is not).

**Files:**
- Modify: `.github/workflows/deploy.yml`
- Modify: `infra/lib/oidc-stack.ts` (the deploy role needs ECR push on the one repository)
- Create: `scripts/tests/test-deploy-rasterizer-step.sh`
- Modify: `.github/workflows/ci.yml` (run the new script test)
- Test: `infra/test/oidc-stack.test.ts`

**Interfaces:**
- Produces: a `Build and push the rasterizer image` step that logs in with
  `aws ecr get-login-password`, builds `engines/rasterizer`, tags
  `${{ github.sha }}` **and** `latest`, pushes both, and exports
  `RASTERIZER_IMAGE_TAG=${{ github.sha }}`; a `Deploy RasterizerStack` step before
  `Deploy CdnStack` passing `-c rasterizerImageTag="$RASTERIZER_IMAGE_TAG"`; the
  existing `Deploy CdnStack` step gains the same context flag plus
  `-c renderedRouting`.

- [ ] **Step 1: Write the failing tests**

`scripts/tests/test-deploy-rasterizer-step.sh`, in the style of
`scripts/tests/test-deploy-regional-stacks.sh`: assert the workflow's rasterizer
steps exist, run in the required order (image push strictly before
`Deploy RasterizerStack`, which is strictly before `Deploy CdnStack`), pass the
image tag as a context flag, never interpolate a GitHub expression directly into a
`run:` body, and never pass `latest` as the deployed tag.
In `infra/test/oidc-stack.test.ts`: `it("grants ECR push on the rasterizer repository only", …)`
— `ecr:*` actions scoped to that repository ARN, plus
`ecr:GetAuthorizationToken` on `*` (the API requires it), and no other new
resource.

- [ ] **Step 2: Run them to verify they fail**

Run: `bash scripts/tests/test-deploy-rasterizer-step.sh; cd infra && pnpm test -- oidc`
Expected: FAIL.

- [ ] **Step 3: Implement the workflow steps and the IAM grant**

- [ ] **Step 4: Verify**

Run: `actionlint .github/workflows/*.yml`, `shellcheck scripts/tests/*.sh`,
`bash scripts/tests/test-deploy-rasterizer-step.sh`, `cd infra && pnpm test`.
Expected: all clean.

- [ ] **Step 5: Commit**

```bash
git add .github/workflows infra scripts/tests
git commit -m "ci(deploy): build and push the rasterizer image, then deploy its stack before the CDN"
```

---

### Task 12: ROLLOUT — deploy the rasterizer dark, then wire and enable the route (CONTROLLER-ONLY)

The first task that changes anything live. Three gates, each with its own
verification; stop at any failure and report.

**Files:**
- Create: `.superpowers/sdd/2026-12-05-phase-2-compat/rollout-rendered.md` (the evidence log, the only file committed)

**Interfaces:**
- Consumes: Tasks 6, 9, 10, 11.
- Produces: a live `/rendered/*` route, and the recorded evidence that it is
  reachable only through CloudFront.

- [ ] **Step 1: Gate A — repository only**

Deploy `RasterizerStack` with no image tag; confirm the ECR repository exists and
no Lambda named `portolan-rasterizer` does.

- [ ] **Step 2: Gate B — image pushed, function dark**

Let the deploy workflow build and push, then deploy `RasterizerStack` with the
tag. Verify, and record the literal output of each:
(a) `aws lambda get-function-configuration --function-name portolan-rasterizer`
shows the expected memory, timeout, reserved concurrency and environment, and
**no** `AWS_*`/`CHIITILER_S3_*` variable;
(b) `aws lambda get-policy` shows only the two CloudFront invoke grants;
(c) the function URL called **directly** with `curl` returns **403**;
(d) a direct `aws lambda invoke` with a synthetic Function-URL event renders a
real tile (proving the image works before any viewer can reach it);
(e) the same invoke with `rawQueryString` set to
`url=http://169.254.169.254/latest/meta-data/` returns the rendered tile of the
*path's* style and the logs show no fetch of that host — REVIEW FOCUS 1.

- [ ] **Step 3: Gate C — wire and enable**

Deploy `CdnStack` with `-c renderedRouting=on`, wait for the distribution to
deploy, then record:
(a) `curl -sD- https://tiles.portolan-sdi.org/rendered/basemaps/protomaps-light/5/16/10.png`
→ 200, `image/png`, the §14 headers, over 1,000 bytes;
(b) the same URL again → `x-cache: Hit from cloudfront`;
(c) `…/5/16/10@2x.png` → 200 and larger than (a);
(d) `…/4/8/5.jpeg` → 404 with `cache-control: public, max-age=300`;
(e) `…/5/16/10.png?url=http://169.254.169.254/` → the same bytes as (a);
(f) `/rendered/does-not-exist/x/y/4/8/5.png` → 404;
(g) WAF's `RenderedRateLimitPerIp` metric is present in CloudWatch;
(h) the rasterizer's log group shows no `ERROR` lines from the above.

- [ ] **Step 4: Write the evidence log and commit**

```bash
git add .superpowers/sdd/2026-12-05-phase-2-compat/rollout-rendered.md
git commit -m "docs(rollout): /rendered deployed dark, then wired and verified live"
```

---

### Task 13: Sync — WMTS capabilities generator

Pure logic, no network, no AWS. Contract sections: **§15**, **§9** (`.xml` row).

**Files:**
- Create: `sync/src/portolan_tiles_sync/wmts.py`
- Test: `sync/tests/test_wmts.py`
- Test: `sync/tests/fixtures/wmts/` (one golden document)

**Interfaces:**
- Consumes: `manifest/full.json`'s shape (`contracts.md` §6) — `tilesets`,
  `styles`, `basemaps`, `catalogs`; `documents.style_url`,
  `documents.unversioned_tiles_url` (`documents.py:188`) for the raster-PMTiles
  `ResourceURL`.
- Produces (all in `wmts.py`):
  - `MAX_WMTS_LAYERS_PER_DOCUMENT = 500`, `MATRIX_SET_IDS = ("GoogleMapsCompatible", "WebMercatorQuad")`, `MAX_WMTS_ZOOM = 22`
  - `def rendered_template(catalog: str, collection_path: str, style_id: str, ext: str = "png") -> str`
  - `def matrix_set(identifier: str) -> dict[str, Any]` — the 23 levels' scale denominators, top-left corner, 256-px tiles
  - `def layer_limits(header: Mapping[str, Any]) -> list[dict[str, int]]` — per level, from `bounds` and `[minzoom, maxzoom]`, clamped to `MAX_WMTS_ZOOM`
  - `def layer_records(full: Mapping[str, Any], catalog: str) -> list[dict[str, Any]]` — eligible tilesets only, sorted by tileset ID, each with `identifier`, `title`, `abstract`, `bbox`, `limits`, `styles` (ordered: default first, then by style ID), `resource_urls`
  - `def basemap_layer_records(full: Mapping[str, Any]) -> list[dict[str, Any]]`
  - `def capabilities_xml(records: Sequence[Mapping[str, Any]], *, title: str, truncated_total: int | None) -> str`
  - `def documents_for(full: Mapping[str, Any]) -> dict[str, str]` — site-bucket key → XML, for every catalog plus `basemaps`, including the per-first-segment shards for an oversized catalog
  - `def excluded_reasons(full, catalog) -> list[str]` — the warnings (`catalog named basemaps`, `no published style`, `header missing bounds`)

- [ ] **Step 1: Write the failing tests**

```python
def test_layer_limits_from_bounds_and_zooms()          # z0 -> 0,0,0,0 ; a bbox over Europe at z6
def test_layer_limits_clamp_to_zoom_22()
def test_matrix_sets_have_identical_geometry()         # GoogleMapsCompatible == WebMercatorQuad except Identifier/CRS
def test_matrix_set_has_23_levels_and_256px_tiles()
def test_only_tilesets_with_a_published_style_become_layers()
def test_a_rejected_style_is_not_a_style_element()
def test_a_raster_pmtiles_tileset_gets_a_default_style_pointing_at_vector()
def test_styles_are_ordered_default_first_then_by_id()
def test_resource_url_template_is_absolute_and_column_before_row()
def test_a_catalog_named_basemaps_is_excluded_with_a_warning()         # REVIEW FOCUS 3
def test_over_500_layers_shards_by_first_segment_and_truncates_the_catalog_document()
def test_capabilities_xml_escapes_every_publisher_string()             # title with <script> and &
def test_capabilities_xml_parses_and_has_the_expected_element_counts() # xml.etree
def test_documents_for_is_deterministic()                              # same input -> byte-identical twice
def test_golden_document_matches_the_fixture()
def test_a_tileset_with_no_header_bounds_is_skipped_with_a_warning()
def test_an_unparseable_tileset_record_skips_only_that_layer()          # contracts §8
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_wmts.py -v`
Expected: FAIL — no module `wmts`.

- [ ] **Step 3: Implement `wmts.py`**

Build the XML with `xml.etree.ElementTree` (never string templating — every
publisher string must be escaped by the serializer), namespaces
`http://www.opengis.net/wmts/1.0`, `http://www.opengis.net/ows/1.1`,
`http://www.w3.org/1999/xlink`. Scale denominators are the standard
WebMercatorQuad series (level 0 = 559082264.028717), tile width/height 256,
`TopLeftCorner` `-20037508.3427892 20037508.3427892`. Strings come through
`sanitize`'s existing bounds (`textio`/`sanitize`), as the other generators do.

- [ ] **Step 4: Run the suite and the linter**

Run: `cd sync && uv run pytest && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/wmts.py sync/tests
git commit -m "feat(sync): generate static WMTS capabilities per catalog and for the basemaps"
```

---

### Task 14: Sync — OGC API - Tiles document generator

Pure logic, no network. Contract sections: **§16**.

**Files:**
- Create: `sync/src/portolan_tiles_sync/ogcapi.py`
- Test: `sync/tests/test_ogcapi.py`
- Test: `sync/tests/fixtures/ogcapi/` (golden landing, conformance, collections, tileset documents)

**Interfaces:**
- Consumes: `manifest/full.json` (§6); `documents.unversioned_tiles_url`,
  `documents.PUBLIC_BASE`; `wmts.rendered_template`, `wmts.layer_limits` (Task 13
  — one implementation of the limits maths, not two).
- Produces (all in `ogcapi.py`):
  - `TILE_MATRIX_SET_ID = "WebMercatorQuad"`,
    `TILE_MATRIX_SET_URI = "http://www.opengis.net/def/tilematrixset/OGC/1.0/WebMercatorQuad"`,
    `CRS_3857 = "http://www.opengis.net/def/crs/EPSG/0/3857"`,
    `CONFORMANCE_CLASSES: tuple[str, ...]` (exactly §16's list),
    `MAX_COLLECTIONS_IN_LIST = 2000`,
    `RESERVED_COLLECTION_SEGMENTS = frozenset({"tiles", "tileMatrixSets"})`
  - `def collection_id(tileset_id: str) -> str` — the tileset ID unchanged
  - `def encoded_collection_id(tileset_id: str) -> str` — `/` → `%2F`, for hrefs
  - `def is_eligible(full, tileset_id) -> tuple[bool, str | None]` — False with a reason for a reserved segment, a `basemaps` catalog, or a missing header
  - `def landing_document(full, catalog) -> dict`, `def root_document(full) -> dict`
  - `def conformance_document() -> dict`, `def api_document(full, catalog) -> dict`
  - `def collections_document(full, catalog) -> dict`, `def collection_document(full, tileset_id) -> dict`
  - `def tilesets_document(full, tileset_id) -> dict`, `def tileset_document(full, tileset_id) -> dict`
  - `def tile_matrix_sets_document() -> dict`, `def tile_matrix_set_document() -> dict`
  - `def documents_for(full) -> dict[str, dict]` — site-bucket key → document, for every eligible tileset and catalog, keys ending `/index.json`

- [ ] **Step 1: Write the failing tests**

```python
def test_conformance_lists_exactly_the_declared_classes()            # and NOT dataset-tilesets (D4)
def test_landing_links_self_service_desc_conformance_data_and_tiling_schemes()
def test_landing_links_the_catalog_html_page_as_its_alternate()      # D3
def test_collections_document_entry_shape()                          # id, title, extent.spatial.bbox, crs, links
def test_collection_id_is_percent_encoded_in_every_href()
def test_tileset_document_fields()
  # title, tileMatrixSetURI, crs, dataType 'vector', tileMatrixSetLimits, layers, centerPoint
def test_tileset_item_links_are_templated_mvt_and_png()
  # mvt -> /vector/{id}/{tileMatrix}/{tileCol}/{tileRow}.mvt ; png -> /rendered/.../{tileMatrix}/{tileCol}/{tileRow}.png
def test_a_tileset_with_no_published_style_has_no_png_item_link()
def test_a_raster_pmtiles_tileset_has_dataType_map_and_a_png_item_link_to_vector()
def test_limits_come_from_the_archive_header()                       # shares wmts.layer_limits
def test_a_collection_segment_named_tiles_is_excluded_with_a_reason()      # REVIEW FOCUS 3
def test_a_collection_segment_named_tileMatrixSets_is_excluded()
def test_a_catalog_named_basemaps_is_excluded()
def test_collections_document_truncates_at_2000_with_the_true_count()
def test_every_key_ends_in_index_json_and_passes_siteio_validation()
def test_documents_for_is_deterministic()
def test_golden_documents_match_the_fixtures()
def test_an_unparseable_tileset_record_skips_only_its_three_documents()
def test_no_document_contains_a_lambda_url_hostname()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_ogcapi.py -v`
Expected: FAIL — no module `ogcapi`.

- [ ] **Step 3: Implement `ogcapi.py`**

The `api` document is one small OpenAPI 3.0 document per catalog, with
parameterised paths (`/collections/{collectionId}/tiles/{tileMatrixSetId}`), not
one path per collection. `tile_matrix_set_document` emits the TMS 2.0 JSON
encoding of WebMercatorQuad (ids `"0"`–`"22"`, `scaleDenominator`,
`cellSize`, `pointOfOrigin`, `tileWidth`/`tileHeight` 256,
`matrixWidth`/`matrixHeight` `2**z`) — the same series as `wmts.matrix_set`, taken
from it rather than restated.

- [ ] **Step 4: Run the suite and the linter**

Run: `cd sync && uv run pytest && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/ogcapi.py sync/tests
git commit -m "feat(sync): generate static OGC API - Tiles documents per catalog"
```

---

### Task 15: Sync — write, publish and advertise the new documents

Wires Tasks 13 and 14 into the real build, and makes the three new endpoint
families discoverable. Contract sections: **§8** (the new generated documents and
their caps), **§9** (already amended in Task 2), **§6** (nothing new in the
manifest — state that explicitly in the commit).

**Files:**
- Modify: `sync/src/portolan_tiles_sync/documents.py` (`write_documents`, `ENDPOINTS`, `build_index`, `_catalog_tileset_entry`)
- Modify: `sync/src/portolan_tiles_sync/publish.py` (`headers_for_key`, `compute_invalidation_paths`)
- Modify: `sync/src/portolan_tiles_sync/pages.py` (the catalog page's copy-paste URLs)
- Modify: `sync/src/portolan_tiles_sync/static/site.js` (the browser-rendered half of the same)
- Modify: `sync/src/portolan_tiles_sync/cli.py` (`--skip-compat` for development)
- Test: `sync/tests/test_documents.py`, `test_publish.py`, `test_pages.py`, `test_site_js.py`, `test_partial_builds.py`, `test_output_tree_suffixes.py`, `test_cli.py`

**Interfaces:**
- Consumes: `wmts.documents_for`, `ogcapi.documents_for`.
- Produces:
  - `documents.ENDPOINTS` gains `wmts_capabilities`
    (`https://tiles.portolan-sdi.org/wmts/{catalog}/1.0.0/WMTSCapabilities.xml`),
    `ogc_landing` (`…/ogc/{catalog}/`) and `rendered_tiles`
    (`…/rendered/{catalog}/{collection_path}/{style_id}/{z}/{x}/{y}.png`)
  - each `catalogs/{catalog}/index.json` tileset entry gains
    `rendered_urls: {"<style ID>": "<template>"}` (at most
    `MAX_STYLES_IN_INDEX_ENTRY`, inside the existing byte budget), and the
    document gains `wmts_url` and `ogc_url`
  - `publish.headers_for_key` returns `application/xml` + the generated-document
    cache-control for a `wmts/` key, and the ordinary `.json` row for an `ogc/`
    key
  - `publish.compute_invalidation_paths` collapses changed `wmts/*` keys to
    `/wmts/*` and changed `ogc/*` keys to `/ogc/*`

- [ ] **Step 1: Write the failing tests**

```python
# test_documents.py
def test_write_documents_writes_the_wmts_and_ogc_documents()
def test_a_document_over_8MiB_is_skipped_with_a_warning_not_raised()
def test_one_bad_tileset_does_not_stop_the_wmts_or_ogc_step()         # contracts §8
def test_catalog_index_carries_rendered_urls_wmts_url_and_ogc_url()
def test_index_json_endpoints_name_the_three_new_templates()
def test_skipped_keys_are_reported_in_the_run_summary()

# test_publish.py
def test_headers_for_key_wmts_xml()
def test_headers_for_key_ogc_json()
def test_invalidation_collapses_wmts_and_ogc_to_two_paths()
def test_adding_20000_new_ogc_keys_does_not_exceed_MAX_INVALIDATION_PATHS()
def test_wmts_and_ogc_keys_are_ordinary_deletion_candidates()         # not NEVER_DELETE

# test_partial_builds.py
def test_skip_compat_leaves_the_previous_documents_alone_and_sets_partial()

# test_pages.py / test_site_js.py
def test_catalog_page_shows_the_wmts_and_ogc_urls_and_a_rendered_tile_url()
def test_server_and_browser_rendered_snippets_are_byte_identical()    # the existing rule
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest -k "wmts or ogc or compat" -v`
Expected: FAIL.

- [ ] **Step 3: Implement the wiring**

Write both document families through the existing bounded per-item writer
(`guard.item_guard` + `siteio.write_json` / `write_site_file`), in `write_documents`,
after the catalog indexes and before the return — so the existing
`skipped`/`warnings`/`finish_counts` machinery covers them with no new policy.
`--skip-compat` sets `partial` and carries the previous documents forward exactly
as `--skip-styles` does.

- [ ] **Step 4: Run every sync suite and a real one-catalog build**

Run: `cd sync && uv run pytest && uv run ruff check .`
Then, against the live registry (read-only):
`uv run --project sync portolan-tiles-sync build --out /tmp/p2 --catalog gaul-geoparquet --skip-basemaps --overwrite`
and confirm `/tmp/p2/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml` parses with
`python3 -c "import xml.etree.ElementTree as E,sys;E.parse(sys.argv[1])"` and that
`/tmp/p2/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad/index.json`
exists and parses.
Expected: PASS; both documents present.

- [ ] **Step 5: Commit**

```bash
git add sync docs/contracts.md
git commit -m "feat(sync): publish the WMTS and OGC documents and advertise the new endpoints"
```

---

### Task 16: The phase check — one tile through XYZ, WMTS and OGC, and a labelled render

This is `docs/plan.md`'s Phase 2 check, minus the parts only a human can do.
Contract sections: none.

**Files:**
- Create: `scripts/phase2-check.sh` (bash 3.2, curl + python3, read-only GETs)
- Modify: `.github/workflows/ci.yml` (a `phase-check` job: `schedule`, `workflow_dispatch`, and pushes to `main` only — never on a pull request, so a fork's PR cannot drive traffic at the live service)
- Modify: `docs/runbook/operations.md`

**Interfaces:**
- Consumes: the live service.
- Produces: `scripts/phase2-check.sh [--base URL] [--catalog ID]`, exit 0 only when
  every assertion below holds; each failure printed with the URL and the two
  values compared.

- [ ] **Step 1: Write the script's assertions as its own `--self-test` fixture mode first**

The script must be testable without the network: `--self-test` runs every
assertion against a tiny local fixture tree served by `python3 -m http.server`,
so the comparison logic itself is covered in CI's offline job.

- [ ] **Step 2: Implement the live assertions**

For `gaul-geoparquet/l1` (configurable):
1. Read `/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad` and extract
   the `item` link templates for `application/vnd.mapbox-vector-tile` and
   `image/png`.
2. Read `/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml` and extract the
   `ResourceURL` template of layer `gaul-geoparquet/l1`, style `style`.
3. Substitute `{tileMatrix}=4, {tileCol}=8, {tileRow}=5` in each, fetch all three
   plus the plain XYZ `/vector/gaul-geoparquet/l1/4/8/5.mvt` and
   `/rendered/gaul-geoparquet/l1/style/4/8/5.png`, and assert: **the OGC mvt
   template's bytes equal the XYZ bytes**, and **the WMTS ResourceURL's bytes
   equal the OGC png template's bytes equal the `/rendered` bytes** (SHA-256 of
   each body printed).
4. Labels: fetch `/rendered/basemaps/protomaps-light/5/16/10.png`, assert over
   1,000 bytes and more than 16 distinct colours (a labelled render is never
   two-tone), and assert it is **not** uniform — REVIEW FOCUS 4.
5. Foreign style URL: fetch
   `/rendered/gaul-geoparquet/l1/style/4/8/5.png?url=http://169.254.169.254/latest/meta-data/`
   and assert the body is byte-identical to the clean fetch; fetch
   `/rendered/https:%2F%2Fevil.test%2Fstyle.json/4/8/5.png` and assert 404 —
   REVIEW FOCUS 1.
6. Every response: `access-control-allow-origin: *` and the §14 cache-control.

- [ ] **Step 3: Add the CI job**

`phase-check`: `schedule` (daily, `47 6 * * *`), `workflow_dispatch`, and `push`
to `main`; runs `bash scripts/phase2-check.sh` and uploads its output as a job
summary. Not in the `summary` job's `needs` (it does not gate pull requests).

- [ ] **Step 4: Verify**

Run: `bash -n scripts/phase2-check.sh && shellcheck scripts/phase2-check.sh && bash scripts/phase2-check.sh --self-test`
Expected: PASS. The live run is expected to fail until Tasks 12 and 15 have both
landed and a sync has published — say so in the script's header comment and in the
commit message.

- [ ] **Step 5: Commit**

```bash
git add scripts/phase2-check.sh .github/workflows/ci.yml docs/runbook/operations.md
git commit -m "test(phase2): one tile through XYZ, WMTS and OGC, plus the label and foreign-style checks"
```

---

### Task 17: Nightly OGC test suite (`ets-ogcapi-tiles10`) against three fixed collections

Contract sections: none.

**Files:**
- Create: `.github/workflows/ogc-ets.yml`
- Create: `scripts/ogc-ets.sh` (bash 3.2, shellcheck-clean)
- Create: `scripts/ogc-ets/*.xml` (three test-run property files)
- Create: `scripts/tests/test-ogc-ets-step.sh`
- Modify: `.github/workflows/ci.yml` (run that script test), `docs/runbook/operations.md`

**Interfaces:**
- Produces: a nightly workflow (`cron: "17 7 * * *"`, plus `workflow_dispatch`)
  that, per collection, runs the ETS and fails the job on any TestNG `FAIL`.

**The three fixed collections** (chosen 2026-12-05 from the live manifest at
`https://tiles.portolan-sdi.org/catalogs/`, one per structural shape Phase 2 must
survive):

| Collection | Why this one |
|---|---|
| `gaul-geoparquet/l1` | flat two-segment ID, z0–10, worldwide, two published styles (so both `item` link types exist) |
| `fieldmaps-international/cc0/humanitarian/adm0-polygons` | four-segment ID — the `%2F` encoding and decoding path |
| `hydroatlas-mirror/hydroatlas/basinatlas-pour-points/hybas_pour_lev01_v1` | a multi-archive collection, so the ID carries an archive stem; z0–7, the narrowest zoom range of the three |

- [ ] **Step 1: Write the failing workflow-shape test**

`scripts/tests/test-ogc-ets-step.sh`: the workflow has a `schedule` and a
`workflow_dispatch` trigger and no `pull_request` trigger; it pins the ETS version
and verifies a checksum before running the JAR; it runs exactly the three property
files; it fails on a non-zero ETS exit **and** on a `FAIL` in
`testng-results.xml`; no GitHub expression is interpolated into a `run:` body.

- [ ] **Step 2: Run it to verify it fails**

Run: `bash scripts/tests/test-ogc-ets-step.sh`
Expected: FAIL — the workflow does not exist.

- [ ] **Step 3: Write the three property files**

The ETS takes an XML properties file (verified 2026-12-05 from
`opengeospatial/ets-ogcapi-tiles10@master:src/site/asciidoc/how-to-run-the-tests.adoc`).
Per collection:

```xml
<entry key="iut">https://tiles.portolan-sdi.org/ogc/gaul-geoparquet/</entry>
<entry key="tilematrixsetdefinitionuri">http://www.opengis.net/def/tilematrixset/OGC/1.0/WebMercatorQuad</entry>
<entry key="urltemplatefortiles">https://tiles.portolan-sdi.org/vector/gaul-geoparquet/l1/{tileMatrix}/{tileCol}/{tileRow}.mvt</entry>
<entry key="tilematrix">1</entry>
<entry key="mintilerow">0</entry><entry key="maxtilerow">1</entry>
<entry key="mintilecol">0</entry><entry key="maxtilecol">1</entry>
```

(`tilematrix` 1 is inside all three collections' zoom ranges.)

- [ ] **Step 4: Implement `scripts/ogc-ets.sh` and the workflow**

The script downloads
`org.opengis.cite:ets-ogcapi-tiles10:1.2` with the `aio` classifier from Maven
Central (verified present 2026-12-05 via `search.maven.org`; `latestVersion` 1.2,
artifacts include `-aio.jar`), checks it against a pinned SHA-256 recorded in the
script, and runs
`java -jar ets-ogcapi-tiles10-1.2-aio.jar -o "$outdir" "$props"` per collection,
then parses `testng-results.xml` with `python3` and prints a pass/fail/skip table.
The workflow uses `actions/setup-java` (Temurin 17 — this machine has no JRE, so
the suite is CI-only by construction) and uploads the results as an artifact.
`continue-on-error` is **not** used; an ETS regression is a red nightly.

- [ ] **Step 5: Verify**

Run: `bash -n scripts/ogc-ets.sh && shellcheck scripts/ogc-ets.sh && bash scripts/tests/test-ogc-ets-step.sh && actionlint .github/workflows/*.yml`
Expected: all clean. **CONTROLLER-RUN:** the first real ETS execution happens in
CI after Task 15 publishes; its first run is expected to produce failures, and
triaging them is the task's closing step — record each as either a document fix
(amend Task 14's generator) or a declared-class reduction (amend `contracts.md`
§16), never as a `continue-on-error`.

- [ ] **Step 6: Commit**

```bash
git add .github/workflows/ogc-ets.yml scripts docs/runbook/operations.md
git commit -m "ci(ogc): nightly ets-ogcapi-tiles10 against three fixed collections"
```

---

### Task 18: Documentation and runbook

Contract sections: none (the contract is already amended).

**Files:**
- Modify: `README.md`, `infra/README.md`, `docs/runbook/operations.md`
- Modify: `engines/rasterizer/README.md`

**Interfaces:**
- Produces the operator procedures Phase 2 adds.

- [ ] **Step 1: Write the four runbook entries**

"Pull the rasterizer breaker" (set `rasterizerReservedConcurrency` to 0, or
`renderedRouting=off`, with the exact commands and what a viewer sees in each
case); "Roll the rasterizer image back" (deploy with the previous tag);
"A WMTS or OGC document went stale" (the sync step that writes it, the
invalidation paths, how to force a rebuild with `--catalog`); "The nightly ETS went
red" (where the artifact is, how to reproduce locally — needs Java, which the dev
machine does not have, so: in CI with `workflow_dispatch`).

- [ ] **Step 2: Update the three READMEs**

`README.md`: the three new endpoint families with one copy-paste example each, and
the sentence that rendered tiles substitute Noto Sans for fonts we do not host.
`infra/README.md`: the two-switch rollout shape and the cost arithmetic behind
`reservedConcurrentExecutions = 6` at 1,536 MB.

- [ ] **Step 3: Verify and commit**

Run: `grep -n "rendered\|wmts\|ogc" README.md docs/runbook/operations.md | head -30`
Expected: the new sections present.

```bash
git add README.md infra/README.md docs/runbook/operations.md engines/rasterizer/README.md
git commit -m "docs: Phase 2 endpoints, rollout switches and operator procedures"
```

---

### Task 19: USER-ASSISTED verification (does not block any task above)

Everything in `docs/plan.md`'s Phase 2 check that needs a human at a desktop GIS.
Run after Tasks 12, 15 and 16 are green. Nothing here blocks a merge; each failure
becomes its own follow-up task.

**Files:**
- Create: `.superpowers/sdd/2026-12-05-phase-2-compat/client-verification.md`

- [ ] **Step 1: QGIS 3.44 — WMTS**

Add `https://tiles.portolan-sdi.org/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml`
as a WMTS connection; confirm the layer list, draw `gaul-geoparquet/l1` over QGIS's
own OpenStreetMap layer, and check alignment at z4 and z10. Record a screenshot
and whether the slash-bearing layer identifier caused any trouble.

- [ ] **Step 2: ArcGIS Pro — WMTS**

The same URL. **This is the test most likely to fail**: if ArcGIS Pro rejects the
RESTful capabilities, the slash-bearing `ows:Identifier`, or the column-before-row
`ResourceURL` template, record exactly which, and open the deferred decision —
either KVP `GetCapabilities`/`GetTile` rewriting at the edge (which costs edge
bytes Task 8 may not have) or `/`→`__` in WMTS layer identifiers only. Do not
implement either without the controller.

- [ ] **Step 3: OpenLayers — OGC API - Tiles**

A local page with `OGCVectorTile` on
`https://tiles.portolan-sdi.org/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad`
and `OGCMapTile` on the same tileset's png links. Confirm both draw.

- [ ] **Step 4: Label and sprite fidelity on 20 real styles**

`docs/plan.md`'s rasterizer spike threshold. Render one tile each from 20
published styles across different catalogs, and record how many are acceptable,
how many lost labels, and how many lost sprites.

- [ ] **Step 5: Write the result file and commit**

```bash
git add .superpowers/sdd/2026-12-05-phase-2-compat/client-verification.md
git commit -m "docs(phase2): desktop client verification results"
```

---

## Self-review notes (for the executor's benefit)

- **Spec coverage.** `docs/plan.md` component 4 → Tasks 1, 3–6, 9–12 (sanitizer
  and fonts endpoint already shipped in Phase 1; the fonts aliasing in
  `edge/viewer-request.js:99-114` is the "never 404s" rule and needs no Phase 2
  change — verified by reading it). Component 6 → Tasks 2, 13–15, 17. Component 8
  → Task 10 (WAF, reserved concurrency, alarms). Phase 2's `2a`/`2b`/`2c` →
  Tasks 3–12 / 13 / 14, with 15–17 shared. Phase 3 (COG/Zarr) is deliberately
  absent, but `wmts.layer_records` and `ogcapi.is_eligible` both branch on
  `kind` already, so a raster coverage is an added branch rather than a rewrite.
- **Known gaps, by design:** KVP WMTS (deferred, Task 19 decides); HTML
  representations of OGC documents and `Accept` negotiation (deviation D3);
  `dataset-tilesets` (deviation D4); `/rendered` presets (deviation D2).
- **Proportion.** 19 tasks for three endpoint families, one new Lambda and one new
  CloudFront behaviour; the two largest tasks (13 and 14) are each one new Python
  module with a golden-fixture suite.
