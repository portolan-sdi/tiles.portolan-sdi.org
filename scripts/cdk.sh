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
# environment variables, never via --profile. It supports only short-lived
# (session) credentials -- a profile backed by permanent IAM user keys is
# refused, since `aws configure export-credentials` for one omits
# AWS_SESSION_TOKEN and this wrapper requires all three of
# AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN.
#
# Usage: scripts/cdk.sh [--profile NAME] <cdk arguments...>
set -euo pipefail

SCRIPT_NAME="$(basename "${BASH_SOURCE[0]}")"

usage() {
  cat <<EOF
Usage: $SCRIPT_NAME [--profile NAME] <cdk arguments...>

The one way to run the AWS CDK CLI against a real account from a
workstation. It exports short-lived (session) credentials from the AWS CLI
(via \`aws configure export-credentials\`) into the cdk child process's
environment instead of passing --profile to cdk itself -- see the comment
at the top of this script for why. Only short-lived credentials are
supported (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN
must all be present); a profile backed by permanent IAM user keys is
refused.

  --profile NAME   AWS CLI profile to export credentials from. Must be
                    given as the first argument pair, before any cdk
                    arguments. Default: "portolan-tiles", or
                    \$PORTOLAN_TILES_PROFILE if that is set.
  <cdk arguments>  Passed through to \`cdk\` untouched (e.g. bootstrap,
                    deploy, synth, diff, and their own flags). A --profile
                    or --profile=NAME in here is refused (pass it to this
                    wrapper itself instead) unless it comes after a literal
                    "--", which belongs to cdk's own argument parsing.

Account guard: every -c/--context account=... form (as two argv entries or
as --context=account=...) and every aws://<account>/<region> argument must
name the same account the credentials resolve to, or the command is
refused, naming both. If no -c/--context account=... was given at all,
"-c account=<caller's account>" is added automatically -- even when an
aws://<account>/<region> argument is present, since that alone does not
supply the \`account\` context value infra/lib/config.ts requires.

Examples:
  $SCRIPT_NAME deploy DnsStack -c alertEmail=ops@example.org
  $SCRIPT_NAME --profile other bootstrap aws://111111111111/us-west-2
EOF
}

# Prints $1 with every non-printable byte replaced by '?' and the result
# cut to 80 characters, for untrusted text (a rejected variable name, CLI
# stderr, a profile name) that ends up in an error message -- so neither
# raw control/escape sequences nor an unbounded amount of text ever reaches
# the operator's terminal verbatim.
sanitize_line() {
  local s
  s=$(LC_ALL=C printf '%s' "$1" | LC_ALL=C tr -c '[:print:]' '?')
  printf '%.80s' "$s"
}

# Same, applied line-by-line to at most 20 lines (for captured CLI stderr).
sanitize_block() {
  local line count=0
  while IFS= read -r line; do
    count=$((count + 1))
    if (( count > 20 )); then
      printf '  ... (truncated)\n'
      break
    fi
    printf '  %s\n' "$(sanitize_line "$line")"
  done
}

print_usage_if_requested_or_empty() {
  if [[ $# -eq 0 ]]; then
    usage >&2
    exit 1
  fi
  if [[ "$1" == "-h" ]] || [[ "$1" == "--help" ]]; then
    usage
    exit 0
  fi
}

print_usage_if_requested_or_empty "$@"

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

print_usage_if_requested_or_empty "$@"

# A --profile or --profile=NAME anywhere in the remaining (cdk) arguments,
# before a literal "--", is refused: the profile belongs to this wrapper,
# as its own first argument, not to cdk. A "--" after that point belongs to
# cdk's own argument parsing and ends this scan.
for arg in "$@"; do
  if [[ "$arg" == "--" ]]; then
    break
  fi
  case "$arg" in
    --profile|--profile=*)
      echo "error: --profile may not appear in the cdk arguments (found \"$(sanitize_line "$arg")\"); pass it to $SCRIPT_NAME itself as its first argument, e.g. \"$SCRIPT_NAME --profile NAME ...\"." >&2
      exit 1
      ;;
  esac
done

# Resolves ${BASH_SOURCE[0]} through any chain of symlinks (looping on
# plain `readlink`, handling both absolute and relative link targets) so
# infra/ is found next to the script's REAL location, not a symlink's own
# directory. Portable to bash 3.2 / macOS: no `realpath`, no `readlink -f`
# (neither is available everywhere this runs).
resolve_script_path() {
  local src="$1" dir target
  while [[ -L "$src" ]]; do
    dir="$(cd "$(dirname "$src")" && pwd)"
    target="$(readlink "$src")"
    case "$target" in
      /*) src="$target" ;;
      *) src="$dir/$target" ;;
    esac
  done
  printf '%s\n' "$src"
}

SCRIPT_DIR="$(cd "$(dirname "$(resolve_script_path "${BASH_SOURCE[0]}")")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
INFRA_DIR="$REPO_ROOT/infra"

if [[ ! -x "$INFRA_DIR/node_modules/.bin/cdk" ]]; then
  echo "error: $INFRA_DIR/node_modules/.bin/cdk not found. Run:" >&2
  echo "  pnpm --dir $INFRA_DIR install --frozen-lockfile" >&2
  exit 1
fi

# A scratch file for capturing a CLI's stderr (never a secret: just error
# text) so it can be shown to the operator instead of thrown away. exec at
# the end of this script replaces the process image, so the EXIT trap below
# would never run on the success path -- it's removed explicitly just
# before that exec too.
ERR_FILE="$(mktemp)"
trap 'rm -f "$ERR_FILE"' EXIT

# Nothing ambient may steer where this script's own `aws` calls, or the cdk
# child process's calls, go: every credential/profile/endpoint-shaped
# variable this process might have inherited is cleared first. The parse
# loop below re-exports only what a trusted call to `aws configure
# export-credentials` for the requested profile actually returned.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN \
  AWS_SECURITY_TOKEN AWS_CREDENTIAL_EXPIRATION AWS_PROFILE AWS_DEFAULT_PROFILE \
  AWS_ROLE_ARN AWS_WEB_IDENTITY_TOKEN_FILE \
  AWS_CONTAINER_CREDENTIALS_RELATIVE_URI AWS_CONTAINER_CREDENTIALS_FULL_URI \
  AWS_ENDPOINT_URL AWS_CA_BUNDLE 2>/dev/null || true

# --- obtain credentials, without ever letting one reach stdout/stderr/log ---
#
# Disabled across this whole block (even under `bash -x`/`set -x`): xtrace
# would otherwise echo the captured `export AWS_...=<value>` lines or the
# parsed values themselves to stderr.
HAD_XTRACE=0
case "$-" in
  *x*) HAD_XTRACE=1; set +x ;;
esac

refuse_credentials() {
  # $1: a message that is already safe to print (no secret values; any
  # untrusted text in it must already have been run through sanitize_line
  # or sanitize_block by the caller).
  [[ "$HAD_XTRACE" -eq 1 ]] && set -x
  echo "error: $1" >&2
  exit 1
}

CREDS_OUTPUT=""
if ! CREDS_OUTPUT=$(aws configure export-credentials --profile "$PROFILE" --format env 2>"$ERR_FILE"); then
  refuse_credentials "could not export credentials for profile \"$(sanitize_line "$PROFILE")\" (aws configure export-credentials failed):
$(sanitize_block < "$ERR_FILE")
Run: aws sso login --profile $(sanitize_line "$PROFILE")"
fi

# Parse ONLY lines of the form `export NAME=VALUE` where NAME is one of the
# four allowed credential variables and VALUE contains nothing outside
# [A-Za-z0-9+/=_:.-]. Anything else (an unexpected variable name, a
# disallowed character, a hostile line smuggled in via newline injection, a
# duplicated variable name) is refused outright -- never eval'd, never
# partially applied, and a rejected name is sanitized before it is echoed
# back in the error message.
line=""
name=""
rest=""
value=""
SEEN_ACCESS_KEY_ID=0
SEEN_SECRET_ACCESS_KEY=0
SEEN_SESSION_TOKEN=0
SEEN_EXPIRATION=0
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  case "$line" in
    "export "*) rest="${line#export }" ;;
    *)
      refuse_credentials "unexpected line in aws configure export-credentials output; refusing to use any of it."
      ;;
  esac
  name="${rest%%=*}"
  value="${rest#*=}"
  case "$name" in
    AWS_ACCESS_KEY_ID)
      [[ "$SEEN_ACCESS_KEY_ID" -ne 0 ]] && refuse_credentials "aws configure export-credentials returned AWS_ACCESS_KEY_ID more than once; refusing to use any of it."
      SEEN_ACCESS_KEY_ID=1
      ;;
    AWS_SECRET_ACCESS_KEY)
      [[ "$SEEN_SECRET_ACCESS_KEY" -ne 0 ]] && refuse_credentials "aws configure export-credentials returned AWS_SECRET_ACCESS_KEY more than once; refusing to use any of it."
      SEEN_SECRET_ACCESS_KEY=1
      ;;
    AWS_SESSION_TOKEN)
      [[ "$SEEN_SESSION_TOKEN" -ne 0 ]] && refuse_credentials "aws configure export-credentials returned AWS_SESSION_TOKEN more than once; refusing to use any of it."
      SEEN_SESSION_TOKEN=1
      ;;
    AWS_CREDENTIAL_EXPIRATION)
      [[ "$SEEN_EXPIRATION" -ne 0 ]] && refuse_credentials "aws configure export-credentials returned AWS_CREDENTIAL_EXPIRATION more than once; refusing to use any of it."
      SEEN_EXPIRATION=1
      ;;
    *)
      refuse_credentials "unexpected variable \"$(sanitize_line "$name")\" in aws configure export-credentials output; refusing to use any of it."
      ;;
  esac
  case "$value" in
    *[!A-Za-z0-9+/=_:.-]*)
      refuse_credentials "unexpected character in the value of $name from aws configure export-credentials; refusing to use any of it."
      ;;
  esac
  export "$name=$value"
