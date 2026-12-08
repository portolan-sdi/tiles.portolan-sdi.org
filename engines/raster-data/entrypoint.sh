#!/usr/bin/env bash
# The container's CMD (task 9), mirroring engines/rasterizer/entrypoint.sh's
# own shape: Lambda Web Adapter (the `/opt/extensions` layer the Dockerfile
# copies in) is what Lambda itself ever hands an invocation to; this
# script is what the adapter in turn talks to, over loopback, on
# `AWS_LWA_PORT`.
#
# Runs the synced virtual environment's own `uvicorn` directly (never `uv
# run`, which would try to re-resolve/re-sync against a lockfile this
# image deliberately does not even carry past the build stage) against
# `bin/serve.py`'s `create_app_factory` (`--factory`: `create_app` takes a
# `Config`, not nothing, so there is no bare `module:app` object to
# import). `--factory` builds that app fresh from the process's own
# environment at server start-up -- after Lambda has already set
# `RASTER_MANIFEST_URL` etc. on this process, never before.
#
# `0.0.0.0`, not uvicorn's own `127.0.0.1` default: every request the
# adapter forwards arrives from its own process in this same container,
# never from a developer's browser, so there is no reason to default to
# loopback-only here (same reasoning as the rasterizer's own entrypoint.sh
# comment on `SHIM_HOST`).
set -euo pipefail

cd "$(dirname "$0")"
# `exec` replaces THIS script with uvicorn (PID 1 in the container) --
# nothing bash-level needs to forward a signal to anything once this line
# runs, because nothing bash-level still exists.
exec /app/.venv/bin/uvicorn \
  --factory portolan_raster_data.bin.serve:create_app_factory \
  --host 0.0.0.0 \
  --port "${AWS_LWA_PORT:-8080}"
