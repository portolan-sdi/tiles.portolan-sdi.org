# pmtiles-gateway

Serves z/x/y tiles out of remote PMTiles archives. Routes, the manifest shape,
and HTTP behaviour are defined in `docs/contracts.md` §2–4 at the repository
root; that document is binding — this crate implements it.

All behaviour lives in the library's `handle(req, state) -> Response` (plain
`http` types), called from two binaries:

- `src/bin/local.rs` — a small development server.
- `src/bin/lambda.rs` — a Lambda Function URL handler (`lambda_http`).

## Running locally

Point `MANIFEST_PATH` at a `gateway.json` manifest file (contracts §3) on
disk. The `local` binary is behind the `local-server` feature (its
`tiny_http` dependency is otherwise never linked into the `lambda` binary),
so pass `--features`:

```sh
MANIFEST_PATH=./gateway.json PORT=8080 cargo run --features local-server --bin local
```

Then request a tile, e.g.:

```sh
curl -i http://localhost:8080/vector/some-tileset-id/5/9/12.mvt
```

Other environment variables (all optional):

- `DIRECTORY_CACHE_MB` — directory cache budget in MB (default 64).
- `HEADER_CACHE_ENTRIES` — initial-read (header + root directory) cache
  bound, by entry count rather than bytes (default 512, clamped to at most
  65,536); `0` disables it entirely.
- `PORT` — local server port (default 8080).

## Building for Lambda

```sh
cargo lambda build --release --arm64 --bin lambda
```

This is **not run in this environment** (`cargo-lambda` is not installed
here); `cargo build` / `cargo test` / `cargo clippy` for the native host
target are what this crate's development loop relies on instead. The
`lambda` binary uses `rustls` throughout (via `reqwest` and `pmtiles`'
`http-async` backend) and the AWS SDK's default rustls-backed HTTP client, so
it needs no system OpenSSL — a requirement for the `aarch64-unknown-linux-gnu`
Lambda target.

In Lambda, configure:

- `MANIFEST_BUCKET` + `MANIFEST_KEY` — where `gateway.json` lives in the site
  bucket (contracts §3).
- `AWS_REGION` — region for the S3 `GetObject` (and is already set by the
  Lambda runtime).
- `MANIFEST_REGION` — optional, the AWS region `MANIFEST_BUCKET` itself
  lives in, defaulting to `AWS_REGION` (contracts §3). A regional gateway
  reading the home region's manifest cross-region (multi-region gateway
  plan, D1) must set this to the home region.
- `PORTOLAN_GATEWAY_REGION` — optional, the AWS region THIS gateway
  instance runs in, defaulting to `AWS_REGION` (contracts §3/§4). Used
  only to populate the `X-Portolan-Gateway-Region` response header; can
  differ from `MANIFEST_REGION` above.
- `DIRECTORY_CACHE_MB` — optional, default 64.
- `HEADER_CACHE_ENTRIES` — optional, default 512 (clamped to at most
  65,536), `0` disables it.

Credentials come from the Lambda execution role via the default AWS
credential chain (the official `aws-sdk-s3` client); no static keys are ever
configured.

## Tests

```sh
cargo test
cargo clippy --all-targets --all-features -- -D warnings
cargo fmt --check
```

(`--all-features` is needed for clippy to also check `src/bin/local.rs`,
which is behind the non-default `local-server` feature.)

Tests build small PMTiles fixtures in-process and serve them from a
localhost range-capable HTTP server, and the manifest's S3 path from a fake
local S3 server (`tests/common/`); nothing in the default test run touches
the network beyond `127.0.0.1`.

## A manifest entry's `u` must be `https://`

Enforced before any upstream read is attempted (502 otherwise). Tests use a
test-only, request-unreachable allowance (`State::
allow_insecure_archive_urls_for_tests`) to point at their localhost fixture
servers; production code never calls it.

## Origin of the ported code

The tile-route-parsing ideas (parsing coordinates from the right, rejecting
non-canonical numeric spellings), `tile_etag`, `if_none_match_matches`, and
the archive-error-to-status mapping are ported, with adaptation to this
service's own routes and manifest, from the wasm-free half of `src/tiles.rs`
in [`source-cooperative/data.source.coop` pull request
#228](https://github.com/source-cooperative/data.source.coop/pull/228) (by
this project's owner; that repository is Apache-2.0 licensed). Everything
Workers-, `multistore`-, or Source-API-specific — the edge cache, the
`PmTilesMiddleware`, TileJSON generation, the public-product gate — was left
behind; this gateway doesn't need it. See the module docs on `src/route.rs`
and `src/respond.rs` for exactly what carried over.
