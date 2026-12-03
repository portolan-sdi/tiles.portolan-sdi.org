# Multi-region gateway Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run the pmtiles-gateway in several AWS regions and send each tile request to the region closest to that tileset's data, so a cold tile on EU-hosted data drops from ~1.0–1.5 s to the 0.35 s target of issue #4, while adding a region stays a one-line list change.

**Architecture:** One ordered CDK context list (`gatewayRegions`) drives everything: one `RegionalGatewayStack` per non-home region (same Rust binary, same gateway manifest read cross-region from the home-region site bucket), one CloudFront origin per region with its own OAC and Origin Shield, and a CloudFront KeyValueStore the existing viewer-request function consults to call `cf.selectRequestOriginById("gateway-<region>")`. The sync job measures 16 KiB range reads from every region through a tiny probe Lambda, assigns each *storage group* (scheme + host + tenant segment) to a region with hysteresis, keeps that state in `manifest/full.json`, and applies the key → region map to the store as a diff. Every region can serve every tileset, so routing is only an optimisation and every failure path falls back to the home region.

**Tech Stack:** AWS CDK 2.278.0 (TypeScript, jest + `aws-cdk-lib/assertions`), CloudFront Functions JS runtime 2.0 + KeyValueStore, Rust (`pmtiles-gateway`, `aws-sdk-s3`), Python 3.11+ (`portolan_tiles_sync`, boto3/botocore, stdlib-only probe Lambda on python3.13), GitHub Actions, bash 3.2 scripts.

**Spec:** `docs/superpowers/specs/2026-12-02-multi-region-gateway.md` (decisions D1–D7, approved). Supporting evidence: `.superpowers/sdd/2026-11-25-phase-1-vector-basemaps/multiregion-research.md` (AWS API findings, limits, open questions) and `multiregion-measurements.md` (measured read times per region — every number this plan pins comes from there).

## Global Constraints

- `docs/contracts.md` is binding. Use its exact routes, field names, header values, status codes and thresholds. Each task below names the contract amendments it makes; make them in the same commit as the code, and if a task seems to need something that contradicts the file, stop and report instead of improvising.
- Work only inside this repository, on the current branch (`multi-region-gateway`). Never modify, commit to, or push any other repository. Never open or comment on pull requests or issues. Never `git push`.
- **No AWS call that changes state, and no deployment, in any task except Task 1 (the spike) and Task 12 — both controller-run.** Read-only public HTTP(S) fetches are fine while developing; unit tests must not touch the network (localhost fixture servers and mocked transports only). A test that needs the network is marked (`pytest` marker `network`, Rust `#[ignore]`) and excluded from the default run.
- No secrets, AWS account IDs, or email addresses anywhere in the repository (including tests, docs and commit messages). The infra tests use the dummy account `111111111111` and `alerts@example.com`.
- Write the failing test first, run it, show it fail (RED), then write the code and show it pass (GREEN). Every task ends with its component's default test suite passing and its linter clean.
- No new dependency without a justification comment at the declaration saying why and what was ruled out. One is planned (Task 10: `botocore[crt]`); anything else needs the controller.
- Shell scripts are bash 3.2 compatible (no associative arrays, no `mapfile`/`readarray`, no `eval`) and shellcheck-clean.
- Test and lint commands, per component:
  - edge: `cd edge && npm test`
  - gateway: `cd engines/pmtiles-gateway && cargo test && cargo clippy --all-targets --all-features -- -D warnings && cargo fmt --check`
  - sync: `cd sync && uv run pytest && uv run ruff check .` (**CI runs the sync tests with `sync/` as the working directory** — never rely on repo-root-relative cwd; derive paths from `__file__`)
  - infra: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
  - scripts: `bash -n`, `shellcheck`, and `bash scripts/tests/test-ci-cdk-context.sh`
- Toolchain on this machine: Rust 1.100, Node 22 + `pnpm`, Python via `uv` (>=3.11), `gh`. `cargo-lambda` and Docker are **not** installed; nothing in a default test run may depend on them.
- Licence Apache-2.0. Code ported from elsewhere keeps a comment naming its origin.
- Small conventional commits (`feat(infra): …`, `fix(sync): …`), each message ending with the two trailer lines:
  `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>` and
  `Claude-Session: https://claude.ai/code/session_01NCUyfaDpQNbrf2p4LErCQL`.
- The feature stays **dark** until Task 12: `gatewayRouting` is honoured, the KeyValueStore ships empty, and no task before Task 12 changes what a viewer receives today.
- Names fixed once, used everywhere (do not invent variants): context `gatewayRegions`, `gatewayRouting`; env vars `PORTOLAN_GATEWAY_REGION`, `MANIFEST_REGION`; response header `x-portolan-gateway-region`; CloudFront origin ids `gateway-<region>` (non-home only); origin-declaration behaviours `/__origin/<region>/*`; KeyValueStore name `portolan-tiles-gateway-routing`; probe function name `portolan-region-probe`; regional stack ids `GatewayStack-<region>` and `RegionProbeStack-<region>`.

## Review Focus

1. **A stored region whose origin no longer exists** (region dropped from `gatewayRegions`, or a hostile/garbage value such as `constructor` or `__proto__`): the request must go to the default origin, never to a non-existent origin id and never to an error. → Task 6.
2. **The edge function outgrowing its 10 KB code limit or its compute budget**, which would fail *every* request on the distribution: the generated code must be measured in a test at the maximum region count, and non-gateway routes must do no store lookup at all. → Tasks 6 and 7.
3. **A regional gateway that cannot read the manifest** (wrong S3 client region for the home-region bucket, or missing IAM) answers 503 for everything routed to it: the manifest region must be explicit and asserted, not inherited from `AWS_REGION`. → Tasks 3, 4 and 12.
4. **Assignment flapping between two near-tied regions** (measured: the winner flipped between runs for 4 of 13 groups): the 25% / 20 ms / two-consecutive-runs rule must hold a near-tie still across three runs. → Task 8.
5. **A probe invocation failing in one region** must not silently move every group somewhere else: a region that did not report is excluded, and a group whose *current* region did not report keeps its assignment. → Task 9.

---

### Task 1: SPIKE — settle the four unknowns on throwaway AWS resources (CONTROLLER-ONLY)

Nothing else in this plan may start until this task's result file exists and answer (1) is YES. Runs against the real account with the AWS CLI profile `portolan-tiles`. Every resource is named `portolan-tiles-spike-*`, tagged `project=portolan-tiles-spike`, and deleted at the end with proof.

**Files:**
- Create: `.superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md` (the written result; the only file this task commits)

**Interfaces:**
- Produces: the five measured answers later tasks cite — **A1** (does OAC signing work for a second-region Function URL origin selected at run time, and with which API call), **A2** (what a viewer receives when the function throws and when a KeyValueStore read rejects uncaught, plus the exact KeyValueStore JS that worked), **A3** (KeyValueStore write → edge propagation time), **A4** (Origin Shield availability per region in the default list), **A5** (a cross-region `GetObject` of the real site bucket from an eu-central-1 client, read-only).

- [ ] **Step 1: Stand up the throwaway gateway pair**

Two Lambda functions, one in `us-west-2` and one in `eu-central-1`, named `portolan-tiles-spike-gw-usw2` / `portolan-tiles-spike-gw-euc1`, python3.13, whose handler returns `200` with a JSON body naming `os.environ["AWS_REGION"]`. Each gets a Function URL with `--auth-type AWS_IAM`. Record both URLs.

```bash
aws --profile portolan-tiles --region eu-central-1 lambda create-function \
  --function-name portolan-tiles-spike-gw-euc1 --runtime python3.13 --architectures arm64 \
  --role <spike role arn> --handler index.handler --zip-file fileb://spike.zip \
  --tags project=portolan-tiles-spike
```

- [ ] **Step 2: Stand up the throwaway distribution**

One CloudFront distribution `portolan-tiles-spike-dist` with **both** Function URL origins, each with its own Origin Access Control (`signingBehavior: always`, `signingProtocol: sigv4`, `originType: lambda`) and its own Origin Shield in its own region; origin ids exactly `gateway-us-west-2` and `gateway-eu-central-1`; default behaviour on the us-west-2 origin; a second behaviour `/__origin/eu-central-1/*` on the eu-central-1 origin (this is the mechanism Task 7 relies on to get a second origin declared at all). Add the two `lambda add-permission` grants per function (`lambda:InvokeFunctionUrl` and `lambda:InvokeFunction`) for principal `cloudfront.amazonaws.com` scoped to the distribution ARN.

- [ ] **Step 3: Answer A1 — OAC signing to the second-region origin**

Attach a viewer-request CloudFront Function (JS 2.0) whose first line is `import cf from 'cloudfront';` and which calls `cf.selectRequestOriginById('gateway-eu-central-1')` for `/euc1/*`. `curl -sS -D- https://<dist>/euc1/x` must return the eu-central-1 function's body, not a 403. Then repeat with `cf.updateRequestOrigin({domainName: '<euc1 function url host>', originAccessControlConfig: {enabled: true, signingBehavior: 'always', signingProtocol: 'sigv4', originType: 'lambda'}})`. Record, verbatim, which form(s) returned 200 and the full response headers of each attempt.

- [ ] **Step 4: STOP CONDITION**

If **both** forms fail (403/5xx, signature not accepted), tear everything down (Step 8), write the result file with the evidence, and **stop the plan**: the design needs a different authentication story and the owner must decide. Do not start Task 2.

