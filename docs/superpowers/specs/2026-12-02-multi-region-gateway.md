# Multi-region gateway — design

Status: approved direction (owner, 2026-12-02): run the gateway in several AWS regions,
send each tile request to the region closest to that tileset's data, and make adding a
region easy.

## Why

The gateway runs only in us-west-2. Measured on 2026-12-02 (after the header cache and
Origin Shield changes of issue #4):

- 43% of tilesets are read from S3 in us-west-2 (26 ms per 16 KiB read from the gateway).
- 54% are hosted in Europe: Google Cloud Storage `carto-open-catalogs` (33% of all
  tilesets; 398 ms per read from us-west-2, 41 ms from eu-central-1) and Azure Blob in
  the Netherlands (20%; 157 ms versus 12 ms).
- A tile needs two to four sequential reads, so a first cold tile on EU-hosted data still
  takes about 1.0–1.5 s to first byte, against the 0.35 s target of issue #4.
- A viewer in Europe additionally pays about 220 ms for the CloudFront-edge ↔ us-west-2
  hop, which disappears when the gateway that serves them is in Europe.
- eu-central-1 and eu-west-3 are within noise of each other; one EU region captures the
  whole gain (about 152 ms saved per read, averaged over all tilesets).
- No storage host was "flat" across regions, including Cloudflare-fronted ones, and no
  provider-neutral location header exists. Measuring read time is the only rule that
  works for every host.

## Decisions

### D1. Regions are one list

CDK context `gatewayRegions`: an ordered list of AWS region names. The FIRST entry is the
home region and must equal the region of the site bucket (`us-west-2`). Default in
`infra/cdk.json`: `["us-west-2", "eu-central-1"]`. Everything else derives from this
list: stacks, CloudFront origins, the edge function's set of valid regions, the regions
the sync job measures from. Adding a region is: enable the region on the account if it
is opt-in, `cdk bootstrap` it once, add it to the list, merge. No other code change.

### D2. Every region can serve every tileset

Each region runs the same gateway binary against the same gateway manifest (read from
the site bucket in the home region). Routing is only an optimisation: a request that
lands in the "wrong" region is served correctly, just more slowly. This is what makes
every failure mode below safe.

### D3. Routing happens in the existing CloudFront Function

The viewer-request CloudFront Function (already JS runtime 2.0) looks the tileset up in a
CloudFront KeyValueStore and, when the value names a non-home region that the
distribution has an origin for, calls `cf.selectRequestOriginById("gateway-" + region)`.

- Origins are declared per region in CDK with explicit IDs `gateway-<region>`, each with
  its own Origin Access Control and Origin Shield in its own region (60 s keep-alive as
  today). The home region's origin stays the behaviour's default origin.
- The function's set of valid regions is generated at synth time from `gatewayRegions`
  (no hand-edited list in the function source). A stored value that is not in that set is
  ignored.
- Key: the first 32 hex characters of SHA-256 of the gateway-manifest key of the tileset
  (tileset IDs can exceed the store's 512-byte key limit). Value: the AWS region name.
- Only NON-home assignments are stored. A missing key, any lookup error, an unknown
  value, or any exception in the routing code means "use the default origin". The routing
  code must never turn a request into an error.
- Lambda@Edge (what marblecutter used) is ruled out: its origin-request event cannot
  attach OAC signing to a Lambda Function URL origin, and the gateway requires IAM auth.
- The cache key is unchanged (origin is not part of it).
- The function is 7.7 KB of a 10 KB limit today; the plan must keep it under the limit
  (measure the built artefact in a test).

### D4. The region is chosen by measurement, per storage group

- A small probe function (Python standard library) is deployed in every gateway region.
  Given a list of HTTPS URLs it times 16 KiB range reads and returns the timings. It is
  invocable only by the sync job's role.
- The sync job groups archives by storage location (scheme + host, plus the bucket /
  account / container segment for multi-tenant hosts such as `storage.googleapis.com`,
  path-style S3 and `*.blob.core.windows.net`), measures a small sample per group from
  every region each run, and assigns the GROUP to a region. All tilesets of a group share
  its region.
- Stability: a group changes region only when another region's median is better by at
  least 25% AND at least 20 ms on two consecutive runs. A new group with no history goes
  to the best region immediately when that margin is met, otherwise it stays in the home
  region. A group whose measurement fails keeps its current assignment.
- State lives in `manifest/full.json` (a new top-level object), so it is versioned with
  everything else and visible to operators. Nothing new is added to the public
  per-catalog documents.
- Kill switch: CDK context `gatewayRouting` = `on` (default) | `off`; `off` makes the
  edge function skip the lookup entirely. Emptying the KeyValueStore has the same effect.

### D5. The sync job publishes the routing table

After a successful site publish, the desired key → region map is applied to the
KeyValueStore as a diff (only changed keys), using the API's optimistic-concurrency
token. A failure to update the routing table never fails the publish of the site itself
and is reported in the run summary; the table simply stays as it was (D2).

### D6. Observability

Gateway responses carry `x-portolan-gateway-region: <region>` (from the Lambda's own
environment). Each region has its own gateway alarms. `docs/contracts.md` §4's sentence
about `Server-Timing` on cache hits is corrected (CloudFront does not return it on a
hit; measured).

### D7. Rollout is staged and reversible

1. Spike with throwaway resources (see below) before any production change.
2. Deploy the second region's gateway, origins, store and function with an EMPTY store:
   behaviour is unchanged.
3. The sync job starts writing assignments; routing goes live.
4. Reverse at any time with `gatewayRouting=off` or by emptying the store.

## Unknowns to settle first (spike, throwaway resources, torn down afterwards)

1. Does `cf.selectRequestOriginById` to a second-region Lambda Function URL origin with
   its own OAC produce a valid signature (the docs do not say how the signing region is
   chosen)? If not, does `cf.updateRequestOrigin` with an explicit OAC config work?
2. What does a viewer receive when the function throws, and when a KeyValueStore read
   rejects and is not caught?
3. How long does a KeyValueStore write take to reach the edge?
4. Does Origin Shield exist in every region in the default list?

If (1) fails for both forms, stop: the design needs a different authentication story and
the owner must decide.

## Findings while planning (2026-12-02)

Reading the code against this design turned up points the decisions above did not cover.
The implementation plan resolves them as follows; they are part of the design.

- **Declaring a second-region origin.** CDK attaches an origin to a distribution only
  through a cache behaviour, and `cf.selectRequestOriginById` needs a declared origin. Each
  non-home region therefore gets one unused behaviour, `/__origin/<region>/*`, which the
  edge function answers with a 404 like any unknown route.
- **Invoke permission across regions.** CDK's `FunctionUrlOrigin.withOriginAccessControl`
  creates the Lambda permission in the distribution's stack, which cannot name a function
  in another region. The regional stack creates the permission itself, scoped to
  CloudFront distributions of this account (the exact distribution ARN would make the
  stacks depend on each other in a cycle). The account holds only this service.
- **Reading the manifest across regions.** The gateway's S3 client takes its region from
  the Lambda's own region. A new `MANIFEST_REGION` setting makes the bucket's region
  explicit.
- **Role names are global.** Regional gateway roles carry the region in their name.
- **Writing the routing table needs SigV4A.** The KeyValueStore API cannot be called with
  plain `boto3`; the sync package gains the `botocore[crt]` extra.
- **The edge function gains an import and becomes async** (required for origin selection
  and the store lookup), which amends the edge contract's "no imports" rule.
- **The home region's origin keeps its existing ID.** Only non-home origins are named
  `gateway-<region>`; the function only ever selects those.
- **`x-portolan-gateway-region` is exposed to browsers** through
  `Access-Control-Expose-Headers`.
- **At most six regions**, so the generated edge function stays inside its size limit.
- **The spike also checks a cross-region manifest read**, a fifth question.

## Out of scope

- Routing by viewer location (no measured host benefited from it).
- Per-tileset overrides in `sources/`.
- Serving archive header bytes from the site bucket.
- Migrating to Lambda "web functions" with multi-region endpoints.
- A region in Africa: af-south-1 is not enabled on the account today; D1 makes adding it
  a list change once it is.

## Evidence

Measurements and research are summarised in the plan's workspace
(`multiregion-measurements.md`, `multiregion-research.md`); the numbers above are copied
from them.
