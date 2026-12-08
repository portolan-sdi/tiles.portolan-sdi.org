# raster-data's deployed image: the FastAPI app (src/portolan_raster_data)
# serving /raster COG and Zarr tiles, run under AWS Lambda Web Adapter so
# this container answers a Lambda function URL exactly like any other HTTP
# service -- the same mechanism engines/rasterizer/Dockerfile uses, for the
# reasons spelled out there. Built and run only in CI
# (`raster-data-package` in .github/workflows/ci.yml) -- there is no
# Docker on the machine this was authored on; every registry digest below
# was resolved against the public registries' own v2 HTTPS APIs, read
# directly with curl, never guessed.
#
# Task 1 R2's measurement: titiler.core + titiler.xarray alone are 278 MB
# unpacked, already over the zip variant's 250 MB unpacked ceiling -- the
# controller ruled this ships as a CONTAINER (<=1 GB), never a zip; the
# zip-variant files task-9-brief.md also describes (scripts/build-zip.sh,
# handler.py) were skipped entirely for that reason, per this task's own
# dispatch.
#
# Architecture: linux/arm64 (Lambda Graviton; controller ruling) -- NOT
# engines/rasterizer's own linux/amd64 (that image targets Lambda
# X86_64; the two engines run on different Lambda architectures). CI's
# build step MUST pass `--platform linux/arm64 --provenance=false
# --sbom=false`: a bare `docker buildx build` (BuildKit's default
# backend on a modern Docker CLI) writes a multi-platform OCI image INDEX
# the moment either attestation is enabled by default, and Lambda's own
# image-pull step rejects an index outright, wanting a concrete
# single-platform manifest -- this exact failure burned Phase 2's first
# deploy attempt. `--provenance=false --sbom=false` is what keeps the
# pushed image a plain manifest. The CI job also registers QEMU
# (`docker/setup-qemu-action`) so the x86_64 GitHub-hosted runner can
# actually execute this arm64 image for its own `docker run`/e2e step --
# building for a foreign architecture needs no emulation (BuildKit cross-
# compiles), but *running* the built image for the e2e suite does.
#
# Base image: public.ecr.aws/docker/library/python:3.13-slim, pinned by
# its own linux/arm64 (arm64v8) manifest digest -- not the multi-arch
# index/tag: unlike a multi-stage `COPY --from=<external image>` (see the
# Lambda Web Adapter and uv stages below), a Dockerfile's `FROM` line
# cannot defer platform selection to the build's own `--platform` flag
# when pinned to one exact digest, so the digest pinned here already
# names the arm64 manifest specifically (same discipline
# engines/rasterizer/Dockerfile uses for its own node:24-slim pin, there
# resolved to amd64 instead, matching *that* image's own architecture).
# Resolved 2026-12-07 against the public ECR registry's own v2 API (`GET
# /v2/docker/library/python/manifests/3.13-slim`, the `arm64`/`v8`
# platform manifest inside the multi-arch index that tag names) --
# `3.13.18-slim-trixie` as of that date.
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:23b1477718ab33f0a4ce93553ba085a09ac7ea65171c7f4af028a9aca223ab5d AS builder

# uv itself, pinned (never the registry-resolved, floating default
# `astral-sh/setup-uv` CI action installs elsewhere in this repo) -- the
# LOCKFILE MANDATE below is only as exact as the tool reading it. Copied
# as a static binary from astral's own distroless image rather than `pip
# install uv` (which would need a working interpreter plus a resolver
# already in place before uv itself exists to provide either) -- pinned
# to the `uv:0.13.13` tag's own `arm64`/`linux` platform manifest digest
# (not the multi-arch index: same single-platform-digest discipline as
# the base image above, so this COPY needs no `--platform` flag of its
# own to pick the right binary). Resolved 2026-12-07 against
# `ghcr.io/astral-sh/uv`'s own v2 API.
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:985fdfe77044010e96d447babc59c74fe28481e753d83300cd834a0737aec522 \
  /uv /usr/local/bin/uv

WORKDIR /app

# LOCKFILE MANDATE (Task 1 R2's "surprise 2": an unpinned resolve can
# silently land an 11-releases-old rasterio/GDAL build with no error) --
# install EXACTLY what engines/raster-data/uv.lock says, nothing
# resolved fresh here. `--frozen` refuses to touch the lockfile at all
# (never silently re-resolves it against this build's own platform);
# `--no-dev` excludes the `dev` dependency group (pytest, ruff, zarr's
# own explicit dev pin, httpx, pillow -- test/e2e-only tooling that has
# no business in a production image; `zarr` itself still installs
# regardless, as a REAL transitive dependency of `titiler.xarray`, which
# is in the main `dependencies` list, not the dev group).
#
# `uv`'s own wheel-tag matching (not a system `pip`, which this image
# never installs) is what accepts rasterio's `manylinux_2_28_aarch64`
# wheel for this platform -- confirmed directly against PyPI's own JSON
# API, 2026-12-07, that `rasterio==1.5.2` ships one for `cp313`. uv
# 0.13.13 (pinned above) is far newer than the "too old to accept
# manylinux_2_28" failure mode the brief warned about; nothing here
# falls back to building from source, and no compiler toolchain
# (`gcc`/`build-essential`) is installed anywhere in this image.
#
# No system GDAL, anywhere in this image: GDAL ships inside the
# `rasterio` wheel itself (confirmed at task 1; `gdalenv.py`'s own module
# docstring says the same) -- there is no `apt-get install
# gdal-bin`/`libgdal-dev` step here, deliberately. "Ships inside the
# wheel" is not "needs nothing from the base image", though: the wheel's
# own vendored `libgdal-*.so` (and its siblings) still dynamically link a
# handful of ordinary system shared libraries that the wheel does not
# vendor and the slim base does not ship by default -- CI round 1 found
# this the hard way (`libexpat.so.1` missing at `import rasterio`); the
# runtime stage below installs exactly what an `objdump`/registry-layer
# audit found actually missing, nothing assumed.
COPY pyproject.toml uv.lock ./
COPY src ./src
# `--no-editable`: confirmed locally (and unlike the default plain `uv
# sync --frozen --no-dev`) that this installs a real, self-contained copy
# of this project's own package into `.venv/lib/.../site-packages`,
# rather than an editable `.pth` shim pointing back at this stage's own
# absolute `/app/src` -- the runtime stage below copies only `.venv` out
# of this stage, never this `src/` directory's own build-time path, so an
# editable install would fail to import at container start. (It would
# "work" only by coincidence if the runtime stage also kept `/app/src` at
# the exact same absolute path -- never rely on that coincidence instead
# of a real, independent install.)
RUN uv sync --frozen --no-dev --no-editable