- [ ] **Step 5: Answer A2 — failure behaviour, and the real KeyValueStore API**

Create `portolan-tiles-spike-kvs`, associate it with the function, and record:
(a) the exact JavaScript that successfully reads a key (the research notes `cf.kvs().get(key)` as async and rejecting on a missing key — confirm or correct it against the live runtime, and paste the working code);
(b) what a viewer receives when the handler throws (`throw new Error('x')`) — status, body, headers;
(c) what a viewer receives when a missing-key read rejects and is **not** caught;
(d) whether a missing-key read rejects or resolves.

- [ ] **Step 6: Answer A3 — write-to-edge propagation**

Write a key with `aws cloudfront-keyvaluestore update-keys` (needs `--kvs-arn`, `--if-match` from `describe-key-value-store`) that makes the function route `/probe` to the eu-central-1 origin, then poll `curl` once a second until the eu-central-1 body appears. Record the elapsed seconds, from three separate writes.

- [ ] **Step 7: Answers A4 and A5**

A4: `aws cloudfront list-origin-shield-regions` or the Origin Shield region list in the console/docs — record, for `us-west-2`, `eu-central-1`, `eu-west-1`, `eu-west-3`, `us-east-1`, whether Origin Shield is offered.
A5 (read-only, the real bucket): `aws --profile portolan-tiles --region eu-central-1 s3api get-object --bucket tiles-portolan-sdi-org-site --key manifest/gateway.json /dev/null` — record whether it succeeds, and whether it needs the bucket's own region. (Task 3 depends on this answer.)

- [ ] **Step 8: Tear down with proof**

Delete the distribution (disable, wait, delete), both OACs, the CloudFront Function, the KeyValueStore, both Lambdas and their Function URLs, both log groups, and the spike IAM role. Then paste into the result file the output of, for each of `us-west-2` and `eu-central-1`:

```bash
aws --profile portolan-tiles --region <r> lambda list-functions --query "Functions[?starts_with(FunctionName,'portolan-tiles-spike')].FunctionName"
aws --profile portolan-tiles --region <r> logs describe-log-groups --log-group-name-prefix /aws/lambda/portolan-tiles-spike --query 'logGroups[].logGroupName'
```

plus `aws --profile portolan-tiles cloudfront list-distributions`, `list-functions`, `list-key-value-stores` and `list-origin-access-controls` filtered to `portolan-tiles-spike`. Every one must be empty.

- [ ] **Step 9: Write the result file and commit it**

`.superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md`: one section per answer A1–A5, each with the command/code and its literal output, the teardown proof, and a final "GO / NO-GO" line.

```bash
git add .superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md
git commit -m "docs(spike): measured answers for the multi-region gateway unknowns"
```

---

### Task 2: Region list and routing switch in CDK config

**Files:**
- Modify: `infra/lib/config.ts`
- Modify: `infra/cdk.json:17-23` (the `context` block)
- Test: `infra/test/config.test.ts`

**Interfaces:**
- Consumes: nothing (`COMPUTE_REGION = "us-west-2"` already exists in `infra/lib/config.ts:7`).
- Produces: `AppConfig.gatewayRegions: readonly string[]` (ordered; `[0]` is the home region and equals `COMPUTE_REGION`) and `AppConfig.gatewayRouting: "on" | "off"`; `export function nonHomeGatewayRegions(config: AppConfig): string[]`; `export const MAX_GATEWAY_REGIONS = 6`.

- [ ] **Step 1: Write the failing tests** in `infra/test/config.test.ts`

```ts
it("defaults to the home region plus eu-central-1", () => {
  expect(loadTestConfig().gatewayRegions).toEqual(["us-west-2", "eu-central-1"]);
  expect(loadTestConfig().gatewayRouting).toBe("on");
});
it("accepts a comma-separated -c override", () => {
  expect(loadTestConfig({ gatewayRegions: "us-west-2,eu-west-1" }).gatewayRegions)
    .toEqual(["us-west-2", "eu-west-1"]);
});
it.each([
  ["", /must list at least one region/],
  ["eu-central-1,us-west-2", /first entry .* must be the home region us-west-2/],
  ["us-west-2,eu-central-1,eu-central-1", /duplicate/],
  ["us-west-2,EU-Central-1", /not a valid AWS region name/],
  ["us-west-2,a,b,c,d,e,f", /at most 6/],
])("rejects %p", (value, message) => {
  expect(() => loadTestConfig({ gatewayRegions: value })).toThrow(message);
});
it("rejects an unknown gatewayRouting value", () => {
  expect(() => loadTestConfig({ gatewayRouting: "maybe" })).toThrow(/must be one of on, off/);
});
it("nonHomeGatewayRegions drops the home region", () => {
  expect(nonHomeGatewayRegions(loadTestConfig())).toEqual(["eu-central-1"]);
});
```

Follow the existing file's helper style for building an `App` with context overrides.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd infra && pnpm test -- config`
Expected: FAIL — `gatewayRegions` is not a property of `AppConfig`.

- [ ] **Step 3: Implement in `infra/lib/config.ts`**

