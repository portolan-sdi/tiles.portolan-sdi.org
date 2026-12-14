# infra

AWS CDK (TypeScript) app for `tiles.portolan-sdi.org` — phases 0-1 only
(everything through vector tiles + basemaps). Nothing here is deployed by
this task: it is designed to synthesize offline and be covered by
`aws-cdk-lib/assertions` tests.

## Stacks

| Stack                       | Region                         | Contents                                                                                                                                                                            |
| --------------------------- | ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DnsStack`                  | us-west-2                      | Public hosted zone (retained), CAA records, NS output                                                                                                                               |
| `EdgeStack`                 | us-east-1                      | ACM certificate (DNS-validated), WAFv2 web ACL (CLOUDFRONT scope)                                                                                                                   |
| `DataStack`                 | us-west-2                      | Site bucket (retained, versioned), log bucket (retained)                                                                                                                            |
| `ComputeStack`              | us-west-2                      | `pmtiles-gateway` Lambda (home region), its function URL, log group, alarms                                                                                                         |
| `GatewayStack-<region>`     | each non-home `gatewayRegions` | One per non-home region: the same `pmtiles-gateway` Lambda/function URL, reading the gateway manifest cross-region from the home-region site bucket (multi-region gateway plan, D1) |
| `RasterizerStack`           | us-west-2                      | `portolan-rasterizer` ECR repository (always, so it's safe to deploy with no image ever pushed); the chiitiler+shim Lambda, its function URL and three self-contained alarms, added only once `rasterizerImageTag` is set (Phase 2 `/rendered`, Task 9) |
| `RasterDataStack`           | us-west-2                      | `portolan-raster-data` ECR repository (always, same "safe to deploy with no image ever pushed" shape as `RasterizerStack`); the titiler+Lambda Web Adapter Lambda, its function URL and three self-contained alarms, added only once `rasterDataImageTag` is set (Phase 3 `/raster`, Task 11/13) |
| `CdnStack`                  | us-west-2                      | The one CloudFront distribution, OAC grants, viewer-request and viewer-response Functions, the routing KeyValueStore, DNS aliases, (only once BOTH `renderedRouting=on` and `rasterizerImageTag` is set) the `/rendered/*` behaviour routing at `RasterizerStack`'s function URL, and (only once BOTH `rasterRouting=on` and `rasterDataImageTag` is set) the `/raster/*` behaviour routing at `RasterDataStack`'s function URL |
| `OpsStack`                  | us-west-2                      | Alerts SNS topic, AWS Budget, distribution-level CloudWatch alarms (including rasterizer and raster-data spend tripwires -- docs/runbook/operations.md, "Alarms")                              |
| `OidcStack`                 | us-west-2                      | GitHub OIDC provider + `gha-deploy` / `gha-sync` / `gha-plan` roles                                                                                                                 |
| `RegionProbeStack-<region>` | every `gatewayRegions` entry   | One per region, **including the home region**: a stdlib-only Lambda the sync job invokes to time reads of archive URLs from that region (multi-region gateway plan, D4)             |

Deploy order (also see "Bootstrap and deploy" below): `DnsStack` →
`EdgeStack` → `DataStack` → `ComputeStack` → `GatewayStack-<region>` /
`RegionProbeStack-<region>` (every region) → `RasterizerStack` →
`RasterDataStack` → `CdnStack` → `OpsStack`. This is also `deploy.yml`'s
own step order (Task 13 inserts `RasterDataStack`'s own repo-only guard,
image build/push and tag-carrying deploy in the same two-deploy shape as
`RasterizerStack`'s, strictly after `RasterizerStack`'s and strictly
before `CdnStack`'s -- see `scripts/tests/test-deploy-raster-data-step.sh`),
which deploys the regional gateway and probe stacks, THEN, ONLY WHEN THE
`portolan-rasterizer` ECR REPOSITORY DOES NOT YET EXIST (an
`aws ecr describe-repositories` check guards it -- C1 round 2, final
review), deploys `RasterizerStack` a FIRST time with no image tag at all
("Pre-create the rasterizer ECR repository") so the repository exists
before anything tries to push to it (ECR never auto-creates one on
`docker push`) -- THEN builds and pushes the rasterizer image, THEN
deploys `RasterizerStack` a SECOND time with that image's tag (this is
the deploy that actually creates/updates the Lambda).
**The guard on the first deploy is load-bearing, not an optimization:**
once the Lambda exists, `cdk deploy RasterizerStack` with no image tag is
NOT a no-op -- CloudFormation converges the live stack down to whatever
that bare template describes (repository only, no Lambda/function URL/
alarms), which would delete the already-deployed Lambda on every single
push after the first one if this step ran unconditionally. Skipping the
first deploy once the repository already exists leaves the live stack
exactly as the second (tag-carrying) deploy last left it.
`RasterizerStack` has no CDK dependency on anything after it in
this list (nothing references it back except `CdnStack`, for
`functionUrl`, and `OidcStack`, for the ECR repository's ARN -- both
deployed later), so either of its two deploys could equally well run any
time before `CdnStack` -- `deploy.yml`'s particular placement is a
workflow-authoring choice, not something a CDK dependency requires; only
the ORDER relative to the image push (repository must exist before the
push; the Lambda-creating deploy must happen after it) is load-bearing.
`GatewayStack-<region>`, `RasterizerStack` and `RasterDataStack` must all
deploy before `CdnStack`: `CdnStack` reads each `GatewayStack-<region>`'s
Lambda function URL through CDK's cross-region reference machinery to
build that region's origin, and reads `RasterizerStack`'s and
`RasterDataStack`'s function URLs as plain, same-region references (all
three deploy into `COMPUTE_REGION`) to build the `/rendered/*` and
`/raster/*` origins respectively. `RegionProbeStack-<region>` has no such
dependency (nothing references it back) but is deployed in the same step
for simplicity.

`RasterDataStack` mirrors `RasterizerStack`'s own "no CDK dependency on
anything after it in this list" shape exactly (nothing references it
back except `CdnStack`, for `functionUrl`, and `OidcStack`, for the ECR
repository's ARN -- both deployed later) -- **unlike** `RasterizerStack`,
though, its repo-only fail-closed guard (`aws ecr describe-repositories`,
skip on success, deploy only on `RepositoryNotFoundException`, `::error::`
+ exit 1 on anything else) shipped from day one (Task 13), not as a
round-2/round-3 hotfix after an unguarded first version had already run
in production -- Task 11's own review flagged exactly this gap ahead of
time.

`OidcStack` is deployed separately, by hand (see below) -- never by
`deploy.yml`. **Sequencing note, the same chicken-and-egg Phase 2 hit
(see "Why a wrapper" and the rasterizer's own ECR-guard history above):**
`OidcStack`'s `PushRasterDataImage` statement (`lib/oidc-stack.ts`)
references `rasterData.repository.repositoryArn`, a cross-stack
reference to a CloudFormation export `RasterDataStack` only produces
once it has been deployed at least once. Redeploying `OidcStack` by hand
with `--exclusively` (as the command below does, deliberately, to never
touch any other stack) BEFORE `RasterDataStack` has ever been deployed
fails to resolve that export. Deploy `RasterDataStack` (repo-only is
enough -- no image tag required) FIRST, THEN redeploy `OidcStack`.

**The real first-run story (final review, I3).** This is not theoretical:
it is exactly what the FIRST `deploy.yml` run after this phase's code
merges hits, in this order --

1. `deploy.yml`'s "Pre-create the raster-data ECR repository
   (RasterDataStack, no image)" step runs `aws ecr describe-repositories`,
   gets `RepositoryNotFoundException` (the repository has never existed),
   and deploys `RasterDataStack` repo-only -- this succeeds unconditionally
   (no dependency on `OidcStack`), and the `portolan-raster-data` ECR
   repository, and the CloudFormation export `OidcStack`'s policy needs,
   now exist for the first time.
2. The very next step, "Build and push the raster-data image", runs
   `docker push` as the `gha-deploy` role -- but that role's LIVE policy
   (whatever `OidcStack` was last deployed with, by hand, before this
   phase's code ever existed) has no `PushRasterDataImage` statement
   naming this repository yet. The push fails `AccessDenied`.
3. An administrator runs `scripts/cdk.sh deploy OidcStack --exclusively`
   (see "Deploying OidcStack" below) -- `rasterData.repository.repositoryArn`
   now resolves (step 1 already created it), so this redeploy picks up
   `PushRasterDataImage`'s own statement for the first time.
4. Re-running `deploy.yml` (or just re-running the failed job) now
   succeeds: the repository already exists (step 1 is a no-op the second
   time), and the push in step 2 now has the permission step 3 just
   granted.

Every later `deploy.yml` run is unaffected -- this sequence is a one-time
cost of the first run after this phase's code merges, not a recurring
step.

### Why the A/AAAA records and the gateway function URL live where they do

Two deliberate departures from a literal stack-per-bullet reading of the task
brief, both to avoid a hard CloudFormation cross-stack dependency cycle
(`cdk synth` refuses to resolve one; see each file's module comment for the
full reasoning):

- The A and AAAA alias records point at the distribution, so creating them in
  `DnsStack` would make `DnsStack` depend on `CdnStack`. But `EdgeStack`
  already depends on `DnsStack` (to DNS-validate the certificate), and
  `CdnStack` depends on `EdgeStack` (for that certificate and the WAF ACL).
  `DnsStack -> CdnStack -> EdgeStack -> DnsStack` would be a cycle, so the
  alias records are created in `CdnStack` instead (`lib/cdn-stack.ts`).
- The gateway's function URL is still defined in `ComputeStack`, as the brief
  asks. `aws-cdk-lib@2.278.0`'s `S3BucketOrigin.withOriginAccessControl()`
  grants bucket access by writing a resource policy into the _bucket's own_
  stack - which would make `DataStack` depend on `CdnStack`'s distribution
  ARN while `CdnStack` already depends on `DataStack` for the bucket. To
  avoid that specific cycle, `CdnStack` imports the site bucket via
  `Bucket.fromBucketAttributes()` before handing it to the OAC origin helper,
  and (since CDK deliberately treats an imported bucket's policy as
  unmanaged) adds the equivalent bucket policy statement itself, scoped to
  `CdnStack`. The Lambda function URL origin does not have this problem -
  `FunctionUrlOrigin.withOriginAccessControl()`'s invoke-permission grants are
  scoped to the Distribution's own stack already - so the real `ComputeStack`
  Lambda and function URL are used as-is.

## Context (`cdk.json`, override with `-c key=value`)

| Key                          | Default                                                         | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ---------------------------- | --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `account`                    | `REPLACE_WITH_AWS_ACCOUNT_ID` (invalid)                         | **Required.** Synth fails with a clear error until a real 12-digit account id is passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `domainName`                 | `tiles.portolan-sdi.org`                                        |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `alertEmail`                 | `REPLACE_WITH_ALERT_EMAIL@example.invalid` (invalid)            | **Required.** Subscribed to the ops SNS topic and the AWS Budget. Synth fails with a clear error until a real address is passed. In `deploy.yml`, this comes from the `ALERT_EMAIL` repository **secret** (not a variable -- see README.md, "repository secrets"), since repository variables are unmasked in this public repo's Actions logs.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `githubRepo`                 | `portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127`      | Used in the OIDC trust conditions, in whichever form matches GitHub's `sub` claim for this repo -- see "GitHub OIDC trust uses the repository's immutable subject" below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `monthlyBudgetUsd`           | `300`                                                           | Account-wide; not filtered by cost allocation tag (those are opt-in and not retroactive, which could leave the budget silently blind to untagged spend).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `gatewayAssetPath`           | `../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip` | Rust Lambda zip, owned by a different task. If missing, `ComputeStack` uses a placeholder package (prints a warning) so synth and tests work without a Rust build.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `gatewayReservedConcurrency` | unset                                                           | **With no value, the gateway Lambda has no concurrency ceiling of its own** (account default). It **cannot be set while the account's Lambda concurrency limit is 10** (a reservation always needs 10 unreserved, so any value here would fail every `ComputeStack` deploy). Once the quota increase is granted, this is a named pre-launch step: set it (e.g. `-c gatewayReservedConcurrency=50`, or `GATEWAY_RESERVED_CONCURRENCY=50` for `deploy.yml`, see below). `0` is a legal value and is the documented kill switch (no gateway invocations at all) — never silently reached from an empty value (`config.ts` rejects one). `infra/cdk.json` deliberately has no default for this key. **This one value deploys to EVERY region's gateway Lambda** (`ComputeStack` in the home region, `GatewayStack-<region>` in every other one — both read the same `config.gatewayReservedConcurrency`), and the Lambda concurrency quota it needs headroom against is set PER REGION, never account-wide — adding a new `gatewayRegions` entry while this is already set means that region's own quota must independently have enough unreserved concurrency, or its `GatewayStack-<region>` deploy fails even though every other region is fine (see `docs/runbook/operations.md`, "Adding a gateway region").                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `rateLimitAction`            | `block`                                                         | What the WAF per-IP rate rule (3,000 requests/5 min, `EdgeStack`) does once hit: `block` returns a 429 with a JSON body; `count` only observes (blocks nothing). Default `block` — decided by the user on 2026-11-27, in place of the approved plan's observe-first `count` default. `-c rateLimitAction=count` (or `RATE_LIMIT_ACTION=count` for `deploy.yml`) switches to observing only. Any other value is a synth error.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `gatewayOriginShield`        | `on`                                                            | Whether CloudFront Origin Shield (`CdnStack`, in `COMPUTE_REGION` i.e. `us-west-2`) sits in front of the gateway's Function URL origin. Issue #4 measured ~480ms on every cold-tile request from a distant edge that is not Lambda time, while a request over an already-open connection to the same Function URL costs one round trip; the likely cause is CloudFront opening a fresh TCP+TLS connection to that origin (its keep-alive defaults to 5s); this is paired with a 60s origin keep-alive (CloudFront's maximum without a quota increase, always on regardless of this key). Origin Shield bills per request that reaches the shield from a different region: $0.0075 per 10,000 HTTPS requests for the United States shield region, which covers `us-west-2` (see [CloudFront pricing](https://aws.amazon.com/cloudfront/pricing/pay-as-you-go/), checked 2026-12-02). `-c gatewayOriginShield=off` on a workstation deploy turns it off without a code change; `deploy.yml` does not read a repository variable for it yet (one can be added through `scripts/ci-cdk-context.sh` once that script is on `main`). Never applied to the S3 site origin. Any other value is a synth error. Applied per-region to the regional gateway origins too, but only when the region also appears in `lib/origin-shield-regions.ts`'s measured support table -- a `gatewayRegions` entry outside that table (e.g. `af-south-1`) simply gets no Origin Shield, never a synth error. |
| `gatewayRegions`             | `["us-west-2", "eu-central-1"]`                                 | **D1 of the multi-region gateway plan: the single ordered list everything else derives from, and (review fix round 1, R1) its ONLY source -- there is no repository variable for it.** `[0]` is the home region and must equal `COMPUTE_REGION` (`us-west-2`); every other entry gets its own `GatewayStack-<region>` and a `gateway-<region>` CloudFront origin. At most 6 entries total (`MAX_GATEWAY_REGIONS` in `lib/config.ts` -- the viewer-request Function must stay under its 10 KB code-size limit). Accepts a JSON array (`cdk.json`'s own form, the only form ever used in practice -- `deploy.yml` passes no `-c gatewayRegions=...` of its own) or a comma-separated string (the `-c gatewayRegions=us-west-2,eu-central-1` CLI form, useful for an ad hoc workstation synth/diff only). `sync.yml` reads this exact committed file directly (`.context.gatewayRegions`, via `jq`) for its own `--gateway-regions` build argument, so a deploy and a sync run always read the one committed list, never two values that could drift apart. See `docs/runbook/operations.md`, "Adding a gateway region" / "Removing a gateway region".                                                                                                                                                                                                                                                                                                                                  |
| `gatewayRouting`             | `on`                                                            | Kill switch for the viewer-request Function's KeyValueStore lookup (multi-region gateway plan, D4): `on` consults the store and may route a `/vector/*` or `/basemaps/tiles/*` request to a non-home region; `off` skips the lookup entirely and every request goes to the home region, which serves every tileset correctly (D2) -- just without the latency win. Does not affect which regions get stacks, only which one serves a request. `-c gatewayRouting=off`, or `GATEWAY_ROUTING=off` as a `deploy.yml` repository variable (read by `scripts/ci-cdk-context.sh`). Emptying the KeyValueStore has the same effect without a redeploy -- see `docs/runbook/operations.md`, "Routing kill switch". Any other value is a synth error.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `rasterizerImageTag`         | unset                                                           | **The first of the two rollout switches (Phase 2 `/rendered`, Task 9/12).** Tag (or digest) of the image in the `portolan-rasterizer` ECR repository to deploy as the rasterizer Lambda. Unset/empty (the default): `RasterizerStack` creates the ECR repository only -- no function, no function URL, no alarms -- safe to deploy at any time, even with no image ever pushed. `deploy.yml` always sets this to the commit SHA of the image it just built and pushed (`RASTERIZER_IMAGE_TAG`, never `latest`) on every run, independent of `renderedRouting` -- see "The rasterizer rollout" below. Must match `/^[A-Za-z0-9._-]{1,128}$/` or synth fails.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `renderedRouting`            | `off`                                                           | **The second rollout switch.** Whether `CdnStack` routes `/rendered/*` at the rasterizer's function URL (`on`) or not at all (`off`, the default -- no behaviour is added to the distribution, see "RasterizerStack"/"CdnStack" in the Stacks table above). Independent of `rasterizerImageTag`: together they let the image be deployed and smoke-tested (direct `aws lambda invoke`, never through CloudFront) before any real traffic reaches it. `-c renderedRouting=on` requires `rasterizerImageTag` to also be set (routing at an image that was never deployed is a synth error); `-c renderedRouting=off`, or the `RENDERED_ROUTING` `deploy.yml` repository variable, is the documented panic switch -- see `docs/runbook/operations.md`, "Pull the rasterizer breaker". Any other value is a synth error.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `rasterizerReservedConcurrency` | unset                                                       | **C2 (final review): omitted by default, mirroring the gateway's own `gatewayReservedConcurrency` exactly** (unlike the rest of this row's history before that fix, this is no longer set unconditionally). **It cannot be set while the account's Lambda concurrency limit is 10** (any reservation needs 10 unreserved, so a value here would fail every `RasterizerStack` deploy once `rasterizerImageTag` is set). Until the quota increase is granted, the ACTIVE controls against a runaway rasterizer are the `RenderedRateLimitPerIp` WAF rule (`EdgeStack`) and the `HourlyRasterizerInvocationsAlarm`/`RasterizerErrorsAlarm`/`RasterizerThrottlesAlarm`/`RasterizerP99DurationAlarm` alarms, not a concurrency ceiling -- see "The rasterizer rollout" below. Once granted, this is a named pre-launch step, the same shape as `gatewayReservedConcurrency`'s. `0` is a legal value and throttles every invocation to nothing -- the tighter, cost-focused half of the panic switch above, but NOT durable across an ordinary `deploy.yml` run, since no repository variable passes this context value through `scripts/ci-cdk-context.sh` today (see `docs/runbook/operations.md`, "Pull the rasterizer breaker" for the exact caveat and commands). `infra/cdk.json` deliberately has no default for this key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `rasterizerMemoryMb`         | `1536`                                                          | Memory, in MB, for the rasterizer Lambda (must be an integer 128-10,240). Paired with `rasterizerReservedConcurrency` in the cost ceiling below ("The rasterizer rollout").                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `rasterDataImageTag`         | unset                                                           | **The first of raster-data's two rollout switches (Phase 3 `/raster`, Task 11/13), mirroring `rasterizerImageTag` exactly.** Tag (or digest) of the image in the `portolan-raster-data` ECR repository to deploy as the raster-data Lambda. Unset/empty (the default): `RasterDataStack` creates the ECR repository only -- no function, no function URL, no alarms -- safe to deploy at any time, even with no image ever pushed. `deploy.yml` always sets this to the commit SHA of the image it just built and pushed (`RASTER_DATA_IMAGE_TAG`, never `latest`) on every run, independent of `rasterRouting` -- see "The raster-data rollout" below. Must match `/^[A-Za-z0-9._-]{1,128}$/` or synth fails.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `rasterRouting`              | `off`                                                           | **The second rollout switch.** Whether `CdnStack` routes `/raster/*` at raster-data's function URL (`on`) or not at all (`off`, the default -- no behaviour is added to the distribution, see "RasterDataStack"/"CdnStack" in the Stacks table above). Independent of `rasterDataImageTag`: together they let the image be deployed and smoke-tested (direct `aws lambda invoke`, never through CloudFront) before any real traffic reaches it. `-c rasterRouting=on` requires `rasterDataImageTag` to also be set (routing at an image that was never deployed is a synth error); `-c rasterRouting=off`, or the `RASTER_ROUTING` `deploy.yml` repository variable, is the documented panic switch -- see `docs/runbook/operations.md`, "Pull the raster-data breaker". Any other value is a synth error.                                                                                                                                                                                                                                                                                                                                                                                       |
| `rasterDataReservedConcurrency` | unset                                                        | **Mirrors `rasterizerReservedConcurrency` exactly, for the same reason: omitted by default.** It cannot be set to a positive value while the account's Lambda concurrency limit is 10 (any reservation needs 10 unreserved, so a value here would fail every `RasterDataStack` deploy once `rasterDataImageTag` is set) -- `0` is the one exception (reserving 0 leaves all 10 unreserved) and is the documented kill switch, see `docs/runbook/operations.md`, "Pull the raster-data breaker". Until the quota increase is granted, the ACTIVE controls against a runaway raster-data Lambda are the `RasterRateLimitPerIp` WAF rule (`EdgeStack`) and the `HourlyRasterDataInvocationsAlarm`/`RasterDataErrorsAlarm`/`RasterDataThrottlesAlarm`/`RasterDataP99DurationAlarm` alarms, not a concurrency ceiling -- see "raster-data's cost ceiling" below. Once granted, this is a named pre-launch step, the same shape as `gatewayReservedConcurrency`'s. `infra/cdk.json` deliberately has no default for this key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `rasterDataMemoryMb`         | `3008`                                                          | Memory, in MB, for the raster-data Lambda (must be an integer 512-10,240 -- a narrower floor than `rasterizerMemoryMb`'s 128, since Task 1 measured real per-tile reads, Zarr especially, that need more headroom than the rasterizer's own renders -- see `docs/runbook/operations.md`, "A Zarr tile is slow or OOMs"). Paired with `rasterDataReservedConcurrency` in "raster-data's cost ceiling" below. No `deploy.yml` repository variable reads this; `deploy.yml` always deploys with `infra/cdk.json`'s committed default unless that file itself is changed, so raising it today is a workstation-only `-c rasterDataMemoryMb=<N>` redeploy (see `docs/runbook/operations.md`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |

Every resource is tagged `project=portolan-tiles` (applied once, at the `App` level, in `lib/build-app.ts`).

### The rasterizer rollout: two independent switches, and its cost ceiling

Phase 2's `/rendered` route ships behind two independent CDK context
switches, not one, so the image can be built, pushed and smoke-tested
(direct `aws lambda invoke` against the function URL, bypassing
CloudFront entirely) before any real viewer traffic can reach it:

1. **`rasterizerImageTag`** (read by `RasterizerStack`) -- unset/empty
   means the stack creates only the `portolan-rasterizer` ECR repository;
   set, it also creates the Lambda, its function URL (`AuthType
   AWS_IAM`, reachable only through CloudFront OAC -- `docs/contracts.md`
   §14) and three self-contained CloudWatch alarms. `deploy.yml` sets
   this on every run (the commit SHA of the image it just built and
   pushed), so in practice the image is redeployed -- dark, with no route
   pointing at it -- on every ordinary `infra/`/`edge/`/`engines/` change.
2. **`renderedRouting`** (read by `CdnStack`) -- `off` (the default) means
   `CdnStack` adds no `/rendered/*` behaviour at all, even once the
   function exists; `on` wires it to `RasterizerStack`'s function URL.
   `config.ts` refuses `renderedRouting=on` with no `rasterizerImageTag`
   at synth time, so the pair can never go live half-wired.

Rolling `/rendered` out for the first time is therefore: deploy with the
image tag set and routing still `off` (confirm the function renders
correctly when invoked directly, and that it answers 403 when the
function URL is called directly without CloudFront's signature), THEN
flip `renderedRouting=on` and redeploy `CdnStack` (see Task 12's own
rollout evidence log,
`.superpowers/sdd/2026-12-05-phase-2-compat-layer/rollout-rendered.md`
-- not yet written as of this writing; Task 12 is controller-run and
parked, see `docs/runbook/operations.md`'s "Phase 2 end-to-end check" --
for the exact gate-by-gate verification this project plans to record).
Reversing that order -- wiring the route before the image has been
smoke-tested -- is exactly what the independence of the two switches
exists to prevent.

**Cost ceiling -- C2 (final review): there is no concurrency-reservation
ceiling by default.** Earlier drafts of this section described
`rasterizerReservedConcurrency = 6` as a hard safety ceiling, but that
value is **unreachable in this account as deployed**: the account's
Lambda concurrent-executions quota is still 10 (as of this writing), any
reservation needs 10 unreserved, and 6 reserved + 10 unreserved is 16 --
CloudFormation rejects the deploy outright (`UnreservedConcurrentExecution
below its minimum value of [10]`). So `rasterizerReservedConcurrency` is
now omitted by default (mirroring `gatewayReservedConcurrency` exactly --
see the context table above), and the rasterizer Lambda has **no
concurrency ceiling of its own** until an operator explicitly sets one.

Until the quota increase is granted (see "Manual steps outside CDK"
below), the ACTIVE controls against a runaway rasterizer -- financially
and operationally -- are:

- The `RenderedRateLimitPerIp` WAF rule (600 requests/5 min per IP,
  scoped to `/rendered/` only, `EdgeStack`), which caps any single client.
- `OpsStack`'s `HourlyRasterizerInvocationsAlarm` and the two hourly spend
  alarms (see `docs/runbook/operations.md`, "Alarms"), plus
  `RasterizerStack`'s own self-contained `RasterizerErrorsAlarm`/
  `RasterizerThrottlesAlarm`/`RasterizerP99DurationAlarm`, which page
  `alertEmail` well before a cost incident is large.
- The two-switch rollout itself (`rasterizerImageTag`/`renderedRouting`)
  and the panic switches in `docs/runbook/operations.md`, "Pull the
  rasterizer breaker" (`renderedRouting=off` is the durable one;
  `rasterizerReservedConcurrency=0` is immediate but does not survive the
  next ordinary `deploy.yml` run, same caveat as before this fix).

None of these is a hard mathematical ceiling the way a reserved
concurrency value is -- that is the honest state of this account today,
not a design choice. Once the Lambda concurrency quota increase is
granted, set `rasterizerReservedConcurrency=<N>` (same mechanism as
`gatewayReservedConcurrency`) to restore a hard ceiling. For reference,
at the account's current quota a value high enough to be useful would
still need to leave 10 unreserved; for example, with a 50-execution quota
(the same figure used as the gateway's own post-quota-increase example),
`rasterizerReservedConcurrency=40` at `rasterizerMemoryMb = 1536` (1.5 GB)
bounds a saturated renderer running flat out for a whole month at roughly:

```
40 reservations × 1.5 GB × 2.59 Ms/month × $0.0000166667/GB-s ≈ $2,592/month
```

using the **x86_64** GB-second price, not the cheaper arm64/Graviton one
`docs/plan.md`'s own cost-ceiling note uses -- `rasterizer-stack.ts` sets
`architecture: lambda.Architecture.X86_64` (`linux/amd64`, matching the
`engines/rasterizer/Dockerfile` base image), unlike the gateway Lambda,
which is arm64. That number is far above the project's $300/month design
budget (`docs/plan.md`, "Budget") precisely because it is a worst-case
mathematical ceiling, not a target -- pick the smallest value that still
gives the rollout headroom, and let the WAF rule and the alarms above do
the actual, practical cost control.

### raster-data's cost ceiling, and why the combined ceiling exceeds $300 (Task 12)

`RasterDataStack` (Task 11) ships behind the same two-independent-switch
shape as the rasterizer -- `rasterDataImageTag` (repository-only until
set) and `rasterRouting` (the `/raster/*` behaviour itself, `CdnStack`,
Task 12) -- and the same "no reserved-concurrency ceiling by default"
state, for the identical reason: the account's Lambda concurrent-
executions quota is still 10, and any reservation needs 10 unreserved.
Until that quota increase is granted, the ACTIVE controls against a
runaway raster-data Lambda are the `RasterRateLimitPerIp` WAF rule (300
requests/5 min per IP, scoped to `/raster/` only, half the rasterizer's
600 -- a COG/Zarr tile costs more to produce than a rendered one),
`OpsStack`'s `HourlyRasterDataInvocationsAlarm` (10,000/hour, half the
rasterizer's 20,000) and `RasterDataThrottlesSpendAlarm`/
`RasterDataP99DurationSpendAlarm`, plus `RasterDataStack`'s own
self-contained `RasterDataErrorsAlarm`/`RasterDataThrottlesAlarm`/
`RasterDataP99DurationAlarm`, and the two-switch rollout itself
(`rasterDataImageTag`/`rasterRouting=off` is the durable panic switch).

**The documented ceiling, once the quota lands** (Global Constraints,
`docs/superpowers/plans/2026-12-06-phase-3-raster.md`): at **1,536 MB
arm64 with reserved concurrency 3**, a saturated month is 3 × 1.5 GB ×
2,592,000 s × $0.0000106667/GB-s ≈ **$124**; at **2,048 MB × 3** ≈
**$166**; at **3,008 MB × 2** ≈ **$162** -- all using the cheaper
arm64/Graviton GB-second price (`raster-data-stack.ts` sets
`architecture: lambda.Architecture.ARM_64`, unlike the rasterizer's own
x86_64), unlike the rasterizer's $310-389 figure above.

**Phase 2's rasterizer already carries a ≈$310-389 theoretical ceiling
on its own** (see above), so **the two breakers together exceed the
project's $300/month design ceiling** (`docs/plan.md`, "Budget") the
moment both reserved-concurrency values are ever set at the same time.

**Ruling (Task 14 Gate D, pre-execution; `.superpowers/sdd/
2026-12-06-phase-3-raster/progress.md`):** document this honestly, do
not fix it by lowering concurrency pre-emptively. The alternative Gate D
also considered -- lowering the rasterizer's reserved concurrency to 4
(≈$207, leaving headroom under $300 combined with raster-data's smallest
option) -- was NOT taken. The $300/month `AWS Budget` (`OpsStack`) stays
the backstop (alerts at 50/80/100% of actual spend, "Where costs show
up" below), and `rasterDataReservedConcurrency`/`rasterizerReservedConcurrency`
both stay unset (no ceiling of their own) until the Lambda concurrency
quota increase lands -- at which point setting either is a deliberate,
separate operator decision, not a default this stack chooses for you.
Until then, the WAF rules and alarms above are the only practical,
day-to-day cost control for either Lambda.

### The raster-data rollout (Task 14 -- executed 2026-12-08)

**Status: done, and live.** Task 14 was parked when this section was first
written (2026-12-07, "stop at push + PR unless the user says otherwise"),
and was executed the next day: the image was deployed dark, smoke-tested by
direct `aws lambda invoke` (Italy z18 Zarr tile 200 in 11.3 s, 477 MB used,
886 MB peak across the Italy/FTW-predictions/COG-mosaic smoke set, 7.4 s
cold init -- the measurement that raised `rasterDataMemoryMb` to `3008`,
commit `36ded84`), and `RASTER_ROUTING` was then set to `on` with
`CdnStack` redeployed. `/raster/*` serves real tiles today, and
`scripts/phase3-check.sh` passes against production (57 checks, 0 failures,
verified 2026-12-14), the COG, mosaic and all three Zarr stores included.
The numbered sequence below is kept as the procedure -- it is what a rerun,
a second engine, or a re-flip after "Pull the raster-data breaker" follows;
it mirrors "The rasterizer rollout" above exactly, substituting
raster-data's own names.

1. **Deploy with the image tag set and routing still `off`.** An ordinary
   `deploy.yml` run on `main` already does the first half of this on
   every push touching `infra/**`/`edge/**`/`engines/**`: it builds and
   pushes the `portolan-raster-data` image, tags it with the commit SHA,
   and deploys `RasterDataStack` with that tag (`RASTER_DATA_IMAGE_TAG`)
   -- `rasterRouting` stays `off` (the default `RASTER_ROUTING` repository
   variable), so the function exists, dark, with no CloudFront behaviour
   pointing at it.
2. **Smoke-test the function directly, bypassing CloudFront entirely**
   (`aws lambda invoke`, same approach as the rasterizer's own rollout
   evidence log is meant to record -- not yet written for either engine
   as of this writing). A real tile or `info` request confirms the
   container boots, Lambda Web Adapter is proxying to the app, and the
   manifest loaded. Include one **Italy z18 tile** in this smoke test and
   read CloudWatch's `memory_utilization` afterwards: the `1536` MB
   default has never been measured against that ~1 GiB single-read worst
   case (no Docker was available pre-merge), and >~80% utilization means
   bump `rasterDataMemoryMb` to `3008` before flipping routing on (see
   `docs/runbook/operations.md`, "A Zarr tile is slow or OOMs"); separately, a plain unsigned HTTP request straight
   at the function URL (`curl`, no SigV4) must come back `403` --
   `addFunctionUrl({ authType: lambda.FunctionUrlAuthType.AWS_IAM, ... })`
   (`raster-data-stack.ts`) means only a SigV4-signed request succeeds,
   and CloudFront's OAC grant is what signs on a viewer's behalf -- so
   this 403 is what proves the function URL cannot be reached by anyone
   who skips CloudFront, exactly as `RasterizerStack`'s own function URL
   already works today.
3. **Flip `rasterRouting=on` and redeploy `CdnStack`:**

   ```sh
   gh variable set RASTER_ROUTING --body on
   gh workflow run deploy.yml --ref main
   ```

   (or, from a workstation, `scripts/cdk.sh deploy CdnStack --exclusively
   -c alertEmail=<ADDR> -c rasterDataImageTag=<TAG> -c rasterRouting=on` --
   see "Every stack deploy must carry the same, complete context" below
   for why the full context must accompany this).
4. **Verify with `scripts/phase3-check.sh`** (`docs/runbook/operations.md`,
   "Phase 3 end-to-end check") against the live site, after a sync has
   published `manifest/raster.json` (the daily scheduled `sync.yml` run is
   enough; `manifest/*` is private, so a 404 on
   `https://tiles.portolan-sdi.org/manifest/raster.json` is the edge
   allowlist working as designed, not a missing manifest). The three Zarr
   checks additionally depend on the sel-pinned presets for the two FTW
   stores in `sources/overrides.yaml` -- the `ftw-overrides` branch, which
   **merged on 2026-12-08** (#26, `f33bfe4`/`cbff69e`), so those entries are
   on `main` and the three Zarr checks pass. The COG check
   (`global-data/ftw-raster-2024`) never had that dependency and is still
   the one to watch first.
5. **Reversing this order -- wiring the route before the image has been
   smoke-tested -- is exactly what the independence of the two switches
   exists to prevent.** If anything looks wrong at any step, use "Pull
   the raster-data breaker" above (`rasterRouting=off` is the durable
   choice) rather than pressing ahead.

### Why each regional gateway's invoke permission is scoped to `distribution/*`

`GatewayStack-<region>` grants `cloudfront.amazonaws.com` `lambda:InvokeFunctionUrl`
and `lambda:InvokeFunction` on its own gateway Lambda, with `sourceArn:
arn:aws:cloudfront::<account>:distribution/*` -- every distribution in this
account, not the one real distribution's exact ARN. This is deliberate, not
an oversight: naming the exact distribution would make `GatewayStack-<region>`
depend on `CdnStack` (for the distribution's ARN) while `CdnStack` already
depends on `GatewayStack-<region>` (for its Lambda function URL, via CDK's
cross-region reference machinery) -- a cycle `cdk synth` cannot resolve. The
account holds exactly one CloudFront distribution today, so the wildcard is
the cycle-free equivalent of scoping to it; see `lib/regional-gateway-stack.ts`'s
module comment for the exact `AWS::Lambda::Permission` shapes this mirrors.

## Site bucket contents the sync job must provide

Besides the generated documents listed in `docs/contracts.md` §8-9,
`CdnStack` expects one more object the sync job (a different task) must
publish: `errors/404.json`, a short JSON body - see "403 to 404" below.

### 403 to 404

The site bucket's execution role (via CloudFront's OAC grant) has only
`s3:GetObject`, deliberately not `s3:ListBucket` (see `lib/cdn-stack.ts`).
That means a request that passed the edge allowlist but has no matching
object gets S3's bare 403-Forbidden response, not a 404 - and that 403 body
is S3's XML error page, not JSON. `CdnStack`'s distribution remaps origin
403s to a real `404` using `responsePagePath: '/errors/404.json'`, cached
300s. (The pmtiles-gateway origin has its own real 404 logic per
`docs/contracts.md` §4 and never 403s for a missing tile, so this mapping
only matters for the site bucket.)

## Commands

```bash
pnpm install
pnpm test                               # jest + aws-cdk-lib/assertions, no AWS calls, no network
pnpm exec tsc --noEmit                  # type-check
pnpm lint                               # tsc --noEmit && prettier --check .
pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org   # dry-run synth; succeeds offline
```

`cdk synth` with no `-c account=...` or no `-c alertEmail=...`, and no real
value for either in `cdk.json`, fails immediately with an explanatory
error, by design.

## Bootstrap and deploy (not run by this task)

### Why a wrapper

Running `cdk` directly from a workstation (`pnpm exec cdk ... --profile
portolan-tiles`) was observed to fail with `NoCredentials: Need to perform
AWS calls for account <id>, but no credentials have been configured`, even
though `aws sts get-caller-identity --profile portolan-tiles` succeeded with
the same profile. The cause: the operator's `~/.aws/config` has an IAM
Identity Center `sso-session` whose name contains a space (quoted in the
section header). The AWS CLI resolves that profile without trouble; cdk's
own JavaScript config loader did not. `scripts/cdk.sh` works around this by
never passing `--profile` to cdk at all -- it exports short-lived
credentials from the AWS CLI (`aws configure export-credentials`) straight
into the `cdk` child process's environment instead. It supports only
short-lived (session) credentials: a profile backed by permanent IAM user
keys (no `AWS_SESSION_TOKEN`) is refused. Use it for every workstation
`cdk` command against the real account:

```bash
scripts/cdk.sh bootstrap aws://<ACCOUNT_ID>/us-west-2 -c alertEmail=<ADDR>
scripts/cdk.sh bootstrap aws://<ACCOUNT_ID>/us-east-1 -c alertEmail=<ADDR>
```

(`-c account=<ACCOUNT_ID>` is added automatically if the arguments don't
already supply it with `-c account=...`/`--context account=...` -- even
when an `aws://<ACCOUNT_ID>/<region>` argument is present, since that alone
doesn't supply the `account` context value `infra/lib/config.ts` requires.
Pass `--profile NAME` as the wrapper's first argument, or set
`$PORTOLAN_TILES_PROFILE`, to use a profile other than the default
`portolan-tiles`.)

Deploy order, each stack its own command so delegation can be checked
between `DnsStack` and `EdgeStack` (DNS validation of the certificate hangs
until it's live):

```bash
scripts/cdk.sh deploy DnsStack --exclusively -c alertEmail=<ADDR>
```

Then add the four NS records for `tiles` at the registrar (Spaceship) from
`DnsStack`'s `NameServers` output, and wait for delegation to propagate:

```bash
dig +short NS tiles.portolan-sdi.org @1.1.1.1
```

(repeat until this returns the same four name servers as the `NameServers`
output). Then the remaining stacks, in order:

```bash
scripts/cdk.sh deploy EdgeStack --exclusively -c alertEmail=<ADDR>
scripts/cdk.sh deploy DataStack --exclusively -c alertEmail=<ADDR>
```

`ComputeStack` requires `engines/pmtiles-gateway` to have been built first
(`cargo lambda build --release --arm64`, producing
`target/lambda/lambda/bootstrap.zip`) and `gatewayAssetPath` to point at
that real file; otherwise this deploys a non-functional placeholder:

```bash
scripts/cdk.sh deploy ComputeStack --exclusively -c alertEmail=<ADDR>
```

Then every `GatewayStack-<region>` and `RegionProbeStack-<region>` the
configured `gatewayRegions` declares (every non-home region needs its own
`cdk bootstrap` first -- see "Adding a gateway region" in
`docs/runbook/operations.md` -- or the deploy below fails with an
unbootstrapped-environment error):

```bash
scripts/cdk.sh deploy 'GatewayStack-*' 'RegionProbeStack-*' --exclusively -c alertEmail=<ADDR>
scripts/cdk.sh deploy CdnStack --exclusively -c alertEmail=<ADDR>
scripts/cdk.sh deploy OpsStack --exclusively -c alertEmail=<ADDR>  # needs a real, confirmable alertEmail
```

Once the account's Lambda concurrency quota increase is granted (see
"Manual steps outside CDK" below), add the gateway's own reserved
concurrency ceiling on a `ComputeStack` redeploy:

```bash
scripts/cdk.sh deploy ComputeStack --exclusively -c alertEmail=<ADDR> -c gatewayReservedConcurrency=50
```

`OidcStack` is deployed by an administrator with their own credentials (not
by `gha-deploy` itself: GitHub Actions never needs to bootstrap its own
trust). Re-run after any change to `githubRepo` or the account id -- and,
per the sequencing note under "Stacks" above, only after `RasterizerStack`
and `RasterDataStack` have each been deployed at least once (repo-only is
enough for either), since this stack's `PushRasterizerImage`/
`PushRasterDataImage` statements reference their ECR repositories' ARNs
as cross-stack exports:

```bash
scripts/cdk.sh deploy OidcStack --exclusively -c alertEmail=<ADDR>
```

#### GitHub OIDC trust uses the repository's immutable subject

This repository has GitHub's immutable subject claims turned on, so GitHub
mints every OIDC token's `sub` claim as `repo:owner@ownerId/name@repoId:...`
rather than `repo:owner/name:...`. `githubRepo`'s default
(`portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127`) matches that,
and `OidcStack`'s trust conditions only ever match the exact form this
context value takes. Trusting the immutable form (instead of the plain
`owner/name` form) means a renamed repository, or a deleted-and-recreated
repository or owner that reuses the same name, cannot assume these roles --
only the owner and repository IDs GitHub actually issued can. Read the
current value for any repo with
`gh api repos/OWNER/REPO/actions/oidc/customization/sub` (the
`sub_claim_prefix` field, minus its leading `repo:`). If this repository is
ever transferred or re-created, `githubRepo` must be updated and
`OidcStack` redeployed from a workstation (see the command above) before
CI can assume any of its three roles again.

**Every stack deploy must carry the same, complete context.** `cdk deploy
<Stack>` also resynthesizes and redeploys that stack's own dependency
stacks (printed in its log as "Including dependency stacks: ..."), using
whatever context _that_ command was given -- not what an earlier command
for a different stack passed. The first production deploy (2026-12-02)
hit this: only the `ComputeStack` and `EdgeStack` steps passed
`gatewayReservedConcurrency` / `rateLimitAction`, so every other stack's
deploy silently resynthesized those two with `cdk.json`'s defaults (no
concurrency ceiling, default `rateLimitAction`), removing a configured
spend control within seconds of it being set. `deploy.yml` now builds the
same context for every step from `scripts/ci-cdk-context.sh`.

**This is the one place "complete context" is spelled out; every other
mention of it in this file and in `docs/runbook/operations.md` points back
here.** It means every `-c` flag below whose value currently differs from
`infra/cdk.json`'s own committed default:

- `-c alertEmail=<ADDR>` -- always required (`cdk.json`'s own value is a
  deliberately invalid placeholder).
- `-c gatewayReservedConcurrency=<N>` -- required on every `ComputeStack`
  deploy once the quota increase has been granted and this has first been
  set (see the `gatewayReservedConcurrency` row above); `cdk.json` has no
  default for it at all. Today's production value is whatever
  `GATEWAY_RESERVED_CONCURRENCY` is currently set to for `deploy.yml`
  (`docs/runbook/operations.md`, "Repository variables these workflows
  read") -- omitting it from a workstation command that is NOT
  `--exclusively` silently reverts the gateway to no concurrency ceiling
  at all, the exact incident this section documents.
- `-c rateLimitAction=<value>` -- only if it has been changed from
  `cdk.json`'s own committed default (`block`).
- `-c gatewayRouting=<value>` / `-c gatewayOriginShield=<value>` -- only
  if toggled away from `cdk.json`'s own committed defaults (`on`, `on`).
- `gatewayRegions` needs no override on a real deploy: it is read from
  the committed `infra/cdk.json`, the one place that list lives (see
  "Background" above and `docs/runbook/operations.md`, "Adding a gateway
  region") -- never pass `-c gatewayRegions=...` here.
- `account` is added automatically by `scripts/cdk.sh` itself (see "Why a
  wrapper" above) -- never pass it by hand.

A `scripts/cdk.sh deploy <AnyStack>` that omits one of the above (that
currently differs from its `cdk.json` default) removes that setting too,
unless `--exclusively` is passed, as every per-stack example above
already does.

After the first deployment, a later redeploy of everything at once (cdk
diffs each stack and only touches what changed) can use the same complete
context as above -- there is no `--exclusively` to fall back on here,
since `--all` already names every stack explicitly, so this command is
exactly as exposed to a dropped flag as the incident this section fixes:

```bash
scripts/cdk.sh deploy --all -c alertEmail=<ADDR> -c gatewayReservedConcurrency=<N>
```

(`deploy.yml` itself does not use this wrapper: CI deploys stack-by-stack
with OIDC-vended credentials already in the job's environment, via a plain
`pnpm exec cdk deploy <Stack>` with no `--profile` at all -- there's no
profile-resolution problem to work around there. The wrapper is only for
running `cdk` from a workstation.)

Manual steps outside CDK:

- Create a `production` environment in the GitHub repository's settings
  (Settings -> Environments) and restrict its deployment branches to `main`.
  `deploy.yml`'s job declares `environment: production`, which makes GitHub
  mint the `gha-deploy` OIDC token's `sub` claim as
  `repo:<repo>:environment:production` (not `ref:refs/heads/main`) -
  `OidcStack` trusts exactly that subject, so deploys fail to assume
  `gha-deploy` until this environment exists.
- Delegate the four NS records at the registrar (see the `DnsStack`
  deployment step above).
- Subscribe to a CloudFront flat-rate plan (Pro, $15/month) once the
  managed-policy-only distribution has been validated against real traffic
  (see `docs/plan.md`, "Pricing"); this is a Billing Console action, not
  something CDK manages.
- Confirm the SNS email subscription and the AWS Budget email subscription
  (both send a confirmation link to `alertEmail`).
- **Pre-launch: request a Lambda concurrent-executions quota increase**
  (Service Quotas, `lambda` -> "Concurrent executions", in `us-west-2` --
  the quota is set PER REGION, and `ComputeStack`/`RasterizerStack`/
  `RasterDataStack` all deploy into `COMPUTE_REGION`, so one request
  covers all three) above the account default of 10. Until it's granted,
  none of `gatewayReservedConcurrency`, `rasterizerReservedConcurrency`
  (C2, final review -- it is now omitted by default for exactly this
  reason, see "The rasterizer rollout" above) or `rasterDataReservedConcurrency`
  (mirrors `rasterizerReservedConcurrency` exactly, see "raster-data's
  cost ceiling" above) can be set to a positive value: any reservation
  needs 10 unreserved, so a positive value for any of the three would
  fail its own stack's deploy, and all three Lambdas have no concurrency
  ceiling of their own in the meantime (`0` is the one exception for
  each -- the documented kill switch, never blocked by this quota). Once
  granted, set `GATEWAY_RESERVED_CONCURRENCY=50` as a repository variable
  (`deploy.yml`'s `ComputeStack` step) and, for a workstation deploy, pass
  `-c gatewayReservedConcurrency=50` via `scripts/cdk.sh` (see "Bootstrap
  and deploy" above); for the rasterizer and raster-data, `deploy.yml`
  does not yet read a repository variable for either
  `rasterizerReservedConcurrency` or `rasterDataReservedConcurrency` (see
  `docs/runbook/operations.md`, "Pull the rasterizer breaker" / "Pull the
  raster-data breaker" for the exact caveat), so pass
  `-c rasterizerReservedConcurrency=<N>` / `-c rasterDataReservedConcurrency=<N>`
  via `scripts/cdk.sh deploy RasterizerStack --exclusively` /
  `scripts/cdk.sh deploy RasterDataStack --exclusively` by hand instead.