done <<< "$CREDS_OUTPUT"

# This wrapper supports only short-lived (session) credentials: all three
# of AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN must
# have been present (AWS_CREDENTIAL_EXPIRATION is informational and
# optional). Anything less -- including a completely empty or unexpectedly
# short successful response -- is refused HERE, before any further AWS
# call, rather than silently falling through to whatever ambient
# credentials (environment, [default] profile, instance metadata,
# credential_process, ...) the `aws` CLI might otherwise resolve on its own.
if [[ "$SEEN_ACCESS_KEY_ID" -ne 1 ]] || [[ "$SEEN_SECRET_ACCESS_KEY" -ne 1 ]] || [[ "$SEEN_SESSION_TOKEN" -ne 1 ]]; then
  refuse_credentials "aws configure export-credentials for profile \"$(sanitize_line "$PROFILE")\" did not return all three required short-lived credential variables (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN); this wrapper supports only short-lived (session) credentials, not permanent IAM user keys."
fi

[[ "$HAD_XTRACE" -eq 1 ]] && set -x
# --- end credential handling -------------------------------------------

# --- account guard -------------------------------------------------------
CALLER_ACCOUNT=""
if ! CALLER_ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>"$ERR_FILE"); then
  echo "error: could not determine the caller's AWS account (aws sts get-caller-identity failed) with the exported credentials for profile \"$(sanitize_line "$PROFILE")\":" >&2
  sanitize_block < "$ERR_FILE" >&2
  exit 1