Add the two readonly members to `AppConfig` with doc comments explaining D1 ("everything derives from this list; adding a region is: enable it if opt-in, `cdk bootstrap` it once, add it here, merge"). In `loadConfig`, read `gatewayRegions` from context accepting either a JSON array (as `cdk.json` holds it) or a comma-separated string (as `-c` passes it); trim entries, drop empties; validate in this order and throw a message naming the offending value: at least one entry; `[0] === COMPUTE_REGION`; each matches `/^[a-z]{2}(-[a-z]+)+-\d$/`; no duplicates; at most `MAX_GATEWAY_REGIONS` (6 — the edge function's 10 KB code limit and per-region fixed cost). `gatewayRouting` defaults to `"on"` and is validated against `["on", "off"] as const` exactly as `gatewayOriginShield` is at `infra/lib/config.ts:183-190`.

- [ ] **Step 4: Add the defaults to `infra/cdk.json`'s context**

`"gatewayRegions": ["us-west-2", "eu-central-1"]` and `"gatewayRouting": "on"`.

- [ ] **Step 5: Run the tests and the offline synth**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
Expected: PASS, and synth succeeds (no new stacks yet).

- [ ] **Step 6: Commit**

```bash
git add infra/lib/config.ts infra/cdk.json infra/test/config.test.ts
git commit -m "feat(infra): gatewayRegions and gatewayRouting context with validation"
```

---

### Task 3: Gateway reports its region and reads the manifest from the home region

Depends on spike answer **A5** (a cross-region `GetObject` works when the client's region is the bucket's). Contract amendments in this task: **§3** gains `MANIFEST_REGION` (the AWS region of `MANIFEST_BUCKET`; defaults to `AWS_REGION`); **§4**'s "Every response carries …" list gains `X-Portolan-Gateway-Region: {region}`, and the `Access-Control-Expose-Headers` value becomes `ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region`.

**Files:**
- Modify: `engines/pmtiles-gateway/src/respond.rs` (`apply_common_headers`, `error_response`, expose-headers constant)
- Modify: `engines/pmtiles-gateway/src/lib.rs` (`State`, `handle`, `serve_tile`, `map_pmt_error`, `options_response`, `method_not_allowed`, `manifest_source_from_env`)
- Modify: `engines/pmtiles-gateway/src/bin/lambda.rs:38-44`, `engines/pmtiles-gateway/src/bin/local.rs:30`
- Modify: `docs/contracts.md` §3 and §4
- Test: `engines/pmtiles-gateway/tests/gateway.rs`, unit tests in `src/respond.rs` and `src/lib.rs`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces:
  - `respond::apply_common_headers(resp: &mut Response<Vec<u8>>, manifest_generated: Option<&str>, gateway_region: Option<&str>)`
  - `respond::error_response(status: StatusCode, cache_control: &str, message: &str, manifest_generated: Option<&str>, gateway_region: Option<&str>) -> Response<Vec<u8>>`
  - `State::with_gateway_region(self, region: Option<String>) -> Self` (builder, `#[must_use]`; default `None`, so `State::new`'s signature is unchanged)
  - `pub fn gateway_region_from_env() -> Option<String>`
  - `pub fn manifest_region(manifest_region: Option<&str>, aws_region: Option<&str>) -> Option<String>`

- [ ] **Step 1: Write the failing tests**

In `src/lib.rs`'s test module (pure, no env mutation):

```rust
#[test]
fn manifest_region_prefers_the_explicit_variable() {
    assert_eq!(manifest_region(Some("us-west-2"), Some("eu-central-1")).as_deref(), Some("us-west-2"));
    assert_eq!(manifest_region(None, Some("eu-central-1")).as_deref(), Some("eu-central-1"));
    assert_eq!(manifest_region(Some("  "), Some("eu-central-1")).as_deref(), Some("eu-central-1"));
    assert_eq!(manifest_region(None, None), None);
}
```

In `tests/gateway.rs`, using the existing `common::state_from_manifest` helper plus `.with_gateway_region(Some("eu-central-1".to_string()))`:

```rust
// a 200 tile, a 404 unknown key, a 503 no-manifest, and an OPTIONS all carry the header
assert_eq!(resp.headers()["x-portolan-gateway-region"], "eu-central-1");
// the expose-headers list names it
assert_eq!(resp.headers()["access-control-expose-headers"],
    "ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region");
// a State without a region emits no such header at all
assert!(resp.headers().get("x-portolan-gateway-region").is_none());
```

Also a unit test that `gateway_region_from_env` rejects a value that is not `^[a-z0-9-]{1,32}$` (it would otherwise be an invalid header value) — test the pure validator it delegates to.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd engines/pmtiles-gateway && cargo test`
Expected: FAIL — `with_gateway_region` and `manifest_region` do not exist; the expose-headers assertion mismatches.

- [ ] **Step 3: Implement**

`respond.rs`: add `pub const EXPOSE_HEADERS: &str = "ETag, Content-Length, Content-Type, X-Portolan-Build, X-Portolan-Gateway-Region";`, use it in `apply_common_headers`, and insert `x-portolan-gateway-region` only when `gateway_region` is `Some`. Thread the new parameter through `error_response` and every call site in `lib.rs` (14 sites), reading it from `state.gateway_region.as_deref()` where a `State` is in scope and passing `None` where it is not.
`lib.rs`: add the private `gateway_region: Option<String>` field (default `None` in `State::new`), the builder, `gateway_region_from_env()` (reads `PORTOLAN_GATEWAY_REGION`, else `AWS_REGION`; trims; rejects empty or non-matching), and `manifest_region(…)`; use `manifest_region` inside `manifest_source_from_env` to set the S3 client's region.
Both binaries: `State::new(...).with_gateway_region(gateway_region_from_env())`.

- [ ] **Step 4: Run the tests and lints**

Run: `cd engines/pmtiles-gateway && cargo test && cargo clippy --all-targets --all-features -- -D warnings && cargo fmt --check`
Expected: PASS, clean.

- [ ] **Step 5: Amend `docs/contracts.md`**

§3: after the `MANIFEST_BUCKET`/`MANIFEST_KEY`/`MANIFEST_PATH` sentence, add that `MANIFEST_REGION` names the AWS region of `MANIFEST_BUCKET` and defaults to `AWS_REGION` — a gateway outside the bucket's region must set it, or every manifest read fails.
§4: add `X-Portolan-Gateway-Region: {the region the gateway runs in, from its own environment}` to the always-present header list and update the `Access-Control-Expose-Headers` value shown there.

- [ ] **Step 6: Commit**

```bash
git add engines/pmtiles-gateway docs/contracts.md
git commit -m "feat(gateway): report the serving region and read the manifest from its own region"
```

---

### Task 4: One gateway stack per non-home region

Depends on spike answer **A1** (the per-region origin shape the spike proved) only for the OAC/permission wiring; nothing here is deployed.

**Files:**
- Create: `infra/lib/gateway-function.ts`
- Create: `infra/lib/regional-gateway-stack.ts`
- Modify: `infra/lib/compute-stack.ts` (re-export the two constants from the new module; add the two new env vars)
- Modify: `infra/lib/build-app.ts`
- Test: `infra/test/regional-gateway-stack.test.ts`, `infra/test/compute-stack.test.ts`, `infra/test/tagging.test.ts`

**Interfaces:**
- Consumes: `AppConfig.gatewayRegions`, `nonHomeGatewayRegions` (Task 2); `resolveGatewayAssetCode(gatewayAssetPath, infraRoot)` from `infra/lib/gateway-asset.ts`; `siteBucketName(domainName)` from `infra/lib/data-stack.ts:11`; `PORTOLAN_GATEWAY_REGION`/`MANIFEST_REGION` (Task 3).
- Produces:
  - `gateway-function.ts`: `GATEWAY_FUNCTION_NAME = "pmtiles-gateway"`, `MANIFEST_KEY = "manifest/gateway.json"`, and
    `gatewayEnvironment(opts: { manifestBucketName: string; region: string }): Record<string, string>` → `{ MANIFEST_BUCKET, MANIFEST_KEY, MANIFEST_REGION: COMPUTE_REGION, DIRECTORY_CACHE_MB: "64", PORTOLAN_GATEWAY_REGION: opts.region }`
  - `regional-gateway-stack.ts`: `class RegionalGatewayStack extends Stack` with props `{ config: AppConfig; region: string }` and public `readonly gatewayFunctionUrl: lambda.FunctionUrl; readonly gatewayRegion: string`
  - `buildApp` returns `regionalGateways: RegionalGatewayStack[]` (ordered as `nonHomeGatewayRegions`)

- [ ] **Step 1: Write the failing tests** in `infra/test/regional-gateway-stack.test.ts`

Using the existing `buildStacks()` helper (extend its `TestContext` with `gatewayRegions`/`gatewayRouting`):

```ts
it("creates one stack per non-home region, in that region", …)          // regionalGateways[0] env.region === "eu-central-1", id "GatewayStack-eu-central-1"
it("runs the same binary and sizing as the home gateway", …)            // FunctionName pmtiles-gateway, provided.al2023, arm64, 256, Timeout 9
it("points the gateway at the home-region bucket and its region", …)    // Environment.Variables: MANIFEST_BUCKET tiles-portolan-sdi-org-site, MANIFEST_REGION us-west-2, PORTOLAN_GATEWAY_REGION eu-central-1, MANIFEST_KEY manifest/gateway.json
it("gives the regional role a region-suffixed, globally unique name", …)// RoleName pmtiles-gateway-execution-eu-central-1
it("grants s3:GetObject on the manifest object only", …)                // Resource arn:aws:s3:::tiles-portolan-sdi-org-site/manifest/gateway.json, no "*" resource
it("sets the function URL to AWS_IAM / BUFFERED", …)
it("lets CloudFront invoke the function URL from this account's distributions", …) // two AWS::Lambda::Permission, actions lambda:InvokeFunctionUrl and lambda:InvokeFunction, Principal cloudfront.amazonaws.com, SourceArn arn:aws:cloudfront::111111111111:distribution/*, the second with FunctionUrlAuthType/invokedViaFunctionUrl
it("passes the reserved-concurrency ceiling through", …)                // -c gatewayReservedConcurrency=5 -> ReservedConcurrentExecutions 5 on the regional function too
it("alarms on errors, throttles and p99 duration", …)                   // same three MetricNames as ComputeStack
it("creates no regional stack when the list is only the home region", …)// -c gatewayRegions=us-west-2 -> regionalGateways.length === 0
```

In `infra/test/compute-stack.test.ts` add the regression gate that the live home-region function is **not** replaced:

```ts
it("keeps the existing logical IDs for the function and its URL", () => {
  expect(Object.keys(template.findResources("AWS::Lambda::Function")))
    .toEqual(["GatewayFunctionA7138035"]);
  expect(Object.keys(template.findResources("AWS::Lambda::Url")))
    .toEqual(["GatewayFunctionFunctionUrl0AEBD54A"]);
});
```

(Those are today's synthesized IDs — verified by `cdk synth ComputeStack`. If a change makes this test fail, the live function would be **replaced**: stop and report.)

In `infra/test/tagging.test.ts` add `GatewayStack-eu-central-1` → `AWS::Lambda::Function` / `Tags`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd infra && pnpm test`
Expected: FAIL — `regional-gateway-stack` module not found.

- [ ] **Step 3: Implement `infra/lib/gateway-function.ts` and point `compute-stack.ts` at it**

Move the two constants there and re-export them from `compute-stack.ts` (other modules and tests import them from there today). Replace `ComputeStack`'s inline `environment` with `gatewayEnvironment({ manifestBucketName: manifestBucket.bucketName, region: COMPUTE_REGION })` — the only change to the home stack, and one that updates the function's configuration in place (no replacement).

- [ ] **Step 4: Implement `RegionalGatewayStack`**

Same resources as `ComputeStack` (`infra/lib/compute-stack.ts:29-122`) with these differences: role name `pmtiles-gateway-execution-${region}`; the site bucket referenced by name, not by object — `const manifestBucketName = siteBucketName(config.domainName)` and the policy resource `arn:aws:s3:::${manifestBucketName}/${MANIFEST_KEY}` (region-agnostic ARN, so no cross-region stack reference); `gatewayEnvironment({ manifestBucketName, region })`; and two `lambda.CfnPermission`s created **here, in the function's own region** (an `AWS::Lambda::Permission` in CdnStack naming a function in another region cannot work — `FunctionUrlOrigin.withOriginAccessControl` would create exactly that, which is why Task 7 builds these origins by hand), with `sourceArn: arn:aws:cloudfront::${config.account}:distribution/*`. Scoping to the exact distribution ARN would make this stack depend on CdnStack while CdnStack depends on it — a cycle; the account holds exactly one distribution, so the wildcard plus the `cloudfront.amazonaws.com` principal is the cycle-free equivalent. Say that in a comment.

- [ ] **Step 5: Wire it into `build-app.ts`**

After `compute`, before `cdn`: map `nonHomeGatewayRegions(config)` to `new RegionalGatewayStack(app, \`GatewayStack-${region}\`, { config, region, env: { account: config.account, region } })`; include `regionalGateways` in the returned object. Do not touch `CdnStack`'s props yet.

- [ ] **Step 6: Run the tests and the offline synth**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
Expected: PASS; synth prints `GatewayStack-eu-central-1` among the stacks.

- [ ] **Step 7: Commit**

```bash
git add infra/lib infra/test
git commit -m "feat(infra): a gateway stack per non-home region reading the home-region manifest"
```

---

### Task 5: Region probe Lambda, deployed in every region

Depends on spike answer **A5** only for context. Contract amendment: a new **§10 "Region probe function"** in `docs/contracts.md` recording the function name, its input and output JSON, and that it is invocable only by the sync role.

**Files:**
- Create: `engines/region-probe/handler.py`, `engines/region-probe/README.md`
- Create: `infra/lib/region-probe-stack.ts`
- Modify: `infra/lib/build-app.ts`
- Modify: `docs/contracts.md` (new §10)
- Test: `sync/tests/test_region_probe.py`, `infra/test/region-probe-stack.test.ts`, `infra/test/tagging.test.ts`

**Interfaces:**
- Consumes: `AppConfig.gatewayRegions` (Task 2).
- Produces:
  - `handler.handler(event: dict, context) -> dict`. Input: `{"urls": [str, …]}` plus optional `"length"` (default `16384`), `"timeout_ms"` (default `5000`, max `10000`), `"attempts"` (default `2`, max `3`), `"deadline_ms"` (default `20000`). Output: `{"region": "<AWS_REGION>", "results": [{"url": …, "ms": <float, the fastest attempt>, "status": <int>} | {"url": …, "error": "<short reason>"}]}`.
  - `handler._timed_read(url: str, *, timeout_s: float, length: int) -> tuple[float, int]` — the one network seam tests monkeypatch.
  - CDK: `class RegionProbeStack extends Stack` (props `{ config, region }`), function name `portolan-region-probe`, one stack per entry in `gatewayRegions` **including the home region**, id `RegionProbeStack-<region>`.

- [ ] **Step 1: Write the failing Python tests** in `sync/tests/test_region_probe.py`

Load the handler from the repo path, derived from `__file__` (the suite's cwd is `sync/`):
`importlib.util.spec_from_file_location("region_probe", Path(__file__).resolve().parents[2] / "engines" / "region-probe" / "handler.py")`.

```python
def test_rejects_a_non_https_url()                  # raises ValueError naming the field, no reads attempted
def test_rejects_a_url_with_userinfo()              # "https://user@host/x"
def test_rejects_an_empty_url_list()
def test_rejects_more_than_64_urls()
def test_rejects_a_url_over_2048_characters()
def test_rejects_an_unknown_top_level_key()         # {"urls": [...], "sneaky": 1}
def test_rejects_a_non_list_urls_value()
def test_clamps_timeout_and_attempts_to_their_maxima()
def test_reports_the_fastest_attempt_per_url(monkeypatch)   # _timed_read returns 50.0 then 41.0 -> ms == 41.0
def test_a_failing_read_is_one_error_entry_not_a_raised_exception(monkeypatch)
def test_remaining_urls_get_error_deadline_once_the_deadline_passes(monkeypatch)
def test_region_comes_from_the_environment(monkeypatch)      # AWS_REGION=eu-central-1
@pytest.mark.network
def test_live_read_of_a_public_archive()            # excluded from the default run
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_region_probe.py -v`
Expected: FAIL — `engines/region-probe/handler.py` does not exist.

- [ ] **Step 3: Implement `engines/region-probe/handler.py`**

Python standard library only (no `sync` imports, no third-party packages: this file is the whole deployment package). `_timed_read` opens one `http.client.HTTPSConnection(host, timeout=timeout_s)` per URL, reuses it across attempts, sends `GET <path>` with `Range: bytes=0-<length-1>` and the `User-Agent` `portolan-tiles-sync-region-probe (+https://tiles.portolan-sdi.org)`, and measures `time.monotonic()` around sending the request and reading the full ranged body. Validation rejects anything the Interfaces block does not list, with a `ValueError` whose message names the field and never echoes more than 80 characters of the offending value. Results are returned in input order.

- [ ] **Step 4: Write the failing CDK test** in `infra/test/region-probe-stack.test.ts`

```ts
it("deploys one probe per gateway region, home region included", …)   // 2 stacks: RegionProbeStack-us-west-2, RegionProbeStack-eu-central-1
it("is a python3.13 arm64 function named portolan-region-probe", …)   // Handler "handler.handler", Timeout 30, MemorySize 256
it("is invocable only by the sync role", …)                          // AWS::Lambda::Permission: Action lambda:InvokeFunction, Principal arn:aws:iam::111111111111:role/gha-sync, and no other permission on the function
it("has no inline policy with a '*' resource", …)
it("retains probe logs for 14 days", …)
```

- [ ] **Step 5: Implement `RegionProbeStack` and wire it into `build-app.ts`**

`lambda.Code.fromAsset(path.join(__dirname, "..", "..", "engines", "region-probe"))`, `lambda.Runtime.PYTHON_3_13`, arm64, handler `handler.handler`, timeout 30 s, 256 MB, log group `/aws/lambda/portolan-region-probe` at 14 days, role `portolan-region-probe-execution-${region}` with only the basic-execution managed policy, and `fn.addPermission("InvokeFromSyncRole", { principal: new iam.ArnPrincipal(\`arn:aws:iam::${config.account}:role/gha-sync\`), action: "lambda:InvokeFunction" })` (the role name is fixed in `infra/lib/oidc-stack.ts:78`, so this needs no cross-stack reference). `buildApp` creates one per `config.gatewayRegions` and returns `regionProbes`. Add the new stack to `infra/test/tagging.test.ts`.

- [ ] **Step 6: Write `engines/region-probe/README.md` and contracts §10**

README: what it is, the input/output JSON, how to run it locally (`python3 -c` against `handler.handler`), and that it holds no dependencies on purpose. Contracts §10: the same input/output contract, the function name, "invocable only by the sync job's role", and that the probe never retries beyond `attempts` and never follows redirects.

- [ ] **Step 7: Run every suite**

Run: `cd sync && uv run pytest && uv run ruff check .` then `cd ../infra && pnpm test`
Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add engines/region-probe infra/lib infra/test sync/tests/test_region_probe.py docs/contracts.md
git commit -m "feat(probe): region probe lambda and its per-region stack"
```

---

### Task 6: Edge routing — look the tileset up and select its region's origin

Depends on spike answers **A1** (the call that works) and **A2** (the exact KeyValueStore read API and the failure behaviour the fallbacks must prevent). Contract amendments: **§5** gains the routing rules (first line `import cf from 'cloudfront';`, `async` handler, the lookup, the fallbacks, the synth-time region set, both size limits) and **§11 "Routing table"** is added with the key derivation and value rule.

**Files:**
- Modify: `edge/viewer-request.js`
- Create: `infra/lib/edge-code.ts`
- Modify: `docs/contracts.md` (§5, new §11)
- Test: `edge/test/viewer-request.test.js`, `edge/test/routing.test.js`, `infra/test/edge-code.test.ts`

**Interfaces:**
- Consumes: `AppConfig.gatewayRegions`, `gatewayRouting` (Task 2).
- Produces:
  - `edge/viewer-request.js`: line 1 is exactly `import cf from 'cloudfront';`; exactly one line matches `/^var ROUTING = /` and in the committed source reads
    `var ROUTING = {"enabled":false,"regions":{}};` — the synth-time injection point. The handler becomes `async function handler(event)`.
  - `infra/lib/edge-code.ts`: `viewerRequestCode(opts: { regions: readonly string[]; routing: "on" | "off" }): string` and `EDGE_CODE_LIMIT_BYTES = 10240`. It reads `../../edge/viewer-request.js`, requires exactly one `var ROUTING = ` line (throws naming the file otherwise), replaces it with `var ROUTING = {"enabled":<routing === "on">,"regions":{<"region":1 for each non-home region>}};`, throws if the result exceeds `EDGE_CODE_LIMIT_BYTES`, and returns the source.
  - the routing key: first 32 characters of the lowercase hex SHA-256 of the **gateway-manifest key** — the tileset ID for `/vector/*`, `<set>/<build>` for `/basemaps/tiles/*`.

- [ ] **Step 1: Write the failing edge tests** in `edge/test/routing.test.js`

Extend the existing harness (`edge/test/viewer-request.test.js:12-20`) into a `loadHandler({ regions, routing, kvs })` that (a) drops a leading `import ` line, (b) replaces the `var ROUTING = ` line the same way `edge-code.ts` does, (c) puts a `cf` stub and a `require` that returns node's `crypto` into the sandbox. The `cf` stub records `selectRequestOriginById` calls and serves `kvs().get(key)` from a map, rejecting on a missing key (per spike answer A2).

```js
test('routes a tileset assigned to eu-central-1 to that origin', …)
  // kvs: { <sha256("carto/boundaries").slice(0,32)>: 'eu-central-1' }
  // GET /vector/carto/boundaries/5/1/2.mvt -> selectRequestOriginById('gateway-eu-central-1'), uri unchanged
test('routes a basemap build by its set/build key', …)                      // /basemaps/tiles/protomaps/abc123/3/1/2.mvt -> sha256("protomaps/abc123")
test('a missing key uses the default origin', …)                            // no selectRequestOriginById call, request still forwarded
test('a rejecting lookup uses the default origin', …)                       // kvs().get throws
test('a region not in the generated set is ignored', …)                     // value 'ap-southeast-1' with regions ['eu-central-1']
test('a prototype-polluting value is ignored', …)                           // values 'constructor', '__proto__', 'hasOwnProperty'
test('a non-string value is ignored', …)
test('the home region is never selected', …)                                // value 'us-west-2'
test('routing off does no lookup at all', …)                                // kvs stub counts calls; 0
test('a non-gateway route does no lookup', …)                               // /index.json, /styles/a/b/c.json, /basemaps/fonts/... -> 0 calls
test('a 404 or 405 response does no lookup', …)
test('every existing case in viewer-request.test.js still passes with routing on', …)
test('the committed source stays under 10,240 bytes', …)                    // already asserted; keep it
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd edge && npm test`
Expected: FAIL — no routing behaviour; `ROUTING` undefined.

- [ ] **Step 3: Implement the routing in `edge/viewer-request.js`**

Add line 1 `import cf from 'cloudfront';` (AWS requires the import on the function's first line), move the existing header comment below it, add `var crypto = require('crypto');` and the `ROUTING` line. Add:
- `function gatewayLookupKey(uri)` — returns the manifest key for an already-accepted gateway URI (strip `/vector/` or `/basemaps/tiles/`, drop the last three segments, re-join with `/`), else `null`;
- `async function applyRouting(uri)` — wrapped so that **nothing** can escape: `try { … } catch (e) { }` around the whole body, including `cf.kvs().get(...)`. It computes the key with `crypto.createHash('sha256').update(key).digest('hex').slice(0, 32)`, reads the value, and calls `cf.selectRequestOriginById('gateway-' + value)` only when `typeof value === 'string'` and `Object.prototype.hasOwnProperty.call(ROUTING.regions, value)` (never `in`, never bare property access — a stored `constructor` must not route).
`handler` becomes `async` and, after it has decided to forward the request and set `request.uri`/`request.querystring`, calls `await applyRouting(uri)` when `ROUTING.enabled` and `uri` starts with `/vector/` or `/basemaps/tiles/`. Responses (404/405) return before any of this.

- [ ] **Step 4: Write the failing `infra/test/edge-code.test.ts`**

```ts
it("injects only the non-home regions", …)        // contains '"eu-central-1":1', not '"us-west-2"'
it("sets enabled from gatewayRouting", …)         // "on" -> "enabled":true ; "off" -> false
it("keeps the import on the first line", …)
it("stays under the 10 KB limit at the maximum region count", …)  // 6 regions -> length < 10240
it("throws when the marker line is missing or duplicated", …)     // feed a temp file
```

- [ ] **Step 5: Implement `infra/lib/edge-code.ts`**

Read the file with `fs.readFileSync(path.join(__dirname, "..", "..", "edge", "viewer-request.js"), "utf8")` and do the replacement with a single-match check, as the Interfaces block states.

- [ ] **Step 6: Run both suites**

Run: `cd edge && npm test` then `cd ../infra && pnpm test -- edge-code`
Expected: PASS both. (`CdnStack` still uses `FunctionCode.fromFile`; Task 7 switches it.)

- [ ] **Step 7: Amend `docs/contracts.md`**

§5: the first line is `import cf from 'cloudfront';`; the handler is `async`; for `/vector/*` and `/basemaps/tiles/*` only, and only when routing is enabled, the function looks the gateway-manifest key up in the KeyValueStore and calls `cf.selectRequestOriginById("gateway-" + region)` when the value names a non-home region the distribution has an origin for; a missing key, a lookup error, an unknown or non-string value, or any exception means the default origin, and the routing code never turns a request into an error; the set of valid regions is generated at synth time from `gatewayRegions` and never hand-edited; the source file stays under 10,240 bytes and so does the generated code.
New §11 "Routing table": key = first 32 lowercase hex characters of SHA-256 of the gateway-manifest key (the tileset ID, or `<set>/<build>` for a basemap build) — tileset IDs can exceed the store's 512-byte key limit; value = the AWS region name; only non-home assignments are stored; an empty store means "everything in the home region".

- [ ] **Step 8: Commit**

```bash
git add edge infra/lib/edge-code.ts infra/test/edge-code.test.ts docs/contracts.md
git commit -m "feat(edge): route a tile request to its tileset's region"
```

---

### Task 7: CloudFront — per-region origins, the KeyValueStore, and the generated function code

Depends on spike answers **A1** (origin shape proved to sign correctly) and **A4** (Origin Shield available in each listed region; a region without it gets `originShieldEnabled: false` and a synth warning). Contract amendment: **§2**'s route table gains a note that `/__origin/{region}/*` behaviours exist only so CloudFront declares the per-region origins, and the edge answers 404 for them like anything else outside the table.

**Files:**
- Create: `infra/lib/signed-function-url-origin.ts`
- Modify: `infra/lib/cdn-stack.ts`
- Modify: `infra/lib/build-app.ts`
- Modify: `docs/contracts.md` §2
- Test: `infra/test/cdn-stack.test.ts`, `infra/test/signed-function-url-origin.test.ts`

**Interfaces:**
- Consumes: `RegionalGatewayStack.gatewayFunctionUrl`/`gatewayRegion` (Task 4); `viewerRequestCode` (Task 6); `nonHomeGatewayRegions` (Task 2).
- Produces:
  - `class SignedFunctionUrlOrigin extends cloudfront.OriginBase` with props `{ originId: string; originAccessControlId: string; readTimeout: Duration; keepaliveTimeout: Duration; originShieldRegion?: string }`, constructed from a Function URL's host; it renders `originSslProtocols: [TLSv1.2]`, `originProtocolPolicy: HTTPS_ONLY`, the timeouts, and `originAccessControlId`, and **adds no Lambda permission** (Task 4's regional stack owns those).
  - `CdnStackProps.regionalGatewayFunctionUrls: { readonly region: string; readonly functionUrl: lambda.IFunctionUrl }[]`
  - `CdnStack.routingKeyValueStore: cloudfront.KeyValueStore` (consumed by Task 10's IAM)

- [ ] **Step 1: Write the failing tests** in `infra/test/cdn-stack.test.ts`

```ts
it("keeps the two existing origin ids unchanged", …)
  // ['CdnStackDistributionOrigin1486778D3', 'CdnStackDistributionOrigin29874163D', 'gateway-eu-central-1']
  // — the first two are today's synthesized ids; a change to them replaces live origins.
it("keeps the first three behaviours in contracts §2 order", …)   // *.json, /vector/*, /basemaps/tiles/* then the origin-declaration ones
it("declares one origin per non-home region with its own OAC and Origin Shield", …)
  // Id 'gateway-eu-central-1', OriginShield { Enabled: true, OriginShieldRegion: 'eu-central-1' },
  // OriginAccessControlId present, CustomOriginConfig OriginKeepaliveTimeout 60 / OriginReadTimeout 10
it("attaches each regional origin to a /__origin/<region>/* behaviour so CloudFront declares it", …)
it("creates no Lambda permission for a regional origin in this stack", …)
  // exactly the two permissions that exist today (both for the home-region function)
it("creates the routing key value store and associates it with the function", …)
  // AWS::CloudFront::KeyValueStore Name 'portolan-tiles-gateway-routing', no ImportSource (it ships empty),
  // AWS::CloudFront::Function FunctionConfig.KeyValueStoreAssociations quantity 1, Runtime cloudfront-js-2.0
it("ships the generated function code, not the raw file", …)      // FunctionCode contains '"eu-central-1":1' and '"enabled":true'
it("ships a disabled routing table when gatewayRouting=off", …)   // '"enabled":false', store still created
it("creates no regional origin and no extra behaviour with only the home region", …)
```

In `infra/test/signed-function-url-origin.test.ts`, bind the origin inside a throwaway stack and assert the rendered `originProperty` (id, domain name derived from the URL, OAC id, shield, timeouts).

- [ ] **Step 2: Run them to verify they fail**

Run: `cd infra && pnpm test -- cdn-stack`
Expected: FAIL — no regional origins, no key value store.

- [ ] **Step 3: Implement `SignedFunctionUrlOrigin`**

Subclass `cloudfront.OriginBase` (the pattern `FunctionUrlOrigin` itself uses), domain name `Fn.select(2, Fn.split("/", functionUrl.url))`, and override `bind()` to merge `originAccessControlId` into the rendered `originProperty`. Comment why this exists rather than `FunctionUrlOrigin.withOriginAccessControl`: that helper's `addInvokePermission` creates the `AWS::Lambda::Permission` in the *distribution's* stack, which cannot name a function in another region.

- [ ] **Step 4: Implement the CdnStack changes**

- One shared `new cloudfront.FunctionUrlOriginAccessControl(this, "RegionalGatewayOac", {})` (defaults to SIGV4/always, origin type `lambda`) for every regional origin.
- One `SignedFunctionUrlOrigin` per entry of `regionalGatewayFunctionUrls`, `originId: \`gateway-${region}\``, `originShieldRegion: region` when `config.gatewayOriginShield === "on"`, the same `readTimeout: 10s` / `keepaliveTimeout: 60s` as the home origin.
- **Append** `"/__origin/<region>/*": { origin: regionalOrigin, ...commonBehaviorOptions }` to `additionalBehaviors` after the three existing keys (CDK binds origins in behaviour-insertion order, so appending leaves today's `Origin1`/`Origin2` ids untouched — asserted in Step 1). A comment must state that these behaviours are unreachable: the edge allowlist has no `/__origin/` route, so the viewer-request function answers 404 before CloudFront ever uses them; they exist only because `cf.selectRequestOriginById` requires the origin to be declared on the distribution and CDK declares only origins a behaviour references.
- `this.routingKeyValueStore = new cloudfront.KeyValueStore(this, "GatewayRouting", { keyValueStoreName: "portolan-tiles-gateway-routing", comment: "tileset key -> AWS region for the viewer-request function (docs/contracts.md §11)" })` — **no `importSource`**: it ships empty, which is what keeps Task 7 dark.
- The `cloudfront.Function` switches from `FunctionCode.fromFile` to `FunctionCode.fromInline(viewerRequestCode({ regions: config.gatewayRegions, routing: config.gatewayRouting }))` and gains `keyValueStore: this.routingKeyValueStore`.
- `build-app.ts` passes `regionalGatewayFunctionUrls` from the Task 4 stacks (CdnStack already sets `crossRegionReferences: true`, which is what carries the other regions' Function URL into this stack).

- [ ] **Step 5: Run the tests and the offline synth**

Run: `cd infra && pnpm test && pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org`
Expected: PASS; synth succeeds.

- [ ] **Step 6: Amend `docs/contracts.md` §2 and commit**

```bash
git add infra/lib infra/test docs/contracts.md
git commit -m "feat(infra): per-region CloudFront origins and the routing key value store"
```

---

### Task 8: Sync — storage groups, sampling, and the assignment rule

Pure logic, no AWS. Contract amendment: **§6** gains the `gateway_routing` top-level object of `manifest/full.json`, and **§11** gains the `manifest/routing.json` document shape.

**Files:**
- Create: `sync/src/portolan_tiles_sync/routing.py`
- Modify: `schema/manifest-full.schema.json`
- Modify: `docs/contracts.md` (§6, §11)
- Test: `sync/tests/test_routing.py`

**Interfaces:**
- Consumes: the gateway manifest's shape (contracts §3) — group membership comes from each entry's `u`, which is already the URL the gateway reads.
- Produces (all in `routing.py`):
  - `HOME_REGION_FALLBACK_REASON`, `MARGIN_FRACTION = 0.25`, `MARGIN_MS = 20.0`, `CONSECUTIVE_RUNS = 2`, `MAX_ROUTING_KEYS = 50_000`, `KVS_SIZE_WARN_BYTES = 4 * 1024 * 1024`
  - `storage_group_key(read_url: str) -> str` (`""` when the URL is unusable)
  - `group_members(gateway: Mapping[str, Any]) -> dict[str, list[str]]` — group → sorted unique `u`
  - `gateway_keys_by_group(gateway: Mapping[str, Any]) -> dict[str, list[str]]` — group → sorted gateway-manifest keys (`vector` keys and `basemaps` keys together)
  - `sample_urls(urls: Sequence[str], *, limit: int = 4) -> list[str]` — deterministic, evenly spaced over `sorted(set(urls))`
  - `median_ms(values: Sequence[float]) -> float | None`
  - `@dataclass(frozen=True, slots=True) class GroupAssignment: region: str; pending_region: str | None; pending_runs: int; reason: str`
  - `assign_group(*, medians: Mapping[str, float], previous: Mapping[str, Any] | None, home_region: str) -> GroupAssignment`
  - `routing_key(gateway_key: str) -> str` — `hashlib.sha256(gateway_key.encode()).hexdigest()[:32]`
  - `desired_routing_keys(*, keys_by_group: Mapping[str, Sequence[str]], assignments: Mapping[str, GroupAssignment], home_region: str) -> dict[str, str]`
  - `routing_state(*, assignments, medians_by_group, keys_by_group, regions: Sequence[str], measured_iso: str) -> dict[str, Any]`
  - `previous_routing_groups(previous_full: Mapping[str, Any] | None) -> tuple[dict[str, dict[str, Any]], list[str]]` — shape-checked, bad entries dropped with a warning
  - `routing_document(keys: Mapping[str, str], *, generated_iso: str) -> dict[str, Any]` → `{"schema": 1, "generated": …, "keys": {…}}`
  - `routing_size_warnings(keys: Mapping[str, str]) -> list[str]`

- [ ] **Step 1: Write the failing tests** in `sync/tests/test_routing.py`

Grouping (the hosts from `multiregion-measurements.md`):

```python
@pytest.mark.parametrize(("url", "expected"), [
    ("https://storage.googleapis.com/carto-open-catalogs/a/b.pmtiles",
     "https://storage.googleapis.com/carto-open-catalogs"),
    ("https://example.blob.core.windows.net/utrecht/x.pmtiles",
     "https://example.blob.core.windows.net/utrecht"),
    ("https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/p/v4.pmtiles",
     "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop"),
    ("https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/x/base.pmtiles",
     "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com"),
    ("https://parquetry.geomermaids.com/a/b.pmtiles", "https://parquetry.geomermaids.com"),
    ("https://pub-abc.r2.dev/x.pmtiles", "https://pub-abc.r2.dev"),
    ("http://insecure/x.pmtiles", ""),
    ("not a url", ""),
])
def test_storage_group_key(url, expected): ...
```

Assignment — one test per branch, with the measured numbers:

```python
def test_switches_a_new_group_immediately_when_the_margin_is_met()
    # medians {us-west-2: 398.0, eu-central-1: 41.0}, previous=None -> region eu-central-1, reason "new group"
def test_first_of_two_runs_keeps_the_current_region_and_records_pending()
    # previous {"region": "us-west-2"} -> region us-west-2, pending_region eu-central-1, pending_runs 1
def test_second_consecutive_run_switches()
    # previous {"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1} -> eu-central-1
def test_a_pending_region_that_changes_restarts_the_count()
def test_a_near_tie_never_moves_across_three_runs()                  # REVIEW FOCUS 4
    # eu-central-1 41.0 vs eu-west-3 38.0: fails both the 25% and the 20 ms tests, three runs in a row
def test_a_margin_in_percent_but_not_in_milliseconds_does_not_move() # 24.0 vs 17.0 ms
def test_a_margin_in_milliseconds_but_not_in_percent_does_not_move() # 398.0 vs 310.0 ms
def test_a_group_whose_current_region_did_not_report_keeps_it()      # REVIEW FOCUS 5
    # medians lack us-west-2 -> region us-west-2, reason names the missing measurement
def test_the_best_region_already_current_clears_pending()
```

Keys and documents:

```python
def test_routing_key_is_the_first_32_hex_of_sha256()   # pinned: sha256(b"carto/boundaries").hexdigest()[:32]
def test_desired_keys_omit_home_region_groups()
def test_desired_keys_cover_basemap_builds()           # key "protomaps/abc123"
def test_routing_state_records_medians_pending_and_counts()
def test_previous_routing_groups_drops_a_malformed_entry_with_a_warning()
def test_routing_size_warnings_fire_above_four_megabytes()
def test_more_than_fifty_thousand_keys_is_a_warning_not_a_crash()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_routing.py -v`
Expected: FAIL — no module `portolan_tiles_sync.routing`.

- [ ] **Step 3: Implement `routing.py`**

`storage_group_key` keeps `scheme://host` lowercased, and appends `/` + the first path segment only for the multi-tenant hosts: `storage.googleapis.com`, any host ending `.blob.core.windows.net`, any host ending `.r2.cloudflarestorage.com`, and path-style S3 (`s3.amazonaws.com` or `^s3[.-][a-z0-9-]+\.amazonaws\.com$`). The assignment rule is the one in the tests; write it as a single function with an explicit `reason` string per branch (the reason is published in the state and read by operators).

- [ ] **Step 4: Run the tests and the linter**

Run: `cd sync && uv run pytest tests/test_routing.py -v && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 5: Extend `schema/manifest-full.schema.json` and amend contracts**

Add a `gateway_routing` property (not required, so an older manifest still validates): object with `schema` (const 1), `measured` (string), `regions` (array of string), and `groups` → per group `{region, pending_region (string|null), pending_runs (integer ≥ 0), medians_ms (object of number), samples (integer), tilesets (integer), reason (string)}`. Mirror the same shape in contracts §6's JSON block, and add `manifest/routing.json`'s shape to §11, noting that it is a private `manifest/` object (never routed by the edge) and that nothing is added to the public per-catalog documents.

- [ ] **Step 6: Commit**

```bash
git add sync/src/portolan_tiles_sync/routing.py sync/tests/test_routing.py schema/manifest-full.schema.json docs/contracts.md
git commit -m "feat(sync): storage groups and the measured region-assignment rule"
```

---

### Task 9: Sync — measure from every region and write the routing state

**Files:**
- Create: `sync/src/portolan_tiles_sync/regionprobe.py`
- Modify: `sync/src/portolan_tiles_sync/manifest.py` (one setter)
- Modify: `sync/src/portolan_tiles_sync/cli.py` (`build` arguments, the routing step, the summary)
- Test: `sync/tests/test_regionprobe.py`, `sync/tests/test_cli_routing.py`

**Interfaces:**
- Consumes: everything `routing.py` produces (Task 8); the probe's input/output JSON (Task 5, contracts §10); `manifest.PrepareResult.full`/`.gateway`/`.previous_full`/`.warnings`; `manifest.iso_z`.
- Produces:
  - `regionprobe.PROBE_FUNCTION_NAME = "portolan-region-probe"`, `DEFAULT_SAMPLE_PER_GROUP = 4`, `MAX_URLS_PER_INVOKE = 64`
  - `@dataclass(frozen=True, slots=True) class RegionProbeResult: medians_by_group: dict[str, dict[str, float]]; regions_reported: list[str]; samples_by_group: dict[str, int]; warnings: list[str]`
  - `def probe_regions(*, members_by_group: Mapping[str, Sequence[str]], regions: Sequence[str], client_factory: Callable[[str], Any], sample_limit: int = DEFAULT_SAMPLE_PER_GROUP) -> RegionProbeResult`
  - `manifest.set_gateway_routing(full: dict[str, Any], state: Mapping[str, Any] | None) -> None` (mirrors `set_basemaps` at `manifest.py:572`)
  - CLI: `build --gateway-regions us-west-2,eu-central-1` (default: unset → the routing step is skipped entirely) and `build --skip-routing`; the step writes `manifest/routing.json` into the output tree and `gateway_routing` into `full.json`.

- [ ] **Step 1: Write the failing tests** in `sync/tests/test_regionprobe.py`

A fake lambda client factory (no boto3 calls, no network): `client_factory(region)` returns an object whose `invoke(FunctionName=…, Payload=…)` returns a canned response per region.

```python
def test_one_invoke_per_region_with_the_sampled_urls()
def test_medians_are_per_group_per_region()
def test_chunks_more_than_64_urls_into_several_invokes()
def test_a_region_whose_invoke_raises_is_excluded_with_a_warning()      # REVIEW FOCUS 5
def test_a_region_returning_FunctionError_is_excluded_with_a_warning()
def test_a_region_returning_unparseable_json_is_excluded_with_a_warning()
def test_a_per_url_error_entry_is_dropped_not_counted_as_zero()
def test_a_group_with_no_successful_read_in_any_region_has_no_medians()
def test_a_payload_naming_a_different_region_than_asked_is_rejected()
```

In `sync/tests/test_cli_routing.py`, drive `build` end to end with mocked probes (reuse the fixtures of `tests/test_cli.py`) and a fake client factory injected through the CLI's seam:

```python
def test_build_writes_gateway_routing_and_manifest_routing_json()
def test_build_without_gateway_regions_writes_neither()
def test_build_with_only_the_home_region_writes_an_empty_key_map()
def test_a_failed_routing_step_carries_the_previous_state_forward_and_warns()
def test_a_partial_run_skips_routing_and_carries_the_previous_state()     # --catalog / --skip-* set
def test_full_json_validates_against_the_schema_with_gateway_routing()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_regionprobe.py tests/test_cli_routing.py -v`
Expected: FAIL — no module `portolan_tiles_sync.regionprobe`.

- [ ] **Step 3: Implement `regionprobe.py`**

One synchronous `invoke` per region per chunk (the probe is fast; `boto3` clients are built by the injected factory so tests never touch AWS). A region is "reported" only if every one of its invokes returned a parseable payload whose `region` equals the region asked; otherwise it is excluded with a warning naming the region and the reason — never a raised exception.

- [ ] **Step 4: Implement the build wiring in `cli.py`**

After `manifest.prepare_manifests` and the basemaps step (so `result.gateway` is final) and **before** the manifests are written: when `--gateway-regions` names two or more regions, the run is not `partial`, and `--skip-routing` is absent, compute `members_by_group`/`keys_by_group` from `result.gateway`, call `probe_regions`, `assign_group` per group against `previous_routing_groups(result.previous_full)`, then `manifest.set_gateway_routing(result.full, routing_state(...))` and write `routing.routing_document(desired_routing_keys(...), generated_iso=now_iso)` to `manifest/routing.json` through `siteio.write_json` inside the existing `guard.item_guard` pattern, extending `result.warnings` with `routing_size_warnings(...)`. Any failure of the whole step (an exception, no region reported, every group unmeasured) carries the previous `gateway_routing` forward unchanged, regenerates `manifest/routing.json` from those carried assignments, and adds a warning — the site publish is never affected. Print one summary line: regions reported, groups measured, groups moved, keys in the table.

- [ ] **Step 5: Run every sync test and the linter**

Run: `cd sync && uv run pytest && uv run ruff check .`
Expected: PASS, clean.

- [ ] **Step 6: Commit**

```bash
git add sync/src/portolan_tiles_sync sync/tests
git commit -m "feat(sync): measure read times per region and record the routing state"
```

---

### Task 10: Sync — publish the routing table as a diff, and the IAM to do it

Depends on spike answer **A3** (propagation time, quoted in the runbook) for the operator-facing wording only.

**Files:**
- Create: `sync/src/portolan_tiles_sync/routing_table.py`
- Modify: `sync/pyproject.toml` (one new dependency)
- Modify: `sync/src/portolan_tiles_sync/cli.py` (`publish --kvs-arn`)
- Modify: `infra/lib/oidc-stack.ts`, `infra/lib/build-app.ts`
- Modify: `.github/workflows/sync.yml`
- Test: `sync/tests/test_routing_table.py`, `infra/test/oidc-stack.test.ts`

**Interfaces:**
- Consumes: `manifest/routing.json` (Task 9); `CdnStack.routingKeyValueStore` (Task 7); `publish.run_publish`'s `(result, exit_code)` contract (`publish.py:572`).
- Produces:
  - `KVS_BATCH_LIMIT = 50`
  - `def load_routing_document(site_dir: Path) -> dict[str, str] | None`
  - `def read_existing_keys(kvs_client: Any, kvs_arn: str) -> tuple[dict[str, str], str]` — paginated `list_keys` plus the `ETag` from `describe_key_value_store`
  - `@dataclass(frozen=True, slots=True) class RoutingDiff: puts: dict[str, str]; deletes: list[str]`
  - `def plan_routing_diff(desired: Mapping[str, str], existing: Mapping[str, str]) -> RoutingDiff`
  - `@dataclass(frozen=True, slots=True) class RoutingPublishResult: applied_puts: int; applied_deletes: int; batches: int; dry_run: bool; warnings: list[str]; errors: list[str]`
  - `def publish_routing_table(*, site_dir: Path, kvs_arn: str, kvs_client: Any, dry_run: bool = False) -> RoutingPublishResult` — **never raises**
  - CLI: `publish --kvs-arn ARN` (optional; omitted → no routing publish), run only after `run_publish` returned exit code 0, and its failure never changes the publish exit code.

- [ ] **Step 1: Write the failing tests** in `sync/tests/test_routing_table.py`

Use `botocore.stub.Stubber` on a real `boto3.client("cloudfront-keyvaluestore", region_name="us-east-1")` (no network). The API shapes are fixed: `update_keys(KvsARN=…, IfMatch=…, Puts=[{"Key","Value"}], Deletes=[{"Key"}])` returning a new `ETag`.

```python
def test_the_client_can_be_built_and_signed_offline()      # fails without botocore[crt]: MissingDependencyException
def test_only_changed_keys_are_put_and_removed_keys_deleted()
def test_an_unchanged_table_sends_no_update_keys_call()
def test_fiftyone_changes_go_out_in_two_batches_threading_the_etag()
def test_a_conflict_rereads_and_retries_once()
def test_a_conflict_on_the_retry_reports_an_error_and_stops()
def test_an_api_failure_returns_errors_and_never_raises()
def test_a_missing_routing_document_is_a_warning_not_an_error()
def test_dry_run_reads_but_writes_nothing()
def test_a_value_naming_a_region_is_written_verbatim()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd sync && uv run pytest tests/test_routing_table.py -v`
Expected: FAIL — no module, and the first test fails with
`botocore.exceptions.MissingDependencyException: ... Use pip install botocore[crt]` (verified on this checkout: the KeyValueStore data-plane endpoint resolves to SigV4A, which botocore can only sign with the CRT extra).

- [ ] **Step 3: Add the dependency with its justification**

In `sync/pyproject.toml`'s `dependencies`, add `"botocore[crt]>=1.44.11",` with a comment: the CloudFront KeyValueStore data plane signs with SigV4A, which botocore refuses without `awscrt` (`MissingDependencyException`); the alternative — shelling out to the AWS CLI, which bundles CRT — was rejected because `publish` is boto3 throughout and a subprocess would make the optimistic-concurrency retry untestable. Then `uv sync --project .` (or `uv lock`) so the lockfile matches, and confirm the wheel installs on this machine. **If `awscrt` has no wheel for the runner platform, stop and report** rather than inventing a fallback.

- [ ] **Step 4: Implement `routing_table.py` and the CLI wiring**

`publish_routing_table` catches `Exception` around everything and reports through `errors`. In `cli.py`'s `_run_publish`, after a zero exit from `run_publish`, build `boto3.client("cloudfront-keyvaluestore")` and call it when `--kvs-arn` is given; append its counts, warnings and errors to the printed summary and keep the exit code from `run_publish`.

- [ ] **Step 5: Write the failing IAM tests, then implement**

`infra/test/oidc-stack.test.ts`:

```ts
it("lets the sync role read and write the routing key value store only", …)
  // Actions cloudfront-keyvaluestore:DescribeKeyValueStore/ListKeys/GetKey/PutKey/DeleteKey/UpdateKeys,
  // Resource = the store's ARN (Ref/GetAtt), never "*"
it("lets the sync role invoke the region probes in any region", …)
  // lambda:InvokeFunction on arn:aws:lambda:*:111111111111:function:portolan-region-probe
```

Then add the two statements to `syncRole` in `infra/lib/oidc-stack.ts`, with a new `OidcStackProps.routingKeyValueStoreArn: string` passed from `build-app.ts` (`cdn.routingKeyValueStore.keyValueStoreArn`; `OidcStack` already depends on `CdnStack`, so this is not a cycle).

- [ ] **Step 6: Wire `sync.yml`**

Add to the `Build site` step's args `--gateway-regions "${{ vars.GATEWAY_REGIONS }}"` and to the `Publish` step `--kvs-arn "${{ vars.ROUTING_KVS_ARN }}"`, each only when the variable is non-empty (same guarded-append style as the existing `force` handling, so an unset variable behaves exactly as today). Add a step-summary line for the routing result.

- [ ] **Step 7: Run every suite**

Run: `cd sync && uv run pytest && uv run ruff check .` then `cd ../infra && pnpm test` then `actionlint .github/workflows/sync.yml`
Expected: PASS, clean.

- [ ] **Step 8: Commit**

```bash
git add sync infra/lib infra/test .github/workflows/sync.yml
git commit -m "feat(sync): publish the routing table as a diff with optimistic concurrency"
```

---

### Task 11: Deploy pipeline, the "Adding a region" runbook, and the Server-Timing correction

Contract amendment: **§4**'s sentence claiming a cache hit still shows the original miss's `Server-Timing` is wrong and must be corrected (measured: CloudFront does **not** return `Server-Timing` on a cache hit).

**Files:**
- Modify: `scripts/ci-cdk-context.sh`
- Modify: `scripts/tests/test-ci-cdk-context.sh`
- Modify: `.github/workflows/deploy.yml`
- Modify: `infra/README.md`, `docs/runbook/operations.md`, `README.md`, `docs/contracts.md` §4
- Test: `scripts/tests/test-ci-cdk-context.sh`

**Interfaces:**
- Consumes: the context keys `gatewayRegions`/`gatewayRouting` (Task 2) and the stack ids `GatewayStack-<region>` / `RegionProbeStack-<region>` (Tasks 4, 5).
- Produces: `GATEWAY_REGIONS` and `GATEWAY_ROUTING` as optional environment inputs to `scripts/ci-cdk-context.sh`, emitted as `-c gatewayRegions=…` / `-c gatewayRouting=…` only when non-empty.

- [ ] **Step 1: Write the failing script tests** in `scripts/tests/test-ci-cdk-context.sh`

Following the file's existing case style:

```sh
# unset GATEWAY_REGIONS / GATEWAY_ROUTING -> neither argument appears (cdk.json's defaults win)
# GATEWAY_REGIONS="us-west-2,eu-central-1" -> "-c" then "gatewayRegions=us-west-2,eu-central-1"
# GATEWAY_ROUTING="off" -> "-c" then "gatewayRouting=off"
# a value containing a newline -> error naming the variable, nothing on stdout
```

- [ ] **Step 2: Run them to verify they fail**

Run: `bash scripts/tests/test-ci-cdk-context.sh`
Expected: FAIL on the new cases.

- [ ] **Step 3: Implement the script change**

Same pattern as `GATEWAY_RESERVED_CONCURRENCY` (`scripts/ci-cdk-context.sh:103-122`): validate first (`reject_newline`), print later. Bash 3.2, shellcheck-clean. Update the header comment's "Optional" list.

- [ ] **Step 4: Add the regional deploy step to `.github/workflows/deploy.yml`**

Add `GATEWAY_REGIONS: ${{ vars.GATEWAY_REGIONS }}` and `GATEWAY_ROUTING: ${{ vars.GATEWAY_ROUTING }}` to the job-level `env:` (non-secret, same reasoning as the existing entries). After `Deploy DataStack` and **before** `Deploy CdnStack`, add one step "Deploy regional gateway and probe stacks" that builds the context args the same way as every other step and then deploys every regional stack the app declares, so adding a region needs no workflow change:

```bash
stacks="$(pnpm exec cdk list "${args[@]}" | grep -E '^(RegionProbeStack|GatewayStack)-' || true)"
for stack in $stacks; do
  pnpm exec cdk deploy "$stack" --require-approval never "${args[@]}"
done
```

- [ ] **Step 5: Correct `docs/contracts.md` §4 and update the three docs**

Grep for the stale claim first (`grep -rn "cache hit still shows" docs README.md engines`) and fix every copy: `Server-Timing` describes the origin fetch that produced the response and is returned **only** on a response CloudFront served from the origin — a cache hit carries no `Server-Timing` at all (measured 2026-12-02).
`infra/README.md`: the two new context keys in the context table; the regional stacks and the deploy order (DnsStack → EdgeStack → DataStack → RegionProbeStack-* / GatewayStack-* → CdnStack → OpsStack); why the `/__origin/<region>/*` behaviours exist; why the regional invoke permissions are scoped to `distribution/*`.
`docs/runbook/operations.md`: a new "Adding a gateway region" section that is literally — 1. enable the region on the account if it is opt-in; 2. `scripts/cdk.sh --profile portolan-tiles bootstrap aws://<account>/<region>` once; 3. add the region to `gatewayRegions` (the `GATEWAY_REGIONS` repository variable, or `infra/cdk.json` for the default); 4. merge — plus "Routing kill switch" (`GATEWAY_ROUTING=off` and redeploy CdnStack, or empty the store; either way every request falls back to the home region, which serves every tileset correctly) and "Read the routing state" (`manifest/full.json`'s `gateway_routing`, `manifest/routing.json`, and the `x-portolan-gateway-region` response header), quoting the spike's measured propagation time (A3) for how long a store write takes to reach the edge.
`README.md`: a short "Multi-region gateway" paragraph under "How it works" and the new response header in the usage section.

- [ ] **Step 6: Run the checks**

Run: `bash -n scripts/ci-cdk-context.sh && shellcheck scripts/ci-cdk-context.sh scripts/tests/test-ci-cdk-context.sh && bash scripts/tests/test-ci-cdk-context.sh && actionlint .github/workflows/*.yml`
Expected: PASS, clean.

- [ ] **Step 7: Commit**

```bash
git add scripts .github/workflows/deploy.yml infra/README.md docs README.md
git commit -m "feat(infra): deploy every regional stack and document adding a region"
```

---

### Task 12: Staged rollout and live verification (CONTROLLER-ONLY)

Every step here touches production AWS or `main` and needs the owner's approval before it runs. Nothing in Tasks 2–11 depends on it.

**Files:**
- Modify: `.superpowers/sdd/2026-12-02-multi-region-gateway/rollout-log.md` (created here; the record of what was verified)

**Interfaces:**
- Consumes: the whole feature; spike answers A1–A5.
- Produces: the verified-live routing, plus a re-measurement of issue #4's ten tilesets.

- [ ] **Step 1: Owner approval and region enablement**

Confirm `eu-central-1` is enabled on the account and `cdk bootstrap` has run there (`aws --profile portolan-tiles --region eu-central-1 ssm get-parameter --name /cdk-bootstrap/hnb659fds/version`).

- [ ] **Step 2: Merge and deploy with an empty store, routing honoured**

Merge the branch, let `deploy.yml` run (regional stacks, then CdnStack). The KeyValueStore ships empty, so behaviour must be unchanged.

- [ ] **Step 3: Verify nothing changed**

For five tilesets across the storage groups: `curl -sS -D- -o /dev/null https://tiles.portolan-sdi.org/vector/<id>/<z>/<x>/<y>.mvt` twice. Expected: `x-portolan-gateway-region: us-west-2` on every miss, `Server-Timing` on misses only, 200/204 as before. Also confirm `/__origin/eu-central-1/x` returns the edge's 404 JSON.

- [ ] **Step 4: Prove the second region serves correctly before anything is routed to it**

Invoke the eu-central-1 gateway directly (`aws --profile portolan-tiles --region eu-central-1 lambda invoke` with a Function URL payload, or a signed `curl`): it must return a real tile and `x-portolan-gateway-region: eu-central-1` — this is the check for Review Focus 3 (a regional gateway that cannot read the home-region manifest would answer 503 here).

- [ ] **Step 5: First sync writes assignments**

Final design (review fix round 1, R1): there is no `GATEWAY_REGIONS` repository variable — the region list has exactly one source, the committed `infra/cdk.json` (`.context.gatewayRegions`), which `sync.yml` already reads directly. Set only the `ROUTING_KVS_ARN` repository variable — that alone switches the sync side of routing on — run `sync.yml` manually, and read the run summary: regions reported, groups measured, groups moved. Then `aws cloudfront-keyvaluestore describe-key-value-store` for the item count. Expect **no** moves on the first run for groups with history and immediate moves for the two big EU groups only if the margin is met; a second run completes the hysteresis.

- [ ] **Step 6: Verify routing live**

One EU-hosted tileset (a `carto-open-catalogs` and an Azure-Utrecht one) and one us-west-2-hosted tileset, each with a cache-busting fresh tile: the EU ones must answer `x-portolan-gateway-region: eu-central-1` and the us-west-2 one must still answer `us-west-2`. Record `Server-Timing` for each.

- [ ] **Step 7: Re-measure issue #4's ten tilesets and log the result**

Re-run the issue #4 cold-tile measurement for the same ten tilesets, from a European and a US vantage point, and write `rollout-log.md`: before/after time to first byte per tileset, the assignments in effect, and whether the 0.35 s target is met. If a regression appears, use the kill switch (`GATEWAY_ROUTING=off`, redeploy CdnStack) and report.
