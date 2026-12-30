# Phase 3 — Raster data Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Serve the raster half of the registry — Cloud Optimized GeoTIFFs and
the three registered Zarr stores — as ordinary XYZ raster tiles at `/raster/*`,
with every render parameter named by a **preset in the path** (no query string,
no second cache-key dimension), and advertise those rasters as WMTS layers and
OGC API - Tiles collections in the documents Phase 2 already generates. A viewer
must never be able to make our tiler open a dataset we did not put in the
manifest ourselves.

**Architecture:** One new Lambda (`engines/raster-data`): a FastAPI app built on
`titiler.core` (COG) and `titiler.xarray` (Zarr), whose `path_dependency`
resolves **a manifest key derived from the request path** into a dataset URL —
there is no `?url=`, no `expression`, no `sel`, no `rescale` and no `colormap`
query parameter anywhere in its OpenAPI schema. Render parameters come from a
**preset** baked into the path (`…/{preset}/{z}/{x}/{y}.png`), resolved
server-side from a preset table the sync job computes from STAC `renders`,
`classification:classes` and `sources/overrides.yaml`. Zarr pyramid level
selection is a port of `portolan-browser/src/utils/zarrSource.js`, done in our
own code and handed to titiler as a fixed `group`. WMTS and OGC gain no compute:
`sync/src/portolan_tiles_sync/wmts.py` and `ogcapi.py` grow a raster branch, as
Phase 2's self-review predicted ("a raster coverage is an added branch rather
than a rewrite").

**Tech Stack:** Python 3.13 (`engines/raster-data`, `pytest`, `ruff`, `uv`),
FastAPI + `titiler.core` + `titiler.xarray` 2.5.x, `rio-tiler` 9.6.x,
`rasterio`/GDAL, `xarray` + `zarr` 3.x (Zarr v3, `sharding_indexed`),
Mangum or AWS Lambda Web Adapter (Task 1 R8 decides), AWS CDK 2.278.0
(TypeScript, jest + `aws-cdk-lib/assertions`), Python 3.14
(`portolan_tiles_sync`, stdlib + jinja2 + duckdb, all already present), Node 22
(the edge function), GitHub Actions, bash 3.2.

**Spec:** `docs/plan.md` — Phase 3 (`3a` COG presets, `3b` Zarr for the three
registered stores, `3c` raster layers in WMTS/OGC plus item-level COG mosaics
for the four large grid catalogs, opt-in through overrides), components **5**
(raster-data), **6** (static OGC/WMTS) and **8** (edge and spend controls), the
`/raster/…` row of the route table, and the "Measure before committing" spikes
table (`TiTiler`, `WAF rules in count mode`). `docs/contracts.md` is the binding
interface file; Task 2 extends it before any Phase 3 code is written.

## Success criteria (copied verbatim from docs/plan.md's Phase 3 check)

> Check: a COG and a Zarr variable draw as XYZ in MapLibre and as WMTS layers in
> QGIS, matching the browser's rendering of the same data; the slowest
> advertised Zarr tile returns in under 25 s; TileJSON and capabilities contain
> no `lambda-url` hostnames.

Owned by: MapLibre + QGIS + "matching the browser" → Task 20 (user-assisted,
non-blocking); slowest advertised Zarr tile under 25 s → Tasks 1 (measured),
8 and 18; no `lambda-url` hostnames → Tasks 6, 15, 16, 18.

## Setup

