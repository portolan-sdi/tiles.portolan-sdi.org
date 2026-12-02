# infra

AWS CDK (TypeScript) app for `tiles.portolan-sdi.org` — phases 0-1 only
(everything through vector tiles + basemaps). Nothing here is deployed by
this task: it is designed to synthesize offline and be covered by
`aws-cdk-lib/assertions` tests.

## Stacks

| Stack          | Region    | Contents                                                                          |
| -------------- | --------- | --------------------------------------------------------------------------------- |
| `DnsStack`     | us-west-2 | Public hosted zone (retained), CAA records, NS output                             |
| `EdgeStack`    | us-east-1 | ACM certificate (DNS-validated), WAFv2 web ACL (CLOUDFRONT scope)                 |
| `DataStack`    | us-west-2 | Site bucket (retained, versioned), log bucket (retained)                          |
| `ComputeStack` | us-west-2 | `pmtiles-gateway` Lambda, its function URL, log group, alarms                     |
| `CdnStack`     | us-west-2 | The one CloudFront distribution, OAC grants, viewer-request Function, DNS aliases |
| `OpsStack`     | us-west-2 | Alerts SNS topic, AWS Budget, distribution-level CloudWatch alarms                |
| `OidcStack`    | us-west-2 | GitHub OIDC provider + `gha-deploy` / `gha-sync` / `gha-plan` roles               |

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

| Key                          | Default                                                         | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ---------------------------- | --------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `account`                    | `REPLACE_WITH_AWS_ACCOUNT_ID` (invalid)                         | **Required.** Synth fails with a clear error until a real 12-digit account id is passed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `domainName`                 | `tiles.portolan-sdi.org`                                        |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `alertEmail`                 | `REPLACE_WITH_ALERT_EMAIL@example.invalid` (invalid)            | **Required.** Subscribed to the ops SNS topic and the AWS Budget. Synth fails with a clear error until a real address is passed. In `deploy.yml`, this comes from the `ALERT_EMAIL` repository **secret** (not a variable -- see README.md, "repository secrets"), since repository variables are unmasked in this public repo's Actions logs.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `githubRepo`                 | `portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127`      | Used in the OIDC trust conditions, in whichever form matches GitHub's `sub` claim for this repo -- see "GitHub OIDC trust uses the repository's immutable subject" below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `monthlyBudgetUsd`           | `300`                                                           | Account-wide; not filtered by cost allocation tag (those are opt-in and not retroactive, which could leave the budget silently blind to untagged spend).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `gatewayAssetPath`           | `../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip` | Rust Lambda zip, owned by a different task. If missing, `ComputeStack` uses a placeholder package (prints a warning) so synth and tests work without a Rust build.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `gatewayReservedConcurrency` | unset                                                           | **With no value, the gateway Lambda has no concurrency ceiling of its own** (account default). It **cannot be set while the account's Lambda concurrency limit is 10** (a reservation always needs 10 unreserved, so any value here would fail every `ComputeStack` deploy). Once the quota increase is granted, this is a named pre-launch step: set it (e.g. `-c gatewayReservedConcurrency=50`, or `GATEWAY_RESERVED_CONCURRENCY=50` for `deploy.yml`, see below). `0` is a legal value and is the documented kill switch (no gateway invocations at all) — never silently reached from an empty value (`config.ts` rejects one). `infra/cdk.json` deliberately has no default for this key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `rateLimitAction`            | `block`                                                         | What the WAF per-IP rate rule (3,000 requests/5 min, `EdgeStack`) does once hit: `block` returns a 429 with a JSON body; `count` only observes (blocks nothing). Default `block` — decided by the user on 2026-11-27, in place of the approved plan's observe-first `count` default. `-c rateLimitAction=count` (or `RATE_LIMIT_ACTION=count` for `deploy.yml`) switches to observing only. Any other value is a synth error.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `gatewayOriginShield`        | `on`                                                            | Whether CloudFront Origin Shield (`CdnStack`, in `COMPUTE_REGION` i.e. `us-west-2`) sits in front of the gateway's Function URL origin. Issue #4 measured ~480ms on every cold-tile request from a distant edge that is not Lambda time, while a request over an already-open connection to the same Function URL costs one round trip; the likely cause is CloudFront opening a fresh TCP+TLS connection to that origin (its keep-alive defaults to 5s); this is paired with a 60s origin keep-alive (CloudFront's maximum without a quota increase, always on regardless of this key). Origin Shield bills per request that reaches the shield from a different region: $0.0075 per 10,000 HTTPS requests for the United States shield region, which covers `us-west-2` (see [CloudFront pricing](https://aws.amazon.com/cloudfront/pricing/pay-as-you-go/), checked 2026-12-02). `-c gatewayOriginShield=off` on a workstation deploy turns it off without a code change; `deploy.yml` does not read a repository variable for it yet (one can be added through `scripts/ci-cdk-context.sh` once that script is on `main`). Never applied to the S3 site origin. Any other value is a synth error. |

Every resource is tagged `project=portolan-tiles` (applied once, at the `App` level, in `lib/build-app.ts`).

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
trust). Re-run after any change to `githubRepo` or the account id:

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

After the first deployment, a later redeploy of everything at once (cdk
diffs each stack and only touches what changed) can use:

```bash
scripts/cdk.sh deploy --all -c alertEmail=<ADDR>
```

(`deploy.yml` itself does not use this wrapper: CI deploys stack-by-stack
with OIDC-vended credentials already in the job's environment, via a plain
`pnpm exec cdk deploy <Stack>` with no `--profile` at all -- there's no
profile-resolution problem to work around there. The wrapper is only for
running `cdk` from a workstation.)

**Every stack deploy must carry the same, complete context.** `cdk deploy
<Stack>` also resynthesizes and redeploys that stack's own dependency
stacks (printed in its log as "Including dependency stacks: ..."), using
whatever context *that* command was given -- not what an earlier command
for a different stack passed. The first production deploy (2026-12-02)
hit this: only the `ComputeStack` and `EdgeStack` steps passed
`gatewayReservedConcurrency` / `rateLimitAction`, so every other stack's
deploy silently resynthesized those two with `cdk.json`'s defaults (no
concurrency ceiling, default `rateLimitAction`), removing a configured
spend control within seconds of it being set. `deploy.yml` now builds the
same context for every step from `scripts/ci-cdk-context.sh`; from a
workstation, a `scripts/cdk.sh deploy <AnyStack>` that omits
`-c gatewayReservedConcurrency=...` (or `-c rateLimitAction=...`) removes
that setting too unless `--exclusively` is passed, as every example above
already does.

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
  (Service Quotas, `lambda` -> "Concurrent executions") above the account
  default of 10. Until it's granted, `gatewayReservedConcurrency` cannot
  be set at all (any reservation needs 10 unreserved, so it would fail
  every `ComputeStack` deploy) and the gateway Lambda has no concurrency
  ceiling of its own. Once granted, set `GATEWAY_RESERVED_CONCURRENCY=50`
  as a repository variable (`deploy.yml`'s `ComputeStack` step) and, for a
  workstation deploy, pass `-c gatewayReservedConcurrency=50` via
  `scripts/cdk.sh` (see "Bootstrap and deploy" above).