# --- runtime stage -----------------------------------------------------------
# Same base image, same pinned digest as the builder stage above -- a
# fresh, minimal layer carrying only the synced virtual environment and
# this app's own source, never uv itself, never the lockfile/pyproject,
# never a build cache.
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:23b1477718ab33f0a4ce93553ba085a09ac7ea65171c7f4af028a9aca223ab5d

# CI round 1 fix: `import rasterio` died here with `ImportError:
# libexpat.so.1: cannot open shared object file` -- the rasterio wheel's
# own `libgdal-*.so` links `libexpat.so.1` directly (confirmed:
# `objdump -p` on every `.so` auditwheel vendored into the wheel's
# `rasterio.libs/` and `rasterio/*.so`, cross-referenced against that
# same directory's own vendored filenames), and this slim base genuinely
# does not ship it -- confirmed by pulling this exact image's own layer
# blobs from the registry (same digest pinned above) and grepping their
# tar contents directly, no running container needed: `libgcc_s.so.1`,
# `libstdc++.so.6` and `libz.so.1` (the other non-vendored, non-glibc
# entries rasterio's dependency tree names) are all already present in
# this base image's own layers; `libexpat.so.1` is the only one that
# is not, anywhere. Every other shared library rasterio's wheel needs is
# either vendored in `rasterio.libs/` (GDAL, PROJ, GEOS, HDF5, NetCDF,
# libtiff, libpng, libjpeg, libwebp, zstd, lzma, curl, ssl/crypto,
# libdeflate, ...) or part of glibc itself (`libc.so.6`, `libdl.so.2`,
# `libm.so.6`, `libpthread.so.0`) -- `libxml2`, floated as a candidate
# when this was first reported, is not in rasterio's NEEDED set at all
# (this GDAL build does not link it). `--no-install-recommends` plus
# dropping the apt cache keeps this to exactly the one package.
RUN apt-get update && \
  apt-get install -y --no-install-recommends libexpat1 && \
  rm -rf /var/lib/apt/lists/*

# Lambda Web Adapter, pinned to the SAME VERSION
# (awsguru/aws-lambda-adapter:1.1.0) engines/rasterizer/Dockerfile pins --
# but deliberately NOT the identical digest: the controller's ruling asks
# for "the same pinned digest", and that wording does not survive contact
# with this image's own architecture. Verified directly against the
# registry (`GET /v2/awsguru/aws-lambda-adapter/manifests/1.1.0`, an
# actual multi-arch manifest LIST -- unlike the python base image's tag
# above, which the registry serves as a per-arch digest set too, but this
# one is the plainer Docker v2 `manifest.list` shape): the rasterizer's
# own pinned digest
# (sha256:9d6b29a45b14a4a70f88d53c68b6d5bab1b22d75baca733958fee59308c509b8)
# resolves, confirmed by reading its image config blob directly, to
# `"architecture": "amd64"`. Copying that exact digest's bytes into this
# arm64 image would silently install an amd64 ELF binary that can never
# execute here -- `exec format error` at container start, not a build
# failure, so it would surface only once this was actually run. The
# digest below is that identical tag's own `arm64`/`linux` platform
# manifest, resolved 2026-12-07 against the same v2 API -- same adapter
# version, lockstep in the only sense that can actually hold across two
# different architectures.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0@sha256:98d6d1dc9ad3f18c6af7baaa397fb033a57d82f5bffb58ff33bef1c2e1f4f0fe \
  /lambda-adapter /opt/extensions/lambda-adapter

WORKDIR /app
# `--no-editable` above (builder stage) is what makes this sufficient --
# `.venv` on its own is a real, self-contained install of this project's
# own package; this stage never needs `src/` again.
COPY --from=builder /app/.venv /app/.venv
COPY entrypoint.sh ./entrypoint.sh

RUN useradd --system --no-create-home --shell /usr/sbin/nologin raster-data && \
  chown -R raster-data:raster-data /app
USER raster-data

# Lambda Web Adapter's own configuration (read by the adapter process
# itself, never by anything in src/) -- same four variables
# engines/rasterizer/Dockerfile sets, for the same reason: `/healthz`
# (app.py, task 9) is 503 until `ManifestStore`'s first refresh succeeds,
# 200 after, so the adapter's readiness probe only starts forwarding real
# invocations once a manifest has actually loaded.
ENV AWS_LWA_READINESS_CHECK_PATH=/healthz
ENV AWS_LWA_READINESS_CHECK_PROTOCOL=http
ENV AWS_LWA_INVOKE_MODE=buffered
ENV AWS_LWA_PORT=8080

EXPOSE 8080

ENTRYPOINT ["/app/entrypoint.sh"]
