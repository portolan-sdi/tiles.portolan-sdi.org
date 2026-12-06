# The rasterizer's deployed image: chiitiler (from npm, pinned in
# package.json) plus the shim, run under AWS Lambda Web Adapter so this
# container serves a Lambda function URL exactly like any other HTTP
# service. Built and run only in CI (`rasterizer-image` in
# .github/workflows/ci.yml) -- there is no Docker on the machine this was
# authored on.
#
# Architecture: linux/amd64 (Lambda X86_64), matching the GitHub-hosted
# runner that builds and tests this image.
#
# Node base image: public.ecr.aws/docker/library/node:24-slim, NOT the
# node:22-slim the original brief named. `node_modules/chiitiler/
# package.json`'s "engines" is `{ "node": ">=24.22.1" }`; the
# `@ml2drender/node` native renderer chiitiler depends on (its own
# "engines") is `{ "node": "^22.23.4 || ^24.22.1 || >=26.12.1" }`. The
# only major line both floors are simultaneously satisfiable on is 24 (22
# fails chiitiler's own >=24.22.1 floor outright; intersecting
# @ml2drender/node's three disjoint ranges with that floor leaves
# [24.22.1, 25.0.0) or >=26.12.1 -- 24 is the smaller). Pinned by digest,
# resolved 2026-12-05 against the public ECR registry's own v2 API
# (`GET /v2/docker/library/node/manifests/24.22.1-slim`, the
# `linux/amd64` platform manifest inside the multi-arch index that tag
# names -- the smallest 24.x patch satisfying >=24.22.1 that the registry
# actually publishes under a `-slim` tag; `24.22.0-slim` exists but does
# not satisfy the floor).
FROM public.ecr.aws/docker/library/node:24-slim@sha256:e1582112fb9f152ed38eefcd712efc93fee1becb519fdfa57574d5e07eaa5e7d

# Lambda Web Adapter: the brief named 0.9.1, but that is well behind the
# adapter's own README (awslabs/aws-lambda-web-adapter), which as of this
# task recommends pinning 1.1.0 --
#   COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 \
#     /lambda-adapter /opt/extensions/lambda-adapter
# -- so that is the version pinned here, by its own `linux/amd64` manifest
# digest (same public ECR v2 API, `GET /v2/awsguru/aws-lambda-adapter/
# manifests/1.1.0`, resolved 2026-12-05).
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0@sha256:9d6b29a45b14a4a70f88d53c68b6d5bab1b22d75baca733958fee59308c509b8 \
  /lambda-adapter /opt/extensions/lambda-adapter

WORKDIR /app

# chiitiler 2.x renders with a pure-Rust engine (@ml2drender/node) and
# needs no GPU, no Xvfb and no sharp (Task 1 R1, re-confirmed at Task 5's
# spike and again here): no `apt-get`, no system packages, anywhere in
# this image.
#
# package.json's dependency ("chiitiler") is pinned by this repo's own
# `pnpm-lock.yaml` (Task 5: `basemaps/` and `infra/` use pnpm for exactly
# this reason -- a real dependency gets a real lockfile), not a
# `package-lock.json` -- there isn't one, and generating a second,
# parallel lockfile for the same dependency tree would be worse than
# installing with the package manager this directory already committed
# to. `corepack` ships with this Node image already enabled by default
# (no package install needed to get a pinned pnpm from
# packageManager/corepack's own shasum-verified fetch), so this adds pnpm
# without `npm install -g` and without apt.
#
# Only the three inputs pnpm needs, in dependency order for layer
# caching: manifest + lockfile, then the source the shim and the local
# launcher actually run. `corepack prepare ... --activate` pins the exact
# pnpm version (matching `infra/`'s own CI pin, `pnpm/action-setup`
# `version: "12.26.0"` in .github/workflows/ci.yml) without writing a
# `packageManager` field into this package's own package.json.
COPY package.json pnpm-lock.yaml ./
# Architecture = linux/amd64, Lambda X86_64 (controller ruling 1): this
# RUN is exactly where a missing prebuilt `@ml2drender/node-linux-x64-
# gnu` optional dependency for this platform would surface, as a
# `pnpm install` failure in the `rasterizer-image` CI job -- deliberately
# not caught or papered over here.
RUN corepack enable && \
  corepack prepare pnpm@12.26.0 --activate && \
  pnpm install --prod --frozen-lockfile
COPY src ./src
COPY entrypoint.sh ./entrypoint.sh

RUN useradd --system --no-create-home --shell /usr/sbin/nologin rasterizer && \
  chown -R rasterizer:rasterizer /app
USER rasterizer

# docs/contracts.md §14's defaults (PUBLIC_BASE, CHIITILER_BASE, etc.) are
# read by src/config.js and already match this deployment; nothing here
# overrides them. These four are Lambda Web Adapter's own configuration,
# read by the adapter process itself (not by any file in src/):
ENV AWS_LWA_READINESS_CHECK_PATH=/healthz
ENV AWS_LWA_READINESS_CHECK_PROTOCOL=http
ENV AWS_LWA_INVOKE_MODE=buffered
ENV AWS_LWA_PORT=8080

EXPOSE 8080

ENTRYPOINT ["/app/entrypoint.sh"]
