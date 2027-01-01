# Runbook: Operations

Day-to-day operation of `tiles.portolan-sdi.org` once phase 0 and phase 1
are deployed. See `docs/runbook/phase-0-account.md` for the one-time account
setup, `infra/README.md` for stacks and deploy order, and
`docs/contracts.md` for the manifest and gateway behaviour referenced below.

## Add or deny a source

- **Add an admin source** not in the registry: add
  `sources/extra/{stem}.yaml` (catalog ID becomes `x-{stem}`). **Deny** a
  catalog, collection, tileset or host: add an entry with a reason to
  `sources/deny.yaml`. Both are git-backed and schema-checked.
- Open a pull request touching `sources/**`. `.github/workflows/validate-sources.yml`
  runs `validate-sources --probe` and posts the report to the job summary
  (reachability, range support, CORS — no AWS access, no secrets). `.github/CODEOWNERS`
  requires `@cholmes` to review and merge.
- Merging to `main` triggers `.github/workflows/sync.yml` (it watches
  `sources/**` and `sync/**`), which rebuilds the manifest and publishes.

## Force a sync

Outside the nightly `23 5 * * *` cron and the `registry-export-updated`
dispatch:

```sh
gh workflow run sync.yml --ref main
```

To also override the circuit breaker (see below) on that run:

```sh
gh workflow run sync.yml --ref main -f force=true
```

Other `workflow_dispatch` inputs: `force_delete=true` passes `--force` to
`publish`, overriding its own refusal to delete more than 10% of objects in
one run (use only after confirming a large deletion is actually intended —
for example after denying a large number of sources at once); `first_run=true`
is required to proceed when the site bucket has no previous
`manifest/full.json` at all (a genuine first-ever sync) — see "A transient
error vs. a genuine first run" below.

Runs are serialized (`concurrency: { group: sync }`): a forced run queues
behind anything already in flight rather than racing or cancelling it.

## Verifying static-document CORS (issue #13)

