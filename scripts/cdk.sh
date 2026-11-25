#!/usr/bin/env bash
#
# The one way a human runs the AWS CDK CLI against a real account from a
# workstation (see docs/runbook/phase-0-account.md and infra/README.md,
# "Why a wrapper").
#
# Observed failure this works around: an operator's ~/.aws/config has an
# IAM Identity Center sso-session whose name contains a space (quoted in
# the section header, e.g. [sso-session 'radiant aws']). The AWS CLI
# resolves a profile built on that session fine (`aws sts
# get-caller-identity --profile <profile>` works), but the `cdk` CLI's own
# JavaScript config loader does not: `cdk bootstrap --profile <profile>`
# fails with "NoCredentials: Need to perform AWS calls ..., but no
# credentials have been configured" even though the same profile works
# everywhere else. This wrapper sidesteps cdk's config loader entirely: it
# asks the AWS CLI for short-lived credentials (`aws configure
# export-credentials`) and hands them to the cdk child process via
# environment variables, never via --profile.
#
# Usage: scripts/cdk.sh [--profile NAME] <cdk arguments...>
set -euo pipefail

SCRIPT_NAME="$(basename "${BASH_SOURCE[0]}")"

usage() {
  cat <<EOF
Usage: $SCRIPT_NAME [--profile NAME] <cdk arguments...>

The one way to run the AWS CDK CLI against a real account from a
workstation. It exports short-lived credentials from the AWS CLI (via
\`aws configure export-credentials\`) into the cdk child process's
environment instead of passing --profile to cdk itself -- see the comment
at the top of this script for why.

  --profile NAME   AWS CLI profile to export credentials from. Must be
                    given as the first argument pair, before any cdk
                    arguments. Default: "portolan-tiles", or
                    \$PORTOLAN_TILES_PROFILE if that is set.
  <cdk arguments>  Passed through to \`cdk\` untouched (e.g. bootstrap,
                    deploy, synth, diff, and their own flags).

Account guard: if the cdk arguments already name an AWS account (-c
account=..., --context account=..., --context=account=..., or an
aws://<account>/<region> argument) and it differs from the account the
credentials resolve to, the command is refused. If they name no account at
all, "-c account=<caller's account>" is added automatically.

Examples:
  $SCRIPT_NAME deploy DnsStack -c alertEmail=ops@example.org
  $SCRIPT_NAME --profile other bootstrap aws://111111111111/us-west-2
EOF
}

if [[ $# -eq 0 ]]; then
  usage >&2
  exit 1
fi
if [[ "$1" == "-h" ]] || [[ "$1" == "--help" ]]; then
  usage
  exit 0
fi

PROFILE="${PORTOLAN_TILES_PROFILE:-portolan-tiles}"
if [[ "$1" == "--profile" ]]; then
  shift
  if [[ $# -eq 0 ]]; then
    echo "error: --profile requires a value" >&2
    exit 1
  fi
  PROFILE="$1"
  shift
fi

if [[ $# -eq 0 ]]; then
  usage >&2
  exit 1
fi
if [[ "$1" == "-h" ]] || [[ "$1" == "--help" ]]; then
  usage
  exit 0
fi

# Resolve infra/ from this script's own location, not the caller's cwd
# (this file lives at <repo>/scripts/cdk.sh).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
INFRA_DIR="$REPO_ROOT/infra"

if [[ ! -x "$INFRA_DIR/node_modules/.bin/cdk" ]]; then
  echo "error: $INFRA_DIR/node_modules/.bin/cdk not found. Run:" >&2
  echo "  pnpm --dir $INFRA_DIR install --frozen-lockfile" >&2
  exit 1
fi

# cdk cannot be allowed to fall back to a profile-based config lookup of
# its own -- the whole point of this wrapper is that it can't resolve the
# operator's sso-session reliably.
unset AWS_PROFILE AWS_DEFAULT_PROFILE 2>/dev/null || true

# --- obtain credentials, without ever letting one reach stdout/stderr/log ---
#
# Disabled across this whole block (even under `bash -x`/`set -x`): xtrace
# would otherwise echo the captured `export AWS_...=<value>` lines or the
# parsed values themselves to stderr.
HAD_XTRACE=0
case "$-" in
  *x*) HAD_XTRACE=1; set +x ;;
esac

CREDS_OUTPUT=""
if ! CREDS_OUTPUT=$(aws configure export-credentials --profile "$PROFILE" --format env 2>/dev/null); then
  [[ "$HAD_XTRACE" -eq 1 ]] && set -x
  echo "error: could not export credentials for profile \"$PROFILE\" (aws configure export-credentials failed)." >&2
  echo "Run: aws sso login --profile $PROFILE" >&2
  exit 1
fi

# Parse ONLY lines of the form `export NAME=VALUE` where NAME is one of the
# four allowed credential variables and VALUE contains nothing outside
# [A-Za-z0-9+/=_:.-]. Anything else (an unexpected variable name, a
# disallowed character, a hostile line smuggled in via newline injection)
# is refused outright -- never eval'd, never partially applied.
line=""
name=""
rest=""
value=""
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  case "$line" in
    "export "*) rest="${line#export }" ;;
    *)
      [[ "$HAD_XTRACE" -eq 1 ]] && set -x
      echo "error: unexpected line in aws configure export-credentials output; refusing to use any of it." >&2
      exit 1
      ;;
  esac
  name="${rest%%=*}"
  value="${rest#*=}"
  case "$name" in
    AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|AWS_CREDENTIAL_EXPIRATION) ;;
    *)
      [[ "$HAD_XTRACE" -eq 1 ]] && set -x
      echo "error: unexpected variable \"$name\" in aws configure export-credentials output; refusing to use any of it." >&2
      exit 1
      ;;
  esac
  case "$value" in
    *[!A-Za-z0-9+/=_:.-]*)
      [[ "$HAD_XTRACE" -eq 1 ]] && set -x
      echo "error: unexpected character in the value of $name from aws configure export-credentials; refusing to use any of it." >&2
      exit 1
      ;;
  esac
  export "$name=$value"
done <<< "$CREDS_OUTPUT"

[[ "$HAD_XTRACE" -eq 1 ]] && set -x
# --- end credential handling -------------------------------------------

# --- account guard -------------------------------------------------------
CALLER_ACCOUNT=""
if ! CALLER_ACCOUNT=$(aws sts get-caller-identity --query Account --output text); then
  echo "error: could not determine the caller's AWS account (aws sts get-caller-identity failed) with the exported credentials for profile \"$PROFILE\"." >&2
  exit 1
fi

CDK_ARGS=("$@")
ACCOUNT_CONTEXT_FOUND=""

i=0
n="${#CDK_ARGS[@]}"
while (( i < n )); do
  arg="${CDK_ARGS[$i]}"
  case "$arg" in
    -c|--context)
      next="${CDK_ARGS[$((i + 1))]:-}"
      key="${next%%=*}"
      val="${next#*=}"
      if [[ "$key" == "account" ]] && [[ "$val" =~ ^[0-9]{12}$ ]]; then
        ACCOUNT_CONTEXT_FOUND="yes"
        if [[ "$val" != "$CALLER_ACCOUNT" ]]; then
          echo "error: $arg account=$val does not match the caller's account $CALLER_ACCOUNT (profile \"$PROFILE\"); refusing to run cdk against a different account than the exported credentials belong to." >&2
          exit 1
        fi
      fi
      i=$((i + 2))
      continue
      ;;
    --context=*)
      next="${arg#--context=}"
      key="${next%%=*}"
      val="${next#*=}"
      if [[ "$key" == "account" ]] && [[ "$val" =~ ^[0-9]{12}$ ]]; then
        ACCOUNT_CONTEXT_FOUND="yes"
        if [[ "$val" != "$CALLER_ACCOUNT" ]]; then
          echo "error: $arg does not match the caller's account $CALLER_ACCOUNT (profile \"$PROFILE\"); refusing to run cdk against a different account than the exported credentials belong to." >&2
          exit 1
        fi
      fi
      ;;
    aws://*)
      if [[ "$arg" =~ ^aws://([0-9]{12})/ ]]; then
        acct="${BASH_REMATCH[1]}"
        ACCOUNT_CONTEXT_FOUND="yes"
        if [[ "$acct" != "$CALLER_ACCOUNT" ]]; then
          echo "error: $arg names account $acct, which does not match the caller's account $CALLER_ACCOUNT (profile \"$PROFILE\"); refusing to run cdk against a different account than the exported credentials belong to." >&2
          exit 1
        fi
      fi
      ;;
  esac
  i=$((i + 1))
done

if [[ -z "$ACCOUNT_CONTEXT_FOUND" ]]; then
  CDK_ARGS+=(-c "account=${CALLER_ACCOUNT}")
fi
# --- end account guard ----------------------------------------------------

# Pass the region through only if the caller already set one -- never
# invent a default here.
[[ -n "${AWS_REGION:-}" ]] && export AWS_REGION
[[ -n "${AWS_DEFAULT_REGION:-}" ]] && export AWS_DEFAULT_REGION

exec pnpm --dir "$INFRA_DIR" exec cdk "${CDK_ARGS[@]}"