The work branches from `phase-2-compat` (stacked on PR #22) as
**`phase-3-raster`**:

```bash
git fetch origin
git switch phase-2-compat && git pull --ff-only
git switch -c phase-3-raster
```

**If PR #22 has already merged**, branch from `main` instead
(`git switch main && git pull --ff-only && git switch -c phase-3-raster`); if it
merges while Phase 3 is in flight, rebase onto `main`
(`git fetch origin && git rebase origin/main`) at the next task boundary — never
mid-task — and re-run the full suite list in Global Constraints before the next
commit. Phase 3 touches five files Phase 2 also touched
(`edge/viewer-request.js`, `infra/lib/{cdn,edge,ops}-stack.ts`,
`sync/src/portolan_tiles_sync/documents.py`, `docs/contracts.md`), so a rebase
after a squash-merge of #22 will conflict in exactly those five; resolve by
keeping `main`'s Phase 2 text and re-applying the Phase 3 additions on top.

Nothing in Phase 3 may be merged before #22: `/raster`'s WMTS and OGC output is
an amendment to documents that only exist on that branch.

## Global Constraints

- `docs/contracts.md` is binding. Use its exact routes, keys, header values,
  status codes and thresholds. **Every task below names the contract sections it
  touches**; amend them in the same commit as the code. If a task seems to need
  something that contradicts the file, stop and report instead of improvising.
- **Edge code-size budget — the tightest constraint in this phase.**
  `infra/lib/edge-code.ts`'s generated code at `MAX_GATEWAY_REGIONS = 6`
  worst-case region names measured **9,314 B on `784842c` (2026-12-06), i.e.
  926 B of headroom under `EDGE_CODE_LIMIT_BYTES = 10240`**, against
  `infra/test/edge-code-generated.test.ts`'s hard gate
  `MIN_HEADROOM_BYTES = 896`. **That is 30 B of slack for all of Phase 3**, and
  that test's own comment forbids lowering the threshold again: "Phase 3's
  `/raster` route is the next consumer of this budget: it must re-walk the
  fallback ladder (a)/(b) first, and if it still can't keep at least this many
  bytes of headroom, it must adopt one of those two options rather than lowering
  this threshold again." A minimal `/raster` branch is estimated at **90–290 B**
  (Task 1 R7 measures it exactly), so **Task 10 is expected to need ladder step
  (c)**, which is a controller decision. Do not lower `MIN_HEADROOM_BYTES`.
- **No query-string cache keys, anywhere.** The cache key stays the path only
  (`CachingOptimized`, `contracts.md` §2). Every raster render parameter —
  bands, rescale, colormap, nodata, resampling, Zarr `sel` (time, band) and
  pyramid level — is resolved server-side from the preset named in the path. The
  viewer's query string is discarded by the edge, as on every other route, and
  **no titiler query parameter may survive into the deployed app's OpenAPI
  schema** (Task 6 asserts this by reading `/api`).
- **Security invariants (binding, from `docs/plan.md` component 5 and titiler's
  own `SECURITY.md`).** rio-tiler's `expression` parameter is evaluated with
  `numexpr`, and titiler's default `BidxExprParams` exposes it; GDAL will open
  any URL it is handed. So: (a) the dataset URL is **never** taken from the
  request — the path yields a manifest key, and the key yields the URL from
  `manifest/raster.json`, with an exact-match lookup, never a prefix or a join;
  (b) the factories are built with `layer_dependency=BidxParams` (no
  `expression`) and with our own fixed dependencies replacing
  `rescale`/`colormap`/`XarrayDsParams`/`XarrayIOParams`, so those parameters do
  not exist at all; (c) GDAL runs with `AWS_NO_SIGN_REQUEST=YES`,
  `GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR`,
  `CPL_VSIL_CURL_ALLOWED_EXTENSIONS=.tif,.tiff`,
  `GDAL_HTTP_UNSAFESSL=NO`, and no credential of any kind in its environment;
  (d) only `tiles`, `tilejson.json` and `info` are routed — `statistics`,
  `crop`, `preview`, `part`, `point`, `feature` and `bbox` are not registered on
  the factory **and** are rejected at the edge; (e) the function URL is
  `AuthType AWS_IAM`, reachable only through CloudFront OAC; (f) the execution
  role can read nothing of value (basic logging plus `s3:GetObject` on the one
  site-bucket key `manifest/raster.json`, nothing else). **A request naming a
  dataset that is not in `manifest/raster.json` must 404 before any network
  I/O.**
- **The sync job's existing guarantees stay intact.** The circuit breaker
  (`contracts.md` §7) counts *tilesets* and is unchanged: raster records are a
  new category and may never trip or weaken it (Task 3 states this in a comment
  and a test). "No single item may abort the run" (§8) applies to every raster
  record, preset, mosaic and document: one unreadable COG costs its own `/raster`
  route and nothing else. `publish`'s delete guard, `INVALIDATION_MONTHLY_CAP`
  (800) and `MAX_INVALIDATION_PATHS` (15) are unchanged; changed `raster/*` keys
  collapse to one `/raster/*` path, as Phase 2 did for `/wmts/*` and `/ogc/*`.
- **Cost ceilings** (design ceiling $300/month, `docs/plan.md`).
  `reservedConcurrentExecutions` is still **off** account-wide pending the
  concurrency quota raise, exactly as for the rasterizer, so the only live
  controls are the WAF rate rule, the invocation alarm and `rasterRouting=off`.
  The documented ceiling, once the quota lands: at **1,536 MB arm64 with
  reserved concurrency 3**, a saturated month is 3 × 1.5 GB × 2,592,000 s ×
  $0.0000106667/GB-s ≈ **$124**; at 2,048 MB × 3 ≈ **$166**; at 3,008 MB × 2 ≈
  **$162**. Phase 2's rasterizer already carries a ≈$310–389 theoretical
  ceiling, so **the two breakers together exceed the $300 design ceiling**:
  Task 12 records that arithmetic in `infra/README.md` and the runbook, and
  Task 14 step 4 asks the controller to choose between lowering the rasterizer's
  reserved concurrency to 4 (≈$207) when `/raster` goes live and accepting a
  documented combined ceiling above $300. Requests are negligible
  ($0.20/M invocations, $0.10/M CloudFront Function invocations, unchanged).
- Work only inside this repository, on branch `phase-3-raster`. Never modify,
  commit to, or push any other repository. Never open or comment on a pull
  request or issue anywhere. If titiler, rio-tiler or zarr needs patching,
  vendor the patch under `engines/raster-data/patches/` with a `README.md` entry
  recording it as an upstream-contribution candidate — never a PR
  (`docs/plan.md`'s upstream table already lists four titiler/rio-tiler
  candidates; Phase 3 will probably add a fifth for the Zarr multiscales
  convention).
- **No AWS call that changes state, and no deployment, except in Tasks 14 and 20
  (both controller-run).** Read-only public HTTPS fetches are fine while
  developing: the registry parquet, `data.source.coop`, and the live service.
  Unit tests must not touch the network (local fixture COGs and Zarr stores
  written by a fixture generator, loopback servers, injected fetch stubs); a test
  that needs the network is marked (`pytest -m network`) and excluded from the
  default run.
- **This machine has no Docker and no Java runtime** (verified 2026-12-05, still
  true). So: the Task 1 spike and the Task 7 demo run titiler from a local `uv`
  environment, not a container; any container build and its end-to-end suite run
  **in CI only**, and those tasks' verification steps say so explicitly.
- Write the failing test first, run it, show it fail (RED), then write the code
  and show it pass (GREEN). Every task ends with its component's default suite
  passing and its linter clean.
- No new dependency without a justification comment at the declaration saying
  why and what was ruled out. Planned, all in `engines/raster-data/pyproject.toml`
  and pinned to exact versions from Task 1 R8: `titiler.core`, `titiler.xarray`,
  `rio-tiler`, `rasterio`, `xarray`, `zarr`, `rioxarray`, `fastapi`, plus
  exactly one of `mangum` / Lambda Web Adapter. **`sync/` gets no new
  dependency**: COG probing uses range reads through the existing `httpx`
  client, Zarr probing reads `zarr.json` as JSON, and the item-level mosaics of
  Task 17 read `items.parquet` with `duckdb`, which `sync/pyproject.toml`
  already declares. Anything else needs the controller.
- No secrets, AWS account IDs or email addresses anywhere in the repository
  (tests, docs and commit messages included). Infra tests use the dummy account
  `111111111111` and `alerts@example.org`.
- Shell scripts are bash 3.2 compatible (no associative arrays, no
  `mapfile`/`readarray`, no `eval`) and shellcheck-clean.
- Test and lint commands, per component:
  - edge: `cd edge && npm test`
  - raster-data: `cd engines/raster-data && uv run pytest && uv run ruff check .`
  - rasterizer: `cd engines/rasterizer && npm test`
  - gateway: `cd engines/pmtiles-gateway && cargo test && cargo clippy --all-targets --all-features -- -D warnings && cargo fmt --check`
  - sync: `cd sync && uv run pytest && uv run ruff check .` (**CI runs the sync
    tests with `sync/` as the working directory** — derive paths from `__file__`,
    never from the repo-root cwd)
  - infra: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
  - scripts: `bash -n`, `shellcheck`, and the suites under `scripts/tests/`
  - workflows: `actionlint .github/workflows/*.yml`
- raster-data is **dark** until Task 14: `rasterRouting` defaults to `"off"` and
  `rasterDataImageTag` defaults to empty, so no task before Task 14 changes what
  a viewer receives. The sync job's raster output is gated on `--skip-raster`
  being absent *and* on nothing else: the documents are written from Task 15 on
  and are simply unreferenced until the route is live.
- Licence Apache-2.0. Code ported from elsewhere keeps a comment naming its
  origin. Three ports are planned, all **copied, never depended on at runtime**:
  `~/repos/portolan-browser/src/utils/renders.js` → `presets.py` (Task 4),
  `~/repos/portolan-browser/src/utils/zarrSource.js` (`multiscalesSource`,
  `resolveLevelPaths`, `zarrMinZoom`) → `zarrlevels.py` (Task 8), and
  `~/repos/portolan-browser/src/utils/mapAssets.js` asset-role rules → `rasters.py`
  (Task 3).
- Small conventional commits (`feat(raster-data): …`, `feat(sync): …`,
  `docs(contracts): …`), each message ending with:
  `Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>`.
- Names fixed once, used everywhere (do not invent variants): route prefix
  `/raster/`; CDK context `rasterDataImageTag`, `rasterRouting`,
  `rasterDataReservedConcurrency`, `rasterDataMemoryMb`; ECR repository
  `portolan-raster-data`; Lambda function `portolan-raster-data`; CloudFront
  origin id `raster-data`; env vars `PUBLIC_BASE`, `RASTER_MANIFEST_URL`,
  `DATASET_CACHE_SIZE`, `TILE_TIMEOUT_S`, `MANIFEST_REFRESH_S`,
  `MAX_IMAGE_BYTES`, `GDAL_*` as listed above; response header
  `X-Portolan-Raster`; sync modules `rasters.py`, `presets.py`, `mosaics.py`;
  manifest documents `manifest/raster.json` and `full.json`'s `rasters` object;
  site-bucket document prefix `raster/` (TileJSON only); preset id `default`
  reserved for the ladder's own fallback.

## Review Focus

1. **A request engineered to make GDAL or zarr open somebody else's URL** — a
   query string (`?url=s3://private/x.tif`), a percent-encoded `s3://` in a path
   segment, `..` or `//` inside the collection path, a manifest key that differs
   only by case, an `expression=` parameter, a `sel=` parameter. Every one must
   404 at the edge or 404 in the app *before* any I/O, and the deployed OpenAPI
   schema must contain none of those parameter names. → Tasks 5, 6, 10, 18.
2. **The generated edge function outgrowing 10,240 bytes or breaching the 896 B
   headroom gate**, which fails *every* request on the distribution. 30 B of
   slack measured; the ladder must be walked in order and step (c) brought to
   the controller. → Tasks 1 (R7), 10.
3. **An ambiguous `/raster` path.** `/raster/{catalog}/{collection}/{preset}/z/x/y`
   and `/raster/{catalog}/{collection}/{asset}/{preset}/z/x/y` have the same
   shape; a collection whose own path ends in a segment equal to another
   collection's asset key (or to a preset id) makes the parse ambiguous. The
   manifest must be the only arbiter (exact-key lookup, longest-prefix rule
   stated once in §17), and the sync job must detect and warn on every
   collision at build time, leaving the loser out of `/raster`, WMTS and OGC
   rather than mis-serving it. → Tasks 2, 3, 5, 16.
4. **A tile that "succeeds" but is useless or ruinous** — a fully transparent or
   single-valued tile from a preset whose rescale is wrong; a 204 that should
   have been a tile; and the inverse, a tile request at a zoom where the only
   available Zarr level forces a multi-hundred-megabyte read. Measured chunk
   sizes make this concrete: the FTW features store's inner shard chunk is
   4096×4096 float32 = **64 MiB per band per chunk**, and the Italy store's
   level-0 shard is 4×16384×16384 uint8 (1 GiB outer, 4 MiB inner). The
   min-zoom/204 rule and the level-selection port are what stand between us and
   a Lambda OOM. → Tasks 1 (R3/R5), 6, 8, 18.
5. **A crawler discovering `/raster`.** Every tile is a cold COG or Zarr read;
   at 1,536 MB and ~1 s a tile this is the most expensive route on the service.
   The `/raster`-scoped WAF rate rule, the hourly invocation alarm and the
   `rasterRouting` switch must all be in place *before* the route is wired. →
   Tasks 12, 14.
6. **A preset that does not exist, for 533 of 572 COG collections.** Measured
   2026-12-06 against the live registry: of 572 collection-level COG
   collections, 21 carry STAC `renders`, 22 `classification:classes`, 26
   `statistics`, and **533 carry none of the three** — 512 of those being
   `california-state-geoportal`, whose class table lives in a sidecar
   `*.classes.parquet` asset. Without a decision here, `3a` ships ~39
   collections, not 572. → Tasks 1 (R6), 4, and the open question in
   `.superpowers/sdd/phase3-plan-report.md`.

---

### Task 1: SPIKE — titiler on this machine, against the live COGs and the three Zarr stores (CONTROLLER-ONLY)

No AWS, no Docker (neither is available here): titiler runs under `uv` with
Python 3.13 and `uvicorn`. Nothing else in this plan starts until this task's
result file exists and answers **R1** and **R4** are both YES.

**Files:**
- Create: `.superpowers/sdd/2026-12-06-phase-3-raster/spike-titiler.md` (the only file this task commits)

**Interfaces:**
- Produces the measured answers later tasks cite:
  **R1** `titiler.core` + `titiler.xarray` 2.5.x install and serve a COG tile on
  this machine (darwin-arm64 wheels for rasterio/GDAL, numpy, pyproj present?);
  **R2** the **packaging decision**: installed-size on linux/aarch64 of
  (a) titiler.core only and (b) titiler.core + titiler.xarray, measured with
  `pip download --platform manylinux2014_aarch64 --only-binary=:all:` plus an
  unpack, against Lambda's **250 MB unzipped** and **50 MB direct-upload zip**
  limits — this is the zip-vs-container ruling (see the decision rule below);
  **R3** COG tile p50/p95 warm and cold, and peak RSS, at 1,536 / 2,048 / 3,008 MB
  equivalents, for three real COGs of different shapes;
  **R4** whether `titiler.xarray`'s reader opens our three Zarr v3 stores at all
  — inline `consolidated_metadata`, `sharding_indexed` codecs, a 4-D
  `variables` array needing `sel` on `time` and `band`, and the
  zarr-conventions `multiscales` attribute (which is **not** the NGFF/pyramid
  layout titiler's own fixtures use);
  **R5** Zarr tile p50/p95 and peak RSS per store and per level, including the
  no-pyramid FTW features store at its lowest legal zoom, and the resulting
  **min-zoom per store**;
  **R6** the preset-coverage recount (Review Focus 6) and whether the
  `*.classes.parquet` sidecar is readable with `duckdb` in one small range read;
  **R7** the exact generated-edge byte cost of a `/raster` branch;
  **R8** the exact versions, Python runtime and adapter to pin.

The three stores, named (measured from the registry parquet, 2026-12-06):

| Store | Registered as | Shape |
|---|---|---|
| `https://data.source.coop/mindearth/italy-aerial/italy-aerial.zarr` | `agea-it-aerial-ortho/orthophoto-mosaic` (asset `data`) | Zarr v3, EPSG:3857, 12 level groups `0`…`11`, each one `rgba` uint8 `[4, H, W]`; level 0 2,899,968 × 2,244,608 @ 0.597 m; `multiscales` is an **object** with `layout`/`tile_matrix_set` (`Native_CRS_3857`)/`tile_matrix_limits`, level 0 = finest |
| `https://data.source.coop/ftw/global-data/predictions/zarr/alpha/global.zarr` | `global-data/predictions-zarr` **and** `ftw-global-data-2e/predictions-zarr` (asset `data`) | Zarr v3, EPSG:4326, `multiscales` is a **list** with `tile_matrix_set: WGS84Quad` and 14 levels (`.`, `2x`…`8192x`); one array `variables` float32 `[time=2, band=3, 1566049, 4007517]`; `cube:dimensions` names the bands `non_field_background`, `field`, `field_boundaries` and the times 2024-01-01, 2025-01-01 |
| `https://data.source.coop/ftw/global-data/features/zarr/alpha/global.zarr` | `global-data/s2-planting-harvest-composites-zarr` **and** `ftw-global-data-2e/s2-planting-harvest-composites-zarr` (asset `data`) | Zarr v3, EPSG:4326, **no `multiscales` at all**; one array `variables` float32 `[time=2, band=10, 1566049, 4007517]`, inner shard chunk 4096×4096 float32 = 64 MiB; band names are **not** in STAC (`cube:variables` absent) — they are in the store's `band` coordinate (zstd) and include `s2med_planting:*`, `s2med_harvest:*`, `N_VALID_PIXELS` |

A fourth Zarr asset exists and is **out of scope**: `goes-fdc/goes-18-fdcc`
asset `icechunk`, `application/vnd.zarr; version=3`, href
`…/goes-fdc/goes-18-fdcc/icechunk` — an Icechunk repository, not a plain Zarr
store, unreadable without the `icechunk` package. It is the one Zarr collection
in the registry that *does* carry a `renders` block (`frp`), which makes it
tempting; Task 3 excludes it by href shape and records the warning, and the
report lists it as a Phase 4 candidate.

- [ ] **Step 1: Install and serve, in a scratch directory**

In `/private/tmp/claude-501/s/.../scratchpad/titiler-spike`, not in the repo:
`uv init && uv add 'titiler.core==<2.5.x>' 'titiler.xarray==<2.5.x>' uvicorn`
with Python 3.13. Record the resolved versions, the wheels chosen, and whether
anything built from source.

- [ ] **Step 2: STOP CONDITION (R1)**

If titiler cannot serve a COG tile here at all, write the result file with the
evidence and **stop the plan**: Tasks 5–8 would then be developed blind against
a CI-only tiler, which is a different plan. Do not start Task 2.

- [ ] **Step 3: Answer R2 — the packaging decision**

```
pip download --platform manylinux2014_aarch64 --python-version 3.13 \
  --only-binary=:all: -d wheels-core 'titiler.core==<v>'
pip download ... -d wheels-xarray 'titiler.core==<v>' 'titiler.xarray==<v>'
```
then unpack each set and `du -sm`. Report four numbers: wheels bytes and
unpacked bytes, for core-only and for core+xarray. Measured reference, from
PyPI wheel sizes on 2026-12-06 (compressed): rasterio 37.7 MB, numpy 15.3 MB,
pandas 11.8 MB, pyproj 10.1 MB, obstore 5.4 MB, pydantic-core 2.1 MB,
numcodecs 1.4 MB, xarray 1.5 MB, everything else under 0.5 MB —
**≈88 MB of wheels, so a zip near the 50 MB direct-upload cap and an unpacked
tree estimated at 280–330 MB against Lambda's 250 MB unzipped limit.**

**Decision rule, recorded in the result file:** if the core+xarray tree unpacks
under **230 MB** after stripping (`--exclude tests`, `strip` the shared objects,
drop `pyproj`'s unused proj data if GDAL's own is present), the Lambda is a
**zip** as `docs/plan.md` component 5 says. If it does not, the Lambda is a
**container image** on the Phase 2 rasterizer's pattern — a documented deviation
(**D1** below) that the controller approves before Task 9 starts, and which
makes Task 9 CI-only. Also report the **core-only** number: if core-only fits a
zip but core+xarray does not, say so explicitly, because splitting COG and Zarr
into two functions is the fallback the controller will want to weigh.

- [ ] **Step 4: Answer R3 — COG timings, on real published COGs**

Serve locally and fetch 20 tiles each, warm, then 20 after a 5-minute idle, for
three real COGs picked for different shapes:

```
https://data.source.coop/epoch/jrc-global-forest-cover-2020/v3/JRC_GFC2020_V3_COG.tif        (global, 1-band classes)
https://data.source.coop/betanyc/nyc-land-cover-2017/land-cover-2017/nyc-land-cover-2017.tif (city, classified)
https://parquetry.geomermaids.com/ca/rasters/amphibians/a001_california_tiger_salamander.tif (one of the 512 california COGs)
```

Report p50/p95 and peak RSS at each zoom tried. Compare against `docs/plan.md`'s
spike threshold (**COG ≤ 1.5 s p95**). A p95 over 1.5 s warm means Task 11's
memory default rises and the ceiling arithmetic in Global Constraints is
recomputed — say so explicitly.

- [ ] **Step 5: Answer R4 and R5 — the three Zarr stores**

For each store in the table above: open it with `xarray`/`zarr` 3.x, print the
tree, then fetch tiles through titiler.xarray at three zooms, recording wall
time, peak RSS and bytes read. Specifically answer:
(a) does the reader need `consolidated=True/False`, and does it accept zarr v3
inline consolidated metadata?
(b) does a `sharding_indexed` array give **partial** reads, or does one tile
pull a whole 64 MiB–1 GiB outer shard? (This is Review Focus 4: report bytes
read per tile.)
(c) can `sel` pin `time` and `band` on the 4-D `variables` array from code (not
from a query parameter), and what does the DataArray look like afterwards?
(d) does anything in titiler/rio-tiler read the zarr-conventions `multiscales`
attribute? (Expected: no — hence `zarrlevels.py` in Task 8.)
(e) the Italy store is EPSG:3857 with level 0 finest. Compute and verify the
level↔zoom mapping; the plan's arithmetic is level 0 = 0.597 m/px →
`z = log2(156543.03 / 0.597) ≈ 18`, level 11 = 1,222 m/px → `z ≈ 7`, so
**level = 18 − z, zooms 7–18**.
(f) the FTW stores' level-0 resolution is 8.983e-5° ≈ 9.99 m, so the matching
web-Mercator zoom is **14** (z14 = 9.55 m/px, z13 = 19.1 m/px). Confirm the
predictions store's 14 levels cover **z0–z14+** (coarsest 8192x ≈ 81.8 km/px ≈
z1) and that the features store, with no pyramid, must answer **204 below z14**.
Report the measured time of the single slowest tile you can legitimately
request from each store — `docs/plan.md`'s Phase 3 check is **under 25 s**, and
`Zarr ≤ 4 s p95` is the spikes table's target.

- [ ] **Step 6: Answer R6 — preset coverage, and the california sidecar**

Re-derive from `https://registry.portolan-sdi.org/v0.1/collections.parquet`
(read-only) and record the table; the plan's own measurement, 2026-12-06:

| Signal | COG collections |
|---|---|
| total collection-level COG collections | 572 |
| with STAC `renders` | 21 |
| with `classification:classes` | 22 |
| with `statistics` | 26 |
| with `raster:bands` / `eo:bands` | 0 |
| with **none** of the above | 533 |
| of those, with a `*.classes.parquet` sidecar asset (role `metadata`) | 512 |

Then try reading one sidecar
(`https://parquetry.geomermaids.com/ca/rasters/amphibians/a001_california_tiger_salamander.classes.parquet`)
with `duckdb`: record its size, row count, columns, and whether a class
table + colour map can be derived. **This answer decides whether `3a` covers
~39 collections or ~551**, and the ruling belongs to the controller — Task 4
implements whichever it gets.

- [ ] **Step 7: Answer R7 — the edge byte cost**

Copy `edge/viewer-request.js` to the scratch directory, add the smallest
`/raster` branch you can write (see Task 10 step 3 for two candidate shapes),
and measure both candidates through the real generator — temporarily point a
scratch copy of `infra/lib/edge-code.ts`'s `viewerRequestCode` at the scratch
source, never at the repo file. Report, for each candidate, the generated bytes
at the six worst-case regions and the resulting headroom against 10,240, next to
today's **9,314 B / 926 B**. State whether 896 B survives.

- [ ] **Step 8: Answer R8, write the result file and commit**

```bash
git add .superpowers/sdd/2026-12-06-phase-3-raster/spike-titiler.md
git commit -m "docs(spike): measured titiler, Zarr and packaging answers for Phase 3"
```

One section per answer R1–R8, each with the command and its literal output, a
GO / NO-GO line, and a short "decisions the controller must make" list naming
R2 (zip vs container), R6 (preset coverage) and R7 (edge ladder).

---

### Task 2: Extend docs/contracts.md with every Phase 3 interface

Pure documentation, and the review gate for all of Phase 3's interfaces: no code
in this task. Cites Task 1's R2/R4/R5/R6 for the limits and presets it pins.

**Files:**
- Modify: `docs/contracts.md` — §1 (preset and asset-key grammar), §2 (the `/raster` rows and the behaviour list), §5 (edge rules), §6 (`full.json`'s `rasters`), §8 (new generated documents), §9 (content types), §15 and §16 (raster layers), and two new sections §17 and §18
- Modify: `docs/plan.md` (a "Phase 3 as built" note)

**Interfaces:**
- Produces the names every later task uses. Write these entries, exactly:

**§1 additions.** A **preset id** matches `^[A-Za-z0-9._~:@-]{1,64}$` (the same
class the edge's `SEG_RE` allows, so a preset is always one legal path segment).
A publisher `renders` key that does not match is **dropped with a warning**,
never rewritten — a silently slugified preset id would not match the one the
browser uses, and `docs/plan.md`'s whole point is that our rendering matches the
browser's. An **asset key** in a `/raster` path obeys the same rule. The
reserved preset id is `default`.

**§2 route table additions** (replacing the single `/raster` row of
`docs/plan.md`'s table, appended before the `anything else` row):

| Route | Origin | Notes |
|---|---|---|
| `/raster/{catalog}/{collection path}[/{asset or variable}]/{preset}/{z}/{x}/{y}.{ext}` | raster-data | `{ext}` is exactly one of `png`, `webp` (no `jpg`, no `jpeg`, no `@2x`: a raster coverage has no label-legibility reason for a 2× tile, and one cache key per image). Parsed from the right: last three segments are `{z}/{x}/{y}.{ext}`, the one before is the preset, and everything between `/raster/` and that is `{catalog}/{collection path}[/{asset or variable}]` — at least two segments. `0 ≤ z ≤ 22`, `0 ≤ x,y < 2^z`. Whether the last of those segments is an asset/variable or part of the collection path is decided **only** by exact lookup in `manifest/raster.json` (§17's longest-prefix rule), never by counting segments |
| `/raster/{…}/{preset}/tilejson.json` | site bucket | static, generated by the sync job (§8); the key is `raster/{catalog}/{collection path}[/{asset or variable}]/{preset}/tilejson.json` |
| `/raster/{…}/{preset}/info.json` | raster-data | the one dynamic non-tile route; `statistics`, `crop`, `preview`, `part`, `point`, `feature` and `bbox` are **404 at the edge** and not registered on the factory (§17) |

`basemaps` is **not** a reserved first segment under `/raster/` (there are no
raster basemaps); a catalog literally named `basemaps` is served on `/raster`
normally. Raster **PMTiles** archives stay on `/vector/{id}/{z}/{x}/{y}.png`
(§2's existing row) and never appear under `/raster` — `/raster` is for COG and
Zarr only. Say that in one clause: a reader who finds a PNG on two routes will
otherwise try to unify them.

CloudFront cache behaviors, in order: `*.json` → site bucket; `/vector/*` →
gateway; `/basemaps/tiles/*` → gateway; `/rendered/*` → rasterizer;
**`/raster/*` → raster-data**; default → site bucket; then the
`/__origin/{region}/*` behaviours. Note that `/raster/…/tilejson.json` is caught
by the earlier `*.json` behaviour and therefore served from the site bucket,
which is deliberate and is why the TileJSON is static.

**§5 edge rule additions:**
- `/raster/*` is validated and forwarded **unchanged**; the edge builds no
  dataset URL, performs no rewrite, and does no KeyValueStore lookup
  (`GATEWAY_KEY` stays `null`). The query string is discarded here exactly as
  everywhere else.
- The edge accepts only `.png`, `.webp` and the literal final segments
  `tilejson.json` and `info.json` under `/raster/`. Percent-encoding stays
  rejected (404) on `/raster` paths, with no exception.
- The edge does **not** know which presets or datasets exist: it is a grammar
  check only, and an unknown dataset is raster-data's 404 (§17). Record why: the
  manifest is thousands of entries and the edge has 30 bytes of room.

**§6 `full.json` additions** — a new top-level `rasters` object, keyed by
**raster ID** (`{catalog}/{collection path}[/{asset or variable}]`):

```json
"rasters": {
  "<raster ID>": {
    "catalog": "…", "collection_id": "original STAC id", "collection_href": "…",
    "title": "…", "description": "…",
    "kind": "cog|zarr|cog-mosaic",
    "asset_key": "data", "variable": null,
    "href": "publisher's absolute URL", "read_url": "URL raster.json carries",
    "size": 0, "etag": "…", "last_modified": "…",
    "crs": "EPSG:3857", "bounds": [w, s, e, n],
    "minzoom": 7, "maxzoom": 18,
    "band_count": 4, "dtype": "uint8", "nodata": null,
    "overview_count": 11,
    "levels": [{"path": "0", "factor": 1, "zoom": 18}],
    "presets": { "<preset id>": { "title": "…", "source": "renders|classes|rgb|statistics|override",
                                  "bidx": [1,2,3], "rescale": [[0,255]],
                                  "colormap": {}, "colormap_name": null,
                                  "nodata": null, "resampling": "nearest",
                                  "sel": {"time": "2024-01-01", "band": "field"} } },
    "attribution": "…", "license": "…",
    "status": "ok|degraded|unavailable|retired",
    "first_seen": "…", "last_ok": "…", "last_probed": "…",
    "fail_count": 0, "fail_reason": null,
    "warnings": []
  }
},
"raster_warnings": []
```

State that `rasters` is **not** counted by §7's circuit breaker (which counts
tilesets) and that a raster record with no preset is written with
`"presets": {}` and is excluded from `/raster`, WMTS, OGC and TileJSON — it
still appears on the catalog page under "rasters we could not render", naming
the missing field (`docs/plan.md` component 5).

**§8 additions:** `raster/{raster ID}/{preset}/tilejson.json` per published
preset; `manifest/raster.json` (private, §17); and, for Task 17,
`raster/{raster ID}/mosaic.json`. Each goes through the existing bounded
per-item writer, so §8's "no single item may abort the run" and the
`MAX_DOCUMENT_BYTES` (8 MiB) cap apply unchanged.

**§9 additions:** prefix `raster/` (always `.json`) → `application/json`, the
ordinary `.json` row.

**New §17 "raster-data HTTP behaviour"** — write it in §4's and §14's shape:
- Methods `GET`, `HEAD`, `OPTIONS`; anything else 405.
- **Resolution, in this order, and never any other:** parse the path from the
  right (§2) → take the segments between `/raster/` and the preset as a
  candidate raster ID → look it up in `manifest/raster.json` **exactly**; if it
  misses, drop the last segment, call it `{asset or variable}`, and look up the
  remainder **exactly**, once; two lookups, no more, no prefix matching, no
  joins, no case folding → look the preset up in that record's `presets` →
  only now open the dataset at the record's `read_url`. A miss at any step is a
  404 with no I/O.
- The dataset URL is **never** taken from the request, and the app has no
  `url`, `expression`, `bidx`, `rescale`, `colormap`, `colormap_name`, `nodata`,
  `resampling`, `sel`, `sel_method`, `variable`, `group` or `decode_times`
  parameter: the factories are constructed with `layer_dependency=BidxParams`
  and with our own fixed dependencies. `GET /api` must list no parameter outside
  `{z}`, `{x}`, `{y}` and the path parameters.

| Case | Status | Body | `Cache-Control` |
|---|---|---|---|
| tile rendered | 200 | image bytes | `public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800` |
| `If-None-Match` matches | 304 | empty | same |
| tile outside the dataset's bounds, or wholly nodata | 204 | empty | same (the gateway's rule, §4) |
| zoom below the record's `minzoom` (a Zarr store with no pyramid, §18) | 204 | empty | same |
| path not matching §2, `z > 22`, bad coordinates, unsupported extension, unknown raster ID, unknown preset | 404 | short JSON | `public, max-age=300` |
| dataset read error, render error, read exceeding `TILE_TIMEOUT_S` (25), image over `MAX_IMAGE_BYTES` (4 MiB) | 502 | short JSON | `no-store` |
| manifest not yet loaded | 503 | short JSON | `no-store` |

- `Content-Type`: `image/png`, `image/webp`, `application/json` (for
  `info.json`). `Content-Length` on every response with a body; omitted on
  204/304. `ETag`: strong, quoted, first 128 bits of SHA-256 of the body, hex
  (as §4 and §14).
- Every response carries `Access-Control-Allow-Origin: *`,
  `Access-Control-Expose-Headers: ETag, Content-Length, Content-Type, X-Portolan-Raster`,
  `Timing-Allow-Origin: *`, `X-Content-Type-Options: nosniff`,
  `X-Portolan-Raster: titiler/{version}`, and `Server-Timing` with `manifest`,
  `open`, `read` and `total` entries — fixed tokens and numbers only, never a
  URL, host, dataset path, preset id or upstream error text.
- `OPTIONS` → 204 with `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: If-None-Match`, `Access-Control-Max-Age: 86400`.
- Tile size is **256×256**; `info.json` self-links are built from
  `PUBLIC_BASE`, never from the function URL host (`docs/plan.md` component 5,
  and the Phase 3 check's "no `lambda-url` hostnames").
- The dataset cache is a **bounded LRU** of `DATASET_CACHE_SIZE` (default 8)
  open readers, never rio-tiler's or titiler's own unbounded cache; it is keyed
  by `(read_url, group, sel)` and evicts on both count and a byte estimate.
- raster-data holds the raster manifest only, and emits no `X-Portolan-Build`.

**New §18 "Raster records, presets and `manifest/raster.json`"**:
- `manifest/raster.json` is the runtime manifest, written by the sync job, read
  by raster-data at cold start and refreshed every `MANIFEST_REFRESH_S` (60) in
  the background — the same contract `gateway.json` has (§3), with the same
  "a refresh failure keeps the last good copy" rule. Shape: `{"schema": 1,
  "generated": "…", "rasters": {"<raster ID>": {"u": read_url, "k": kind,
  "a": asset_key, "v": variable, "c": crs, "b": bounds, "z": [minzoom, maxzoom],
  "l": levels, "p": {preset id: compact preset}}}}`, short keys for size as
  §3 does. Budget: **≤ 2 MB uncompressed for 1,000 raster records** (measured in
  Task 3 step 5; 600 records is the expected Phase 3 number).
- **The preset ladder, in order** (ported from
  `portolan-browser/src/utils/renders.js`, so the service and the browser agree):
  1. `sources/overrides.yaml` → `rasters.{raster ID}.presets` (admin, wins over
     everything);
  2. STAC `renders` on the collection (the key becomes the preset id verbatim;
     measured ids in the live registry today: `classes`, `years`, `fwi`,
     `overview`, `classification`, `forest-class`, `forest-cover`,
     `forest-types`, `profundidad`, `frp`, `band-1`…`band-7`,
     `probability-1`…`probability-7`, `semantic_2class_mask`,
     `semantic_3class_mask`, `instance_mask`, `decode_boundary_mask`,
     `decode_distance_mask`, `field_density`, `confidence`, `default`);
  3. `classification:classes` → one `classes` preset with a colormap built from
     the class list;
  4. a 3- or 4-band 8-bit dataset → one `natural` preset with `bidx [1,2,3]`;
  5. a single band with `statistics` → one `default` preset with
     `rescale` from the statistics and `colormap_name: viridis`.
  No rung matching means **no presets, no tiles, no TileJSON, no WMTS layer and
  no OGC collection**, and the catalog page says which field is missing.
  Record Task 1 R6's ruling here as a sixth rung or as an explicit
  non-goal — one sentence either way, so no implementer re-opens it.
- Zarr level selection: `levels` is the record's ordered list of
  `{path, factor, zoom}`; raster-data picks the level whose `zoom` is the
  smallest value ≥ the requested `z` (i.e. the coarsest level that still has
  enough resolution), clamps to the list, and answers 204 below the record's
  `minzoom`. The three stores' measured mappings are in §18's table: Italy
  `level = 18 − z` over z7–z18; FTW predictions `.`→z14, `2x`→z13 … `8192x`→z1;
  FTW features one level only, z14 and deeper, 204 below.

- [ ] **Step 1: Write the amended sections and the two new ones**

Keep the file's voice: say what, not why, with the reason in one clause where a
reader would otherwise "fix" it.

- [ ] **Step 2: Record the deviations in `docs/plan.md`'s Phase 3 section**

Append a "Phase 3 as built" note naming the deviations listed under
"Deviations" below, in that file's Phase 2 style (D1…Dn), with Task 1's measured
numbers inline.

- [ ] **Step 3: Check nothing already in the file contradicts the additions**

Run: `grep -n "raster\|preset\|zarr\|Zarr\|cog\|COG" docs/contracts.md`
Expected: no surviving statement that conflicts with §17/§18 — in particular
§2's existing raster-PMTiles note on `/vector` must still read correctly next to
the new `/raster` rows, and §9's `.png` row (`public, max-age=86400`) must not
be read as applying to a `/raster` tile (which comes from the Lambda, not the
bucket).

- [ ] **Step 4: Commit**

```bash
git add docs/contracts.md docs/plan.md
git commit -m "docs(contracts): Phase 3 /raster routes, raster-data behaviour, raster records and presets"
```

---

### Task 3: Sync — discover and probe COG and Zarr datasets

Contract sections: **§6** (`rasters`), **§1** (IDs), **§18**.

`crawl.py` already collects what this task needs:
`raster_asset_candidates()` (assets whose `type` starts with `image/tiff`) and
`zarr_asset_candidates()` (assets whose `type` contains `zarr`) are called on
every collection and stored on `models.Collection` as `raster_assets` and
`zarr_assets`, documented as "recorded for later phases". This is that phase.

**Files:**
- Create: `sync/src/portolan_tiles_sync/rasters.py`
- Modify: `sync/src/portolan_tiles_sync/models.py` (`RasterCandidate`, `RasterRecord`)
- Modify: `sync/src/portolan_tiles_sync/manifest.py` (build `rasters`, carry-forward, collision detection)
- Modify: `sync/src/portolan_tiles_sync/probe.py` (COG and Zarr probes)
- Modify: `schema/manifest-full.schema.json`
- Test: `sync/tests/test_rasters.py`, `sync/tests/test_manifest_rasters.py`, `sync/tests/fixtures/rasters/` (a tiny real COG, a tiny Zarr v3 store with two levels, and three recorded `zarr.json` documents from the live stores)

**Interfaces:**
- Consumes: `crawl.raster_asset_candidates`, `crawl.zarr_asset_candidates`,
  `models.Collection`, `ids`' stickiness and collision rules, `probe`'s per-host
  concurrency limits and wall-clock deadline, `guard.item_guard`.
- Produces (all in `rasters.py`):
  - `COG_TYPE_PREFIX = "image/tiff"`, `COG_PROFILE = "profile=cloud-optimized"`,
    `ZARR_TYPE_PREFIX = "application/vnd.zarr"`,
    `MAX_RASTERS_PER_CATALOG = 1000`, `MAX_RASTER_ZOOM = 22`
  - `def raster_id(catalog, collection_path, asset_or_variable) -> str`
  - `def candidates(collection) -> tuple[list[RasterCandidate], list[str]]` —
    one candidate per COG asset and per Zarr asset, skipping: a `type` of
    `image/tiff; application=geotiff` with no `profile=cloud-optimized`
    (10 assets in 4 catalogs today — probed, and kept only if the probe finds
    internal overviews and tiling), an Icechunk href (`…/icechunk`, 1 asset
    today), a non-`https` href, and anything `deny.yaml` names
  - `def probe_cog(client, href) -> CogProbe | ProbeFailure` — two range reads:
    the TIFF header/IFD chain for size, dtype, band count, nodata, CRS,
    overview count and tile size, and nothing else
  - `def probe_zarr(client, href) -> ZarrProbe | ProbeFailure` — one GET of
    `{href}/zarr.json`, bounded at `MAX_ZARR_METADATA_BYTES` (2 MiB; the Italy
    store's is 97,679 B and the FTW predictions store's 133,913 B, measured),
    reading `zarr_format`, `consolidated_metadata`, `attributes.proj:code` /
    `spatial_reference`, `attributes.spatial:bbox` / `service_extent`, the array
    shapes and dtypes, and both shapes of `multiscales` (the object-with-`layout`
    form and the list-with-`datasets` form)
  - `def records(candidates, probes, previous) -> tuple[dict, list[str]]` —
    carry-forward and status rules identical to §7's for tilesets, applied to
    rasters, with every failure a warning rather than an abort
  - `def collisions(records) -> list[str]` — Review Focus 3: a raster ID that is
    also another record's ID plus one segment, or whose last segment equals one
    of its own presets' ids; both losers excluded with a warning

- [ ] **Step 1: Write the failing tests**

```python
def test_cog_candidate_from_a_cloud_optimized_asset()
def test_plain_geotiff_without_the_cog_profile_is_probed_then_kept_or_skipped()
def test_an_icechunk_zarr_asset_is_skipped_with_a_warning()            # goes-fdc
def test_the_same_store_registered_under_two_catalogs_yields_two_records_and_one_probe()
  # global-data/predictions-zarr and ftw-global-data-2e/predictions-zarr share an href
def test_probe_cog_reads_bands_dtype_nodata_crs_and_overviews_from_two_range_reads()
def test_probe_cog_counts_its_range_reads()                            # exactly 2
def test_probe_zarr_reads_the_object_form_of_multiscales()             # italy fixture
def test_probe_zarr_reads_the_list_form_of_multiscales()               # ftw predictions fixture
def test_probe_zarr_with_no_multiscales_records_one_level()             # ftw features fixture
def test_probe_zarr_refuses_metadata_over_the_byte_cap()
def test_zarr_level_zooms_italy()        # level 0 -> z18 ... level 11 -> z7
def test_zarr_level_zooms_ftw_predictions()  # '.' -> z14 ... '8192x' -> z1
def test_ftw_features_minzoom_is_14_with_one_level()
def test_records_carry_forward_a_failed_probe_and_degrade_after_three()
def test_one_unreadable_cog_does_not_stop_the_other_records()           # contracts §8
def test_rasters_are_not_counted_by_the_circuit_breaker()               # contracts §7
def test_collision_between_a_collection_path_and_a_collection_plus_asset()  # REVIEW FOCUS 3
def test_a_catalog_over_MAX_RASTERS_PER_CATALOG_is_truncated_with_a_warning()
def test_records_are_deterministic()                                    # byte-identical twice
def test_full_json_validates_against_the_amended_schema()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_rasters.py -v`
Expected: FAIL — no module `rasters`.

- [ ] **Step 3: Implement `rasters.py`, the probes and the manifest wiring**

Probe through `probe.py`'s existing client and limits — never a new HTTP path.
The COG probe reads bytes 0–16 KiB and then one targeted range for the IFD
chain; it must never read a whole image. Write a comment recording the measured
reference numbers (Italy `zarr.json` 97,679 B, FTW predictions 133,913 B) next
to `MAX_ZARR_METADATA_BYTES`.

- [ ] **Step 4: Run the suite and the linter**

Run: `cd sync && uv run pytest && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 5: Measure the real thing, read-only, and record the numbers**

Run against the live registry:
`uv run --project sync portolan-tiles-sync build --out /tmp/p3 --skip-styles --skip-pages --skip-basemaps --skip-compat --overwrite`
and record in the commit body: the number of raster records by `kind`, the
number of warnings by reason, `manifest/raster.json`'s byte size (budget: ≤2 MB),
and the wall-clock added to the run (budget: **≤5 minutes** over Phase 2's
baseline; the probe is two range reads per COG and one small GET per Zarr store,
so ~600 datasets at 8 concurrent should be well inside it).

- [ ] **Step 6: Commit**

```bash
git add sync/src/portolan_tiles_sync sync/tests schema
git commit -m "feat(sync): discover and probe COG and Zarr datasets into full.json's rasters"
```

---

### Task 4: Sync — the preset ladder and the overrides schema

Contract sections: **§18** (the ladder), **§1** (preset grammar).

**Files:**
- Create: `sync/src/portolan_tiles_sync/presets.py`
- Modify: `schema/sources-overrides.schema.json` (a `rasters` object beside the existing `tilesets`)
- Modify: `sources/overrides.yaml` (comment block documenting the new keys; still `{}`)
- Modify: `sync/src/portolan_tiles_sync/sources.py` (load and validate the new overrides)
- Modify: `sync/src/portolan_tiles_sync/rasters.py` (call the ladder)
- Test: `sync/tests/test_presets.py`, `sync/tests/test_sources_raster_overrides.py`

**Interfaces:**
- Consumes: the STAC `original` document, `rasters.probe_*` output,
  `sources.overrides`.
- Produces (all in `presets.py`):
  - `LADDER = ("override", "renders", "classes", "rgb", "statistics")`
  - `PRESET_ID_RE`, `MAX_PRESETS_PER_RASTER = 24`, `RESERVED_PRESET_IDS = frozenset({"tilejson", "info"})`
  - `def from_renders(original, asset_key) -> dict[str, Preset]` — one preset per
    `renders` key whose `assets` includes this asset (or which names no assets),
    carrying `bidx`, `rescale`, `colormap`, `colormap_name`, `nodata`,
    `resampling` through unchanged, and dropping any other field with a note
  - `def from_classification(original, asset_key) -> dict[str, Preset]`
  - `def from_rgb(probe) -> dict[str, Preset]`
  - `def from_statistics(original, probe) -> dict[str, Preset]`
  - `def from_override(entry) -> dict[str, Preset]`
  - `def presets_for(original, probe, override) -> tuple[dict[str, Preset], list[str]]` —
    the ladder, first rung that yields anything wins, with the reason recorded
  - `def zarr_presets_for(original, probe, override) -> tuple[dict, list[str]]` —
    the Zarr branch: a preset may pin `sel` (`time`, `band`) and must, when the
    variable has more than two non-spatial dimensions

- [ ] **Step 1: Write the failing tests**

Use the real measured blocks as fixtures (copy them verbatim into
`sync/tests/fixtures/presets/`):

```python
def test_renders_preset_ids_are_the_renders_keys_verbatim()
  # epoch-jrc-tmf/annual-change -> {'classes'}; wb-fwi/fwi-rp10 -> {'fwi'};
  # copernicus-dem/glo-30-2024-1 -> {'overview'};
  # epoch-global-forest-loss-drivers -> {'classification','probability-1'..'probability-7'}
def test_a_renders_key_outside_the_grammar_is_dropped_with_a_warning()   # contracts §1
def test_a_renders_entry_naming_another_asset_is_not_this_asset_preset()
def test_colormap_colormap_name_rescale_nodata_resampling_survive_unchanged()
def test_an_unknown_renders_field_is_dropped_with_a_note()
def test_classification_classes_builds_a_classes_preset()
def test_a_4_band_uint8_cog_gets_a_natural_preset_with_bidx_123()        # italy rgba, nyc
def test_a_single_band_with_statistics_gets_a_default_preset()
def test_no_rung_matching_yields_no_presets_and_a_named_missing_field()  # REVIEW FOCUS 6
def test_an_override_beats_every_other_rung()
def test_over_MAX_PRESETS_PER_RASTER_truncates_deterministically()
def test_a_preset_id_equal_to_tilejson_or_info_is_rejected()             # path ambiguity
def test_zarr_preset_must_pin_sel_for_a_4d_variable()
  # ftw predictions: variables[time, band, y, x] -> sel {'time': ..., 'band': 'field'}
def test_zarr_rgba_store_gets_a_natural_preset()                         # italy
def test_ftw_features_has_no_automatic_preset_and_says_why()
  # no cube:variables, band names only inside the store -> override-only
def test_overrides_schema_rejects_an_unknown_preset_field()
def test_overrides_schema_rejects_a_preset_id_outside_the_grammar()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_presets.py -v`
Expected: FAIL — no module `presets`.

- [ ] **Step 3: Implement `presets.py` and the schema**

Copy the ladder's order and field handling from
`~/repos/portolan-browser/src/utils/renders.js` (comment naming it as the
origin; copy, never depend). Keep the closed-schema discipline of
`schema/sources-*.json`: `additionalProperties: false` everywhere, so an
admin typo is a PR failure rather than a silently ignored preset.

- [ ] **Step 4: Run the suite and the linter, and recount coverage**

Run: `cd sync && uv run pytest && uv run ruff check .`
Then re-run Task 3 step 5's build and record in the commit body **how many
raster records got at least one preset, by ladder rung** — the plan's measured
expectation without Task 1 R6's sidecar ruling is ~39 of 572 COG collections
plus 3 Zarr records; with it, ~551.

- [ ] **Step 5: Commit**

```bash
git add sync schema sources
git commit -m "feat(sync): the raster preset ladder and per-raster overrides"
```

---

### Task 5: raster-data — path parsing and manifest resolution

Pure functions, no I/O, no network. Contract sections: **§2** (`/raster` rows),
**§17**.

**Files:**
- Create: `engines/raster-data/pyproject.toml` (private, `ruff` + `pytest` only at this point)
- Create: `engines/raster-data/src/portolan_raster_data/__init__.py`
- Create: `engines/raster-data/src/portolan_raster_data/route.py`
- Create: `engines/raster-data/src/portolan_raster_data/resolve.py`
- Test: `engines/raster-data/tests/test_route.py`, `tests/test_resolve.py`

**Interfaces:**
- Produces:
  - `route.py`: `parse_raster_path(path) -> RasterPath | None` with
    `{kind: "tile"|"tilejson"|"info", prefix_segments, preset, z, x, y, ext}`;
    `MAX_RASTER_ZOOM = 22`; `RASTER_EXTENSIONS = ("png", "webp")`;
    `SEGMENT_RE` — the same class the edge uses (`[A-Za-z0-9._~:@-]+`), checked
    independently here so the app stands alone even if the edge changed
  - `resolve.py`: `resolve(manifest, prefix_segments) -> tuple[RasterRecord, str | None] | None`
    — §17's two-lookup rule, exactly; `resolve_preset(record, preset_id)`;
    `class Resolution` carrying the record, the asset/variable and the preset

- [ ] **Step 1: Write the failing tests**

```python
def test_parses_a_collection_tile()         # /raster/wb-fwi/fwi-rp10/fwi/4/8/5.png
def test_parses_a_deep_collection_path()    # /raster/global-mangrove-watch/annual-extent/extent-raster/classes/4/8/5.webp
def test_parses_an_asset_tile()             # /raster/copernicus-dem/glo-30-2024-1/dem/overview/4/8/5.png
def test_parses_tilejson_and_info()
@pytest.mark.parametrize("path", [...])     # every one returns None:
#  '/raster/a/b/c/4/8/5.jpg'   '/raster/a/b/c/4/8/5.jpeg'   '/raster/a/b/c/4/8/5@2x.png'
#  '/raster/a/b/c/4/8/5.tif'   '/raster/a/b/c/23/8/5.png'   '/raster/a/b/c/4/16/5.png'
#  '/raster/a/b/c/4/08/5.png'  '/raster/a/b/4/8/5.png'      (too few segments)
#  '/raster/a/b/c%2Fd/4/8/5.png'  '/raster/a/../c/4/8/5.png'  '/raster/a//c/4/8/5.png'
#  '/raster/a/b/c\\d/4/8/5.png'   '/raster/a/b/c/4/8/5.png\x00'
#  '/raster/a/b/c/statistics/4/8/5.png'   '/raster/a/b/c/4/8/5.png/../../etc/passwd'
#  '/raster/'  '/raster'  ''  '/vector/a/b/4/8/5.png'
#  a 1,100-character path, and a path with a control character
def test_resolve_prefers_the_full_prefix_as_a_raster_id()
def test_resolve_falls_back_to_dropping_one_segment_as_an_asset()
def test_resolve_does_exactly_two_lookups_and_never_a_prefix_match()   # REVIEW FOCUS 1
def test_resolve_is_case_sensitive()
def test_resolve_returns_none_for_an_unknown_id_without_touching_the_record()
def test_resolve_preset_returns_none_for_an_unknown_preset()
def test_a_collision_fixture_resolves_to_the_manifest_winner_only()     # REVIEW FOCUS 3
def test_no_resolution_path_ever_builds_a_url_from_the_request()
  # the only URL that comes back is record['u'] from the fixture manifest
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd engines/raster-data && uv run pytest`
Expected: FAIL — no module `route`.

- [ ] **Step 3: Implement `route.py` and `resolve.py`**

Parse from the right, as §2 requires. Reject the whole path on `%`, `..`, `//`,
`\`, a control character, or a length over 1,024. `resolve` takes a plain
`Mapping` — the manifest loader is Task 6's problem — and must be importable
with no titiler, rasterio or network dependency at all, so these tests run in
milliseconds and cannot be broken by a GDAL build.

- [ ] **Step 4: Run the suite and the linter**

Run: `cd engines/raster-data && uv run pytest && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 5: Commit**

```bash
git add engines/raster-data
git commit -m "feat(raster-data): parse /raster paths and resolve them only through the manifest"
```

---

### Task 6: raster-data — the FastAPI app, its fixed dependencies and its status table

The place the viewer's request actually lands. Contract sections: **§17**.

**Files:**
- Create: `engines/raster-data/src/portolan_raster_data/config.py`
- Create: `engines/raster-data/src/portolan_raster_data/manifest.py` (load + background refresh)
- Create: `engines/raster-data/src/portolan_raster_data/cache.py` (bounded LRU of open readers)
- Create: `engines/raster-data/src/portolan_raster_data/respond.py`
- Create: `engines/raster-data/src/portolan_raster_data/app.py`
- Create: `engines/raster-data/src/portolan_raster_data/gdalenv.py`
- Modify: `engines/raster-data/pyproject.toml` (the real dependencies, exact versions from Task 1 R8, each with a justification comment)
- Test: `engines/raster-data/tests/test_config.py`, `test_manifest.py`, `test_cache.py`, `test_respond.py`, `test_app.py`, `test_openapi.py`
- Test: `engines/raster-data/tests/fixtures/make_fixtures.py` (writes a 3-band uint8 COG, a 1-band float COG with nodata, and a two-level Zarr v3 store into a temp dir; committed as a script, not as binaries, with one tiny COG committed for the offline path)

**Interfaces:**
- Consumes: `parse_raster_path`, `resolve`, `resolve_preset` (Task 5).
- Produces:
  - `config.py`: `load_config(env)` →
    `{public_base, raster_manifest_url, dataset_cache_size, tile_timeout_s, manifest_refresh_s, max_image_bytes, titiler_version}`,
    reading `PUBLIC_BASE` (default `https://tiles.portolan-sdi.org`),
    `RASTER_MANIFEST_URL`, `DATASET_CACHE_SIZE` (8), `TILE_TIMEOUT_S` (25),
    `MANIFEST_REFRESH_S` (60), `MAX_IMAGE_BYTES` (4194304); raises naming the
    variable on a non-numeric or out-of-range value
  - `manifest.py`: `ManifestStore` with `get()`, `refresh()`, "last good copy
    wins" on failure, and a `loaded` flag the 503 case reads
  - `cache.py`: `ReaderCache(maxsize, max_bytes)` — explicit, bounded, with hit
    and eviction counters a test can assert on
  - `respond.py`: `image_response`, `empty_response` (204), `error_response`,
    `options_response`, `etag_of`, `EXPOSE_HEADERS` — §17's exact header values
  - `gdalenv.py`: `GDAL_ENV` — the fixed dict of §17(c), and nothing else
  - `app.py`: `create_app(config)` → FastAPI app registering **only** the tile
    and `info.json` routes of two factories (`titiler.core.factory.TilerFactory`
    for COG, `titiler.xarray.factory.TilerFactory` for Zarr), both built with
    `layer_dependency=BidxParams` and with our fixed
    `path_dependency`/render dependencies

- [ ] **Step 1: Write the failing tests**

`test_respond.py` pins §17's exact header values (CORS, expose list,
`X-Content-Type-Options`, `Timing-Allow-Origin`, `X-Portolan-Raster`,
`Server-Timing` token names, both `Cache-Control` strings, the ETag of a known
buffer).

`test_openapi.py` is the security gate — **Review Focus 1**:

```python
def test_the_openapi_schema_has_no_dataset_or_render_parameter():
    # for every operation, every parameter name must be in
    # {'z','x','y','prefix','preset','ext'} -- and in particular none of
    # {'url','expression','bidx','rescale','colormap','colormap_name','nodata',
    #  'resampling','sel','sel_method','variable','group','decode_times',
    #  'buffer','color_formula','algorithm','unscale','dst_crs'}
def test_only_tile_tilejson_and_info_paths_are_registered()
    # no /statistics, /crop, /preview, /part, /point, /feature, /bbox, /map
def test_the_app_registers_no_map_viewer_and_no_docs_in_production()
```

`test_app.py` runs the app with `fastapi.testclient` against the fixture
datasets and a fixture manifest:

```python
def test_200_png_with_the_mutable_cache_control_and_an_etag()
def test_200_webp()
def test_head_returns_the_same_headers_with_no_body()
def test_options_returns_204_and_the_allow_headers()
def test_post_returns_405()
def test_304_when_if_none_match_matches()
def test_204_for_a_tile_outside_the_dataset_bounds()
def test_204_for_a_wholly_nodata_tile()                       # REVIEW FOCUS 4
def test_404_for_an_unknown_raster_id_with_zero_file_opens()  # REVIEW FOCUS 1
def test_404_for_an_unknown_preset_with_zero_file_opens()
def test_404_for_z_over_22_and_for_a_bad_extension()
def test_a_viewer_query_string_changes_nothing()
  # '?url=/etc/passwd&expression=b1*2&rescale=0,1' -> byte-identical to the clean fetch
def test_a_viewer_host_header_never_reaches_a_self_link()
def test_502_when_the_dataset_read_errors()
def test_502_when_the_read_exceeds_TILE_TIMEOUT_S()
def test_502_when_the_image_exceeds_MAX_IMAGE_BYTES()
def test_503_before_the_manifest_has_loaded()
def test_no_response_body_or_header_contains_the_dataset_url_or_upstream_error_text()
def test_info_json_self_links_use_PUBLIC_BASE_not_the_request_host()   # phase check
def test_the_reader_cache_is_bounded_and_evicts()
def test_a_manifest_refresh_failure_keeps_the_last_good_copy()
def test_the_gdal_environment_contains_no_credential_key()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd engines/raster-data && uv run pytest`
Expected: FAIL — no module `app`.

- [ ] **Step 3: Implement the modules**

The request order is fixed: method gate → parse the path → resolve the raster ID
and the preset **from the manifest** → check the zoom against the record's
`minzoom`/`maxzoom` (204 below, 404 above 22) → open through `ReaderCache`
inside `GDAL_ENV` → read the tile with a timeout → respond. Build the preset
into rio-tiler's call arguments in our own code; never pass anything derived
from the request into `expression`, `sel` or a URL. Keep `app.py` under ~250
lines: the factories do the rendering, this file does the policy.

- [ ] **Step 4: Run the suite and the linter**

Run: `cd engines/raster-data && uv run pytest && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 5: Commit**

```bash
git add engines/raster-data
git commit -m "feat(raster-data): the FastAPI app, its fixed dependencies, status table and headers"
```

---

### Task 7: raster-data — COG tiles from the live registry, locally (demo milestone)

The first point at which Phase 3 is visible: a real tile of a real published COG,
rendered on this machine, no AWS and no Docker.

**Files:**
- Create: `engines/raster-data/src/portolan_raster_data/bin/local.py` (builds a one-off manifest from the live registry or from a given `full.json`, serves on `127.0.0.1:8080`)
- Create: `engines/raster-data/scripts/local-tiles.sh` (bash 3.2, shellcheck-clean)
- Create: `engines/raster-data/README.md`
- Test: `engines/raster-data/tests/test_local_bin.py`

**Interfaces:**
- Consumes: `create_app`, `load_config` (Task 6); optionally the `manifest/raster.json`
  Task 3 can now produce.
- Produces: `local.py --manifest <path|url> [--port 8080]`;
  `scripts/local-tiles.sh [manifest]` writes PNGs into a temp directory and
  prints sizes and distinct-colour counts.

- [ ] **Step 1: Write the failing test**

```python
def test_local_serves_only_after_the_manifest_is_loaded()
def test_local_exits_non_zero_on_an_unreadable_manifest()
def test_local_refuses_a_manifest_url_that_is_not_https_or_a_local_file()
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd engines/raster-data && uv run pytest tests/test_local_bin.py`
Expected: FAIL — no module `bin.local`.

- [ ] **Step 3: Implement `local.py` and `scripts/local-tiles.sh`**

The script renders, against live published COGs and with no credentials of any
kind, one tile each from four records of different shapes (all measured present
in the registry on 2026-12-06):

```
/raster/epoch-jrc-global-forest-cover-2020/v3/classes/4/8/5.png        (global, classified, renders)
/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png                                   (colormap_name + rescale + nodata)
/raster/copernicus-dem/glo-30-2024-1/overview/4/8/5.png                 (hillshade, bidx 1,2,3 + rescale)
/raster/nyc-land-cover-2017/land-cover-2017/classes/12/1205/1540.webp   (city scale, webp)
```

then the four that must fail: `…/4/8/5.jpg`, `…/23/8/5.png`,
`/raster/does-not-exist/x/classes/4/8/5.png`, and
`/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png?url=/etc/passwd&expression=b1*2`
(which must return bytes identical to the clean fetch). It asserts each image is
over 1,000 bytes, has the right magic bytes, and has more than one distinct
pixel value — **Review Focus 4**.

- [ ] **Step 4: Run the demo and the unit suite**

Run: `cd engines/raster-data && uv run pytest && bash scripts/local-tiles.sh`
Expected: PASS; the script prints four images with sizes and "3 expected 404s,
1 identical-bytes check". Paste its output into the commit message body,
including the measured per-tile wall time next to Task 1 R3's p95.

- [ ] **Step 5: Write `README.md`**

What the app is, why the dataset URL can only come from the manifest, the env
vars, how to run it locally, the GDAL environment, and the sentence that this
directory holds no AWS credentials and needs none.

- [ ] **Step 6: Commit**

```bash
git add engines/raster-data
git commit -m "feat(raster-data): serve COG tiles from the live registry, locally"
```

---

### Task 8: raster-data — Zarr, the level ladder, and the three stores

Contract sections: **§17**, **§18** (level selection and the 204 rule).

**Files:**
- Create: `engines/raster-data/src/portolan_raster_data/zarrlevels.py`
- Modify: `engines/raster-data/src/portolan_raster_data/app.py` (the Zarr branch)
- Modify: `engines/raster-data/src/portolan_raster_data/cache.py` (key by `(url, group, sel)`)
- Test: `engines/raster-data/tests/test_zarrlevels.py`, `tests/test_app_zarr.py`
- Test: `engines/raster-data/tests/fixtures/zarr/` (the three real `zarr.json` documents, plus a tiny two-level local store the fixture script writes)
- Test: `engines/raster-data/tests/test_live_zarr.py` (marked `network`, excluded from the default run)

**Interfaces:**
- Consumes: the record's `levels`, `minzoom`, `maxzoom`, `crs` (Task 3).
- Produces (all in `zarrlevels.py`, ported from
  `portolan-browser/src/utils/zarrSource.js` — `multiscalesSource`,
  `resolveLevelPaths`, `zarrMinZoom`; copied, never depended on):
  - `def levels_from_metadata(zarr_json) -> list[Level]` — both `multiscales`
    shapes and the no-multiscales case
  - `def level_for_zoom(levels, z) -> Level | None` — the coarsest level with
    resolution at least as fine as `z` needs; `None` below the store's minimum
  - `def min_zoom(levels) -> int`
  - `def group_and_sel(record, preset, level) -> tuple[str | None, dict]`

- [ ] **Step 1: Write the failing tests**

```python
def test_italy_levels_from_the_object_form_of_multiscales()
def test_italy_level_for_zoom_is_18_minus_z()      # z18->'0', z12->'6', z7->'11'
def test_italy_204_below_z7_and_404_above_z22()
def test_ftw_predictions_levels_from_the_list_form()   # '.',2x..8192x -> z14..z1
def test_ftw_predictions_level_for_zoom_picks_the_coarsest_sufficient_level()
def test_ftw_features_has_one_level_and_min_zoom_14()
def test_ftw_features_204_below_z14()                  # REVIEW FOCUS 4
def test_level_for_zoom_clamps_at_both_ends()
def test_group_and_sel_pins_time_and_band_from_the_preset()
def test_group_and_sel_never_reads_anything_from_the_request()
def test_a_store_whose_metadata_lists_no_usable_level_yields_no_tiles()
# test_app_zarr.py, against the tiny local two-level store:
def test_200_from_the_fine_level_and_200_from_the_coarse_level()
def test_the_reader_cache_keys_on_group_and_sel()
def test_a_4d_variable_without_a_sel_preset_is_a_404_not_a_500()
# test_live_zarr.py (marked network):
def test_one_tile_from_each_of_the_three_live_stores_under_25s()   # phase check
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd engines/raster-data && uv run pytest tests/test_zarrlevels.py`
Expected: FAIL — no module `zarrlevels`.

- [ ] **Step 3: Implement `zarrlevels.py` and the Zarr branch**

Record Task 1 R4(b)'s measured bytes-read-per-tile in a comment beside the cache
size: if a sharded read pulls a whole outer shard (up to 1 GiB on the Italy
store's level 0, 64 MiB per band on the FTW features store), that number is the
memory floor and Task 11's `rasterDataMemoryMb` default must match it. If the
measurement says partial shard reads work, say so and keep 1,536 MB.

- [ ] **Step 4: Run both suites and the live one explicitly**

Run: `cd engines/raster-data && uv run pytest && uv run ruff check .`
then `uv run pytest -m network -v` and paste the three measured per-store tile
times into the commit body, next to the 25 s phase-check threshold and the 4 s
spike target.

- [ ] **Step 5: Commit**

```bash
git add engines/raster-data
git commit -m "feat(raster-data): Zarr tiles, multiscale level selection and the min-zoom 204 rule"
```

---

### Task 9: raster-data — packaging and the CI job that proves it

Shape decided by Task 1 R2 and the controller's ruling. Authored here; if the
ruling is a container, **verified in CI only** (no Docker on this machine).
Contract sections: none new.

**Files (zip variant):**
- Create: `engines/raster-data/scripts/build-zip.sh`, `engines/raster-data/handler.py` (Mangum adapter)
- Create: `engines/raster-data/scripts/tests/test-build-zip.sh`

**Files (container variant):**
- Create: `engines/raster-data/Dockerfile`, `engines/raster-data/entrypoint.sh`, `engines/raster-data/.dockerignore`

**Files (both):**
- Create: `engines/raster-data/tests/test_e2e.py` (the deployed-artifact end-to-end suite CI runs, `E2E_BASE`)
- Modify: `.github/workflows/ci.yml` (new `raster-data` and `raster-data-package` jobs; add both to `summary`)
- Modify: `engines/raster-data/README.md`

**Interfaces:**
- Produces: an artifact whose size is **asserted in CI** against the limit that
  applies (zip: ≤50 MB zipped **and** ≤250 MB unzipped; container: ≤1 GB, with
  the measured number printed either way), a `/healthz` route that is 200 only
  once the manifest has loaded, and an end-to-end suite that fetches the six
  URLs of Task 7's script plus one tile from each Zarr store.

- [ ] **Step 1: Write the failing `/healthz` test**

In `engines/raster-data/tests/test_app.py`:
`def test_healthz_is_503_before_the_manifest_loads_and_200_after()`.
Run `uv run pytest` — FAIL, implement, PASS.

- [ ] **Step 2: Write the packaging script or Dockerfile and the size assertion**

Either way, the build **prints the measured size** and fails on the limit. For
the zip variant, strip tests and `__pycache__`, `strip` the shared objects, and
record what was removed and what it saved. For the container variant, base
`public.ecr.aws/lambda/python:3.13` (pinned by digest) or
`public.ecr.aws/docker/library/python:3.13-slim` plus the Lambda Web Adapter at
the Phase 2 rasterizer's pinned digest — whichever the ruling names — non-root
user, and a comment recording that GDAL comes from the rasterio wheel, so no
system GDAL is installed.

- [ ] **Step 3: Write the e2e suite**

`tests/test_e2e.py` (run only by `uv run pytest -m e2e`, never by the default
run): the six URLs of Task 7's script against `E2E_BASE`, one tile from each of
the three Zarr stores, and — **Review Focus 4** — an assertion that each image
has more than 8 distinct colours and is not uniform.

- [ ] **Step 4: Add the two CI jobs**

`raster-data`: Python 3.13, `cd engines/raster-data && uv sync && uv run pytest && uv run ruff check .`.
`raster-data-package`: builds the artifact, prints and asserts its size, runs it
(container: `docker run -p 8080:8080`; zip: a local `uv run` against the same
code), waits for `/healthz`, then `E2E_BASE=http://127.0.0.1:8080 uv run pytest -m e2e`.
Add both to the `summary` job's `needs` and its table.

- [ ] **Step 5: Verify**

Run locally: `cd engines/raster-data && uv run pytest`, `bash -n` and
`shellcheck` every new script, `actionlint .github/workflows/*.yml`.
**CONTROLLER-RUN:** push the branch and confirm `raster-data-package` passes;
paste the job URL and the printed artifact size into the review note. (If the
controller is not pushing yet, this task's gate defers to Task 14's rollout,
which must then include it.)

- [ ] **Step 6: Commit**

```bash
git add engines/raster-data .github/workflows/ci.yml
git commit -m "feat(raster-data): deployable package and a CI end-to-end job"
```

---

### Task 10: Edge — the `/raster` route, and the byte gate (CONTROLLER CHECKPOINT)

Contract sections: **§2** (`/raster` rows), **§5**.

This is the task most likely to need a decision. Today's measurement: generated
**9,314 B**, headroom **926 B**, gate **896 B** — **30 B of slack**, and
`infra/test/edge-code-generated.test.ts`'s comment forbids lowering the gate.

**Files:**
- Modify: `edge/viewer-request.js`
- Test: `edge/test/cases.js`, `edge/test/viewer-request.test.js`
- Test: `infra/test/edge-code.test.ts`, `infra/test/edge-code-generated.test.ts`

**Interfaces:**
- Consumes: nothing from earlier tasks (two independent implementations of the
  same grammar, by design — Task 5's parser must stand alone).
- Produces: `/raster/*` accepted and forwarded **unchanged**, `GATEWAY_KEY`
  still `null`, no KeyValueStore lookup.

- [ ] **Step 1: Write the failing tests**

Add to `edge/test/cases.js`:

```js
// accepted, URI unchanged, querystring emptied:
'/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png'
'/raster/global-mangrove-watch/annual-extent/extent-raster/classes/4/8/5.webp'
'/raster/copernicus-dem/glo-30-2024-1/dem/overview/4/8/5.png'
'/raster/wb-fwi/fwi-rp10/fwi/tilejson.json'
'/raster/wb-fwi/fwi-rp10/fwi/info.json'
// 404:
'/raster/wb-fwi/fwi-rp10/fwi/4/8/5.jpg'      '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.jpeg'
'/raster/wb-fwi/fwi-rp10/fwi/4/8/5@2x.png'   '/raster/wb-fwi/fwi-rp10/fwi/23/8/5.png'
'/raster/wb-fwi/fwi/4/8/5.png'               (too few segments)
'/raster/wb-fwi/fwi-rp10/fwi/statistics'     '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png%00'
'/raster/a/b%2Fc/fwi/4/8/5.png'              '/raster/'   '/raster'
```

```js
test('a /raster request does no KeyValueStore lookup', …)
test('the viewer query string is removed on /raster', …)     // REVIEW FOCUS 1
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd edge && npm test`
Expected: FAIL — `/raster/...` returns the edge's 404.

- [ ] **Step 3: Implement, trying the cheapest shape first**

Candidate A (cheapest): generalise `routeRendered` into one shared tile-route
helper taking the prefix length, the extension list and the `@2x` flag, and give
`/raster` a second call site. Candidate B: a standalone `routeRaster`. Task 1 R7
measured both; take the cheaper one that still passes `edge/test/cases.js`.

- [ ] **Step 4: Measure, then walk the ladder in order**

Run: `cd edge && npm test && cd ../infra && pnpm test -- edge-code`
and print the generated size at six worst-case regions.
If headroom is below 896 B:
(a) tighten the new code only (shared helper, shorter tables) and re-measure;
(b) `compact()`'s whitespace pass already exists and was already spent in
Phase 2 — confirm there is nothing left in it, and say so with a number rather
than assuming;
(c) **STOP. Controller decision**, with these two options and this
recommendation:
  - **Recommended: a second viewer-request function** attached to the
    `/raster/*` behaviour (and optionally `/rendered/*`, `/wmts/*`, `/ogc/*`)
    only, each function with its own 10,240-byte budget. `/raster/*` already
    needs its own cache behaviour for its own origin, so this costs **no extra
    invocation and no extra money** (one function runs per request either way,
    $0.10/M unchanged); it needs a `contracts.md` §5 amendment retiring the "one
    function pair" rule and a second generated-code size test.
  - The alternative: move the static route tables (`SIMPLE_FILES`, the
    stats/lookup patterns) into the KeyValueStore — which only helps for *data*,
    adds an async lookup to routes that do none today, and needs a §11
    amendment.
Do not pick one without the controller, and do not lower `MIN_HEADROOM_BYTES`.

- [ ] **Step 5: Commit**

```bash
git add edge infra docs/contracts.md
git commit -m "feat(edge): accept and forward the /raster route"
```

---

### Task 11: Infra — the raster-data stack (synth only, nothing deployed)

Contract sections: none (infrastructure).

**Files:**
- Create: `infra/lib/raster-data-stack.ts`
- Modify: `infra/lib/config.ts`, `infra/cdk.json`, `infra/lib/build-app.ts`
- Test: `infra/test/raster-data-stack.test.ts`, `infra/test/config.test.ts`, `infra/test/tagging.test.ts`

**Interfaces:**
- Consumes: `AppConfig`, `COMPUTE_REGION`, the site bucket (for the
  `manifest/raster.json` read grant).
- Produces:
  - `config.ts`: `rasterDataImageTag?: string` (empty/absent means "no
    function"), `rasterRouting: "on" | "off"` (default `"off"`),
    `rasterDataReservedConcurrency?: number` (**unset by default**, exactly as
    the rasterizer's is today, pending the account quota raise),
    `rasterDataMemoryMb: number` (default from Task 1 R3/R5, 1536 unless
    measured otherwise), each validated with a message naming the offending
    value, in `gatewayOriginShield`'s existing style
  - `raster-data-stack.ts`: `RASTER_DATA_FUNCTION_NAME = "portolan-raster-data"`,
    `RASTER_DATA_REPOSITORY_NAME = "portolan-raster-data"` (container variant
    only), `class RasterDataStack extends Stack` with props
    `{ config: AppConfig; siteBucket: s3.IBucket }` and public
    `readonly functionUrl?: lambda.IFunctionUrl`
  - `buildApp` returns `rasterData: RasterDataStack`

- [ ] **Step 1: Write the failing tests**

```ts
// config.test.ts
it("defaults rasterRouting to off and leaves reserved concurrency unset", …)
it.each([["-1"],["abc"],["0.5"]])("rejects rasterDataReservedConcurrency %p", …)
it("rejects an unknown rasterRouting value", …)
it("rejects a rasterDataImageTag that is not [A-Za-z0-9._-]{1,128}", …)
it("rejects a rasterDataMemoryMb outside 512..10240", …)

// raster-data-stack.test.ts
it("creates no Lambda at all when rasterDataImageTag is unset", …)        // dark by default
it("creates the function from the tagged artifact when it is set", …)
  // FunctionName portolan-raster-data, MemorySize from config, Timeout 29,
  // Architectures arm64, no ReservedConcurrentExecutions property while unset
it("sets the environment from contracts §17", …)
  // PUBLIC_BASE, RASTER_MANIFEST_URL, DATASET_CACHE_SIZE, TILE_TIMEOUT_S 25,
  // MANIFEST_REFRESH_S 60, MAX_IMAGE_BYTES 4194304, the GDAL_* set --
  // and NO AWS_ACCESS_KEY*, no AWS_PROFILE, no GDAL_HTTP_UNSAFESSL=YES
it("grants s3:GetObject on exactly manifest/raster.json and nothing else", …)  // REVIEW FOCUS 1
  // resource ends '/manifest/raster.json'; no 's3:*', no '*' resource, no ListBucket
it("gives the execution role basic logging and that one grant", …)
it("sets the function URL to AWS_IAM / BUFFERED", …)
it("lets CloudFront invoke the function URL", …)                          // both invoke actions
it("retains raster-data logs for 14 days", …)
it("alarms on errors, throttles and p99 duration", …)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd infra && pnpm test`
Expected: FAIL — `raster-data-stack` not found.

- [ ] **Step 3: Implement**

Model it on `infra/lib/rasterizer-stack.ts` (role, log group, alarms, function
URL, the two-switch dark-by-default shape). For the container variant use
`lambda.DockerImageCode.fromEcr` — **never** `DockerImageAsset`, which needs
Docker at synth time (unavailable here and in the deploy job). For the zip
variant, take the artifact from S3 (`lambda.Code.fromBucket`) with the object
key passed as context, so synth needs no build.

- [ ] **Step 4: Wire into `build-app.ts` and the tagging test**

After `rasterizer`, before `cdn`. Add `RasterDataStack` to
`infra/test/tagging.test.ts`.

- [ ] **Step 5: Run the suite and both offline synths**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
then again with `-c rasterDataImageTag=abc123` and confirm the function appears.
Expected: PASS both.

- [ ] **Step 6: Commit**

```bash
git add infra
git commit -m "feat(infra): the raster-data stack, dark by default"
```

---

### Task 12: Infra — the `/raster/*` behaviour, its WAF rate rule, and its spend alarm

Contract sections: **§2** (behaviour order).

**Files:**
- Modify: `infra/lib/cdn-stack.ts`, `infra/lib/edge-stack.ts`, `infra/lib/ops-stack.ts`, `infra/lib/build-app.ts`
- Modify: `docs/contracts.md` §2 (behaviour sentence), `infra/README.md`
- Test: `infra/test/cdn-stack.test.ts`, `edge-stack.test.ts`, `ops-stack.test.ts`

**Interfaces:**
- Consumes: `RasterDataStack.functionUrl` (Task 11), `config.rasterRouting`.
- Produces: `CdnStackProps.rasterDataFunctionUrl?`; the behaviour `/raster/*` on
  origin id `raster-data`, appended **after** `/rendered/*` and **before** the
  `/__origin/*` declarations, present only when `rasterRouting === "on"` and the
  function URL exists.

- [ ] **Step 1: Write the failing tests**

```ts
// cdn-stack.test.ts
it("adds no raster-data origin or behaviour when rasterRouting is off", …)      // default
it("keeps today's origin ids unchanged when it is on", …)                       // incl. 'rasterizer'
it("declares the /raster/* behaviour after /rendered/*", …)
  // CacheBehaviors order: *.json, /vector/*, /basemaps/tiles/*, /rendered/*, /raster/*, /__origin/...
it("uses CachingOptimized and forwards no query string to raster-data", …)
it("signs the raster-data origin with OAC and a 30s read timeout", …)           // Lambda timeout 29
it("attaches the viewer-request function but not the viewer-response function", …)
it("serves /raster/**/tilejson.json from the site bucket via the *.json behaviour", …)

// edge-stack.test.ts
it("adds a /raster-scoped rate rule at priority 3, tighter than the global one", …)
  // RateBasedStatement limit 300, evaluationWindowSec 300, aggregateKeyType IP,
  // scopeDownStatement byteMatchStatement on UriPath STARTS_WITH '/raster/',
  // the same rateLimitAction switch as RateLimitPerIp, metricName RasterRateLimitPerIp
it("leaves the three existing rules and their priorities unchanged", …)

// ops-stack.test.ts
it("alarms when raster-data exceeds 10000 invocations in an hour", …)           // REVIEW FOCUS 5
it("alarms on raster-data throttling, with the SNS action", …)
it("alarms on raster-data p99 duration over 20s", …)                            // the 25s check
```

The `/raster` rate limit is **half** the rasterizer's 600: a COG or Zarr tile
costs more than a vector render, and `docs/plan.md`'s WAF spike ("a 20-layer
QGIS project stays under the per-IP limit") is satisfied with room to spare at
300 per 5 minutes per IP. State that arithmetic in a comment.

- [ ] **Step 2: Run them to verify they fail**

Run: `cd infra && pnpm test`
Expected: FAIL.

- [ ] **Step 3: Implement the three stack changes**

Build the origin with
`origins.FunctionUrlOrigin.withOriginAccessControl(rasterDataFunctionUrl, { readTimeout: Duration.seconds(30), keepaliveTimeout: Duration.seconds(60) })`;
give it `commonBehaviorOptions`, not `siteBehaviorOptions`. In `EdgeStack`,
insert the new rule at priority 3 and shift nothing. In `OpsStack`, take the
function name from `RASTER_DATA_FUNCTION_NAME` rather than a stack reference, so
no new cross-stack dependency appears — the pattern `ops-stack.ts` already uses
for `RASTERIZER_FUNCTION_NAME`.

- [ ] **Step 4: Record the cost arithmetic in `infra/README.md`**

The combined-ceiling paragraph from Global Constraints, with the three memory
options' numbers and the sentence that the rasterizer's and raster-data's
breakers together exceed the $300 design ceiling until the controller rules on
it (Task 14 step 4).

- [ ] **Step 5: Run the suite and both synths**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
and again with `-c rasterDataImageTag=abc123 -c rasterRouting=on`.
Expected: PASS both; the second shows the `/raster/*` behaviour.

- [ ] **Step 6: Commit**

```bash
git add infra docs/contracts.md
git commit -m "feat(infra): /raster behaviour, its WAF rate rule and its spend alarms"
```

---

### Task 13: Deploy pipeline — build and publish the artifact, then deploy the stacks in order

Workflow only; no deployment happens in this task (`deploy.yml` runs on pushes
to `main`, which this branch is not).

**Files:**
- Modify: `.github/workflows/deploy.yml`
- Modify: `infra/lib/oidc-stack.ts` (ECR push on the one new repository, or
  `s3:PutObject` on the one artifact prefix, per Task 1 R2's ruling)
- Create: `scripts/tests/test-deploy-raster-data-step.sh`
- Modify: `.github/workflows/ci.yml`
- Test: `infra/test/oidc-stack.test.ts`

**Interfaces:**
- Produces: a `Build and publish the raster-data artifact` step; a
  `Deploy RasterDataStack` step **before** `Deploy CdnStack`; the existing
  `Deploy CdnStack` step gains `-c rasterDataImageTag` and `-c rasterRouting`.

- [ ] **Step 1: Write the failing tests**

`scripts/tests/test-deploy-raster-data-step.sh`, in the style of
`scripts/tests/test-deploy-rasterizer-step.sh`: the steps exist, run in the
required order (publish strictly before `Deploy RasterDataStack`, which is
strictly before `Deploy CdnStack`), pass the tag as a context flag, never
interpolate a GitHub expression into a `run:` body, and never deploy `latest`.
In `infra/test/oidc-stack.test.ts`:
`it("grants publish rights on the raster-data artifact only", …)`.

- [ ] **Step 2: Run them to verify they fail**

Run: `bash scripts/tests/test-deploy-raster-data-step.sh; cd infra && pnpm test -- oidc`
Expected: FAIL.

- [ ] **Step 3: Implement the workflow steps and the IAM grant**

Follow Phase 2's `fix(deploy)` lessons already in the file: the ECR/artifact
existence check must **fail closed** on an error, and a repository is
pre-created only when it does not exist.

- [ ] **Step 4: Verify**

Run: `actionlint .github/workflows/*.yml`, `shellcheck scripts/tests/*.sh`,
`bash scripts/tests/test-deploy-raster-data-step.sh`, `cd infra && pnpm test`.
Expected: all clean.

- [ ] **Step 5: Commit**

```bash
git add .github/workflows infra scripts/tests
git commit -m "ci(deploy): publish the raster-data artifact, then deploy its stack before the CDN"
```

---

### Task 14: ROLLOUT — deploy raster-data dark, then wire and enable the route (CONTROLLER-ONLY)

The first task that changes anything live. Four gates, each with its own
verification; stop at any failure and report.

**Files:**
- Create: `.superpowers/sdd/2026-12-06-phase-3-raster/rollout-raster.md` (the evidence log, the only file committed)

**Interfaces:**
- Consumes: Tasks 9, 11, 12, 13, and a sync run that has published
  `manifest/raster.json` (Task 15 may land first; if it has not, Gate B uses a
  hand-published manifest written by the controller and then re-verified after
  Task 15).
- Produces: a live `/raster/*` route, and the recorded evidence that it is
  reachable only through CloudFront.

- [ ] **Step 1: Gate A — artifact published, no function**

Deploy `RasterDataStack` with no image tag; confirm the repository (or the
artifact prefix) exists and no Lambda named `portolan-raster-data` does.

- [ ] **Step 2: Gate B — artifact deployed, function dark**

Deploy with the tag, then verify and record the literal output of each:
(a) `aws lambda get-function-configuration --function-name portolan-raster-data`
shows the expected memory, timeout, architecture and environment, and **no**
credential variable;
(b) `aws lambda get-policy` shows only the two CloudFront invoke grants;
(c) `aws iam get-role-policy`/`list-attached-role-policies` shows basic logging
plus `s3:GetObject` on exactly `manifest/raster.json`;
(d) the function URL called **directly** with `curl` returns **403**;
(e) a direct `aws lambda invoke` with a synthetic Function-URL event renders a
real COG tile and a real Zarr tile;
(f) the same invoke with `rawQueryString` set to
`url=/etc/passwd&expression=b1*2&rescale=0,1` returns byte-identical bytes to
(e) and the logs show no attempt to open that path — **Review Focus 1**;
(g) `GET /api` on the deployed function lists no parameter outside the allowed
set (the Task 6 assertion, re-run against the real artifact).

- [ ] **Step 3: Gate C — wire and enable**

Deploy `CdnStack` with `-c rasterRouting=on`, wait for the distribution, then
record:
(a) `curl -sD- https://tiles.portolan-sdi.org/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png`
→ 200, `image/png`, the §17 headers, over 1,000 bytes;
(b) the same URL again → `x-cache: Hit from cloudfront`;
(c) one Zarr tile from each of the three stores → 200, each under 25 s;
(d) `…/4/8/5.jpg` → 404 with `cache-control: public, max-age=300`;
(e) `…/4/8/5.png?url=/etc/passwd&expression=b1*2` → the same bytes as (a);
(f) `/raster/does-not-exist/x/classes/4/8/5.png` → 404;
(g) a tile below the FTW features store's min zoom → 204;
(h) `/raster/wb-fwi/fwi-rp10/fwi/statistics` and `…/crop/0,0,1,1.png` → 404;
(i) WAF's `RasterRateLimitPerIp` metric is present in CloudWatch;
(j) raster-data's log group shows no `ERROR` lines from the above;
(k) the measured p50/p95 of 20 repeats of (a) and of one Zarr tile.

- [ ] **Step 4: Gate D — the combined cost ceiling (CONTROLLER RULING)**

Record the live numbers (invocations, average duration, memory) and present the
controller with the choice named in Global Constraints: lower the rasterizer's
reserved concurrency when the quota lands, or accept and document a combined
ceiling above $300. Write the ruling into `infra/README.md` and
`docs/runbook/operations.md` in the same commit.

- [ ] **Step 5: Write the evidence log and commit**

```bash
git add .superpowers/sdd/2026-12-06-phase-3-raster/rollout-raster.md infra/README.md docs/runbook/operations.md
git commit -m "docs(rollout): /raster deployed dark, then wired and verified live"
```

---

### Task 15: Sync — write, publish and advertise the raster documents

Wires Tasks 3 and 4 into the real build. Contract sections: **§8** (the new
documents and their caps), **§9** (amended in Task 2), **§18**
(`manifest/raster.json`), **§6**.

**Files:**
- Modify: `sync/src/portolan_tiles_sync/documents.py` (`write_documents`, `ENDPOINTS`, `build_index`, `_catalog_tileset_entry` and a new `_catalog_raster_entry`)
- Modify: `sync/src/portolan_tiles_sync/publish.py` (`headers_for_key`, `compute_invalidation_paths`)
- Modify: `sync/src/portolan_tiles_sync/pages.py` and `static/site.js` (the catalog page's raster section and copy-paste URLs)
- Modify: `sync/src/portolan_tiles_sync/cli.py` (`--skip-raster`)
- Create: `schema/manifest-raster.schema.json`
- Test: `sync/tests/test_documents_raster.py`, `test_publish.py`, `test_pages.py`, `test_site_js.py`, `test_partial_builds.py`, `test_output_tree_suffixes.py`, `test_cli.py`

**Interfaces:**
- Consumes: `rasters.records`, `presets.presets_for`.
- Produces:
  - `manifest/raster.json` (§18), written whole, all-or-nothing, like
    `gateway.json`
  - `raster/{raster ID}/{preset}/tilejson.json` per published preset, with
    `tiles`, `bounds`, `center`, `minzoom`, `maxzoom`, `tileSize: 256`,
    `attribution` and `scheme: "xyz"`, and **no `lambda-url` hostname anywhere**
  - `documents.ENDPOINTS` gains `raster_tiles`
    (`…/raster/{raster_id}/{preset}/{z}/{x}/{y}.png`) and `raster_tilejson`
  - each `catalogs/{catalog}/index.json` gains a `rasters` array (bounded,
    inside the existing byte budget) with `id`, `title`, `kind`, `presets`,
    `tilejson_url`, `tiles_url`, and a `rasters_unrenderable` array carrying the
    missing-field reason
  - `publish.headers_for_key` returns the ordinary `.json` row for a `raster/`
    key; `compute_invalidation_paths` collapses changed `raster/*` keys to
    `/raster/*`

- [ ] **Step 1: Write the failing tests**

```python
def test_write_documents_writes_manifest_raster_json_and_the_tilejsons()
def test_manifest_raster_json_validates_against_its_schema()
def test_a_raster_with_no_preset_gets_no_tilejson_and_is_listed_as_unrenderable()
def test_tilejson_contains_no_lambda_url_hostname()                 # phase check
def test_tilejson_tile_template_matches_contracts_section_2()
def test_one_bad_raster_record_does_not_stop_the_raster_step()      # contracts §8
def test_a_document_over_8MiB_is_skipped_with_a_warning_not_raised()
def test_catalog_index_carries_rasters_and_rasters_unrenderable()
def test_index_json_endpoints_name_the_two_new_templates()
def test_headers_for_key_raster_json()
def test_invalidation_collapses_raster_keys_to_one_path()
def test_adding_2000_new_raster_keys_does_not_exceed_MAX_INVALIDATION_PATHS()
def test_raster_keys_are_ordinary_deletion_candidates()             # not NEVER_DELETE
def test_skip_raster_leaves_the_previous_documents_alone_and_sets_partial()
def test_catalog_page_shows_a_raster_tile_url_and_the_preset_list()
def test_server_and_browser_rendered_snippets_are_byte_identical()  # the existing rule
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest -k raster -v`
Expected: FAIL.

- [ ] **Step 3: Implement the wiring**

Write every raster document through the existing bounded per-item writer
(`guard.item_guard` + `siteio.write_json`), inside `write_documents`, after the
catalog indexes — so `skipped`/`warnings`/`finish_counts` cover them with no new
policy. `--skip-raster` sets `partial` and carries the previous documents
forward exactly as `--skip-compat` does.

- [ ] **Step 4: Run every sync suite and a real one-catalog build**

Run: `cd sync && uv run pytest && uv run ruff check .`
Then, against the live registry (read-only):
`uv run --project sync portolan-tiles-sync build --out /tmp/p3 --catalog wb-fwi --skip-basemaps --overwrite`
and confirm `/tmp/p3/raster/wb-fwi/fwi-rp10/fwi/tilejson.json` and
`/tmp/p3/manifest/raster.json` exist, parse, and contain no `lambda-url`
substring. Record `manifest/raster.json`'s size against the 2 MB budget.

- [ ] **Step 5: Commit**

```bash
git add sync schema docs/contracts.md
git commit -m "feat(sync): publish the raster manifest, raster TileJSON and the catalog raster sections"
```

---

### Task 16: Sync — raster layers in the WMTS and OGC documents (3c)

Phase 2's self-review promised this is "an added branch rather than a rewrite":
`wmts.layer_records` and `ogcapi.is_eligible` both already branch on `kind`.
Contract sections: **§15**, **§16**.

**Files:**
- Modify: `sync/src/portolan_tiles_sync/wmts.py`, `ogcapi.py`
- Modify: `docs/contracts.md` §15, §16
- Test: `sync/tests/test_wmts.py`, `test_ogcapi.py`, and new golden fixtures under `sync/tests/fixtures/wmts/` and `fixtures/ogcapi/`

**Interfaces:**
- Consumes: `full.json`'s `rasters`, `documents.raster_tile_url`,
  `wmts.layer_limits`, `wmts.matrix_set`.
- Produces:
  - `wmts.raster_layer_records(full, catalog)` — one `<Layer>` per raster record
    with at least one preset, `ows:Identifier` the raster ID verbatim (slashes
    kept), **one `<Style>` per preset** (`docs/plan.md` component 6: "raster
    coverages appear with their presets as styles"), each `ResourceURL`
    `template` the absolute
    `{PUBLIC_BASE}/raster/{raster ID}/{preset}/{TileMatrix}/{TileCol}/{TileRow}.png`,
    `format` `image/png`, and `<TileMatrixSetLimits>` from the record's bounds
    and `minzoom`/`maxzoom` (so a Zarr store with no pyramid advertises only the
    zooms it can serve — the WMTS half of the 204 rule)
  - `ogcapi` gains raster collections: `dataType: "map"`, one templated `item`
    link per preset with `type: image/png`, the same `%2F` encoding rule as
    tilesets, and the same reserved-segment exclusions
  - both: a raster record is excluded, with a reason, when it has no preset, a
    reserved path segment (`tiles`, `tileMatrixSets`, `tilejson`, `info`), a
    collision (Task 3's `collisions`), or `status` `unavailable`/`retired`

- [ ] **Step 1: Write the failing tests**

```python
def test_a_raster_with_two_presets_becomes_one_layer_with_two_styles()
def test_raster_resource_url_is_absolute_and_column_before_row()
def test_raster_layer_limits_come_from_the_record_not_an_archive_header()
def test_a_zarr_store_with_no_pyramid_advertises_only_z14_and_deeper()
def test_a_raster_with_no_preset_is_excluded_with_a_reason()
def test_a_raster_whose_id_has_a_reserved_segment_is_excluded()        # REVIEW FOCUS 3
def test_a_colliding_raster_id_is_excluded_from_both_document_families()
def test_rasters_count_towards_MAX_WMTS_LAYERS_PER_DOCUMENT()
def test_a_catalog_of_only_rasters_still_gets_a_document()
def test_ogc_raster_collection_has_dataType_map_and_one_png_item_link_per_preset()
def test_ogc_raster_collection_has_no_mvt_item_link()
def test_capabilities_xml_escapes_every_raster_publisher_string()
def test_documents_for_is_deterministic_with_rasters()
def test_golden_documents_match_the_fixtures()
def test_no_document_contains_a_lambda_url_hostname()                  # phase check
def test_an_unparseable_raster_record_skips_only_its_layer()           # contracts §8
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_wmts.py tests/test_ogcapi.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement the two branches**

Reuse `wmts.layer_limits`' maths rather than restating it; the only new input is
that a raster record's bounds and zooms come from its own probe instead of a
PMTiles header. Do not add a third matrix set: WMTS stays
`GoogleMapsCompatible` + `WebMercatorQuad`, OGC stays `WebMercatorQuad`, and the
Italy store's native `Native_CRS_3857` matrix set is **not** advertised
(deviation D4 below) — we reproject into WebMercatorQuad like everything else.

- [ ] **Step 4: Run the suite and a real build**

Run: `cd sync && uv run pytest && uv run ruff check .`
then rebuild `wb-fwi` and `agea-it-aerial-ortho` as in Task 15 step 4 and
confirm the WMTS document parses and contains the expected `<Layer>`/`<Style>`
counts.

- [ ] **Step 5: Commit**

```bash
git add sync docs/contracts.md
git commit -m "feat(sync): raster layers in the WMTS and OGC documents"
```

---

### Task 17: Sync — item-level COG mosaics for the four large grid catalogs, opt-in through overrides (3c)

The four catalogs, **named and measured** (row counts of each collection's
`items.parquet`, read 2026-12-06):

| Catalog / collection | Items | Shape |
|---|---|---|
| `nthh-data-publications` (NAIP), `naip.parquet` | **245,554** | US NAIP quads; the collection's own COG asset is a national `overviews/national-latest.tif` |
| `copernicus-dem/glo-30-2024-1` | **26,475** | 1°×1° DEM tiles, item assets `dem`, `hem`, `edm`, `flm`, `wbm` — five mosaics, not one |
| `glc-fcs30d/glc_fcs30d` | **24,986** | 5°×5° global land-cover tiles, item asset `data` |
| `gwl-fcs30d/gwl-fcs30d` | **22,011** | the wetland companion of the same grid |

Near misses, named so nobody re-derives them: `oam-portolan/oam-cc-by-4-0`
(19,336 items, but OpenAerialMap scenes, not a grid — overlapping footprints
need a priority rule we do not have), and `epoch-jrc-tmf` (3,096 items × 6
collections). Contract sections: **§6**, **§8**, **§17**, **§18**.

**Files:**
- Create: `sync/src/portolan_tiles_sync/mosaics.py`
- Modify: `sync/src/portolan_tiles_sync/rasters.py` (`kind: "cog-mosaic"`), `documents.py`, `sources.py`
- Modify: `schema/sources-overrides.schema.json` (`rasters.{id}.mosaic`)
- Modify: `engines/raster-data/src/portolan_raster_data/app.py` (the mosaic branch)
- Test: `sync/tests/test_mosaics.py`, `engines/raster-data/tests/test_app_mosaic.py`

**Interfaces:**
- Consumes: the collection's `items.parquet` (`geoparquet-items` / `items` /
  `quads` asset), read with `duckdb` — **already a `sync/` dependency**, so no
  new one; `sources.overrides`.
- Produces:
  - `MAX_MOSAIC_ITEMS = 50000`, `MOSAIC_MIN_ZOOM` (from the items' resolution),
    `MOSAIC_QUADKEY_ZOOM = 8`
  - `def mosaic_for(items_url, asset_key, bbox) -> Mosaic | None` — a
    MosaicJSON-shaped document (`quadkey_zoom`, `tiles: {quadkey: [hrefs]}`)
    built by one DuckDB query that reads only the item id, bbox and the one
    asset href
  - `def documents_for(full) -> dict[str, dict]` — `raster/{raster ID}/mosaic.json`
    per opted-in mosaic
  - raster-data serves a `cog-mosaic` record by looking the tile's quadkey up in
    the mosaic document (fetched and cached like the manifest) and reading at
    most `MAX_MOSAIC_ASSETS_PER_TILE` (8) COGs, first-wins by the mosaic's own
    order

- [ ] **Step 1: Write the failing tests**

```python
def test_mosaic_is_opt_in_and_absent_by_default()                  # overrides only
def test_mosaic_for_reads_only_id_bbox_and_the_named_asset()
def test_mosaic_quadkeys_cover_every_item_bbox()
def test_copernicus_dem_yields_one_mosaic_per_item_asset_key()
def test_over_MAX_MOSAIC_ITEMS_is_refused_with_a_warning_naming_the_count()
  # NAIP's 245,554 -- REVIEW FOCUS: the document would be ~30 MB, over §8's 8 MiB cap
def test_a_mosaic_document_over_8MiB_is_skipped_with_a_warning()
def test_mosaic_minzoom_comes_from_the_items_resolution()
def test_a_tile_outside_every_quadkey_is_204_not_404()
def test_a_tile_reads_at_most_MAX_MOSAIC_ASSETS_PER_TILE_cogs()
def test_a_broken_item_href_degrades_to_the_remaining_assets()
def test_mosaic_documents_are_deterministic()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py -v`
Expected: FAIL — no module `mosaics`.

- [ ] **Step 3: Implement, and bring the NAIP decision to the controller**

Measured: at ~120 B of href plus a quadkey entry per item, a MosaicJSON is
≈3 MB for 26,475 items (fine) and ≈30 MB for NAIP's 245,554 (over §8's 8 MiB
document cap by nearly 4×). Implement the three that fit, refuse the fourth with
a warning naming the count, and **stop for the controller** on NAIP with two
options stated and no implementation: shard the mosaic by `MOSAIC_QUADKEY_ZOOM`
prefix (one document per z4 quadkey, ~16–64 documents, each well under the cap)
or leave NAIP's item level to Phase 4 and serve only its national overview COG.
Do not pick one alone.

- [ ] **Step 4: Verify**

Run: `cd sync && uv run pytest && uv run ruff check .` and
`cd engines/raster-data && uv run pytest`.
Then build one mosaic for real (read-only) and record its byte size and item
count in the commit body.

- [ ] **Step 5: Commit**

```bash
git add sync schema engines/raster-data
git commit -m "feat(sync): opt-in item-level COG mosaics for the large grid catalogs"
```

---

### Task 18: The phase check — a COG and a Zarr variable through XYZ, TileJSON and WMTS

This is `docs/plan.md`'s Phase 3 check, minus the parts only a human can do.
Contract sections: none.

**Files:**
- Create: `scripts/phase3-check.sh` (bash 3.2, curl + python3, read-only GETs)
- Modify: `.github/workflows/ci.yml` (fold into the existing `phase-check` job: `schedule`, `workflow_dispatch`, and pushes to `main` only — never on a pull request, so a fork's PR cannot drive traffic at the live service)
- Modify: `docs/runbook/operations.md`

**Interfaces:**
- Consumes: the live service.
- Produces: `scripts/phase3-check.sh [--base URL]`, exit 0 only when every
  assertion holds; each failure printed with the URL and the two values compared;
  `--self-test` runs every assertion against a local fixture tree served by
  `python3 -m http.server`, so the comparison logic is covered in CI's offline
  job.

- [ ] **Step 1: Write the `--self-test` fixture mode first**

Same discipline as `scripts/phase2-check.sh`: the assertions must be testable
without the network.

- [ ] **Step 2: Implement the live assertions**

1. Read `/raster/wb-fwi/fwi-rp10/fwi/tilejson.json`; assert `tileSize` 256,
   `scheme` `xyz`, bounds present, and **no `lambda-url` substring**.
2. Fetch the tile its `tiles[0]` template names at z4/8/5 and the plain
   `/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png`; assert **identical bytes**
   (SHA-256 of each printed).
3. Read `/wmts/wb-fwi/1.0.0/WMTSCapabilities.xml`; extract the `ResourceURL`
   template of layer `wb-fwi/fwi-rp10`, style `fwi`; substitute
   `{TileMatrix}=4, {TileCol}=8, {TileRow}=5`; assert its bytes equal (2)'s and
   that the document contains no `lambda-url` substring.
4. Read `/ogc/wb-fwi/collections/wb-fwi%2Ffwi-rp10/tiles/WebMercatorQuad`;
   assert `dataType: map`, one `image/png` `item` link per preset, and that its
   templated tile matches (2) byte-for-byte.
5. Zarr: one tile from each of the three stores, each **200 in under 25 s**
   (print the measured seconds — this is the phase check's explicit threshold);
   one tile below the FTW features store's min zoom → **204**.
6. Usefulness: each image over 1,000 bytes, with more than 8 distinct colours
   and not uniform — **Review Focus 4**.
7. Hostile inputs: `…/4/8/5.png?url=/etc/passwd&expression=b1*2` identical to
   the clean fetch; `/raster/wb-fwi/fwi-rp10/fwi/statistics` → 404;
   `/raster/https:%2F%2Fevil.test%2Fx.tif/classes/4/8/5.png` → 404 —
   **Review Focus 1**.
8. Every response: `access-control-allow-origin: *` and §17's cache-control.

- [ ] **Step 3: Extend the CI job**

Add `bash scripts/phase3-check.sh` to the existing `phase-check` job and upload
its output as a job summary. Not in `summary`'s `needs` (it does not gate pull
requests).

- [ ] **Step 4: Verify**

Run: `bash -n scripts/phase3-check.sh && shellcheck scripts/phase3-check.sh && bash scripts/phase3-check.sh --self-test`
Expected: PASS. The live run is expected to fail until Tasks 14, 15 and 16 have
all landed and a sync has published — say so in the script's header comment and
in the commit message.

- [ ] **Step 5: Commit**

```bash
git add scripts/phase3-check.sh .github/workflows/ci.yml docs/runbook/operations.md
git commit -m "test(phase3): a COG and a Zarr variable through XYZ, TileJSON, WMTS and OGC"
```

---

### Task 19: Documentation and runbook

Contract sections: none (the contract is already amended).

**Files:**
- Modify: `README.md`, `infra/README.md`, `docs/runbook/operations.md`, `engines/raster-data/README.md`, `sources/README.md`

**Interfaces:**
- Produces the operator procedures Phase 3 adds.

- [ ] **Step 1: Write the five runbook entries**

"Pull the raster-data breaker" (`rasterRouting=off`, or
`rasterDataReservedConcurrency=0` once the quota lands, with the exact commands
and what a viewer sees in each case); "Roll the raster-data artifact back";
"A raster has no preset" (how to read the catalog page's "rasters we could not
render", and how to add one in `sources/overrides.yaml`); "A Zarr tile is slow
or OOMs" (the level ladder, the min-zoom rule, how to raise
`rasterDataMemoryMb`, and the measured chunk sizes that make it matter); "The
raster manifest went stale" (the sync step that writes it, the invalidation
path, how to force a rebuild with `--catalog`).

- [ ] **Step 2: Update the READMEs**

`README.md`: the `/raster` endpoint family with one copy-paste example each for
a COG and a Zarr variable, the sentence that presets — not query strings — are
how render parameters are chosen, and the three named Zarr stores.
`infra/README.md`: the two-switch rollout shape, the memory/concurrency
arithmetic, and the combined-ceiling ruling from Task 14 Gate D.
`sources/README.md`: how to write a raster preset override, with one worked
example for the FTW features store (the one store whose presets can only come
from an override).

- [ ] **Step 3: Verify and commit**

Run: `grep -n "raster\|preset\|Zarr" README.md docs/runbook/operations.md | head -40`
Expected: the new sections present.

```bash
git add README.md infra/README.md docs/runbook/operations.md engines/raster-data/README.md sources/README.md
git commit -m "docs: Phase 3 /raster endpoints, presets, rollout switches and operator procedures"
```

---

### Task 20: USER-ASSISTED verification (does not block any task above)

Everything in `docs/plan.md`'s Phase 3 check that needs a human at a map. Run
after Tasks 14, 15, 16 and 18 are green. Nothing here blocks a merge; each
failure becomes its own follow-up task.

**Files:**
- Create: `.superpowers/sdd/2026-12-06-phase-3-raster/client-verification.md`

- [ ] **Step 1: MapLibre — a COG and a Zarr variable as XYZ**

A local page with two raster sources: `/raster/wb-fwi/fwi-rp10/fwi/{z}/{x}/{y}.png`
and the Italy store's `natural` preset. Confirm both draw and pan.

- [ ] **Step 2: QGIS 3.44 — the same two as WMTS layers**

Add `https://tiles.portolan-sdi.org/wmts/wb-fwi/1.0.0/WMTSCapabilities.xml` and
the Italy catalog's document as WMTS connections; confirm the layer and style
lists, draw over QGIS's own OpenStreetMap layer, and check alignment at z4 and
z12. Record a screenshot and whether the slash-bearing raster identifier caused
trouble.

- [ ] **Step 3: "Matching the browser's rendering of the same data"**

The check's hardest clause. Open the same four datasets in portolan-browser
(which renders from the same STAC `renders` blocks through
`src/utils/renders.js`) and compare side by side with our tiles at the same
zoom: same colours, same class breaks, same nodata handling. Record a
screenshot pair per dataset and, for each difference, whether the cause is our
preset translation (fix in Task 4) or the browser's own default (leave alone and
note it).

- [ ] **Step 4: The slowest advertised Zarr tile**

Walk each store's advertised zoom range and record the slowest tile's wall time
against the 25 s threshold. If any exceeds it, the fix is to raise that store's
`minzoom` in the override (so it is no longer advertised), not to raise the
timeout.

- [ ] **Step 5: Write the result file and commit**

```bash
git add .superpowers/sdd/2026-12-06-phase-3-raster/client-verification.md
git commit -m "docs(phase3): client verification results for /raster"
```

---

## Deviations from docs/plan.md (proposed, for the controller)

**D1 — packaging.** `docs/plan.md` component 5 says "Python zip Lambda".
Measured PyPI wheel sizes on 2026-12-06 total ≈88 MB compressed for
`titiler.core` + `titiler.xarray` and their dependency tree (rasterio 37.7 MB,
numpy 15.3, pandas 11.8, pyproj 10.1, obstore 5.4 …), which unpacks to an
estimated 280–330 MB against Lambda's **250 MB unzipped** limit. Task 1 R2
measures it exactly; if it does not fit, raster-data is a **container image** on
the Phase 2 rasterizer's pattern (ECR + Lambda Web Adapter + CI-only build),
which this plan is written to accept either way.

**D2 — no `@2x` and no JPEG on `/raster`.** `/rendered` has `@2x` because labels
need it; a raster coverage has no labels, and each variant is another cache key
and another cold render. `png` and `webp` only, as `docs/plan.md`'s own route
table already says.

**D3 — titiler's WMTS extension is not used.** `docs/plan.md`'s spikes table
asks whether "`wmtsExtension` works on the Zarr factory". Phase 2 already
generates static WMTS and OGC documents from the manifest, so Phase 3 adds a
raster branch to those generators (Task 16) instead of serving a second,
dynamic, differently-shaped capabilities document from the Lambda. The spike row
is therefore answered "not needed" rather than measured.

**D4 — no native tile matrix set for the Italy store.** That store declares its
own `Native_CRS_3857` matrix set with level 0 as the *finest* level. We
reproject into `WebMercatorQuad` like every other dataset and advertise only the
two matrix sets §15 already names; the store's own level table is used for
*level selection*, never advertised to clients.

**D5 — Icechunk is out of scope.** `goes-fdc/goes-18-fdcc`'s `icechunk` asset is
`application/vnd.zarr; version=3` but is an Icechunk repository, unreadable
without the `icechunk` package; it is the only Zarr collection in the registry
that carries a `renders` block, which makes the exclusion worth stating
explicitly. "The three registered stores" of `3b` are the three plain Zarr v3
stores named in Task 1.

**D6 — the preset ladder may need a sixth rung.** `docs/plan.md` component 5's
ladder is "override → STAC `renders` → `classification:classes` → 8-bit RGB →
single band with statistics". Measured, that ladder reaches **39 of 572** COG
collections, because 512 of them (`california-state-geoportal`) keep their class
table in a `*.classes.parquet` sidecar instead of in `classification:classes`.
Task 1 R6 measures whether that sidecar is cheaply readable; the controller
rules on whether to add it as a rung (3a then covers ~551 collections) or to
ship 3a at ~39 and treat the rest as a publisher-metadata gap (a
`portolan-registry` validator candidate, which `docs/plan.md`'s upstream table
would gain).

**D7 — the edge may need a second function.** See Task 10; this is the one
deviation that changes a Phase 2 contract (§5's "one function pair").

## Risks

| Risk | Measured today | Mitigation |
|---|---|---|
| **The edge function cannot fit `/raster`** | generated **9,314 B**, headroom **926 B**, gate **896 B** → **30 B of slack**; a minimal `/raster` branch costs an estimated 90–290 B | Task 1 R7 measures; Task 10 walks the ladder and stops for the controller at step (c); recommended fix is a second viewer-request function on the `/raster/*` behaviour, which costs no extra invocation |
| **The titiler dependency tree does not fit a zip** | ≈88 MB of wheels; ≈280–330 MB estimated unpacked vs a 250 MB limit | D1: container, on the pattern Phase 2 already proved and already has CI and IAM for |
| **Most COGs have no preset** | 533 of 572 COG collections carry no `renders`, no `classification:classes` and no `statistics`; 512 of those have a `*.classes.parquet` sidecar | D6 + Task 1 R6; either way the catalog page names the missing field, and nothing is mis-rendered |
| **A Zarr tile reads a whole shard and OOMs the Lambda** | Italy level-0 outer shard 4×16384×16384 uint8 = **1 GiB** (inner 4 MiB); FTW features inner shard chunk 4096×4096 float32 = **64 MiB per band**; FTW predictions inner 2048×2048 float32 = 16 MiB | Task 1 R4(b) measures bytes-read-per-tile; `zarrlevels.py`'s level ladder and the min-zoom 204 rule; `rasterDataMemoryMb` default set from the measurement; p99-duration alarm at 20 s |
| **A Zarr store with no pyramid is advertised too shallow** | FTW features: one level at 8.983e-5° ≈ 9.99 m over 1,566,049 × 4,007,517 px → legal from **z14** only | 204 below `minzoom` in §17, and WMTS/OGC `TileMatrixSetLimits` that advertise only servable zooms (Task 16) |
| **The combined Lambda cost ceiling exceeds the $300 design ceiling** | rasterizer ≈$310–389; raster-data ≈$124 (1,536 MB × 3) / $166 (2,048 × 3) / $162 (3,008 × 2) | Task 12 documents it; Task 14 Gate D is an explicit controller ruling; `rasterRouting=off` and the WAF rate rule (300/5 min/IP, half the rasterizer's) are the live controls while reserved concurrency is unavailable |
| **The NAIP mosaic document is too large** | 245,554 items → ≈30 MB MosaicJSON vs §8's 8 MiB cap | Task 17 implements the three that fit (26,475 / 24,986 / 22,011 items, ≈3 MB each) and stops for the controller on sharding vs deferring NAIP |
| **An ambiguous `/raster` path serves the wrong dataset** | the `{asset or variable}` segment is optional, so two manifest keys can both plausibly match | §17's exactly-two-exact-lookups rule, Task 3's build-time collision detection (both losers excluded), and Review Focus 3 tests in Tasks 5 and 16 |
| **A viewer reaches GDAL's or numexpr's open-anything behaviour** | titiler's default `BidxExprParams` exposes `expression`; `XarrayDsParams`/`XarrayIOParams` expose `variable`, `sel`, `group` | `layer_dependency=BidxParams` + our own fixed dependencies, asserted against the deployed `/api` in Tasks 6 and 14 Gate B(g); the dataset URL only ever comes from `manifest/raster.json` |
| **The sync run gets slower or the breaker misfires** | Phase 2's run already probes ~7,264 tilesets; Phase 3 adds ~600 datasets at two range reads (COG) or one small GET (Zarr) each | Task 3 step 5's ≤5-minute budget, measured and recorded; rasters are explicitly outside §7's tileset-counting breaker |
| **PR #22 is still open and Phase 3 diverges** | five shared files | the Setup section's rebase rule, at task boundaries only |

## Budgets, in one place

| Budget | Limit | Measured / expected |
|---|---|---|
| Generated edge code at 6 regions | 10,240 B, with ≥896 B headroom | 9,314 B today; Phase 3 must not breach either number |
| raster-data artifact | zip ≤50 MB / ≤250 MB unpacked, or container ≤1 GB | Task 1 R2; ≈88 MB wheels today |
| `manifest/raster.json` | ≤2 MB uncompressed | ~600 records expected |
| Any generated document | `MAX_DOCUMENT_BYTES` 8 MiB (§8) | mosaics ≈3 MB each; NAIP's ≈30 MB is refused |
| Zarr metadata read per store | `MAX_ZARR_METADATA_BYTES` 2 MiB | 97,679 B (Italy), 133,913 B (FTW predictions), 9,500 B (FTW features) |
| Tile response | `MAX_IMAGE_BYTES` 4 MiB, and the Lambda function URL's 6 MB buffered response cap | a 256-px PNG is kilobytes |
| Tile latency | COG ≤1.5 s p95, Zarr ≤4 s p95 (spikes table), **any advertised tile <25 s** (phase check) | Task 1 R3/R5 |
| Invalidation | `MAX_INVALIDATION_PATHS` 15, `INVALIDATION_MONTHLY_CAP` 800 | `raster/*` collapses to one path |
| WAF | 300 requests / 5 min / IP on `/raster` | half the rasterizer's 600; a 20-layer QGIS project stays well under |
| Monthly compute ceiling | $300 design ceiling | raster-data $124–166; combined with the rasterizer it exceeds $300 → Task 14 Gate D |

## Self-review notes (for the executor's benefit)

- **Spec coverage.** `docs/plan.md` component 5 → Tasks 1, 5–9, 11–14, 17.
  Component 6 → Tasks 2, 16. Component 8 → Task 12. Phase 3's `3a` → Tasks 3–7,
  15; `3b` → Tasks 3, 4, 8; `3c` → Tasks 16, 17. The spikes table's `TiTiler`
  row → Task 1 R3/R5 (its `wmtsExtension` clause → deviation D3); its
  `WAF rules in count mode` row → Task 12's rate-rule arithmetic.
- **What Phase 1 and 2 already built that this reuses, verified by reading the
  code:** `crawl.raster_asset_candidates` / `zarr_asset_candidates` and
  `models.Collection.raster_assets` / `zarr_assets` already exist and are
  documented as "recorded for later phases"; `wmts.layer_records` and
  `ogcapi.is_eligible` already branch on `kind`; `ops-stack.ts` already imports
  a function name constant rather than a stack reference;
  `infra/lib/rasterizer-stack.ts` is the two-switch dark-by-default template;
  `duckdb` is already a `sync/` dependency, so Task 17 adds none.
- **Known gaps, by design:** Icechunk (D5); the Italy store's native matrix set
  (D4); `/raster` HTML and `?f=` negotiation (Phase 2's D3 applies unchanged);
  item-level mosaics for OpenAerialMap's overlapping scenes; NAIP's item level
  pending the Task 17 ruling; `statistics`/`crop`/`part` endpoints, which are
  refused by design (`docs/plan.md` component 5).
- **Proportion.** 20 tasks for one new Lambda, one new CloudFront behaviour, one
  new manifest, two new sync modules and two generator branches. The two largest
  are Task 6 (the app and its security surface) and Task 3 (discovery and
  probing); the two riskiest are Task 1 (three rulings depend on it) and Task 10
  (30 bytes).
