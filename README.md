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
| `sync/` | `cd sync && uv run pytest && uv run ruff check .` | `uv run --project sync portolan-tiles-sync build --out build/site` (from the repo root; see `sync/` for `validate-sources` and `publish`) |
| `infra/` | `cd infra && pnpm install && pnpm test` | `pnpm exec cdk synth -c account=111111111111 -c alertEmail=alerts@example.org` (dry run; nothing here is deployed by this repository's own tooling) |

See each component's own README (`engines/pmtiles-gateway/README.md`,
`infra/README.md`) for details, including environment variables and the
reasoning behind stack boundaries.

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
| `ALERT_EMAIL` | `deploy.yml` | address subscribed to budget/ops alarms (CDK context `alertEmail`) |

> `GHA_PLAN_ROLE_ARN` (`arn:aws:iam::<account>:role/gha-plan`) is not in the
> table above because no workflow in this repository consumes it yet — see
> the `gha-plan` paragraph just above. Set it only once a PR-time `cdk diff`
> workflow is added that actually reads it.

All actions in these workflows are pinned to full commit SHAs (see the
trailing comment on each `uses:` line for the tag that SHA corresponds to).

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
