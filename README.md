# tiles.portolan-sdi.org

A public, keyless CDN and tile service for catalogs in the
[Portolan registry](https://registry.portolan-sdi.org/).

Portolan data needs no server: clients can read the published PMTiles, COG,
GeoParquet and Zarr files directly. This service is a convenience layer over
those same public files, for clients that want cached XYZ tiles, WMTS or OGC
API - Tiles instead. One CloudFront distribution fronts a generated S3 "site"
bucket and a Rust Lambda PMTiles gateway; a Python sync job rebuilds the
manifest and every generated document nightly from the Portolan registry plus
an admin allowlist.

Status: under construction, phases 0-1 (foundation, vector tiles and
basemaps). See `docs/plan.md` for the full design and `docs/contracts.md` for
the binding interfaces (IDs, routes, manifest shape, HTTP behaviour).

## URL scheme (phases 0-1)

`{catalog}` is the registry ID (`x-{stem}` for admin-added sources).
`{collection path}` is the STAC collection ID with its slashes kept.
`{tileset ID}` is `{catalog}/{collection path}`, or
`{catalog}/{collection path}/{archive stem}` when a collection has more than
one PMTiles archive. See `docs/contracts.md` §1 for exactly how IDs are
assigned and kept stable across runs.

| Route | Served by | Notes |
|---|---|---|
| `/` | site bucket `index.html` | |
| `/index.json`, `/lookup.json`, `/robots.txt`, `/favicon.ico` | site bucket | |
| `/assets/{file}` | site bucket | CSS/JS/images for the pages |
| `/catalogs/`, `/catalogs/{catalog}/` | site bucket `…/index.html` | |
| `/catalogs/{catalog}/index.json` | site bucket | |
| `/vector/{tileset ID}/{z}/{x}/{y}.mvt` (also `.pbf`) | gateway | |
| `/vector/{tileset ID}/tilejson.json` | site bucket | |
| `/styles/{catalog}/{collection path}/{style ID}.json` | site bucket | |
| `/basemaps/tiles/{set}/{build}/{z}/{x}/{y}.mvt` (also `.pbf`) | gateway | immutable |
| `/basemaps/{set}.json` | site bucket | TileJSON pointing at the current build |
| `/basemaps/styles/{name}.json` | site bucket | |
| `/basemaps/fonts/{fontstack}/{range}.pbf` | site bucket | fontstack aliased at the edge |
| `/basemaps/sprites/{path}` | site bucket | |
| anything else | 404 generated at the edge | includes `/manifest/*` |

## Running each component locally

| Component | Tests | Local run |
|---|---|---|
| `edge/` | `cd edge && npm test` | — (loaded by CloudFront, see `edge/viewer-request.js`) |
| `engines/pmtiles-gateway/` | `cd engines/pmtiles-gateway && cargo test && cargo clippy --all-targets --all-features -- -D warnings && cargo fmt --check` | `MANIFEST_PATH=./gateway.json PORT=8080 cargo run --features local-server --bin local`, then `curl -i http://localhost:8080/vector/<tileset-id>/5/9/12.mvt` |
| `sync/` | `cd sync && uv run pytest && uv run ruff check .` | `uv run --project sync portolan-tiles-sync build --out build/site` (from the repo root; `--out` must be empty or hold a previous build of this job -- pass `--overwrite` to empty it first; see `sync/` for `validate-sources` and `publish`) |
| `infra/` | `cd infra && pnpm install && pnpm test` | `pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org` (dry run; nothing here is deployed by this repository's own tooling) |

See each component's own README (`engines/pmtiles-gateway/README.md`,
`infra/README.md`) for details, including environment variables and the
reasoning behind stack boundaries.

### `build` exit codes (docs/contracts.md §6)

| Code | Meaning |
|---|---|
| 0 | Complete: every manifest, document and page was written. |
| 2 | Circuit breaker tripped (too many tilesets would change status or be removed compared with the previous manifest); nothing written. Pass `--force` to override. |
| 3 | The `--previous` manifest could not be parsed, or its root is not an object; nothing written. Never treated as "no previous manifest". |
| 4 | `lookup.json` or `index.json` is over its hard size limit; nothing written this step. |
| 5 | Too many site-bucket keys were skipped (more than 50, or more than 1% of the keys the run set out to write); the manifests were not written. |
| 6 | `--out` is not empty (and, with `--overwrite`, does not look like a previous build of this job); nothing written. |

Command-line usage errors (a bad flag, a missing required argument) are
`argparse`'s own exit code, also 2 -- distinct in cause from the circuit
breaker, but sharing the same number by `argparse` convention.

## CI/CD

Four workflows under `.github/workflows/`:

| Workflow | Trigger | Does |
|---|---|---|
| `ci.yml` | every pull request, push to `main` | edge, gateway, sync and infra tests in parallel; a `summary` job always reports and is the required check |
| `validate-sources.yml` | pull requests touching `sources/**` | `validate-sources --probe`, report in the job summary; no secrets, no AWS access |
| `sync.yml` | nightly cron, `repository_dispatch` (`registry-export-updated`), push to `main` touching `sources/**`/`sync/**`, manual | rebuilds the manifest and generated documents and publishes them to the site bucket, by assuming `gha-sync` |
| `deploy.yml` | push to `main` touching `infra/**`/`edge/**`/`engines/**`, manual | builds the gateway Lambda artifact and runs `cdk deploy` for every stack except `OidcStack`, by assuming `gha-deploy` under the `production` GitHub environment (must exist and be restricted to `main` — see `docs/runbook/phase-0-account.md`) |

`gha-sync` and `gha-deploy` are GitHub OIDC roles defined in
`infra/lib/oidc-stack.ts` (no long-lived AWS credentials are stored in
GitHub). A third role, `gha-plan`, is also defined there (trusted for
`pull_request` runs, scoped to a read-only `cdk diff`) but is not yet
consumed by any workflow in this repository; its ARN is still exposed as a
repository variable below so a future PR-time plan workflow can use it
without a `infra/` change.

These repository **variables** (Settings → Secrets and variables → Actions
→ Variables) must be set before `sync.yml` or `deploy.yml` can run for real;
they are not secrets, since OIDC means no access keys ever need to be
stored:

| Variable | Used by | Value |
|---|---|---|
| `AWS_ACCOUNT_ID` | `deploy.yml` | the 12-digit "Portolan Tiles" account ID (CDK context `account`) |
| `GHA_DEPLOY_ROLE_ARN` | `deploy.yml` | `arn:aws:iam::<account>:role/gha-deploy` |
| `GHA_SYNC_ROLE_ARN` | `sync.yml` | `arn:aws:iam::<account>:role/gha-sync` |
| `SITE_BUCKET_NAME` | `sync.yml` | the site bucket's name, from `DataStack` |
| `DISTRIBUTION_ID` | `sync.yml` | the CloudFront distribution ID, from `CdnStack` |
| `GATEWAY_RESERVED_CONCURRENCY` | `deploy.yml` | optional; CDK context `gatewayReservedConcurrency` on the `ComputeStack` deploy, only passed when this variable is non-empty. With no value, the gateway Lambda has no concurrency ceiling of its own, and it **cannot be set at all while the account's Lambda concurrency limit is 10** (any reservation needs 10 unreserved). Set to `50` as a named pre-launch step once a quota increase is granted (see `infra/README.md`). `0` is the documented kill switch. |
| `RATE_LIMIT_ACTION` | `deploy.yml` | optional; CDK context `rateLimitAction` on the `EdgeStack` deploy, only passed when this variable is non-empty. Default (when unset, same as the CDK default) is `block`: the WAF per-IP rate rule (3,000 requests/5 min) returns a 429. Set to `count` to switch to observing only (blocks nothing). |

> `GHA_PLAN_ROLE_ARN` (`arn:aws:iam::<account>:role/gha-plan`) is not in the
> table above because no workflow in this repository consumes it yet — see
> the `gha-plan` paragraph just above. Set it only once a PR-time `cdk diff`
> workflow is added that actually reads it.

This repository **secret** (Settings → Secrets and variables → Actions →
Secrets) must also be set before `deploy.yml` can run for real:

| Secret | Used by | Value |
|---|---|---|
| `ALERT_EMAIL` | `deploy.yml` | address subscribed to budget/ops alarms (CDK context `alertEmail`). A secret, not a variable, because repository variables are unmasked in this public repo's Actions logs. |

All actions in these workflows are pinned to full commit SHAs (see the
trailing comment on each `uses:` line for the tag that SHA corresponds to).

## Known limitations

Things this service does not do for a published archive. All three are
properties of the archive or of the service's size limits, not of your
catalog metadata, so re-publishing the metadata will not change them.

- **Brotli- and zstd-compressed archive metadata is not served.** A PMTiles
  archive may compress its internal metadata with any of several codecs;
  this service reads uncompressed and gzip metadata only. An archive whose
  metadata uses brotli or zstd fails its probe and is left out, so none of
  its tiles are served. Re-writing the archive with gzip (the PMTiles
  default) or uncompressed metadata fixes it.
- **Very large tiles answer 502; archives with an oversize leaf directory or
  an oversize tile named by the root directory are not published at all.**
  Two separate limits, with different reach:
  - A tile larger than 4 MiB once decompressed cannot be served, and only
    that tile returns HTTP 502. It is usually a global dataset's z0–z2
    tiles, which carry every feature; re-tiling with less detail at the
    lowest zooms fixes it. This case cannot be detected ahead of time, so
    such a tileset is still published.
  - The gateway reads a leaf directory, or a tile, in one read, and any
    single read above 8 MiB is refused. The probe catches this from the
    archive's root directory — either a leaf directory, or an ordinary
    tile entry the root addresses directly (`hydroatlas-mirror`'s
    `riveratlas` is this second case: it has no leaf directories at all,
    just root-level tile entries up to 67.5 MB) — and fails with a stated
    reason, so the tileset is left out the same as any other probe
    failure. Re-tiling with smaller leaf directories or tiles fixes it.
    (The same case one level down — a leaf directory that itself points at
    an oversize leaf or tile — is not detected this way and is still
    published.)
- **Raw `.pmtiles` downloads are not offered here.** This service serves
  tiles, TileJSON and styles; it never re-hosts the archive itself. Each
  catalog page links to the publisher's own file instead, which is where
  the data has always been.

## Runbooks

- `docs/runbook/phase-0-account.md` — one-time AWS account setup: creating
  the member account, the Identity Center permission set, guard policies,
  the Lambda quota increase, `cdk bootstrap`, DNS delegation, and the
  checks that prove phase 0 is done.
- `docs/runbook/operations.md` — day-to-day operation: adding or denying a
  source, forcing a sync, reading a circuit-breaker failure, rolling back a
  bad publish, the kill switch, and where costs show up.

## License

Apache-2.0. See `LICENSE`.
