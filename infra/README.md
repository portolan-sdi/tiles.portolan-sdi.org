# infra

AWS CDK (TypeScript) app for `tiles.portolan-sdi.org` — phases 0-1 only
(everything through vector tiles + basemaps). Nothing here is deployed by
this task: it is designed to synthesize offline and be covered by
`aws-cdk-lib/assertions` tests.

## Stacks

| Stack | Region | Contents |
|---|---|---|
| `DnsStack` | us-west-2 | Public hosted zone (retained), CAA records, NS output |
| `EdgeStack` | us-east-1 | ACM certificate (DNS-validated), WAFv2 web ACL (CLOUDFRONT scope) |
| `DataStack` | us-west-2 | Site bucket (retained, versioned), log bucket (retained) |
| `ComputeStack` | us-west-2 | `pmtiles-gateway` Lambda, its function URL, log group, alarms |
| `CdnStack` | us-west-2 | The one CloudFront distribution, OAC grants, viewer-request Function, DNS aliases |
| `OpsStack` | us-west-2 | Alerts SNS topic, AWS Budget, distribution-level CloudWatch alarms |
| `OidcStack` | us-west-2 | GitHub OIDC provider + `gha-deploy` / `gha-sync` / `gha-plan` roles |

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
  grants bucket access by writing a resource policy into the *bucket's own*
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

| Key | Default | Notes |
|---|---|---|
| `account` | `REPLACE_WITH_AWS_ACCOUNT_ID` (invalid) | **Required.** Synth fails with a clear error until a real 12-digit account id is passed. |
| `domainName` | `tiles.portolan-sdi.org` | |
| `alertEmail` | `REPLACE_WITH_ALERT_EMAIL@example.invalid` (invalid) | **Required.** Subscribed to the ops SNS topic and the AWS Budget. Synth fails with a clear error until a real address is passed. |
| `githubRepo` | `portolan-sdi/tiles.portolan-sdi.org` | Used in the OIDC trust conditions. |
| `monthlyBudgetUsd` | `300` | Account-wide; not filtered by cost allocation tag (those are opt-in and not retroactive, which could leave the budget silently blind to untagged spend). |
| `gatewayAssetPath` | `../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip` | Rust Lambda zip, owned by a different task. If missing, `ComputeStack` uses a placeholder package (prints a warning) so synth and tests work without a Rust build. |
| `gatewayReservedConcurrency` | unset | Optional circuit breaker; omitted unless passed. |

Every resource is tagged `project=portolan-tiles` (applied once, at the `App` level, in `lib/build-app.ts`).

## Site bucket contents the sync job must provide

Besides the generated documents listed in `docs/contracts.md` §8-9,
`CdnStack` expects one more object the sync job (a different task) must
publish: `errors/404.json`, a short JSON body for CloudFront to serve
whenever the gateway or the site bucket itself has no object at a path that
otherwise passed the edge allowlist (see "403 to 404" below).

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

Bootstrap both regions once, in the real account:

```bash
pnpm exec cdk bootstrap aws://<ACCOUNT_ID>/us-west-2 -c account=<ACCOUNT_ID>
pnpm exec cdk bootstrap aws://<ACCOUNT_ID>/us-east-1 -c account=<ACCOUNT_ID>
```

Deploy order (also the dependency order `cdk deploy --all` will use):

1. `DnsStack` - then add the four NS records for `tiles` at the registrar
   (Spaceship) from its `NameServers` output, and wait for delegation to
   propagate before deploying `EdgeStack` (DNS validation of the certificate
   will otherwise hang).
2. `EdgeStack`
3. `DataStack`
4. `ComputeStack` - requires `engines/pmtiles-gateway` to have been built
   (`cargo lambda build --release --arm64`, producing
   `target/lambda/lambda/bootstrap.zip`) and `gatewayAssetPath` to point at
   that real file; otherwise this deploys a non-functional placeholder.
5. `CdnStack`
6. `OpsStack` - requires a real `alertEmail` (the SNS subscription needs
   confirming by that address).
7. `OidcStack` - deployed by an administrator with their own credentials
   (not by `gha-deploy` itself: GitHub Actions never needs to bootstrap its
   own trust). Re-run after any change to `githubRepo` or the account id.

```bash
pnpm exec cdk deploy --all -c account=<ACCOUNT_ID>
```

Manual steps outside CDK:

- Delegate the four NS records at the registrar (step 1 above).
- Subscribe to a CloudFront flat-rate plan (Pro, $15/month) once the
  managed-policy-only distribution has been validated against real traffic
  (see `docs/plan.md`, "Pricing"); this is a Billing Console action, not
  something CDK manages.
- Confirm the SNS email subscription and the AWS Budget email subscription
  (both send a confirmation link to `alertEmail`).
- Activate `project` as a cost allocation tag in the Billing Console (the
  AWS Budget filters by it); this can take up to 24 hours to take effect
  after a resource is first tagged.
