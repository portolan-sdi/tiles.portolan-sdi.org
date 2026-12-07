#!/usr/bin/env bash
#
# Builds the -c/--context arguments that EVERY `cdk deploy` in
# .github/workflows/deploy.yml must pass. Incident this fixes: `cdk deploy
# <Stack>` also resynthesizes and redeploys that stack's dependency stacks
# (printed in its own log as "Including dependency stacks: ..."), using
# whatever context THAT step passed -- so when only the ComputeStack and
# EdgeStack steps passed `-c gatewayReservedConcurrency=...` / `-c
# rateLimitAction=...`, every OTHER step's deploy resynthesized those two
# stacks with infra/cdk.json's defaults instead (no reserved concurrency,
# default rateLimitAction), silently reverting a production spend control
# within seconds of being set. See
# .superpowers/sdd/2026-11-25-phase-1-vector-basemaps/deploy-context-brief.md.
#
# Reads context values from the environment and prints the resulting `cdk
# -c key value` arguments to stdout, ONE ARGUMENT PER LINE (an "-c" line
# followed by its "key=value" line, for each context entry) -- so a caller
# reads them back into a shell array with a plain `while read` loop,
# without ever re-splitting, re-quoting, or re-interpreting a value (no
# `eval`, anywhere). Values are never transformed: whatever came in on the
# environment goes out on stdout byte-for-byte, so GitHub Actions' secret
# masking (a verbatim match against the registered secret) still covers
# ALERT_EMAIL wherever a line printed here ends up in a log.
#
# Required: AWS_ACCOUNT_ID, ALERT_EMAIL, GATEWAY_ASSET_PATH. A missing or
# empty required variable is a readable error on stderr NAMING the
# variable -- never its value, since there is none to print -- and nothing
# is written to stdout.
#
# Optional (added only when set to a non-empty value; omitted entirely
# otherwise, which keeps infra/lib/config.ts's own default for that key):
# GATEWAY_RESERVED_CONCURRENCY, RATE_LIMIT_ACTION, GATEWAY_ROUTING,
# RASTERIZER_IMAGE_TAG, RENDERED_ROUTING, RASTER_DATA_IMAGE_TAG,
# RASTER_ROUTING.
#
# Task 11: RASTERIZER_IMAGE_TAG and RENDERED_ROUTING are deliberately a
# CONSISTENT PAIR wherever either is passed -- deploy.yml's "Deploy
# RasterizerStack" and "Deploy CdnStack" steps pass both or neither,
# never one without the other, because infra/lib/config.ts's own
# validation throws when renderedRouting="on" and rasterizerImageTag is
# unset (routing /rendered/* at an image that was never deployed). This
# script does not enforce that pairing itself -- it is the one place that
# would make every OTHER step (DnsStack, EdgeStack, ...) silently start
# receiving one of the two as well, which is exactly the resynthesis
# hazard this script's own header comment exists to prevent.
#
# Task 13: RASTER_DATA_IMAGE_TAG and RASTER_ROUTING mirror
# RASTERIZER_IMAGE_TAG/RENDERED_ROUTING exactly, same reasoning, for
# deploy.yml's "Deploy RasterDataStack" and "Deploy CdnStack" steps.
# Task 13 polish (review): config.ts DOES cross-validate this pair now
# too (rejects rasterRouting="on" with rasterDataImageTag unset, mirroring
# renderedRouting/rasterizerImageTag's own throw exactly) -- every step
# that passes either one still carries both anyway, for the same
# resynthesis-safety reason as the rasterizer pair above.
#
# Review fix round 1, R1 (controller ruling): `gatewayRegions` has exactly
# ONE source, the committed infra/cdk.json -- this script does NOT read a
# GATEWAY_REGIONS variable (there is no such repository variable for
# deploy.yml; sync.yml's own region source is infra/cdk.json too, read
# directly there). Do not reintroduce it here without undoing that ruling.
#
# Bash 3.2 compatible: no associative arrays, no mapfile/readarray, no
# eval. Shellcheck-clean.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/ci-cdk-context.sh

Reads AWS_ACCOUNT_ID, ALERT_EMAIL, GATEWAY_ASSET_PATH (required) and
GATEWAY_RESERVED_CONCURRENCY, RATE_LIMIT_ACTION, GATEWAY_ROUTING,
RASTERIZER_IMAGE_TAG, RENDERED_ROUTING, RASTER_DATA_IMAGE_TAG,
RASTER_ROUTING
(optional, added only when non-empty) from the
environment, and prints the `cdk -c key=value`
arguments every `cdk deploy` step in deploy.yml must pass, one argument
per line ("-c" then "key=value", repeated), so a caller can read them back
into a shell array without re-splitting or evaluating anything.
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  usage
  exit 0
fi

# $1: variable name, used only in the error message -- never the value.
# $2: the variable's current value.
require_nonempty() {
  if [ -z "$2" ]; then
    echo "error: required variable $1 is not set (or is empty)." >&2
    exit 1
  fi
}

