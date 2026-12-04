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