Every static document (a `.json` document, an HTML page, …) must carry
`Access-Control-Allow-Origin: *` on every response, even when the request
has no `Origin` header (`docs/contracts.md` §5, "Viewer response: CORS on
static documents"). Verify with a plain, no-`Origin` request:

```sh
curl -sS -D- -o /dev/null https://tiles.portolan-sdi.org/lookup.json
```

The response headers must include `access-control-allow-origin: *` and
`access-control-expose-headers: ETag, Content-Length, Content-Type,
X-Portolan-Build`. If either is missing, check that the `*.json` and
default distribution behaviours still have the `viewer-response` function
association (`infra/lib/cdn-stack.ts`'s `ViewerResponseFunction`) in
addition to `viewer-request` — a regression there is exactly what caused
issue #13.

## Phase 2 end-to-end check (`scripts/phase2-check.sh`)

Proves one tile is byte-identical through all three URL forms -- plain XYZ,
the WMTS `ResourceURL` template, and the OGC API - Tiles `item` link
templates (`docs/contracts.md` §2/§15/§16) -- plus a labelled-render sanity
check and the foreign-style-URL (SSRF) guard. It does not assume the route
grammar: it reads the WMTS capabilities document and the OGC tileset
document live, extracts their templates, substitutes one tile's
`{z}`/`{x}`/`{y}`, and fetches all three, so a published document whose own
template has drifted away from the route that actually serves the tile is
caught, not just "is the route up".

```sh
bash scripts/phase2-check.sh                       # gaul-geoparquet/l1 against the live site
bash scripts/phase2-check.sh --catalog trimet/roads # a different tileset ID
bash scripts/phase2-check.sh --self-test            # fixtures only, no network
```

Runs in CI as the `phase-check` job (`.github/workflows/ci.yml`): daily
(`47 6 * * *`), on `workflow_dispatch`, and on push to `main` -- **never**
on a pull request, so a fork's PR can never drive traffic at the live
service. It is not in the `summary` job's `needs:`, so it does not gate
pull requests either way. `--self-test` (fixtures under
`scripts/tests/fixtures/phase2-check/`, served locally by `python3 -m
http.server`, no network) runs instead in the `lint-workflows` job on every
trigger, including pull requests, as the offline coverage of the
comparison logic itself.

**Live since 2026-12-06.** Task 12 (rollout) deployed to production at
2026-12-06T22:10Z, immediately after Phase 2 merged (#22); the `/rendered`
route and the `/wmts`/`/ogc` documents have been live ever since, and this
job has run green against them on every `main` push and daily cron since
that deploy. There is no `continue-on-error` on this job -- and no other
grace mechanism anywhere in the script -- on purpose: a real
template-drift regression must turn this job red, with each failing URL
printed (a true drift shows mismatched SHA-256 hashes on a 200 response;
the pre-rollout 404/000 status this paragraph used to describe no longer
applies).

**Validity floor (review round 1, C1).** Every tile body compared by
SHA-256 is checked first for a minimum size and a cheap PNG-signature /
MVT-protobuf-plausibility sniff, so a 0-byte HTTP 200 (CDN/cache
corruption, a stripped Lambda response, …) cannot make `sha256("") ==
sha256("")` pass every cross-route comparison trivially -- confirmed by
reproducing the review's own repro (truncating all three compared tile
bodies to 0 bytes against a local stand-in server) and watching it now
fail loudly instead of reporting all-green.

**What the "labelled render" check can and cannot prove (review round 1,
I1).** It is NOT a label detector. It asserts: (a) more than 16 distinct
colours and not a single uniform colour (proves the tile isn't blank --
any real basemap tile clears this from anti-aliased polygon/line edges
alone, labelled or not); and (b) at least one pixel close to one of
`basemaps/styles/protomaps-light.json`'s own declared symbol-layer
`text-color` values (fetched live, never hardcoded) -- proves the tile
contains pixels coloured the way this style's labels are configured to
draw glyph fills. It deliberately checks `text-color` only, never
`text-halo-color`: in the real style, halo colours are reused verbatim as
adjacent fill colours (`earth`'s fill and `places_country`'s halo are
both `#e2dfda`; `water`'s fill and `water_label_ocean`'s halo are both
`#80deea`), so matching on halo colour would "find labels" on ordinary
land/water background with no label anywhere. It does NOT prove the
matched pixels are glyph shapes rather than a coincidental near-match
elsewhere, and it does NOT prove a genuinely sparse tile (open ocean, few
place names) that legitimately shows few or no labels is a regression
rather than real data. The `>0 matching pixels` threshold has not yet
been recalibrated against a real chiitiler render now that the rollout
is live -- so treat a failure here as a strong signal worth a human
look, not an automatic proof the label pipeline is broken, until someone
does that recalibration pass.

**Self-test regression coverage (review round 1, I2).** `--self-test`
also runs `http_get()`/`header_value()` directly against the fixture
server's real "header absent" response and a real "connection refused"
port -- the two `set -o pipefail` bugs fixed in review round 1 (a `grep`
pipeline whose whole exit status became 1 when a header was simply
absent; a double-printed `"000000"` status) were found only by a manual
non-self-test run during review, with no automated coverage before this.
Reverting either fix now fails `--self-test`.

## Phase 3 end-to-end check (`scripts/phase3-check.sh`)

Proves a COG (`global-data/ftw-raster-2024`, preset `natural`) and a Zarr
variable (one tile from each of the three live Zarr stores -- Italy, FTW
predictions, FTW features) draw correctly through `/raster`'s own TileJSON, the WMTS
`ResourceURL` template and the OGC API - Tiles `item` link template
(`docs/contracts.md` §2/§15/§16/§17/§18), same "read the published
document, extract its template, substitute, fetch, compare bytes"
discipline `phase2-check.sh` already established -- a template that has
drifted away from the route that actually serves the tile is caught, not
just "is the route up". Also checks: no `tilejson.json`/WMTS document
ever leaks a `*.lambda-url.*.on.aws` hostname; every advertised Zarr tile
answers inside `TILE_TIMEOUT_S` (25s, §17's hard ceiling) with the
measured seconds printed; a tile below the FTW features store's min zoom
answers 204; every successfully-fetched tile image is non-blank (over
1,000 bytes, more than 8 distinct colours); the hostile-input cases
Review Focus 1 named (`?url=`/`&expression=` query-string injection
ignored, `/statistics` 404, an attacker-controlled foreign raster ID
404); and every raster-data response carries
`access-control-allow-origin: *` plus §17's own `Cache-Control` for its
status code.

```sh
bash scripts/phase3-check.sh              # against the live site
bash scripts/phase3-check.sh --self-test  # fixtures only, no network
```

Runs in the same `phase-check` job as `phase2-check.sh`
(`.github/workflows/ci.yml`), as its own separate step so either phase's
log/exit code is independently readable in the job summary -- same
triggers (daily `47 6 * * *`, `workflow_dispatch`, push to `main`;
**never** a pull request), same exclusion from the `summary` job's
`needs:`. `--self-test` (fixtures under
`scripts/tests/fixtures/phase3-check/`, served locally by `python3 -m
http.server`, no network) runs instead in `lint-workflows` on every
trigger, including pull requests.

**WAF request budget.** `/raster/*` is rate-limited by `EdgeStack`'s
`RasterRateLimitPerIp` WAF rule (300 requests/5 min per source IP --
"Where costs show up" below). `phase3-check.sh` makes at most 16 HTTP
requests per run (its own header comment itemizes them), under 6% of
that budget -- comfortably clear of a CI runner's single IP tripping the
rule on its own. A 429 is reported as its own distinct failure naming the
rule, never silently conflated with an ordinary 404/502.

**Passing live.** Both prerequisites this check used to wait on have
landed: the raster-data rollout ran on 2026-12-08 (`infra/README.md`, "The
raster-data rollout") and the FTW preset overrides merged the same day
(#26), so a live run is green -- 57 checks, 0 failures as of 2026-12-14.
Same rule as `phase2-check.sh`: no `continue-on-error` and no code-level
grace period anywhere in the script, on purpose -- a failure here is now a
real regression, not a pre-rollout 404, and the failing URLs printed are
where to start.

**Raster IDs are measured, not assumed.** The COG route
(`global-data/ftw-raster-2024`/`natural`) is a record the live registry
serves (#32/#33 moved it there from the brief's own
`wb-fwi/fwi-rp10`/`fwi`); the three Zarr raster IDs
(`agea-it-aerial-ortho/orthophoto-mosaic`/`natural`,
`global-data/predictions-zarr`/`fields`,
`global-data/s2-planting-harvest-composites-zarr`/`planting-nir`) are
not named anywhere in the task brief and were reconstructed from the
project's own records (`.superpowers/sdd/2026-12-06-phase-3-raster/
task-1-brief.md`'s measured catalog/collection table, plus the
FTW-overrides branch's preset ids) -- `phase3-check.sh`'s own header
comment cites exactly where each one came from. All four, plus the mosaic
record, served real tiles through the live routes on 2026-12-14, which is
the available proof that each id resolves: `manifest/raster.json` itself
is private (docs/contracts.md §18 -- the edge never routes `/manifest/*`),
so a served tile, not a manifest read, is what confirms a raster ID. If a
future sync ever renames one, that is how the rename shows up: as a 404
naming the exact URL.

## OGC compliance (`ets-ogcapi-tiles10`) nightly run

`.github/workflows/ogc-ets.yml` runs the OGC conformance test suite
(`org.opengis.cite:ets-ogcapi-tiles10:1.2`, the "aio" -- all-in-one --
JAR from Maven Central) against three fixed collections' `/ogc/{catalog}/`
landing pages on the live site, chosen 2026-12-05 to cover each
structural shape Phase 2 must survive (`docs/contracts.md` section 16):

| Collection | Why this one |
|---|---|
| `gaul-geoparquet/l1` | flat two-segment ID, z0-10, worldwide, two published styles |
| `fieldmaps-international/cc0/humanitarian/adm0-polygons` | four-segment ID -- the `%2F` encoding/decoding path |
| `hydroatlas-mirror/hydroatlas/basinatlas-pour-points/hybas_pour_lev01_v1` | a multi-archive collection (archive stem in the ID); z0-7, the narrowest zoom range of the three |

Each collection's test-run property file lives at
`scripts/ogc-ets/*.xml` (exactly three, in the XML `java.util.Properties`
format `ets-ogcapi-tiles10` itself documents in
`src/site/asciidoc/how-to-run-the-tests.adoc`). `scripts/ogc-ets.sh`
downloads the pinned JAR, verifies its SHA-256
(`037d7ad1056e46426250100fda25ee01b225f2f569bea749fb8ffbe9cd9c5251`,
computed directly from the downloaded JAR and cross-checked against Maven
Central's own published `.sha1` for the same artifact) before running it
at all, runs `java -jar ... -o <outdir> <props>` once per collection, and
fails if any run either exits nonzero or reports a `FAIL` in its
`testng-results.xml` -- or produces no `testng-results.xml` at all.

```sh
bash scripts/ogc-ets.sh --out ogc-ets-results
```

Runs nightly (`17 7 * * *`) and on `workflow_dispatch` only -- never on a
pull request, same reasoning as the `phase-check` job in `ci.yml`: this
drives real traffic at the live service, which a fork's PR must never be
able to trigger. There is no `continue-on-error` anywhere in this
workflow or in `scripts/ogc-ets.sh`: an ETS regression against the live
site is a red nightly. The TEAM Engine report (`testng-results.xml`,
each run's stdout log, and anything else the ETS itself writes) is
uploaded as the `ogc-ets-results` artifact on every run, pass or fail.

**If the nightly run goes red:** start with the `ogc-ets-results`
artifact on the failed run (Actions -> the failed `ogc-ets.yml` run ->
Artifacts) -- `testng-results.xml` names exactly which assertion failed
for which collection. `scripts/ogc-ets.sh` cannot be reproduced on this
project's own dev machine: it needs a JRE to run the downloaded
`ets-ogcapi-tiles10` JAR, and this machine has neither Java nor Docker
installed (verified 2026-12-05, see `docs/superpowers/plans/2026-12-05-phase-2-compat-layer.md`).
Reproduce in CI instead, the same `gh` pattern "Force a sync" above uses:

```sh
gh workflow run ogc-ets.yml --ref main
```

then read the new run's `ogc-ets-results` artifact the same way. (A
machine with a JRE available can instead run
`bash scripts/ogc-ets.sh --out ogc-ets-results` directly against the
live site, outside CI.)

**Live since 2026-12-06, with real (if imperfect) conformance.** Task 12
(rollout) deployed to production at 2026-12-06T22:10Z; every nightly run
since has exercised the three `/ogc/{catalog}/` landing pages for real
and reported genuine per-assertion results (not 404s). The suite is
still red as of this writing -- real conformance gaps, now being
triaged against the live documents ("ETS triage" in the commit
history): amend Task 14's document generator for a genuine document
bug, or amend `docs/contracts.md` section 16's declared conformance
classes for a real gap -- never silence a finding with
`continue-on-error`.

`scripts/tests/test-ogc-ets-step.sh` (run in the `lint-workflows` job on
every trigger, including pull requests) covers this offline: it checks
the workflow's shape statically (schedule + workflow_dispatch only, no
`continue-on-error`, no bare GitHub-expression interpolation in any
`run:` block) and exercises `scripts/ogc-ets.sh`'s own download/checksum/
exactly-three-collections/pass-fail-parsing logic for real, against a
fake `curl` and a fake `java` on `PATH` -- no network, no JRE required.

## Pull the rasterizer breaker (`/rendered` panic switch)

Two independent switches can stop the rasterizer, the same two `infra/`
wires for the staged rollout (`infra/README.md`, "The rasterizer rollout:
two independent switches"; docs/contracts.md §14). They differ in what a
viewer sees and in how durable the change is -- pick based on which you
need.

- **`renderedRouting=off`** -- removes CloudFront's `/rendered/*` behaviour
  entirely (`CdnStack` redeploy). This is the clean, durable choice: once
  set as the `RENDERED_ROUTING` repository variable, every future
  `deploy.yml` run (it reads that variable on both the `RasterizerStack`
  and `CdnStack` steps) keeps the route off until someone changes it back
  -- no need to repeat anything.

  ```sh
  gh variable set RENDERED_ROUTING --body off
  gh workflow run deploy.yml --ref main
  ```

  or immediately from a workstation (needs the complete context --
  `infra/README.md`, "Every stack deploy must carry the same, complete
  context"):

  ```sh
  scripts/cdk.sh deploy CdnStack --exclusively -c alertEmail=<ADDR> -c renderedRouting=off
  ```

  **What a viewer sees:** once `CdnStack` finishes deploying, a
  `/rendered/*` request has no matching CloudFront behaviour, so it falls
  through to the default (site-bucket) behaviour; the site bucket has no
  object at that key, so S3 answers 403, and `CdnStack`'s own remap turns
  that into a clean, cacheable `404` (`/errors/404.json`'s body,
  `cache-control: public, max-age=300` -- `infra/README.md`, "403 to
  404") -- not the rasterizer's own 404 shape (docs/contracts.md §14). No
  request reaches the Lambda at all.

- **`rasterizerReservedConcurrency=0`** -- throttles the Lambda itself to
  zero concurrent executions (`RasterizerStack` redeploy, or the same
  plain Lambda API call the gateway's own kill switch below uses, for an
  immediate stopgap):

  ```sh
  aws lambda put-function-concurrency --profile portolan-tiles --region us-west-2 \
    --function-name portolan-rasterizer --reserved-concurrent-executions 0
  ```

  **Caveat: this one does not stick either, the same way the gateway's
  kill switch below doesn't.** C2 (final review) made
  `rasterizerReservedConcurrency` optional, mirroring
  `gatewayReservedConcurrency` exactly: `RasterizerStack` sets
  `reservedConcurrentExecutions` from `config.rasterizerReservedConcurrency`
  ONLY when that context value is explicitly passed -- by default (no
  value passed) it sets no reservation at all, and the account's Lambda
  concurrency quota is still 10 (as of this writing), so a value here
  would fail the deploy unless that quota has been raised. `deploy.yml`
  redeploys `RasterizerStack` on every push touching
  `infra/**`/`edge/**`/`engines/**` (the image-push and `RasterizerStack`
  steps run every time, independent of `RENDERED_ROUTING`), and passes no
  `rasterizerReservedConcurrency` context at all -- there is no
  repository variable for it, and `scripts/ci-cdk-context.sh` does not
  read one. The very next such deploy reconciles the Lambda straight back
  to "no reservation", silently undoing the CLI override above. To make
  it durable you must either repeat the CLI call after every later
  `RasterizerStack` deploy, or redeploy with the context value set by
  hand (needs the current image tag too -- see "Roll the rasterizer image
  back" below for finding it):

  ```sh
  scripts/cdk.sh deploy RasterizerStack --exclusively -c alertEmail=<ADDR> \
    -c rasterizerImageTag=<TAG> -c rasterizerReservedConcurrency=0
  ```

  and that, too, is reverted by the next ordinary `deploy.yml` run unless
  repeated again. For anything meant to outlast a single incident, prefer
  `renderedRouting=off` above.

  **What a viewer sees:** CloudFront still has the `/rendered/*`
  behaviour and still forwards every request to the rasterizer's function
  URL; every invocation is now throttled by Lambda itself, so the viewer
  gets whatever status that throttle returns -- not the clean, cacheable
  404 `renderedRouting=off` gives, and not one of the codes `CdnStack`'s
  `errorResponses` remaps (403, 500, 502, 503, 504), so it passes straight
  through, uncached.

This is the control Review Focus 5 (a crawler discovering `/rendered` and
collapsing the cache hit ratio) exists for, alongside the
`RenderedRateLimitPerIp` WAF rule (600 requests/5 min per IP, scoped to
`/rendered/` only, `infra/lib/edge-stack.ts`) and two CloudWatch alarms
that email `alertEmail` (`OpsStack`): `HourlyRasterizerInvocationsAlarm`
(> 20,000 invocations/hour) and `RasterizerThrottlesSpendAlarm` (any
`Throttles` for 3 consecutive 5-minute periods) -- see "Alarms" below.
`RasterizerStack`'s own `RasterizerErrorsAlarm`/`RasterizerThrottlesAlarm`/
`RasterizerP99DurationAlarm` are self-contained (CloudWatch only, no SNS
action) and are a health check, not a spend guardrail.

## Roll the rasterizer image back

The rasterizer Lambda runs whatever image `RasterizerStack`'s
`rasterizerImageTag` context names (an ECR tag or digest in the
`portolan-rasterizer` repository, `infra/lib/rasterizer-stack.ts`).
`deploy.yml` always tags a freshly built image with both the triggering
commit's SHA and `latest`, and always passes the SHA (never `latest`) to
every `cdk deploy` step as `RASTERIZER_IMAGE_TAG` -- so the tag actually
running in production is some commit SHA, not `latest`.

To roll back to a previously-pushed image: find a known-good SHA (the
commit history of `infra/**`/`edge/**`/`engines/**`, or
`aws ecr describe-images --profile portolan-tiles --repository-name
portolan-rasterizer --region us-west-2` to list what ECR still has --
the repository's lifecycle rule keeps only the 10 most recently pushed
images, so an older rollback target may already be gone), then redeploy
`RasterizerStack` with that tag by hand:

```sh
scripts/cdk.sh deploy RasterizerStack --exclusively -c alertEmail=<ADDR> \
  -c rasterizerImageTag=<KNOWN_GOOD_SHA>
```

If `renderedRouting` is also `on` at the time, `CdnStack` does not need a
redeploy of its own: the `/rendered/*` behaviour already points at
`RasterizerStack`'s function URL by reference, so swapping the Lambda's
own image under it takes effect immediately, with no distribution change.
**This workstation rollback is temporary**: the next ordinary `deploy.yml`
run (any push touching `infra/**`/`edge/**`/`engines/**`) builds and
pushes a new image from whatever is on `main` at that time and redeploys
`RasterizerStack` with that SHA, overwriting the manual rollback -- fix
the underlying regression on `main` rather than relying on the rollback
to hold.

## Pull the raster-data breaker (`/raster` panic switch)

**Live.** The raster-data rollout (`infra/README.md`, "The raster-data
rollout") ran on 2026-12-08: `RASTER_ROUTING` is `on`, the Lambda is
deployed, and `/raster/*` serves real tiles -- so everything below acts on
a real route and a real function, and a viewer feels every switch here.

Same two independent switches as the rasterizer's own breaker above
(`infra/README.md`, "The raster-data rollout"; docs/contracts.md §17),
mirrored exactly for `/raster`. They differ in what a viewer sees and in
how durable the change is -- pick based on which you need.

- **`rasterRouting=off`** -- removes CloudFront's `/raster/*` behaviour
  entirely (`CdnStack` redeploy). This is the clean, durable choice: once
  set as the `RASTER_ROUTING` repository variable, every future
  `deploy.yml` run (it reads that variable on both the `RasterDataStack`
  and `CdnStack` steps) keeps the route off until someone changes it back.

  ```sh
  gh variable set RASTER_ROUTING --body off
  gh workflow run deploy.yml --ref main
  ```

  or immediately from a workstation (needs the complete context --
  `infra/README.md`, "Every stack deploy must carry the same, complete
  context"):

  ```sh
  scripts/cdk.sh deploy CdnStack --exclusively -c alertEmail=<ADDR> -c rasterRouting=off
  ```

  **What a viewer sees:** once `CdnStack` finishes deploying, a
  `/raster/*` request has no matching CloudFront behaviour, so it falls
  through to the default (site-bucket) behaviour; the site bucket has no
  object at that key, so S3 answers 403, and `CdnStack`'s own remap turns
  that into a clean, cacheable `404` (`/errors/404.json`'s body,
  `cache-control: public, max-age=300` -- `infra/README.md`, "403 to
  404") -- not raster-data's own 404 shape (docs/contracts.md §17). No
  request reaches the Lambda at all.

- **`rasterDataReservedConcurrency=0`** -- throttles the Lambda itself to
  zero concurrent executions (`RasterDataStack` redeploy, or the same
  plain Lambda API call below for an immediate stopgap). `0` is the one
  value this can take **right now**: the account's Lambda concurrency
  quota is still 10 (raise pending -- see `infra/README.md`, "Manual
  steps outside CDK"), and reserving 0 leaves all 10 unreserved, so it
  never trips the quota the way any positive value would.

  ```sh
  aws lambda put-function-concurrency --profile portolan-tiles --region us-west-2 \
    --function-name portolan-raster-data --reserved-concurrent-executions 0
  ```

  **Caveat: this one does not stick, the same way the rasterizer's own
  doesn't.** `RasterDataStack` sets `reservedConcurrentExecutions` from
  `config.rasterDataReservedConcurrency` ONLY when that context value is
  explicitly passed; by default it sets no reservation at all.
  `deploy.yml` redeploys `RasterDataStack` on every push touching
  `infra/**`/`edge/**`/`engines/**` and passes no
  `rasterDataReservedConcurrency` context at all -- there is no
  repository variable for it. The very next such deploy reconciles the
  Lambda straight back to "no reservation", silently undoing the CLI
  override above. To make it durable you must either repeat the CLI call
  after every later `RasterDataStack` deploy, or redeploy with the
  context value set by hand (needs the current image tag too -- see
  "Roll the raster-data artifact back" below for finding it):

  ```sh
  scripts/cdk.sh deploy RasterDataStack --exclusively -c alertEmail=<ADDR> \
    -c rasterDataImageTag=<TAG> -c rasterDataReservedConcurrency=0
  ```

  and that, too, is reverted by the next ordinary `deploy.yml` run unless
  repeated again. For anything meant to outlast a single incident, prefer
  `rasterRouting=off` above.

  **What a viewer sees:** CloudFront still has the `/raster/*` behaviour
  and still forwards every request to raster-data's function URL; every
  invocation is now throttled by Lambda itself, so the viewer gets
  whatever status that throttle returns -- not the clean, cacheable 404
  `rasterRouting=off` gives, and not one of the codes `CdnStack`'s
  `errorResponses` remaps (403, 500, 502, 503, 504), so it passes
  straight through, uncached.

This is the control the `RasterRateLimitPerIp` WAF rule (300 requests/5
min per IP, scoped to `/raster/` only, half the rasterizer's own 600 --
a COG/Zarr tile costs more to produce than a rendered one,
`infra/lib/edge-stack.ts`) exists alongside, plus `OpsStack`'s
`HourlyRasterDataInvocationsAlarm` (> 10,000 invocations/hour) and
`RasterDataThrottlesSpendAlarm`/`RasterDataP99DurationSpendAlarm` (email
`alertEmail` -- see "Alarms" below). `RasterDataStack`'s own
`RasterDataErrorsAlarm`/`RasterDataThrottlesAlarm`/
`RasterDataP99DurationAlarm` are self-contained (CloudWatch only, no SNS
action) and are a health check, not a spend guardrail.

## Roll the raster-data artifact back

The raster-data Lambda runs whatever image `RasterDataStack`'s
`rasterDataImageTag` context names (an ECR tag or digest in the
`portolan-raster-data` repository, `infra/lib/raster-data-stack.ts`).
`deploy.yml` always tags a freshly built image with both the triggering
commit's SHA and `latest`, and always passes the SHA (never `latest`) to
every `cdk deploy` step as `RASTER_DATA_IMAGE_TAG` -- so the tag actually
running in production is some commit SHA, not `latest`.

To roll back to a previously-pushed image: find a known-good SHA (the
commit history of `infra/**`/`edge/**`/`engines/**`, or
`aws ecr describe-images --profile portolan-tiles --repository-name
portolan-raster-data --region us-west-2` to list what ECR still has --
the repository's lifecycle rule keeps only the 10 most recently pushed
images, so an older rollback target may already be gone), then redeploy
`RasterDataStack` with that tag by hand:

```sh
scripts/cdk.sh deploy RasterDataStack --exclusively -c alertEmail=<ADDR> \
  -c rasterDataImageTag=<KNOWN_GOOD_SHA>
```

If `rasterRouting` is also `on` at the time, `CdnStack` does not need a
redeploy of its own: the `/raster/*` behaviour already points at
`RasterDataStack`'s function URL by reference, so swapping the Lambda's
own image under it takes effect immediately, with no distribution
change. **This workstation rollback is temporary**: the next ordinary
`deploy.yml` run (any push touching `infra/**`/`edge/**`/`engines/**`)
builds and pushes a new image from whatever is on `main` at that time
and redeploys `RasterDataStack` with that SHA, overwriting the manual
rollback -- fix the underlying regression on `main` rather than relying
on the rollback to hold.

## A raster has no preset

A raster record that probed successfully but matched no rung of the
preset ladder (`docs/contracts.md` §18) is excluded from `/raster`, WMTS
and OGC entirely -- but, unlike a tileset, it is not simply invisible:
it is still listed, with a reason, in its catalog's own
`catalogs/{catalog}/index.json`, under `rasters_unrenderable` (one entry
per such record: `{"id", "title", "kind", "reason"}` -- `sync/src/
portolan_tiles_sync/documents.py`'s `_catalog_raster_unrenderable_entry`).
`reason` is the ladder's own message, not a generic placeholder:

- A COG that reached the bottom of the ladder with nothing matching
  reads literally like `no rung matched: no 'renders'; no
  'classification:classes'; no classes sidecar was read; not a 3- or
  4-band uint8 asset; no single-band 'statistics'` -- each clause names
  one rung's own missing field, so the reason tells you exactly which
  STAC field (or sidecar asset) would need to exist for an automatic
  preset.
- A Zarr variable with no automatic rung at all reads
  `no rung matched: no 'cube:variables' on this Zarr record;
  override-only`, or, for a variable with more than one non-spatial
  dimension of size > 1 that the ladder can never auto-pin,
  `... variable has N non-spatial dimensions of size >1 ...; an override
  pins sel for it; override-only` (`sync/src/portolan_tiles_sync/
  presets.py`'s `_missing_field_reason`/`zarr_presets_for`). Either way,
  "override-only" is the literal signal that this record can **only**
  ever get a preset from `sources/overrides.yaml`, never from the ladder.

**To add one:** add (or edit) an entry under `rasters:` in
`sources/overrides.yaml`, keyed by the raster ID shown in `"id"` above
(the same key `manifest/raster.json`'s own `"rasters"` object uses), with
a `presets:` map -- see `sources/README.md`, "Overriding a raster", for
the field list and a worked Zarr example (`sel` pins included, for the
"override-only" case above). Then rebuild: the nightly sync picks it up
automatically, or force it sooner with `build --catalog <ID>` -- see "The
raster manifest went stale" below for the exact commands.

**A raster absent from BOTH `rasters` and `rasters_unrenderable` is a
different failure mode, not this one.** `rasters.collisions()` (§18)
excludes a colliding raster ID (raster-vs-raster, or raster-vs-tileset)
*before* the catalog documents are even built, with only a run-level
warning in the sync job's own log -- it never reaches the catalog page at
all, renderable or not. If an expected raster ID is missing from the
catalog page entirely, check that run's warnings for a collision, not
`rasters_unrenderable`.

## A mosaic was built but serves nothing (`built=N written=M`)

Every run now logs, per catalog, how many raster records it BUILT against
how many a document is actually written for:

```
raster records catalog=ftw-global-data-2e built=13 written=4 -- 9 record(s)
earned no preset and will serve nothing (contracts.md 18); see this run's
mosaic/preset warnings for which and why
```

`built == written` is logged at INFO; a gap is logged at **WARNING**. This
is the invariant that was missing when nine `ftw-global-data-2e` year
collections each logged `mosaic built ... items=14593`, the run published,
and every `/raster/ftw-global-data-2e/ftw-raster-2024/mosaic/data/{preset}/
tilejson.json` returned 404.

**This is not a drop.** `contracts.md` §18 reads an empty `presets` as "no
presets, no tiles, no TileJSON, no WMTS layer and no OGC collection", and
the record is still listed on the catalog page as unrenderable with its
reason. What is missing is a map, not a record.

**Why a record earns nothing.** The preset ladder's two probe-shaped rungs
are `rgb` (3 or 4 uint8 bands) and `statistics` (a *single* band carrying
`statistics`). An asset with **2 bands** — or 5 or more — matches neither,
and if the collection also has no `renders`, no `classification:classes`
and no classes sidecar, no rung can match at all. FTW's `data` asset is
2-band uint8 (field-interior and field-boundary probability), which is
exactly that case.

**What to do.** Give the collection a renderable description, in
preference order: ask the publisher for `renders`; or add a `presets`
override under `sources/overrides.yaml`
(`rasters.{catalog}/{collection path}/mosaic/{asset key}.presets`), which
is ladder rung 1 and overrides everything. A 2-band probability asset
usually wants one band with a colormap, e.g.

```yaml
rasters:
  ftw-global-data-2e/ftw-raster-2024/mosaic/data:
    presets:
      probability:
        bidx: [1]
        colormap_name: viridis
        rescale: [[0, 255]]
```

Such a candidate is now **refused before its scan is paid for** when the
collection's metadata proves no rung can match (one warning naming the
collection, the asset and the band count). The refusal is deliberately
conservative: an asset declaring 1, 3 or 4 bands, or declaring none, is
always built, and the post-build warning above reports it if it still
earns nothing — so wrong metadata costs a build, never a servable mosaic.

Only a **non-empty** `presets` override lifts the refusal. `mosaic: true`
does not: it opts an id into being *built* and says nothing about how to
render it, so on its own it would buy the whole scan and still serve
nothing. Neither does `presets: {}`, which earns nothing. If you want one
of these built, give it a real preset — the warning names the exact key.
Per-band `statistics` does not lift it either when the band count is 2 or
5+, because the `statistics` rung only ever applies to a single band.

## A collection's mosaic serves nothing, or its items could not be placed

Two warnings cover the way a mosaic used to fail in silence.

**"N item href(s) skipped -- relative (e.g. './x.tif') with no resolvable
base".** The mirror stores relative asset hrefs and the collection has no
`rel="item"` link naming where its items live, so nothing can say where
the asset is. The rows are refused rather than pointed at a guessed URL.
Relative hrefs are legal (stac-geoparquet: "Relative and absolute URI are
both allowed"), so this is not a spec violation to report upstream as one
— the fix is for the publisher to list the collection's item links, or to
store absolute asset hrefs. Live examples:
`ftw-global-data-2e/ftw-raster-2017` and
`madrid-datos-abiertos/urbanismo/modelo-digital-superficies-2023`.

**"representative item '...' could not be probed (...)".** The one item
COG the preset ladder reads (#36 G2b) did not answer. The ladder falls
back to a neutral probe, which usually yields no preset, and
`contracts.md` §18 reads an empty `presets` as "no tiles, no TileJSON, no
WMTS layer and no OGC collection" — so the collection's mosaics are built
but serve nothing. The warning carries the url and the probe's own reason,
which includes the status (`unexpected status 404`). One warning per
collection, not per `item_assets` key.

**How to diagnose.** Take the url from the warning and fetch it:

```
curl -s -o /dev/null -w '%{http_code}\n' -H 'Range: bytes=0-1023' '<url>'
```

A `404` on a url that looks almost right — the item id present but a path
segment missing or extra — is the resolution problem above. Compare it
with the collection's own item links:

```
curl -s '<collection.json>' | jq -r '.links[] | select(.rel=="item") | .href' | head -3
```

If those links exist and the probed url does not match their directory,
the sync did not use them: check that the collection's `original` in the
registry export still carries its `links` array. If they do not exist, the
mirror's asset hrefs must be absolute for the collection to be mosaicable.

## A catalog's WMTS capabilities document is truncated (issue #50)

A run's warnings include a line like:

```
wmts/global-data/1.0.0/WMTSCapabilities.xml is truncated to 500 of 1160
layers (auto-detected mosaics last, then by tileset ID); these are
advertised only in their per-segment documents: global-data/..., and 640 more
```

**Nothing is unreachable.** `contracts.md` §15 gives a catalog over
`MAX_WMTS_LAYERS_PER_DOCUMENT` (500) one document per first
collection-path segment **in addition to** the catalog-level one, and the
per-segment documents are never truncated. Every layer this warning names
is advertised in `wmts/{catalog}/{segment}/1.0.0/WMTSCapabilities.xml`,
and its XYZ and OGC endpoints are unaffected. The warning is about an
incomplete *overview*, so do not go hunting a broken tile endpoint.

**What to check when a specific layer is missing from the catalog-level
document.** Confirm it is in its own segment's document first:

```
curl -s "$BASE/wmts/{catalog}/{first path segment}/1.0.0/WMTSCapabilities.xml" \
  | grep -c '{the tileset or raster id}'
```

If it is there, the truncation is working as designed. If it is in
*neither*, the layer was excluded rather than truncated — look in that
run's warnings for its exclusion reason (no published style, reserved path
segment, a collision, `status: unavailable`/`retired`, or a `basemaps`
catalog), which `wmts.excluded_reasons` emits per layer.

**Why the order is what it is.** Before #50 truncation was purely
alphabetical. Item-level mosaic auto-detection (#36 G2a) then began
proposing mosaics in bulk from third-party registry metadata, and on
2026-12-14 `global-data`'s catalog-level document held 369
`.../mosaic/...` layers of its 500 while `global-data/ftw-raster-2024`, an
explicitly-published COG, had dropped out of it entirely. The document now
admits by tier (`wmts.LAYER_TIER_*`): PMTiles tilesets, then raster
records that are not auto-detected mosaics, then `kind: "cog-mosaic"`
records, with the tileset ID breaking ties. A layer an admin published is
never displaced by one nobody asked for.

**Do not raise `MAX_WMTS_LAYERS_PER_DOCUMENT`** to make the warning go
away. The limit exists because a capabilities document is parsed whole by
every client, and `documents.MAX_DOCUMENT_BYTES` (8 MiB) will refuse the
document outright well before a client gives up on it — at which point the
catalog loses its overview document completely rather than most of it.

## A mosaic was deferred to a later run (issue #50)

A run's warnings include lines like:

```
mosaic 'some-catalog/some/collection/mosaic/data' deferred to a later run:
its 412903 items do not fit this run's remaining mosaic item budget
(1994550 of 2000000 spent, MAX_MOSAIC_ITEMS_PER_RUN)
mosaic item budget: 933 mosaic(s) built with 1994550 of 2000000 items;
350 deferred; 2 budget-exempt mosaic(s) scanned a further 1012755 items
```

The trailing **`budget-exempt`** clause appears only when a run built an
exempt mosaic (the two tiers below). Those items are scanned every run but
are deliberately not charged against the budget, so they are reported
beside `spent`, never inside it -- read the two numbers added together as
the run's real scan volume. A single wide stepped record can dominate that
second figure on its own.

**This is expected, not a failure.** Since #46 a collection no longer
needs an `overrides.yaml` entry to be mosaiced -- `mosaics.
candidates_for` proposes one for every registry collection carrying a
conformant item mirror crossed with each COG-typed `item_assets` key.
Measured against the live registry (2026-12-14) that is **3,158
candidates**, of which 1,283 survive `rasters.MAX_RASTERS_PER_CATALOG`,
carrying **24.3 million item rows** between them. Every one of those rows
is scanned and materialized, and whichever survive the asset-key and
host-allowlist gates are embedded in `manifest/full.json` (which carries
every mosaic's payload) at a measured 148-545 bytes each. (Far fewer
survive than are scanned -- measured, 656,068 built items out of 1,994,550
rows priced -- so the scan cost is the reliable one; the embedded size
depends on how many publishers' item hrefs pass the allowlist.) `mosaics.
MAX_MOSAIC_ITEMS_PER_RUN` (2,000,000) is the ceiling on what one run
adds; anything past it waits, named individually so nothing is dropped
silently.

**It is a growth throttle, not an eviction policy** (`mosaics.
admit_within_budget` / `_BUDGET_EXEMPT_TIERS`). Two tiers are exempt from
the budget entirely and are always built:

1. `ADMIT_OPTED_IN` -- an id with `mosaic: true` in
   `sources/overrides.yaml`. An admin typed it.
2. `ADMIT_SERVING` -- an id the previous `manifest/full.json` already
   carries. It is being served right now, and a sync run must never
   retire a live dataset to make room for a newly auto-detected one.
   (Raster records have **no** graceful retirement, unlike tilesets: the
   circuit breaker counts tilesets only, and nothing carries an unbuilt
   mosaic forward, so a dropped record simply vanishes from
   `manifest/full.json` and `publish --delete` removes its documents.)

Only `ADMIT_NEW` -- a candidate auto-detection proposed for the first
time -- is charged against the budget, smallest first. So the budget caps
what one run may **add**: a large step change in the registry is taken on
over several runs instead of one.

**To make sure a specific mosaic is always built,** add it under
`rasters:` in `sources/overrides.yaml` with `mosaic: true` -- that makes
it exempt. (`mosaic: false` is the opposite: it suppresses a candidate
entirely.)

**Do not raise `MAX_MOSAIC_ITEMS_PER_RUN` to clear the warnings.** The
deferred tail is overwhelmingly ML training-chip collections, whose
metadata is indistinguishable from a grid catalog's but whose items are
hundreds of thousands of tiny chips -- and such a mosaic is not usefully
servable even when built (measured: one such collection's 4,963 items
land in **7** quadkeys at `MOSAIC_QUADKEY_ZOOM`, and the engine reads at
most 8 of a quadkey's items per tile, `contracts.md` §17). Narrowing
which collections qualify is tracked on issue #36, not solved by a bigger
number here.

## A band-group (multi-asset RGB) record serves blank or wrong colour

A band group is one record whose items carry a separate COG per band
(`assets: [B04, B03, B02]` in `sources/overrides.yaml`). One tile is N
ranged reads per item, stacked into one N-band image.

**Diagnose from the raster-data logs first.** Both per-item failures are
caught inside `mosaic_reader`'s own per-candidate loop -- the item is
dropped and the tile degrades to the items after it, which is correct --
so they appear ONLY as these lines, never as a non-200 status:

```
band group not stackable, item dropped from this tile: 3 single-band reads
declared, [3, 1, 1] bands read (.../B04.tif, .../B03.tif, .../B02.tif)
band group read failed, item dropped from this tile: <error> (...)
mosaic tile 11/330/790: 37 items cover this quadkey, reading the first 8
(MAX_MOSAIC_ITEMS_PER_TILE)
```

- *not stackable* -- a constituent did not answer with exactly one band.
  Usually a publisher replaced a single-band COG with a multi-band one, or
  a preset's `bidx` selects several bands out of one. The item is skipped
  whole; serving the bands that did read would change which band is which.
- *read failed* -- one band 404'd, timed out or is unreadable. Check that
  band's href directly.
- *items cover this quadkey* -- the 8-item cap thinned coverage. Expected
  for dense collections; only act if a tile looks patchy.

**Wrong colour, not blank, is almost always the preset.** `color_formula:
"gamma rgb G"` is `value ** (1.0 / G)`, so **G above 1 brightens and G
below 1 darkens** -- the reciprocal of the exponent a publisher documents.
A mosaic that is visibly darker or lighter than its own overview at the
zoom where the two meet is this, inverted. Compare a tile either side of
the record's `minzoom` before changing anything.

**Rollback.** There is no code rollback for a bad band group -- the record
is data:

1. Edit its `sources/overrides.yaml` entry (fix `color_formula`,
   `rescale`, `nodata`, or the `assets` order) and force a sync.
2. To unpublish it entirely, set `mosaic: false` on that id, or delete the
   entry if the id is not auto-detectable. One sync run removes it; raster
   records are rebuilt from scratch each run with no retirement grace
   period.
3. **An auto-detected mosaic has no entry to delete.** For a record
   proposed by `mosaics.candidates_for` rather than typed by an admin, the
   only lever is to ADD a `mosaic: false` entry -- which unpublishes the
   whole record, not one region of it. Deleting nothing and reverting code
   does not help, because the record was never declared in this repo.

## A Zarr tile is slow or OOMs

**The level ladder and the min-zoom rule (`docs/contracts.md` §18,
kind-agnostic with COG).** A Zarr record's `levels` is its ordered list
of `{path, factor, zoom}`; raster-data (`zarrlevels.level_for_zoom`)
picks the coarsest level whose own `zoom` is still ≥ the requested `z`,
clamped to the list -- and answers 204, never an over-zoom-out fallback,
below the record's `minzoom`, exactly as a COG's own overview floor does
(fix round 1, I4). The three live stores' own mappings: Italy
`level = 18 − z` over z7–z18; FTW predictions `.`→z14 … `8192x`→z1 (14
levels); FTW features one level only, z14 and deeper (204 below it).

**Why it's slow: the measured chunk sizes.** `zarr`'s sharded chunks are
read close to a WHOLE shard every time through the `obstore` wrapper --
confirmed, not assumed (Task 1 R4(b)/R5: partial inner-shard reads do not
work for this reader stack) -- so a single 256×256 tile can cost far more
than its own pixels: the FTW features store reads ~57-59 MB per tile
(nearly one whole 64 MiB band shard); Italy's level 0 (the finest,
reached only at z18) has shards up to roughly 1 GiB. `TILE_TIMEOUT_S`
(25s) is the contract's binding ceiling -- the worst measured real tile
(FTW features, at its only legal zoom) took 22.5s, inside the ceiling but
by under 3s. The spikes table's "Zarr ≤ 4s p95" figure is **aspirational,
not binding** -- only the Italy store, once warm, meets it; treat a slow
cold FTW tile as expected, not a regression, as long as it stays under
25s.

**If it's OOMing rather than just slow, raise `rasterDataMemoryMb`.**
Default `1536` MB, validated range 512–10,240 (`infra/lib/config.ts`).
The 1536 default has **never been measured** against the worst single
read (Italy z18, ~1 GiB transient) -- no environment with Docker was
available before merge. The rollout smoke test must fetch an Italy z18
tile (e.g. `/raster/agea-it-aerial-ortho/orthophoto-mosaic/natural/18/139500/95000.png`-shaped, see `scripts/phase3-check.sh`) and check
CloudWatch's `memory_utilization`; if it exceeds ~80%, bump to `3008`.
The real memory floor for the *process* is the single-read worst case
above (up to ~1 GiB for Italy's level 0), independent of
`ReaderCache`'s own `DEFAULT_MAX_BYTES` (512 MiB) eviction bookkeeping,
which bounds how many open readers the cache keeps, not the size of any
one read. There is no repository variable for this value (`deploy.yml`
always uses `infra/cdk.json`'s committed default), so raising it today is
a workstation redeploy (needs the current image tag too -- see "Roll the
raster-data artifact back" above):

```sh
scripts/cdk.sh deploy RasterDataStack --exclusively -c alertEmail=<ADDR> \
  -c rasterDataImageTag=<TAG> -c rasterDataMemoryMb=3008
```

and, like every other context value not carried by `deploy.yml`, this is
reverted to `1536` by the next ordinary `deploy.yml` run unless
`infra/cdk.json`'s own committed default is changed instead.

**If a read exceeds `TILE_TIMEOUT_S`, the reader is poisoned, not
closed.** `ReaderCache.poison` (`cache.py`) drops the stuck entry's key
from the cache's own tracking without ever closing the underlying
reader: `asyncio.wait_for` only gave up on its own *await* -- the
blocking read keeps running on its thread-pool worker regardless, quite
possibly still holding that entry's own per-entry lock, so forcibly
closing it here would be exactly the cross-thread-concurrent-use hazard
the cache's locking exists to prevent. The *next* request for that same
key opens a fresh reader instead of reusing the possibly-stuck one; the
accepted residual cost is that one reader handle leaking until its
stuck worker thread eventually returns (or the container recycles) --
bounded, not eliminated. A `cog-mosaic` record is a special case
(`app.py`'s `_poison_timed_out_entries`): the mosaic record's own key
(`record["u"]`, the `mosaic.json` URL) is never itself inserted into
`ReaderCache` -- only each constituent item's own `(href, None, None)`
key is, inside `_render_mosaic_tile`'s `_read_band` (one per BAND of one
item, for a band group) -- so poisoning the
mosaic record's key would be a true no-op, leaving the real stuck
constituent reader (and the lock a worker thread may still hold inside
it) to survive indefinitely, with every later request for a quadkey
that includes that same href deterministically blocking on the same
lock for a full `TILE_TIMEOUT_S` each time. Instead, a mosaic timeout
re-derives the same `hrefs_for_tile` lookup the timed-out render itself
used and poisons every constituent href's own key, since which one
actually blocked isn't observable from the timeout handler. **What to
look for as an operator:** each occurrence logs
`tile read exceeded TILE_TIMEOUT_S=<n>; cache entry evicted` once (never
per retry) and the request itself 502s (`ERROR_UPSTREAM_READ_FAILED`);
the cache's own `timeouts` counter (distinct from ordinary LRU/byte
`evictions` -- `cache.py`'s own comment explains why they're counted
separately) is not yet exposed as a CloudWatch metric, so the log line
and the `RasterDataP99DurationAlarm`/`RasterDataP99DurationSpendAlarm`
alarms above are today's actual signal that this is happening, not a
dashboard counter.

## The raster manifest went stale

**The sync step that writes it.** `manifest/raster.json` and every
per-preset raster TileJSON are written by the same build step as every
other generated document (`sync/src/portolan_tiles_sync/
documents.write_documents`, guarded by `--skip-raster`, which mirrors
`--skip-compat` exactly) -- there is no separate "raster sync" step to
run or to fall behind on its own.

**Invalidation.** `manifest/raster.json` lives under `manifest/`, so it
is written with `Cache-Control: no-store` (`publish.headers_for_key`) --
CloudFront never caches it at all, so a CloudFront invalidation of that
one key is close to moot (it still gets an exact path on an ordinary
publish, same as `manifest/gateway.json`). The per-preset raster TileJSON
documents (`raster/{id}/{preset}/tilejson.json`) collapse to a single
wildcard, `/raster/*`, never a per-catalog one (`publish.
compute_invalidation_paths`), counted toward the same 15-path cap and
monthly invalidation budget as every other document family.

**What actually bounds staleness is raster-data's own refresh loop, not
CloudFront.** Because the manifest itself is never CDN-cached, a
raster-data container's own picture of it is only as fresh as its last
successful fetch: one synchronous load at cold start (the ASGI
lifespan), then a background refresh every `MANIFEST_REFRESH_S` (default
60) seconds -- "a refresh failure keeps the last good copy", the same
rule `manifest/gateway.json` follows (§3/§18). So after a publish that
changes raster records, an already-running raster-data container can
keep serving the previous manifest for up to 60 seconds, independent of
anything CloudFront does.

**Forcing a rebuild of one catalog.** Same recipe as "WMTS and OGC API -
Tiles documents" below -- `build --catalog <ID>` (repeatable) rebuilds
that catalog's raster records (and its WMTS/OGC documents) in the same
pass, marks the manifest `partial: true`, and `publish --allow-partial`
is required (never `--delete`):

```sh
aws s3 cp s3://<SITE_BUCKET_NAME>/manifest/full.json /tmp/previous-full.json --profile portolan-tiles
uv run --project sync portolan-tiles-sync build --out /tmp/rebuild \
  --previous /tmp/previous-full.json --catalog <ID>
uv run --project sync portolan-tiles-sync publish --site /tmp/rebuild \
  --bucket <SITE_BUCKET_NAME> --distribution <DISTRIBUTION_ID> --allow-partial
```

**Live**, same as "Pull the raster-data breaker" above: since the
2026-12-08 rollout, `manifest/raster.json` exists in production and the
Lambda reads it on every tile, so everything here acts on a real
object. It stays private either way (docs/contracts.md §18 -- the edge
never routes `/manifest/*`), so a 404 for it at `PUBLIC_BASE` is the
route allowlist, not a missing or stale manifest; what a stale manifest
looks like to a viewer is a 404 on a raster ID that should resolve.

## WMTS and OGC API - Tiles documents: staleness, invalidation, and forcing a rebuild

Both families are generated by the sync job's documents step
(`sync/src/portolan_tiles_sync/wmts.py`, `ogcapi.py`, called from
`documents.write_documents`) on every ordinary `build`, from the same
`manifest/full.json` every other generated document reads -- there is no
separate "WMTS sync" or "OGC sync" step, and no way to refresh just these
two families without running the whole build.

- **Invalidation.** A changed WMTS or OGC key collapses to a single
  wildcard per family, never a per-catalog path
  (`publish.compute_invalidation_paths`, docs/contracts.md §9): any WMTS
  document change invalidates `/wmts/*`; any OGC document change
  invalidates `/ogc/*`. Both count toward the same 15-path cap and the
  monthly invalidation budget as every other change in the run.
- **Forcing a rebuild of one catalog.** `build --catalog <ID>` (repeatable)
  limits the run to the named catalog(s) and marks the manifest `partial:
  true` (docs/contracts.md §6); `sync.yml`'s own `workflow_dispatch` does
  **not** expose this (it always builds every catalog), so a single-catalog
  rebuild is a manual, workstation step using the `gha-sync` role's
  credentials (or an admin's own, if separately permitted):

  ```sh
  aws s3 cp s3://<SITE_BUCKET_NAME>/manifest/full.json /tmp/previous-full.json --profile portolan-tiles
  uv run --project sync portolan-tiles-sync build --out /tmp/rebuild \
    --previous /tmp/previous-full.json --catalog <ID>
  uv run --project sync portolan-tiles-sync publish --site /tmp/rebuild \
    --bucket <SITE_BUCKET_NAME> --distribution <DISTRIBUTION_ID> --allow-partial
  ```

  `--allow-partial` is required (a `partial: true` tree is otherwise
  refused) and never combines with `--delete` -- a partial tree must not
  delete what it does not contain, so nothing outside the named catalog is
  touched.
- **`incomplete_compat_catalogs`** (`manifest/full.json`,
  docs/contracts.md §6): `{"wmts": [...], "ogc": [...]}`, the catalogs
  whose WMTS or OGC document *build* (not a single document's write, which
  is already covered by `skipped`) raised and was caught this run --
  almost always a genuine bug in the generator (`wmts.py`/`ogcapi.py`),
  since every other per-item failure in the documents step is caught and
  skipped rather than allowed to abort a whole catalog's build. When it is
  non-empty:
  1. Read that run's `warnings` for the underlying exception -- the same
     item-guard machinery that names the catalog here also records the
     exception there.
  2. `publish` keeps that catalog's whole `wmts/{catalog}/` and
     `ogc/{catalog}/` key prefixes out of deletion candidates for this run
     specifically so a guarded build failure is never mistaken for a
     genuine catalog removal and deleted the same night -- so nothing
     breaks for a viewer immediately; that catalog's WMTS/OGC documents
     are simply **stale**, still serving whatever the last successful
     build wrote.
  3. Fix the root cause (almost certainly a `wmts.py`/`ogcapi.py` bug for
     some shape of catalog data the generator did not anticipate -- a code
     fix, never a `continue-on-error` or a config workaround) and re-run
     a normal sync; the catalog rejoins the rest of the fleet once its
     build succeeds again.

## Freshness checks

A build's summary line `Freshness checks: unchanged=… changed=… inconclusive_or_failed=… not_completed_before_deadline=…`
reports what happened to every archive the 7-day incremental rule would
otherwise have skipped outright. `unchanged` needed no full probe this run
(its `HEAD` validators still matched); `changed` and `inconclusive_or_failed`
both got a full probe anyway — the first because the archive genuinely
changed, the second because nothing about it was comparable (see
`docs/contracts.md` §7); `not_completed_before_deadline` ran out of
wall-clock budget — either the `HEAD` check itself never ran, or it ran,
decided CHANGED/inconclusive, and the full probe it then triggered was cut
off before finishing — and in both cases the archive is simply carried
forward untouched and retried from scratch on the next run. None of these
four counts are probe failures on their own.

A publisher whose host returns an unstable validator on every `HEAD` (a
`Last-Modified` that changes on every request, or no validator at all) will
simply show up in `changed` or `inconclusive_or_failed` on every run — this
service treats that the same as "needs a fresh probe," which costs one
extra probe per run for that archive but is otherwise harmless. The reverse
is also possible: a host that only ever sends a `Last-Modified` (no `ETag`)
with a one-second resolution, serving a replacement whose size happens not
to change, could hide a replacement made within the same wall-clock second
as the one it's compared against — rare, and not detectable from a `HEAD`
alone.
`--no-freshness-check` on a manual `build` invocation turns this off
entirely (no `HEAD`s at all, today's pre-freshness-check behaviour) if a
host's behaviour under it ever needs investigating; it is not currently a
`sync.yml` `workflow_dispatch` input.

## Source Cooperative direct reads

A build's summary line `Source Cooperative direct reads: api=… legacy_guess=…
proxy=… lookup_failures=…` (`docs/contracts.md` §3 `u`) counts, for every
archive published behind Source Cooperative's `data.source.coop` proxy,
which direct-to-storage URL (if any) it ended up on this run, plus how many
distinct products the Source Cooperative API itself could not be read for
(`lookup_failures`) -- never an exception message, response body, or
anything else from that API. Setting the environment variable
`PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP` to `1`/`true` makes a build skip the
API lookup entirely and restores exactly the pre-feature, legacy-guess-only
behaviour, including not force-probing an archive still on the proxy ahead
of the 7-day rule; it is set as a workflow/repository variable only if
`sync.yml` is edited to pass it through to the job's environment -- it is
not currently a `sync.yml` `workflow_dispatch` input.

## Gateway routing

With `--gateway-regions` set, a build's summary line
`Gateway routing: regions_reported=<n>/<m> groups=<n> moved=<n> pending=<n> carried_forward=<yes|no>`
reports the region-probe routing step (`docs/contracts.md` §6/§10/§11/§12):
`regions_reported` is how many of the `<m>` configured regions produced a
usable measurement this run, `moved`/`pending` count groups that switched
or are mid-hysteresis. `carried_forward=yes` means the step could not
measure at all this run (every region failing, an AccessDenied before the
later task that grants `lambda:InvokeFunction` lands, or a partial build
such as `--catalog`) and republished the previous assignment unchanged
instead -- never a build failure, always worth a look at the `Warnings`
list right below it for why.

### Routing table publish

With `--kvs-arn` set, `publish` applies `manifest/routing.json`'s desired
table to the CloudFront KeyValueStore as a diff, after the site publish
itself has already succeeded -- never before, and never if the site publish
failed. A write reaches the edge in roughly 1.5–30 seconds (measured), so an
operator checking "did my change take effect" should allow for that window
before concluding it did not.

A failure of any kind in this step -- a missing dependency, access denied,
throttling, a concurrent-modification conflict that persists twice in a row,
a missing or malformed `manifest/routing.json` (or a `manifest/full.json`
with no usable `gateway_routing.regions` state), or the blast-radius refusal
below -- never fails the `publish` command or changes its exit code. It is
reported in the `Gateway routing table publish:` block of the run's printed
summary and the job's step summary; no exception message, account id, or
resource ARN ever appears there (only an exception's class name and, for an
AWS error, its short error code).

A missing or malformed `manifest/routing.json`, or a `manifest/full.json`
without usable routing state, does nothing: the KeyValueStore is left
exactly as it was, with a warning naming why -- never treated as "the
desired table is empty" (which would otherwise delete every entry).

Delete breaker: the step refuses to delete more than half of the keys this
job manages (floor 20, so a small table's ordinary churn is never blocked) in
one run. `--force-routing` overrides it (on `sync.yml`, the `force_routing`
`workflow_dispatch` input) -- independent of `--force`/`force_delete`, which
only governs the site publish's own object-delete guard.

An existing KeyValueStore key that does not have this job's own key shape
(the first 32 lowercase hex characters of a SHA-256 digest) was never written
by this job -- presumably entered manually -- and is left alone entirely,
never deleted or overwritten; the summary reports how many such keys it saw.

## Multi-region gateway

Background: `infra/cdk.json`'s `gatewayRegions` context key (D1 of the
multi-region gateway plan) is the one ordered list everything else derives
from, and — since review fix round 1 (R1) — its **only** source: there is
no repository variable for it, only the committed file. `[0]` is the home
region (`us-west-2`, fixed); every other entry gets its own
`GatewayStack-<region>` and CloudFront origin. `gatewayRouting` (`on`/
`off`) is a build-time kill switch baked into the generated viewer-request
Function code; the CloudFront KeyValueStore (`portolan-tiles-gateway-routing`)
is a separate, runtime kill switch — see "Routing kill switch" below. Every
region can serve every tileset (D2): nothing below can make a request fail,
only slower.

### Repository variables these workflows read

| Variable | Read by | Value |
|---|---|---|
| `GATEWAY_ROUTING` | `deploy.yml` (CDK context `gatewayRouting`) | `on` (default) or `off`. An edge kill switch, needing a `CdnStack` redeploy to take effect — see "Routing kill switch" below. |
| `ROUTING_KVS_ARN` | `sync.yml` (`--kvs-arn`, and — only when this is non-empty — as the gate on whether the build step reads `infra/cdk.json`'s `gatewayRegions` and passes it as `--gateway-regions` at all) | The routing KeyValueStore's ARN. See "Obtaining the KeyValueStore ARN" below. Unset means exactly today's behaviour: the sync job still runs, but it neither measures nor publishes the routing table. **This is the one switch that turns the sync side of routing on**, not a region list. |

There is deliberately no `GATEWAY_REGIONS` repository variable: both
workflows read the region list from the one committed
`infra/cdk.json`, never from two independently-settable places that could
disagree (`scripts/tests/test-ci-cdk-context.sh` fails the suite if either
workflow file ever mentions one again).

### Adding a gateway region

1. **Check whether the region is enabled for the account** (some regions are
   opt-in and return `AccessDenied`/`AuthFailure` for every API call until
   enabled):

   ```sh
   aws account list-regions --profile portolan-tiles \
     --query "Regions[?RegionName=='<region>']"
   ```

   `RegionOptStatus` is one of `ENABLED_BY_DEFAULT`, `ENABLED`, `DISABLED`,
   `ENABLING`, `DISABLING`. If it is `DISABLED`, enable it (this can take
   several minutes to settle):

   ```sh
   aws account enable-region --region-name <region> --profile portolan-tiles
   ```

2. **If `gatewayReservedConcurrency` is already set, check the new
   region's OWN Lambda concurrency quota before merging.** Reserved
   concurrency quotas are set PER REGION, never account-wide:
   `gatewayReservedConcurrency=<N>` deploys the SAME value to every
   region's gateway Lambda (`ComputeStack` in the home region,
   `GatewayStack-<region>` in every other one — `infra/lib/compute-stack.ts`
   and `regional-gateway-stack.ts` both read the one configured value), so
   the new region needs its own account-level concurrency limit high
   enough to leave at least `<N>` unreserved (a reservation always needs
   some headroom left unreserved — see the `gatewayReservedConcurrency` row
   in `infra/README.md`) — not just the home region's limit. A region whose
   quota cannot spare it fails that region's own `GatewayStack-<region>`
   deploy outright. Check the new region's current limit and, if it's not
   enough, request an increase there the same way the home region's own
   increase was requested, before merging the region addition. (If
   `gatewayReservedConcurrency` is not set at all yet, there is nothing to
   check here — every region deploys with no concurrency ceiling by
   default.)

3. **Bootstrap the region once, BEFORE merging the list change below.**
   Same way `us-west-2` and `us-east-1` were bootstrapped (see
   `infra/README.md`, "Bootstrap and deploy" — the only supported way to
   run `cdk` from a workstation here, and the only command below that
   needs no `-c gatewayReservedConcurrency=...`/other stack-specific
   context, since `bootstrap` does not read `infra/lib/config.ts` at all):

   ```sh
   scripts/cdk.sh bootstrap aws://<ACCOUNT_ID>/<region> -c alertEmail=<ADDR>
   ```

   If a region is added to `gatewayRegions` and merged **before** this
   step, `deploy.yml`'s new "Deploy regional gateway and probe stacks" step
   fails outright (an unbootstrapped-environment `SSM parameter
   /cdk-bootstrap/.../version not found` error from that region, visible in
   the run's own log) — nothing partial or silent, but also nothing that
   deploys until the bootstrap above is run and the workflow is re-run.

4. **Add the region to `gatewayRegions` in `infra/cdk.json`** (the only
   place it lives — see "Background" above) and open a pull request. At
   most 6 regions total (`MAX_GATEWAY_REGIONS`, `infra/lib/config.ts` —
   the viewer-request Function must stay under its 10 KB code limit).

5. **Merge.** `deploy.yml` reads every regional stack straight from the
   app's own stack list (`pnpm exec cdk list | grep -E
   '^(RegionProbeStack|GatewayStack)-'`), so a new `GatewayStack-<region>`
   and `RegionProbeStack-<region>` appear and deploy with no workflow
   change (that step now also fails loudly, rather than silently deploying
   nothing, if `cdk list` itself fails or the filtered list comes up
   empty — review fix round 1, I1). `sync.yml` reads the same, now-updated
   `infra/cdk.json` directly, so the next sync run after this merge starts
   probing the new region too, with no separate step. A region outside
   `infra/lib/origin-shield-regions.ts`'s measured support table (e.g.
   `af-south-1`) simply gets no Origin Shield on its origin — this is not
   an error and needs no extra configuration.

**Before any workstation deploy by stack name, remove `infra/cdk.out`.**
A stale synthesized stack left over from an earlier context (a previous
`-c` flag, an old `gatewayRegions`, a different account) is a foot-gun:
`cdk deploy <Stack>` can reuse a cached synthesis from `infra/cdk.out`
instead of resynthesizing from the current context, so start clean:

```sh
rm -rf infra/cdk.out
```

Every workstation `scripts/cdk.sh` command shown in this runbook and in
`infra/README.md` either carries the stack's full required context itself
or uses `--exclusively` (which deploys only the named stack, no
dependents) — see `infra/README.md`, "Every stack deploy must carry the
same, complete context" for the one place that spells this out in full.
In particular, omitting `-c gatewayReservedConcurrency=...` on a
workstation `ComputeStack` deploy that is NOT `--exclusively` removes the
gateway's own concurrency ceiling, the same way an incomplete `deploy.yml`
step once did (see that section).

No other code change. `OidcStack` does **not** need redeploying for a new
region: `gha-sync`'s `InvokeRegionProbes` statement already wildcards the
region on the probe function's fixed name
(`arn:aws:lambda:*:<ACCOUNT_ID>:function:portolan-region-probe`), and each
region's own `cloudfront.amazonaws.com` invoke permission is granted by that
region's own `GatewayStack-<region>` (never `OidcStack`). It **does** need a
one-time manual redeploy the first time this branch's stacks land in
production, since this is the change that first gave `gha-sync` its
KeyValueStore data-plane rights and `lambda:InvokeFunction` on the probe
function.

**Order matters: run this only AFTER `deploy.yml` has completed `CdnStack`
on the merge commit that first included this branch's changes.**
`OidcStack` now imports the routing KeyValueStore's ARN from `CdnStack`
(`build-app.ts` passes `cdn.routingKeyValueStore.keyValueStoreArn` straight
in as a prop, which CDK resolves as a same-region `Fn::ImportValue` since
the two stacks are deployed independently here) — the KeyValueStore does
not exist as a CloudFormation export until `CdnStack` itself has deployed.
Running the command below before that happens is harmless, not something
to recover from: CloudFormation refuses the OidcStack update outright,
nothing is changed, and the error names the missing export, e.g.:

```
Export GatewayCdnStack:ExportsOutputFnGetAttCdnRoutingKeyValueStore...
cannot be found.
```

(exact export name depends on CDK's own generated logical ID; the "cannot
be found"/"No export named ..." shape is what identifies this case). If you
see this, just wait for `deploy.yml` to finish on the merge commit and
re-run the same command — nothing needs to be undone.

```sh
scripts/cdk.sh deploy OidcStack --exclusively -c alertEmail=<ADDR>
```

#### Obtaining the KeyValueStore ARN

No CDK output exposes it (`CdnStack` does not export it); list it directly:

```sh
aws cloudfront list-key-value-stores --profile portolan-tiles \
  --query "KeyValueStoreList.Items[?Name=='portolan-tiles-gateway-routing']"
```

Set the ARN from that result as the `ROUTING_KVS_ARN` repository variable so
`sync.yml`'s routing-table publish step runs.

#### Verifying a new region is serving

For a tileset known to be assigned to the new region (check
`manifest/routing.json`, or wait for a sync run after the region is probed),
request a cache-busting tile twice:

```sh
curl -sS -D- -o /dev/null "https://tiles.portolan-sdi.org/vector/<tileset-id>/<z>/<x>/<y>.mvt?_=$(date +%s)"
```

The first (`x-cache: Miss from cloudfront`) response carries
`x-portolan-gateway-region: <region>` naming the region that actually
served it, and a `Server-Timing` header (`docs/contracts.md` §4 — present
**only** on a miss, never on a cache hit). A second, identical request
(same key, no new cache-buster) comes back `x-cache: Hit from cloudfront`
with no `Server-Timing` at all, and `x-portolan-gateway-region` reflecting
whichever region produced the cached copy, not necessarily the region
closest to you.

#### How long a routing change takes to appear

A KeyValueStore write (the sync job's routing-table publish, or a manual
`update-keys` call) was measured reaching the edge in **1.5–30 seconds**
(`.superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md`, A3) —
not a sub-second guarantee. A `gatewayRouting` context change instead needs
a `CdnStack` redeploy (it is baked into the generated Function code at synth
time, not read at request time), so it takes as long as that deploy step —
typically a minute or two, same as any other CloudFront Function update.

### Removing a gateway region

Harder than adding one, because of the cross-region reference `CdnStack`
holds on each `GatewayStack-<region>`'s Lambda function URL (CDK's
`crossRegionReferences` creates a CloudFormation custom resource in *both*
the producing stack, `GatewayStack-<region>`, and the consuming stack,
`CdnStack`). Simply deleting the region from `gatewayRegions` and merging
is not safe: it changes `CdnStack` and tries to delete `GatewayStack-<region>`
in the same pass, and `cdk deploy` does not destroy a stack dropped from the
app at all — it is only ever created or updated, never torn down, by
`deploy.yml`.

**A stale routing-table entry naming a region that is no longer configured
is harmless, not a safety issue.** The edge function only ever selects a
stored region that is one of `gatewayRegions`' current entries
(`docs/contracts.md` §5/§11 — an unrecognized value is treated exactly
like a missing key: the default/home origin is used); and once the region
is out of `infra/cdk.json`, the sync job's own routing step (reading that
same file) no longer assigns anything to it and deletes any of its own
previously-written keys that still name the removed region on its next
run (`gateway_routing`'s "a removed current region is treated as no
history at all" rule, `docs/contracts.md` §6). So step 1 below is tidy-up
and a faster, certain cutover — not something that must happen before the
region is safe to remove.

Safe order:

1. **Stop new traffic from landing on the leaving region.** Either wait for
   the sync job's own hysteresis to move every group off it naturally (slow,
   and not guaranteed if no other region reads it faster — and it only
   starts once the region is actually removed from `infra/cdk.json`, per
   the note above), or clear its keys from the KeyValueStore by hand right
   away: look up which keys currently map to the region in
   `manifest/routing.json` (§12), then delete exactly those keys:

   ```sh
   aws cloudfront-keyvaluestore describe-key-value-store \
     --kvs-arn <ROUTING_KVS_ARN> --profile portolan-tiles   # -> ETag (data-plane)
   aws cloudfront-keyvaluestore update-keys --kvs-arn <ROUTING_KVS_ARN> \
     --if-match <ETag> --profile portolan-tiles \
     --deletes '[{"Key":"<hash1>"},{"Key":"<hash2>"}]'
   ```

   (This is the **data-plane** ETag — see "Routing kill switch" below for
   why that distinction matters.) Confirm with a few cache-busting requests
   (see "Verifying a new region is serving" above, but checking that the
   region is *gone* from the `x-portolan-gateway-region` header on a miss)
   that nothing routes there anymore.

2. **Deploy once with the region still present** in `gatewayRegions` — this
   is just the normal deploy that follows step 1's KeyValueStore change; it
   confirms the stack set is healthy and gives time to verify step 1 before
   touching CloudFormation.

3. **Remove the region from `gatewayRegions` in `infra/cdk.json`** and
   merge. `CdnStack`
   redeploys without that region's origin, behavior, and cross-region
   reference to its function URL — this is what releases `CdnStack`'s side
   of the custom resource. `GatewayStack-<region>` and
   `RegionProbeStack-<region>` simply stop appearing in `cdk list`/
   `deploy.yml`'s loop; they are **not** deleted by this deploy.

4. **Manually destroy the orphaned stacks** (this step is never run by
   `deploy.yml` — it only creates/updates stacks the app currently
   declares):

   ```sh
   scripts/cdk.sh destroy GatewayStack-<region> RegionProbeStack-<region> \
     --exclusively -c alertEmail=<ADDR>
   ```

   If this fails with a CloudFormation error naming the cross-region export
   as still in use, step 3's `CdnStack` deploy has not actually completed
   (or was skipped) — `GatewayStack-<region>`'s own stack cannot release the
   value it exported while `CdnStack` still consumes it. Redeploy `CdnStack`
   with the shorter `gatewayRegions` list first, confirm it succeeds, and
   retry the destroy.

### Routing kill switch

Two independent switches, at different layers:

- **`gatewayRouting=off`** (CDK context / `GATEWAY_ROUTING` repository
  variable): compiled into the generated viewer-request Function at synth
  time (`infra/lib/edge-code.ts`), so it takes a **`CdnStack` redeploy** to
  take effect. Once deployed, the function skips the KeyValueStore lookup
  entirely for every request — the cheapest, most certain "off".
- **Emptying the KeyValueStore**: takes effect without any deploy, within
  the propagation window above (1.5–30 s). List and delete every key:

  ```sh
  aws cloudfront-keyvaluestore list-keys --kvs-arn <ROUTING_KVS_ARN> \
    --profile portolan-tiles
  aws cloudfront-keyvaluestore describe-key-value-store \
    --kvs-arn <ROUTING_KVS_ARN> --profile portolan-tiles   # -> ETag (data-plane)
  aws cloudfront-keyvaluestore update-keys --kvs-arn <ROUTING_KVS_ARN> \
    --if-match <ETag> --profile portolan-tiles \
    --deletes '[{"Key":"<hash1>"}, ...]'
  ```

  **The KeyValueStore has two unrelated ETag namespaces** — easy to
  confuse (`.superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md`,
  "Other observations"): `aws cloudfront-keyvaluestore describe-key-value-store`
  (used above, the `cloudfront-keyvaluestore` service) returns the
  **data-plane** ETag (`KV...`), the one `update-keys` needs. `aws
  cloudfront describe-key-value-store --name ...` (the plain `cloudfront`
  service — a different command namespace despite the near-identical name)
  returns a **control-plane** ETag (`E...`), needed only for
  `update-key-value-store`/`delete-key-value-store` (renaming or deleting
  the store itself, never needed for this kill switch). Using the wrong one
  fails with `InvalidIfMatchVersion`.

Either way, every request falls back to the home region, which serves every
tileset correctly (D2) — just without the latency win routing provides.

### Read the routing state

- `manifest/full.json`'s `gateway_routing` object (`docs/contracts.md` §6):
  the full per-storage-group assignment state (region, pending region,
  medians, reason) the sync job computed — the authoritative, versioned
  record.
- `manifest/routing.json` (§12): a flat `{hash: region}` mirror of the
  desired KeyValueStore contents the sync job applied this run, for
  diffing without reading the KeyValueStore itself.
- The `x-portolan-gateway-region` response header (see "Verifying a new
  region is serving" above) — the actual region that served one specific
  request, readable on a cache MISS only.

## A transient error vs. a genuine first run

The sync job checks for a previous manifest with `aws s3api head-object`
before `build` runs, not a plain `aws s3 cp` whose failure it would
otherwise have to guess the reason for. Only a `404`/"Not Found" response is
treated as "no previous manifest" (the `build` step then runs without
`--previous`, and the anti-flap/circuit-breaker comparison in
`docs/contracts.md` §7 has nothing to compare against for this run). Any
other failure (throttling, a permissions problem, a network blip) fails the
job immediately, before `build` ever runs, rather than silently treating a
transient error as "this must be the first run".

Because building without `--previous` disables the circuit breaker for that
run, a missing manifest additionally requires the `first_run` input to be
set on a manual `workflow_dispatch` run (`gh workflow run sync.yml --ref main
-f first_run=true`). A scheduled, push-triggered, or `repository_dispatch`
run that finds no previous manifest fails with a message pointing back here,
rather than proceeding unattended.

## Read the circuit-breaker failure

`portolan-tiles-sync build` exits with code **2**, and writes nothing, when
compared with the previous manifest more than 5% of tilesets (minimum 20)
would change status or be removed, or more than 200 would be removed
(`docs/contracts.md` §7). The sync job's "Build site" step fails with that
exit code, the run is marked failed, and the job summary gets a note
pointing back here; `basemaps/fetch-assets.sh` and `publish` never run, so
the site bucket and manifest are untouched.

To investigate: open the failed run's logs for the `build` step — it
reports which tilesets would flip status or disappear and why. Common
causes are a source host outage wide enough to look like mass removal, or a
genuinely large upstream change (a registry re-export that drops many
collections). Either fix the underlying cause and re-run normally, or, once
you have confirmed the change is real and intended, re-run with
`workflow_dispatch`'s `force` input set (`-f force=true` above), which
passes `--force` to `build` and publishes despite the threshold.

## What each build exit code means and what to do

`portolan-tiles-sync build` (contracts.md §6) exits one of these codes.
Every non-zero code means nothing was written for that run -- the
previously published site is unchanged -- and the sync job's "Note build
failure" step puts a short note in the run's job summary naming the code.

| Code | Meaning | What to do |
|---|---|---|
| 0 | Complete: every manifest, document and page was written, and `publish` ran. | Nothing. |
| 2 | Circuit breaker tripped: too many tilesets would change status or be removed compared with the previous manifest. | See "Read the circuit-breaker failure" above. |
| 3 | The previous manifest (`previous/full.json`, downloaded from the site bucket) could not be parsed, or its root is not a JSON object. | This should not happen from a healthy bucket; check `manifest/full.json` directly (`aws s3 cp s3://.../manifest/full.json -`) for corruption, and consider restoring a previous object version (see "Roll back a bad publish" below) before re-running. |
| 4 | `lookup.json` or `index.json` would exceed its hard size limit. | Check the build log for which document and its size; this means the registry (or an admin source) has grown far beyond what this service's bounds anticipate -- consider `sources/deny.yaml` for the catalog driving the growth. |
| 5 | More than 50 site-bucket keys, or more than 1% of the keys the run set out to write, were skipped (contracts.md §6 "skipped"). | Check the build log's warnings for which keys and why (each names the exception type). A single flaky probe or two is normal and stays under the threshold; this code means something systemic broke (a template error, a widespread malformed record) and needs a real fix before rebuilding. |
| 6 | `--out` (`build/site` in the sync job) was not empty and does not look like a previous build of this job. | Should not happen on a fresh `actions/checkout` runner; if it does, something upstream left files in the workspace -- re-run on a clean runner. |

Command-line usage errors (a bad flag) are `argparse`'s own exit code 2,
which the sync job never triggers (its own invocation is fixed).

## Roll back a bad publish

The site bucket is versioned. A bad publish (wrong manifest, corrupted
document) is undone by restoring the previous object versions rather than
re-running the sync job backwards.

```sh
# Find the version just before the bad one.
aws s3api list-object-versions --profile portolan-tiles \
  --bucket <SITE_BUCKET_NAME> --prefix manifest/gateway.json

# Restore it by copying that version back onto the current one.
aws s3api copy-object --profile portolan-tiles \
  --bucket <SITE_BUCKET_NAME> --key manifest/gateway.json \
  --copy-source "<SITE_BUCKET_NAME>/manifest/gateway.json?versionId=<GOOD_VERSION_ID>"
```

Repeat for every affected generated document (any `tilejson.json`,
`styles/*.json`, catalog/index pages, etc. that the bad run rewrote — the
run's own log lists what it changed). Then invalidate the paths you
restored so CloudFront stops serving the bad cached copies:

```sh
aws cloudfront create-invalidation --profile portolan-tiles \
  --distribution-id <DISTRIBUTION_ID> \
  --paths "/manifest/gateway.json" "/vector/*/tilejson.json" "/catalogs/*"
```

The gateway Lambda refreshes `manifest/gateway.json` from S3 at most every
60 seconds in the background, never on the request path, so tiles resolve
against the restored manifest shortly after the restore, independent of the
CloudFront invalidation above (which only affects the site-bucket-served
documents).

## Remove stale stats/ documents

The four `stats/*.json` documents (docs/contracts.md §13) are outside the
published tree Publish's `--delete` manages, so disabling `STATS_ENABLED`
or revoking the Stats step's log-bucket access leaves the last-published
copies in the site bucket indefinitely -- each still carries its own
`generated` timestamp, so a reader can tell they've gone stale, but
nothing removes them automatically. To remove them manually once stats
are genuinely retired, delete exactly those four keys -- **never**
`aws s3 rm --recursive .../stats/`, which also deletes `stats/index.html`
(the `/stats/` dashboard page itself, published through the ordinary
site-publish tree, not written by the Stats step). `stats/index.html` is
never re-uploaded by a later `publish` run (its content, and so its hash
in `manifest/published.json`, never changes) and is never re-created by
`--delete`'s own guard either (`stats/` is in
`publish.NEVER_DELETE_PREFIXES`) -- deleting it this way leaves a
permanent 404 behind the site's own `/stats/` nav link until someone
notices and re-publishes it by hand:

```sh
aws s3 rm --profile portolan-tiles "s3://<SITE_BUCKET_NAME>/stats/summary.json"
aws s3 rm --profile portolan-tiles "s3://<SITE_BUCKET_NAME>/stats/datasets.json"
aws s3 rm --profile portolan-tiles "s3://<SITE_BUCKET_NAME>/stats/map.json"
aws s3 rm --profile portolan-tiles "s3://<SITE_BUCKET_NAME>/stats/edges.json"
aws cloudfront create-invalidation --profile portolan-tiles \
  --distribution-id <DISTRIBUTION_ID> --paths "/stats/*"
```

## Kill switch

To stop the gateway from serving tiles immediately (for example, a bad
archive is causing 502s, or an upstream is being hammered):

```sh
aws lambda put-function-concurrency --profile portolan-tiles --region us-west-2 \
  --function-name pmtiles-gateway --reserved-concurrent-executions 0
```

This throttles every invocation of the gateway to nothing. CloudFront keeps
serving whatever it already has cached. For `/vector/*`'s unversioned route
(the mutable cache policy in `docs/contracts.md` §4), that's `stale-if-error`
kicking in once `max-age` expires, serving the stale cached tile for up to 7
more days instead of hitting the broken origin — and the SAME `stale-if-error`
benefit now covers the **versioned** route too whenever its `v` does NOT
exactly match (PR #19 review ruling A, replacing issue #18's original "404
with a short TTL" for a mismatch): it gets the identical mutable policy, so a
previously-cached response under a stale `v` also survives the kill switch.
Only for `/basemaps/tiles/*`, and for `/vector/*`'s versioned route once its
`v` has been confirmed current, is there no `stale-if-error` — neither needs
one: `max-age=31536000, immutable` means CloudFront already treats every
cached tile as valid for a full year regardless of origin health, so an
already-cached tile just keeps being served as normal, not as a fallback.
Either way, viewers mostly see cached tiles continue to work, with only
previously-uncached tiles failing instead of reaching a broken origin.

To restore service, remove the override (this is a plain Lambda API call,
not a CloudFormation-managed property — `ComputeStack` only sets reserved
concurrency when `gatewayReservedConcurrency` CDK context is passed, which
it isn't by default (and **cannot** be set at all while the account's Lambda
concurrency limit is 10 — a reservation always needs 10 unreserved; raising
that quota is a named pre-launch step, see `infra/README.md`), so there is
nothing for `cdk deploy` to "put back"; you must remove the override
yourself):

```sh
aws lambda delete-function-concurrency --profile portolan-tiles --region us-west-2 \
  --function-name pmtiles-gateway
```

**Why every deploy must carry the same context.** The first production
deploy (2026-12-02) silently removed a configured `gatewayReservedConcurrency`
30 seconds after an unrelated stack's `cdk deploy` finished: CDK
resynthesizes and redeploys a stack's dependency stacks as part of
deploying any other stack, using whatever context that deploy command was
given, so a step that didn't pass `-c gatewayReservedConcurrency=...`
reverted it (and `rateLimitAction` likewise) to `infra/cdk.json`'s
defaults. Every `cdk deploy` in `deploy.yml` now passes the same complete
context via `scripts/ci-cdk-context.sh`; from a workstation, pass
`--exclusively` (see `infra/README.md`, "Bootstrap and deploy") or supply
the same full context on every stack.

## Alarms (`OpsStack`, all to the `alertEmail` SNS topic)

| Alarm | Metric | Threshold | Why |
|---|---|---|---|
| `FiveXxErrorRateAlarm` | `5xxErrorRate` (Average, 10 min) | > 1% | the gateway or origin is failing |
| `RequestVolume4xxAlarm` | `Requests` (Sum) × `4xxErrorRate` (Average) ÷ 100, both 5 min | > 3,000 per period, 2 consecutive periods | request **volume**, not rate, so scanner noise on a quiet site (a high rate over a handful of requests) doesn't alarm; `treatMissingData: notBreaching`. `CdnStack` remaps every origin 403 (OAC/WAF) to a cached 404, which hides them from the 5xx alarm above — this is what catches a flood of them instead (an unknown-key scan, or the WAF rate rule itself once `rateLimitAction` is `block`) |
| `HourlyRequestsAlarm` | `Requests` (Sum, 1 hr) | > 2,000,000 | spend tripwire |
| `HourlyBytesDownloadedAlarm` | `BytesDownloaded` (Sum, 1 hr) | > 100 GB | spend tripwire |
| `HourlyRasterizerInvocationsAlarm` | `AWS/Lambda` `Invocations` (Sum, 1 hr, `portolan-rasterizer`) | > 20,000 | rasterizer spend tripwire (Review Focus 5's crawler scenario) -- see "Pull the rasterizer breaker" above |
| `RasterizerThrottlesSpendAlarm` | `AWS/Lambda` `Throttles` (Sum, 5 min, `portolan-rasterizer`) | ≥ 1, 3 consecutive periods | the rasterizer is being throttled (its own concurrency ceiling, or the panic switch above) for long enough to be worth a look |
| `HourlyRasterDataInvocationsAlarm` | `AWS/Lambda` `Invocations` (Sum, 1 hr, `portolan-raster-data`) | > 10,000 | raster-data spend tripwire, half the rasterizer's threshold (a COG/Zarr tile costs more to produce) -- see "Pull the raster-data breaker" above |
| `RasterDataThrottlesSpendAlarm` | `AWS/Lambda` `Throttles` (Sum, 5 min, `portolan-raster-data`) | ≥ 1, 3 consecutive periods | raster-data is being throttled (its own concurrency ceiling, or the panic switch above) for long enough to be worth a look |
| `RasterDataP99DurationSpendAlarm` | `AWS/Lambda` `Duration` (p99, 5 min, `portolan-raster-data`) | > 20s, 3 consecutive periods | paged, not just self-observed, unlike the rasterizer's own duration alarm: the slowest real tile measured at 22.5s against the 25s `TILE_TIMEOUT_S` ceiling leaves under 3s of margin -- see "A Zarr tile is slow or OOMs" above |

## Where costs show up

- **AWS Budget** (`OpsStack`, $300/month design ceiling): alerts at 50%,
  80%, 100% of actual spend and on forecast, emailed to the `alertEmail`
  CDK context value. The budget is account-wide, not filtered by the
  `project=portolan-tiles` cost allocation tag (tags are opt-in and not
  retroactive, so a tag-filtered budget could silently miss untagged
  spend — see `infra/README.md`).
- **Cost Explorer**, grouped by the `project=portolan-tiles` tag (applied
  to every resource at the CDK `App` level), for a breakdown once that tag
  is activated for cost allocation and has accrued data.
- **CloudWatch alarms** (`OpsStack`): distribution-level request/byte count
  alarms as hourly tripwires, separate from the monthly budget — see the
  table above.
- **The WAF per-IP rate rule** (`EdgeStack`, `rateLimitAction`, default
  `block`): the one control that can actually say no to a single host
  driving unbounded spend, rather than only describing it after the fact.
  3,000 requests per 5 minutes per IP get a 429 instead of reaching
  CloudFront/the origin at all. `-c rateLimitAction=count` (or
  `RATE_LIMIT_ACTION=count`) switches to observing only, matching the
  approved plan's original default — the user decided to ship blocking
  instead on 2026-11-27.
- **CloudFront flat-rate billing** (Pro, $15/month once subscribed — a
  manual Billing Console step, not managed by CDK; see `infra/README.md`)
  replaces most pay-as-you-go CloudFront line items once active.
- **CloudFront Origin Shield on the gateway origin** (`CdnStack`,
  `gatewayOriginShield`, default `on`): bills per request that reaches the
  shield from another region; `-c gatewayOriginShield=off` on a workstation
  deploy turns it off (`deploy.yml` reads no repository variable for it yet) —
  see `infra/README.md` for the measurement and current price.

## Pending manual step: registry dispatch (not done by this task)

The Portolan registry repository is meant to send a `repository_dispatch`
event of type `registry-export-updated` to this repository (consumed by
`.github/workflows/sync.yml`), the same way it already dispatches to other
consumers. Wiring that up means changing the registry repository's own
workflow, which is a different repository and needs its owner's approval —
it has **not** been attempted here. Until it exists, `sync.yml` still runs
on its nightly cron, on `push` to `main` touching `sources/**`/`sync/**`,
and via `workflow_dispatch`, so a registry update is picked up by the next
nightly run at the latest.