# $1: variable name, used only in the error message -- never the value.
# $2: the variable's current value.
#
# The output protocol is one ARGUMENT per line: a value containing its own
# newline (or bare carriage return -- some editors/CI UIs normalize CRLF
# to LF, but not always) would silently become two or more lines on
# stdout, which a caller's `while read` loop reads back as extra,
# unintended `cdk` arguments (e.g. a trailing `ALERT_EMAIL=$'x\n'` turns
# into one real argument plus a stray empty one). Refusing this up front
# keeps the one-argument-per-line protocol honest instead of silently
# corrupting the argument list.
reject_newline() {
  case "$2" in
    *$'\n'* | *$'\r'*)
      echo "error: variable $1 must not contain a newline or carriage return." >&2
      exit 1
      ;;
  esac
}

# --- validate everything first -- nothing is printed until every value in
# play has passed every check, so a rejection (required-but-missing,
# required-or-optional-but-newline-containing) never leaves a partial
# argument list on stdout for a caller to misread. ---
require_nonempty AWS_ACCOUNT_ID "${AWS_ACCOUNT_ID:-}"
require_nonempty ALERT_EMAIL "${ALERT_EMAIL:-}"
require_nonempty GATEWAY_ASSET_PATH "${GATEWAY_ASSET_PATH:-}"

reject_newline AWS_ACCOUNT_ID "${AWS_ACCOUNT_ID:-}"
reject_newline ALERT_EMAIL "${ALERT_EMAIL:-}"
reject_newline GATEWAY_ASSET_PATH "${GATEWAY_ASSET_PATH:-}"

# Optional context: added only when set AND non-empty, in the same style
# as today's guarded EdgeStack/ComputeStack steps -- an unset repository
# variable must still mean "use config.ts's default", never "deploy with
# value 0" (config.ts itself rejects an empty gatewayReservedConcurrency
# for exactly this reason: Number("") === 0 would otherwise silently become
# the documented kill switch).
if [ -n "${GATEWAY_RESERVED_CONCURRENCY:-}" ]; then
  reject_newline GATEWAY_RESERVED_CONCURRENCY "${GATEWAY_RESERVED_CONCURRENCY}"
fi

if [ -n "${RATE_LIMIT_ACTION:-}" ]; then
  reject_newline RATE_LIMIT_ACTION "${RATE_LIMIT_ACTION}"
fi

if [ -n "${GATEWAY_ROUTING:-}" ]; then
  reject_newline GATEWAY_ROUTING "${GATEWAY_ROUTING}"
fi

if [ -n "${RASTERIZER_IMAGE_TAG:-}" ]; then
  reject_newline RASTERIZER_IMAGE_TAG "${RASTERIZER_IMAGE_TAG}"
fi

if [ -n "${RENDERED_ROUTING:-}" ]; then
  reject_newline RENDERED_ROUTING "${RENDERED_ROUTING}"
fi

if [ -n "${RASTER_DATA_IMAGE_TAG:-}" ]; then
  reject_newline RASTER_DATA_IMAGE_TAG "${RASTER_DATA_IMAGE_TAG}"
fi

if [ -n "${RASTER_ROUTING:-}" ]; then
  reject_newline RASTER_ROUTING "${RASTER_ROUTING}"
fi

# --- everything validated: now print ---
printf '%s\n' -c "account=${AWS_ACCOUNT_ID}"
printf '%s\n' -c "alertEmail=${ALERT_EMAIL}"
printf '%s\n' -c "gatewayAssetPath=${GATEWAY_ASSET_PATH}"

if [ -n "${GATEWAY_RESERVED_CONCURRENCY:-}" ]; then
  printf '%s\n' -c "gatewayReservedConcurrency=${GATEWAY_RESERVED_CONCURRENCY}"
fi

if [ -n "${RATE_LIMIT_ACTION:-}" ]; then
  printf '%s\n' -c "rateLimitAction=${RATE_LIMIT_ACTION}"
fi

if [ -n "${GATEWAY_ROUTING:-}" ]; then
  printf '%s\n' -c "gatewayRouting=${GATEWAY_ROUTING}"
fi

if [ -n "${RASTERIZER_IMAGE_TAG:-}" ]; then
  printf '%s\n' -c "rasterizerImageTag=${RASTERIZER_IMAGE_TAG}"
fi

if [ -n "${RENDERED_ROUTING:-}" ]; then
  printf '%s\n' -c "renderedRouting=${RENDERED_ROUTING}"
fi

if [ -n "${RASTER_DATA_IMAGE_TAG:-}" ]; then
  printf '%s\n' -c "rasterDataImageTag=${RASTER_DATA_IMAGE_TAG}"
fi

if [ -n "${RASTER_ROUTING:-}" ]; then
  printf '%s\n' -c "rasterRouting=${RASTER_ROUTING}"
fi
