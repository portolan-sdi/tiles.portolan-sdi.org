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

## Kill switch

To stop the gateway from serving tiles immediately (for example, a bad
archive is causing 502s, or an upstream is being hammered):

```sh
aws lambda put-function-concurrency --profile portolan-tiles --region us-west-2 \
  --function-name pmtiles-gateway --reserved-concurrent-executions 0
```

This throttles every invocation of the gateway to nothing. CloudFront keeps
serving whatever it already has cached. For `/vector/*` (the mutable cache
policy in `docs/contracts.md` §4), that's `stale-if-error` kicking in once
`max-age` expires, serving the stale cached tile for up to 7 more days
instead of hitting the broken origin. For `/basemaps/tiles/*` (the immutable
policy), there is no `stale-if-error` — it doesn't need one: `max-age=31536000,
immutable` means CloudFront already treats every cached basemap tile as
valid for a full year regardless of origin health, so an already-cached
basemap tile just keeps being served as normal, not as a fallback. Either
way, viewers mostly see cached tiles continue to work, with only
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
