# raster-data

The `/raster` tile, TileJSON and info service for `tiles.portolan-sdi.org`
(`docs/contracts.md` §17/§18). It hand-wires `rio_tiler.io.Reader` (COG) and
`titiler.xarray.io.Reader` (Zarr) directly around a small FastAPI app
(`src/portolan_raster_data/app.py`) -- never titiler's own `TilerFactory`,
which would expose query parameters this service's contract forbids.

**This directory holds no AWS credentials of any kind and needs none.**
Every dataset this app ever opens is a plain HTTPS URL
(`manifest/raster.json`'s own `"u"` key) read with GDAL's VSI curl driver,
not the S3 API -- `gdalenv.py`'s `GDAL_ENV` carries no `AWS_*`/`GS_*`/
`AZURE_*` configuration at all, and `test_the_gdal_environment_contains_no_
credential_key` is one of this package's own tests, not an afterthought.
Running this service, including the local demo below, performs only
read-only GETs against the public internet.

## Why the dataset URL can only come from the manifest

`app.py` never reads a dataset path, URL, band index or colormap from the
request -- not from the path, not from a query parameter, not from a
header. Every pixel-producing read uses exactly the `"u"` (read URL) and
compact preset (`"i"`/`"r"`/`"m"`/`"n"`/`"d"`/`"s"`/`"e"`, §18) the
*manifest* names for that raster ID, resolved by `resolve.py`'s two-lookup
rule. A client's `?url=`, `?expression=`, `?rescale=`, etc. are inert --
there is no code path that ever looks at them -- which is what keeps this
service from being an open SSRF/arbitrary-read proxy onto whatever GDAL
can open. `test_a_viewer_query_string_changes_nothing` (and the local
demo's own identical-bytes check, below) prove this rather than just
asserting it.

## Environment variables (`config.py`)

| variable | required | default | meaning |
|---|---|---|---|
| `RASTER_DOCUMENTS_BUCKET` | in production | -- | site-bucket name; with `RASTER_MANIFEST_KEY`, the manifest is read from S3 with the execution role (§18: internal documents never go through the public edge). Exactly one of this pair or `RASTER_MANIFEST_URL` must be set |
| `RASTER_MANIFEST_KEY` | in production | -- | S3 key of the manifest, `manifest/raster.json`; set together with `RASTER_DOCUMENTS_BUCKET` |
| `RASTER_MANIFEST_URL` | dev only | -- | `https://` or `file://` URL to a `manifest/raster.json`-shaped document (§18) -- the local-harness mode (`bin/local.py`, CI's container e2e); mutually exclusive with the S3 pair |
| `PUBLIC_BASE` | no | `https://tiles.portolan-sdi.org` | base URL written into TileJSON/info self-links -- never the request's `Host` header |
| `DATASET_CACHE_SIZE` | no | `8` | max open readers `ReaderCache` holds at once |
| `TILE_TIMEOUT_S` | no | `25` | per-tile read timeout before a 502 |
| `MANIFEST_REFRESH_S` | no | `60` | background manifest refresh interval |
| `MAX_IMAGE_BYTES` | no | `4194304` | rendered image size ceiling before a 502 |

`load_config` raises `ValueError` naming the offending variable for a
missing required value, a non-integer, or a non-positive integer -- it
never silently falls back for anything but the five variables that have a
real default above.

## The GDAL environment (`gdalenv.py`)

Every dataset open and read runs inside `rasterio.Env(**GDAL_ENV)`:
`GDAL_DISABLE_READDIR_ON_OPEN` (skip the directory-listing GET/LIST an
HTTPS-opened COG/Zarr would otherwise trigger), merged HTTP range
requests, a capped GDAL block cache, a per-file-handle VSI cache, and
HTTP/2 multiplexing against CloudFront -- titiler's own documented
"recommended configuration for dynamic tiling". `GDAL_ENV` is a frozen
`MappingProxyType`; nothing in this package ever extends it at runtime,
and it is checked, not just documented, to carry no credential-shaped key.

## Running it locally

`create_app` takes a `Config`, not nothing, so there is no bare
`uvicorn module:app` import to point at -- use `bin/local.py`, which does
that wiring (`load_config` from the environment, then `create_app`) for
you:

## The local demo (task 7)

`bin/local.py` is a thin CLI around `load_config`/`create_app` meant for
exactly this: proving a real tile of a real published COG renders on this
machine, with no AWS and no Docker.

```sh
cd engines/raster-data
uv run python -m portolan_raster_data.bin.local \
  --manifest scripts/demo-manifest.json --port 8080
```

`scripts/local-tiles.sh` does the same, plus the actual demo: it starts
`bin/local.py` against `scripts/demo-manifest.json`, renders four tiles of
four real, live, published COGs (global classified, global
colormap+rescale+nodata, a collection-level hillshade overview, and a
city-scale `.webp`), checks three requests that must 404 and one that must
come back byte-identical to its clean twin despite an attacker-controlled
query string, then tears the server down:

```sh
cd engines/raster-data
bash scripts/local-tiles.sh
```

`--manifest` (and `local-tiles.sh`'s own optional first argument) accepts
either an `https://` URL or a local file -- never anything else
(`http://`, `s3://`, `ftp://`, ...), checked before any I/O in
`resolve_manifest_source`. Unlike the production Lambda entry point,
`bin/local.py` loads the manifest once, synchronously, *before* it starts
serving, and exits non-zero if that load never succeeds -- a local dev
tool should fail fast on a typo'd path rather than answer 503 forever.

## Deployment: a Lambda container image (task 9)

Task 1 R2 measured `titiler.core` + `titiler.xarray` alone at 278 MB
unpacked -- already over the zip variant's 250 MB unpacked ceiling -- so
this ships as a **container image** (`<=1 GiB`), never a zip. `Dockerfile`
builds `linux/arm64` (Lambda Graviton), running under [AWS Lambda Web
Adapter](https://github.com/awslabs/aws-lambda-web-adapter) exactly like
`engines/rasterizer`'s own image, just a different architecture and
runtime: `entrypoint.sh` execs the synced virtual environment's own
`uvicorn --factory portolan_raster_data.bin.serve:create_app_factory`
(never a bare `module:app` import -- `create_app` takes a `Config`, not
nothing).

Every dependency is installed `uv sync --frozen` straight from this
directory's own `uv.lock` (the LOCKFILE MANDATE: Task 1 R2's "surprise 2"
showed an unpinned resolve can silently land an 11-releases-old
rasterio/GDAL build with no error). No system GDAL is ever installed --
GDAL ships statically inside the `rasterio` wheel itself. The image runs
as a non-root user.

`/healthz` (`app.py`) is 503 until the ASGI lifespan's first manifest
refresh succeeds, 200 after -- the same readiness signal
`AWS_LWA_READINESS_CHECK_PATH` polls before the adapter forwards any real
invocation.

CI's `raster-data-package` job (`.github/workflows/ci.yml`) is the only
place this image is ever built or run (there is no Docker on the machine
this was authored on): it builds with `--platform linux/arm64
--provenance=false --sbom=false` (Lambda's image-pull step rejects a
multi-platform OCI image INDEX outright -- the flags are what keep the
pushed image a plain single-platform manifest), registers QEMU so the
runner's own x86_64 Docker can execute the arm64 image it just built,
starts it against `scripts/e2e-manifest.json` (`RASTER_MANIFEST_URL=
file:///manifest.json`, mounted read-only), waits for `/healthz`, then
runs `tests/test_e2e.py` (`uv run pytest -m e2e`) against it over real
HTTP -- the deployed-artifact counterpart of this directory's own
in-process test suite, covering Task 7's four COG renders, its three
must-404 paths and one identical-bytes check, plus one tile from each of
the three live Zarr stores Task 8 proved render. See that test file's own
module docstring for two places it deliberately diverges from the task 9
brief's literal wording, and why.

### Where `scripts/demo-manifest.json` comes from

**Status update (task 19): sync's raster manifest serializer now exists**
(`sync/src/portolan_tiles_sync/documents.py`'s raster-manifest step, built
in tasks 15/15b/15c of this phase) -- the paragraph below describes why
this file was hand-built at task 7's demo milestone, before that
serializer was written, and it is left as-is on purpose: this package
must not depend on the `sync` package at all, so `scripts/demo-
manifest.json` stays a small, independently-maintained fixture rather
than becoming a copy sync could now generate for it. A real
`manifest/raster.json`, once the phase 3 rollout (`infra/README.md`,
"The raster-data rollout") publishes one, is a drop-in `--manifest`
replacement for anything below -- same compact §18 shape, same
`ManifestStore`/`load_config`/`create_app` wiring, no code change needed
here to point at it.

`scripts/demo-manifest.json` is a small, hand-built document in the §18
compact shape, covering exactly the four collections the demo above
renders. It was built once, by querying the *live* registry
(`https://registry.portolan-sdi.org/v0.1/collections.parquet`) and the
live STAC `collection.json` documents it points at, both over plain
HTTPS with no credentials, and reading their `renders`/
`classification:classes` fields by hand against §18's ladder. Its own
top-level `"_note"` field records exactly how, including two corrections
this process found against the live data (a collection id and a preset
id that the task's original brief named differently from what the live
registry actually serves). This was a deliberate, acknowledged
duplication of a document shape sync now generates programmatically --
`docs/contracts.md` §18 is the contract both sides keep honoring
independently, not just this file's job once.
