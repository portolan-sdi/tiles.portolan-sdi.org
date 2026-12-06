#!/usr/bin/env bash
# The container's CMD (Task 6). Lambda Web Adapter (the `/opt/extensions`
# layer the Dockerfile copies in) is what Lambda itself ever hands an
# invocation to; this script is what the adapter in turn talks to, over
# loopback, on `AWS_LWA_PORT`.
#
# This does not duplicate `src/bin/local.js`'s process supervision
# (spawn chiitiler, wait for it, start the shim, kill both cleanly on a
# signal or a crash -- already written, already covered by
# test/local-bin.test.js, including review round 1's uncaught-exception
# fix) in bash. It sets the two environment variables that differ between
# a developer's workstation and this container, then `exec`s into that
# same, already-tested entry point:
#   - SHIM_HOST=0.0.0.0 (not 127.0.0.1): the adapter's readiness check and
#     every invocation it forwards arrive from its own process in this
#     same container, not from a developer's browser, so there is no
#     reason to default to loopback-only here the way `npm start` does.
#   - SHIM_PORT=$AWS_LWA_PORT (default 8080): the adapter's own
#     `AWS_LWA_PORT` is the contract with the shim it forwards to.
#
# chiitiler's own bind address is unaffected by any of this and is not
# settable: chiitiler 2.0.5 has no bind-address option (confirmed at Task
# 5 -- it always listens on every interface). Nothing here, and nothing
# in `local.js`, can make it loopback-only. What keeps chiitiler
# unreachable from outside this container is the Lambda execution
# environment's own network sandbox, which exposes no inbound path to
# chiitiler's port -- not a bind address (see docs/contracts.md §14).
set -euo pipefail

export SHIM_HOST="0.0.0.0"
export SHIM_PORT="${AWS_LWA_PORT:-8080}"

cd "$(dirname "$0")"
# `exec` here replaces THIS script with `local.js` (PID 1 in the
# container) -- it is `local.js`'s own `detached`/process-group signalling
# (review round 1) that reaches chiitiler's whole process chain from
# there; nothing bash-level needs to signal anything, because nothing
# bash-level still exists once this line runs.
exec node src/bin/local.js