fi
if [[ ! "$CALLER_ACCOUNT" =~ ^[0-9]{12}$ ]]; then
  echo "error: aws sts get-caller-identity returned an unexpected account value (expected exactly 12 digits): \"$(sanitize_line "$CALLER_ACCOUNT")\"" >&2
  exit 1
fi

CDK_ARGS=("$@")
# Two different questions: does an argument NAME an account (validated
# against the caller's account below, for -c/--context account=... AND
# aws://<account>/<region>), and does an argument SUPPLY the `account`
# context value infra/lib/config.ts requires (only -c/--context
# account=... does -- an aws:// argument alone does not). Only the second
# question controls whether "-c account=<caller>" is auto-appended.
CONTEXT_SUPPLIED=""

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
        CONTEXT_SUPPLIED="yes"
        if [[ "$val" != "$CALLER_ACCOUNT" ]]; then
          echo "error: $arg account=$val does not match the caller's account $CALLER_ACCOUNT (profile \"$(sanitize_line "$PROFILE")\"); refusing to run cdk against a different account than the exported credentials belong to." >&2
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
        CONTEXT_SUPPLIED="yes"
        if [[ "$val" != "$CALLER_ACCOUNT" ]]; then
          echo "error: $arg does not match the caller's account $CALLER_ACCOUNT (profile \"$(sanitize_line "$PROFILE")\"); refusing to run cdk against a different account than the exported credentials belong to." >&2
          exit 1
        fi
      fi
      ;;
    aws://*)
      if [[ "$arg" =~ ^aws://([0-9]{12})/ ]]; then
        acct="${BASH_REMATCH[1]}"
        # Names an account -- validated -- but does NOT supply the
        # `account` context value; CONTEXT_SUPPLIED is deliberately left
        # untouched here.
        if [[ "$acct" != "$CALLER_ACCOUNT" ]]; then
          echo "error: $arg names account $acct, which does not match the caller's account $CALLER_ACCOUNT (profile \"$(sanitize_line "$PROFILE")\"); refusing to run cdk against a different account than the exported credentials belong to." >&2
          exit 1
        fi
      fi
      ;;
  esac
  i=$((i + 1))
done

if [[ -z "$CONTEXT_SUPPLIED" ]]; then
  CDK_ARGS+=(-c "account=${CALLER_ACCOUNT}")
fi
# --- end account guard ----------------------------------------------------

# Pass the region through only if the caller already set one -- never
# invent a default here.
[[ -n "${AWS_REGION:-}" ]] && export AWS_REGION
[[ -n "${AWS_DEFAULT_REGION:-}" ]] && export AWS_DEFAULT_REGION

rm -f "$ERR_FILE"
exec pnpm --dir "$INFRA_DIR" exec cdk "${CDK_ARGS[@]}"
