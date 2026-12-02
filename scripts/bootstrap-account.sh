#!/usr/bin/env bash
#
# One-time phase 0 account setup for tiles.portolan-sdi.org (docs/plan.md,
# "Phase 0 -- Foundation"). Run from the Radiant Earth management account
# (<MGMT_ACCOUNT_ID>, AWS CLI profile "radiant-earth"). May be run from any
# directory -- infra/ paths below are absolute, derived from this script's
# own location, not the caller's cwd.
#
# MGMT_ACCOUNT_ID and SSO_START_URL identify this organisation's AWS
# management account and IAM Identity Center start URL and are never
# hardcoded here -- see resolve_bootstrap_config_values() below and
# scripts/bootstrap-account.local.env.example.
#
# Without --execute this prints every command it would run and changes
# nothing. With --execute, before doing anything irreversible it looks up
# whether that thing already exists (so re-running after a partial run, or
# after the account already exists, never creates a duplicate), prints
# exactly what it is about to do, and requires the operator to type the
# literal word "yes" -- anything else, including empty input or EOF, aborts
# with nothing changed. --execute also refuses to run at all unless stdin is
# an interactive terminal.
#
# This script does NOT cover: the organization guard policies, DNS
# delegation at the registrar, or the checks that prove phase 0 is done --
# see docs/runbook/phase-0-account.md for those.
set -euo pipefail

SCRIPT_NAME="$(basename "${BASH_SOURCE[0]}")"
MGMT_PROFILE="radiant-earth"
NEW_ACCOUNT_NAME="Portolan Tiles"
OU_NAME="Portolan"
PERMISSION_SET_NAME="PortolanTilesAdministrator"
WORKLOAD_PROFILE="portolan-tiles"
LAMBDA_QUOTA_CODE="L-B99A9384"
TARGET_LAMBDA_CONCURRENCY=1000
REGIONS=(us-west-2 us-east-1)

# Resolves ${BASH_SOURCE[0]} through any chain of symlinks (looping on
# plain `readlink`, handling both absolute and relative link targets) so a
# symlink to this script still resolves infra/ next to the script's REAL
# location, not the symlink's own directory. Portable to bash 3.2 / macOS:
# no `realpath`, no `readlink -f` (neither is available everywhere this
# runs). Shared, nearly verbatim, with scripts/cdk.sh's own copy.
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

# Absolute path to infra/, derived from this script's own location (this
# file lives at <repo>/scripts/bootstrap-account.sh), so step 5 works
# regardless of the caller's current directory. Overridable via
# BOOTSTRAP_INFRA_DIR for tests, which need to control whether a fake
# node_modules/.bin/cdk exists without touching the real repo checkout.
SCRIPT_DIR="$(cd "$(dirname "$(resolve_script_path "${BASH_SOURCE[0]}")")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
INFRA_DIR="${BOOTSTRAP_INFRA_DIR:-$REPO_ROOT/infra}"
SCRIPT_PATH="$SCRIPT_DIR/$SCRIPT_NAME"

# scripts/cdk.sh is the one way this script (or a human) runs cdk against a
# real account -- see its own header comment for why (cdk's JS config
# loader cannot reliably resolve every profile shape the AWS CLI accepts).
# Overridable via BOOTSTRAP_CDK_SH for tests, the same way BOOTSTRAP_INFRA_DIR
# overrides INFRA_DIR above.
CDK_SH="${BOOTSTRAP_CDK_SH:-$SCRIPT_DIR/cdk.sh}"

# --- organisation-specific config (never hardcoded; see the pre-publication
# scrub that removed the real values from this file) --------------------
#
# MGMT_ACCOUNT_ID (required) and SSO_START_URL (optional) are resolved
# below, in this precedence: the PORTOLAN_MGMT_ACCOUNT_ID /
# PORTOLAN_SSO_START_URL environment variables; else the config file at
# $PORTOLAN_BOOTSTRAP_CONFIG, or else bootstrap-account.local.env next to
# this script's own (symlink-resolved) location. That file is PARSED, never
# sourced or eval'd (see parse_bootstrap_config_file_or_exit), so nothing in
# it can ever run as a command. A missing MGMT_ACCOUNT_ID is NOT treated as
# fatal here -- see require_mgmt_account_id_or_exit below, called only from
# the direct-execution path at the bottom of this file, after the
# --help/usage checks, so both those checks and sourcing this file for
# tests work with no config present at all.

# Trims leading/trailing [:space:] from $1. Portable to bash 3.2.
trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

# Truncates $1 to a sane display length, so an invalid (and possibly very
# long) config value is never echoed back to the terminal in full.
truncate_for_display() {
  local s="$1" max=60
  if [[ "${#s}" -gt "$max" ]]; then
    printf '%s...' "${s:0:$max}"
  else
    printf '%s' "$s"
  fi
}

# Parses $1 (a KEY=VALUE config file) into CONFIG_FILE_MGMT_ACCOUNT_ID /
# CONFIG_FILE_SSO_START_URL. Every line is read with `read -r` and every
# value reaches its destination only via plain parameter expansion --
# never `eval`, never `source`, never a command-substitution context -- so
# a `$(...)` or backtick sequence embedded in a line is just inert text,
# never executed. Blank lines and lines whose first non-blank character is
# `#` are ignored. Any other line that isn't KEY=VALUE, an unknown key, or
# a key repeated more than once is a fatal error naming the key and/or
# line number. Neither value's shape (digits-only, URL form) is validated
# here -- that happens once in resolve_bootstrap_config_values, on
# whichever value wins after applying the environment variables'
# precedence over this file.
parse_bootstrap_config_file_or_exit() {
  local file="$1" lineno=0 raw_line line key value first last
  local seen_mgmt=false seen_sso=false
  CONFIG_FILE_MGMT_ACCOUNT_ID=""
  CONFIG_FILE_SSO_START_URL=""
  while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
    lineno=$((lineno + 1))
    line="$(trim "$raw_line")"
    [[ -z "$line" ]] && continue
    [[ "${line:0:1}" == "#" ]] && continue
    if [[ "$line" != *=* ]]; then
      echo "error: $file line $lineno: expected KEY=VALUE, got: $(truncate_for_display "$line")" >&2
      exit 1
    fi
    key="$(trim "${line%%=*}")"
    value="$(trim "${line#*=}")"
    if [[ "${#value}" -ge 2 ]]; then
      first="${value:0:1}"
      last="${value:$((${#value} - 1)):1}"
      if { [[ "$first" == '"' ]] && [[ "$last" == '"' ]]; } || { [[ "$first" == "'" ]] && [[ "$last" == "'" ]]; }; then
        value="${value:1:${#value} - 2}"
      fi
    fi
    case "$key" in
      MGMT_ACCOUNT_ID)
        if [[ "$seen_mgmt" == true ]]; then
          echo "error: $file line $lineno: duplicate key MGMT_ACCOUNT_ID" >&2
          exit 1
        fi
        seen_mgmt=true
        CONFIG_FILE_MGMT_ACCOUNT_ID="$value"
        ;;
      SSO_START_URL)
        if [[ "$seen_sso" == true ]]; then
          echo "error: $file line $lineno: duplicate key SSO_START_URL" >&2
          exit 1
        fi
        seen_sso=true
        CONFIG_FILE_SSO_START_URL="$value"
        ;;
      *)
        echo "error: $file line $lineno: unknown key '$key'" >&2
        exit 1
        ;;
    esac
  done < "$file"
}

# Resolves MGMT_ACCOUNT_ID and SSO_START_URL (environment variables win
# over the config file) and validates whichever value is actually used.
# Does NOT treat an unset MGMT_ACCOUNT_ID as an error -- see
# require_mgmt_account_id_or_exit, called separately so --help/usage and
# sourcing this file for tests both work with no config present. Called
# unconditionally below, exactly where the hardcoded MGMT_ACCOUNT_ID
# constant used to be assigned.
resolve_bootstrap_config_values() {
  BOOTSTRAP_CONFIG_FILE="${PORTOLAN_BOOTSTRAP_CONFIG:-$SCRIPT_DIR/bootstrap-account.local.env}"
  CONFIG_FILE_MGMT_ACCOUNT_ID=""
  CONFIG_FILE_SSO_START_URL=""
  if [[ -f "$BOOTSTRAP_CONFIG_FILE" ]]; then
    parse_bootstrap_config_file_or_exit "$BOOTSTRAP_CONFIG_FILE"
  fi

  local mgmt_source="$BOOTSTRAP_CONFIG_FILE" sso_source="$BOOTSTRAP_CONFIG_FILE"
  MGMT_ACCOUNT_ID="$CONFIG_FILE_MGMT_ACCOUNT_ID"
  if [[ -n "${PORTOLAN_MGMT_ACCOUNT_ID:-}" ]]; then
    MGMT_ACCOUNT_ID="$PORTOLAN_MGMT_ACCOUNT_ID"
    mgmt_source="the PORTOLAN_MGMT_ACCOUNT_ID environment variable"
  fi
  SSO_START_URL="$CONFIG_FILE_SSO_START_URL"
  if [[ -n "${PORTOLAN_SSO_START_URL:-}" ]]; then
    SSO_START_URL="$PORTOLAN_SSO_START_URL"
    sso_source="the PORTOLAN_SSO_START_URL environment variable"
  fi

  if [[ -n "$MGMT_ACCOUNT_ID" ]] && [[ ! "$MGMT_ACCOUNT_ID" =~ ^[0-9]{12}$ ]]; then
    echo "error: MGMT_ACCOUNT_ID from $mgmt_source is not exactly 12 digits: '$(truncate_for_display "$MGMT_ACCOUNT_ID")'" >&2
    exit 1
  fi
  if [[ -n "$SSO_START_URL" ]] && [[ ! "$SSO_START_URL" =~ ^https://[a-z0-9-]+\.awsapps\.com/start/?$ ]]; then
    echo "error: SSO_START_URL from $sso_source does not look like https://d-xxxxxxxxxx.awsapps.com/start: '$(truncate_for_display "$SSO_START_URL")'" >&2
    exit 1
  fi
}
resolve_bootstrap_config_values

# Called only from the direct-execution path at the bottom of this file,
# after the --help/usage checks (so those still work with no config at
# all): a missing MGMT_ACCOUNT_ID must stop the script before any AWS call
# or prompt, in dry-run and --execute alike.
require_mgmt_account_id_or_exit() {
  if [[ -z "$MGMT_ACCOUNT_ID" ]]; then
    echo "error: no management account id configured. Checked the PORTOLAN_MGMT_ACCOUNT_ID environment variable and $BOOTSTRAP_CONFIG_FILE. Copy $SCRIPT_DIR/bootstrap-account.local.env.example to $BOOTSTRAP_CONFIG_FILE and fill in MGMT_ACCOUNT_ID, or export PORTOLAN_MGMT_ACCOUNT_ID." >&2
    exit 1
  fi
}

# Mutable state, given sane defaults here so this file can also be sourced
# (by scripts/tests/test-bootstrap-account.sh) without running argument
# parsing or main() -- see the "sourced vs. executed" guard at the bottom.
ROOT_EMAIL=""
ALERT_EMAIL_OVERRIDE=""
ALERT_EMAIL=""
PRINCIPAL_ID_OVERRIDE=""
EXECUTE=false
ACCOUNT_ID_OVERRIDE=""
FROM_STEP=1
NEW_ACCOUNT_ID="<NEW_ACCOUNT_ID>"

# Set once verify_caller_identity_or_exit has run.
CALLER_ACCOUNT_ID=""
CALLER_ARN=""

usage() {
  cat <<EOF
Usage: $SCRIPT_NAME <root-email> [--execute] [--account-id ID] [--from-step N] [--alert-email ADDR] [--principal-id ID]

  <root-email>    Root user email for the new "$NEW_ACCOUNT_NAME" AWS
                  account. Required. It can never be reused once the
                  account exists.
  --execute       Actually run the AWS CLI / cdk commands below, asking
                  for confirmation before each one. Without this flag
                  every command is printed and nothing changes. Requires
                  an interactive terminal on stdin.
  --account-id ID Use this existing account id (exactly 12 digits) instead
                  of looking one up or creating one. Verified against the
                  organization (must exist, be ACTIVE, named
                  "$NEW_ACCOUNT_NAME", not the management account, and have
                  the root email you gave) before use. Required alongside
                  --from-step when --from-step is greater than 1, in both
                  dry-run and --execute mode (step 1, which would normally
                  discover or create the account id, is being skipped).
  --from-step N   Resume from step N (1-5), skipping the earlier steps
                  entirely. Useful after a partial run.
  --alert-email ADDR
                  Email address passed to the CDK app as the alertEmail
                  context value for step 5 (default: the root email).
  --principal-id ID
                  Identity Center user id to grant the account assignment
                  to in step 3, skipping automatic resolution from your
                  SSO session.

Runs the one-time phase 0 steps from docs/plan.md against the Radiant
Earth management account (<MGMT_ACCOUNT_ID>, AWS CLI profile "$MGMT_PROFILE"):
  1. Find or create the "$NEW_ACCOUNT_NAME" member account
  2. Create the "$OU_NAME" organizational unit (if needed) and move the
     account into it (if it isn't already there)
  3. Create an Identity Center permission set (if needed) and grant the
     account assignment to your SSO user (if not already granted)
  4. Check the new account's Lambda concurrent-executions quota and
     request an increase to $TARGET_LAMBDA_CONCURRENCY (if needed)
  5. cdk bootstrap both workload regions (${REGIONS[*]}) in the new account

Every step is safe to re-run: each looks up whether its work is already
done before proposing to do it, and a create-account request already in
progress is waited on instead of a new one being started. This script
never issues organizations create-account more than once across any
sequence of runs for the same root email / account name.

See docs/runbook/phase-0-account.md for the organization guard policies,
DNS delegation at the registrar, and the checks that prove phase 0 is
done -- none of that is run by this script.
EOF
}

# A real (if minimal) shape check: non-empty local part, an "@", a domain
# with at least one dot, and no whitespace anywhere. Rejects "a@", "@b",
# bare "@", and anything containing a space.
is_valid_email() {
  [[ "$1" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]]
}

# Identity Center user id: 1-47 chars of [0-9a-f-], with an optional
# 10-hex-char dash prefix (matches the UserId pattern in the identitystore
# API reference).
is_valid_principal_id() {
  [[ "$1" =~ ^([0-9a-f]{10}-)?[0-9a-f-]{1,47}$ ]]
}

# Lowercases via `tr`, not bash's `${var,,}` (bash >=4 only -- macOS ships
# bash 3.2, which this script must still run under).
to_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

# True if $1 (an account id) appears as the first tab-separated field of
# any line in $2 (an Id/Name/Email/Status accounts table as produced by
# the list-accounts query below).
account_id_in_list() {
  local needle="$1" haystack="$2" id rest
  while IFS=$'\t' read -r id rest; do
    [[ -n "$id" ]] || continue
    [[ "$id" == "$needle" ]] && return 0
  done <<< "$haystack"
  return 1
}

# Prints each argument individually shell-quoted (bash's own `%q` quoting
# via printf), so the line is literally copy-paste-safe even when an
# argument contains spaces (e.g. --account-name "Portolan Tiles").
show_command() {
  local out="  $" arg
  for arg in "$@"; do
    out+=" $(printf '%q' "$arg")"
  done
  printf '%s\n' "$out"
}

show_step() {
  echo "== Step $1: $2 =="
}

# Requires the literal word "yes" (case-sensitive) typed on its own line.
# Empty input and EOF both count as "no". Returns 0 for yes, 1 otherwise;
# never exits on its own, so callers decide what aborting means.
confirm_step() {
  local reply=""
  read -r -p "$1 Type exactly 'yes' to proceed: " reply || reply=""
  [[ "$reply" == "yes" ]]
}

# Called once, only from main() (never when a step function is unit-tested
# directly), immediately before anything mutating can run.
require_tty_if_executing() {
  if [[ "$EXECUTE" == true ]] && [[ ! -t 0 ]]; then
    echo "error: --execute requires an interactive terminal on stdin (refusing to run non-interactively)" >&2
    exit 1
  fi
}

# Reconstructs the exact command to re-run this script from step $1,
# using the same %q quoting as show_command (and reusing it, so the
# output is both consistent with every other printed command and directly
# testable: strip the "  $ " prefix and `eval "set -- ..."` the rest to
# recover the arguments). Every stop-and-resume message in this script
# uses this helper rather than hand-writing the re-run command.
print_rerun_command() {
  local step="$1"
  local args=("$SCRIPT_PATH" "$ROOT_EMAIL")
  [[ "$EXECUTE" == true ]] && args+=(--execute)
  if (( step > 1 )); then
    args+=(--from-step "$step")
    [[ -n "$NEW_ACCOUNT_ID" ]] && args+=(--account-id "$NEW_ACCOUNT_ID")
  fi
  [[ -n "$ALERT_EMAIL_OVERRIDE" ]] && args+=(--alert-email "$ALERT_EMAIL_OVERRIDE")
  [[ -n "$PRINCIPAL_ID_OVERRIDE" ]] && args+=(--principal-id "$PRINCIPAL_ID_OVERRIDE")
  show_command "${args[@]}"
}

# Sets NEW_ACCOUNT_ID from ACCOUNT_ID_OVERRIDE, if one was given. Called
# both right after argument parsing (so every printed dry-run command
# shows the real id) and from verify_account_id_override_or_exit (so
# direct/unit-tested calls that only set ACCOUNT_ID_OVERRIDE still work).
# Idempotent and side-effect-free otherwise.
resolve_new_account_id() {
  [[ -n "$ACCOUNT_ID_OVERRIDE" ]] && NEW_ACCOUNT_ID="$ACCOUNT_ID_OVERRIDE"
  return 0
}

# The one function that verifies the management account, used by every
# path that needs it (step 1 directly, and the pre-step-N-N check in
# main() when step 1 is skipped). Sets CALLER_ACCOUNT_ID / CALLER_ARN.
# Aborts if the call fails or the caller isn't signed in to $MGMT_ACCOUNT_ID.
verify_caller_identity_or_exit() {
  local out
  if ! out=$(aws sts get-caller-identity --profile "$MGMT_PROFILE" --query '[Account,Arn]' --output text); then
    echo "error: could not read the caller identity via --profile $MGMT_PROFILE (aws sts get-caller-identity failed); aborting before anything irreversible." >&2
    exit 1
  fi
  IFS=$'\t' read -r CALLER_ACCOUNT_ID CALLER_ARN <<< "$out"
  if [[ "$CALLER_ACCOUNT_ID" != "$MGMT_ACCOUNT_ID" ]]; then
    echo "error: --profile $MGMT_PROFILE is signed in to account $CALLER_ACCOUNT_ID, not the expected management account $MGMT_ACCOUNT_ID; aborting." >&2
    exit 1
  fi
}

# Requires verify_caller_identity_or_exit to have already run. The one
# function that verifies a --account-id override, used by every path that
# can enter with one (step 1's override branch, and the resume preflight
# in main() when step 1 is skipped): the account must exist, be ACTIVE, be
# named "Portolan Tiles", not be the management account itself, and have
# the root email given -- before it is used for anything (a mistyped id
# must never be moved into the OU or have policies attached).
verify_account_id_override_or_exit() {
  resolve_new_account_id
  if [[ "$NEW_ACCOUNT_ID" == "$MGMT_ACCOUNT_ID" ]]; then
    echo "error: --account-id $NEW_ACCOUNT_ID is the management account itself; refusing to treat it as the workload account." >&2
    exit 1
  fi
  local describe_out d_id d_name d_email d_status
  describe_out=$(aws organizations describe-account --profile "$MGMT_PROFILE" \
    --account-id "$NEW_ACCOUNT_ID" --query 'Account.[Id,Name,Email,Status]' --output text)
  IFS=$'\t' read -r d_id d_name d_email d_status <<< "$describe_out"
  if [[ "$d_id" != "$NEW_ACCOUNT_ID" ]] || [[ "$d_status" != "ACTIVE" ]] || [[ "$d_name" != "$NEW_ACCOUNT_NAME" ]]; then
    echo "error: --account-id $NEW_ACCOUNT_ID did not verify: describe-account returned id=\"$d_id\" name=\"$d_name\" email=\"$d_email\" status=\"$d_status\" (expected name=\"$NEW_ACCOUNT_NAME\", status=ACTIVE). Aborting rather than moving a possibly-mistyped account." >&2
    exit 1
  fi
  if [[ "$(to_lower "$d_email")" != "$(to_lower "$ROOT_EMAIL")" ]]; then
    echo "error: account $NEW_ACCOUNT_ID's root email is \"$d_email\", not the root email you gave ($ROOT_EMAIL); aborting so a wrong root email is never missed." >&2
    exit 1
  fi
  echo "  Verified --account-id $NEW_ACCOUNT_ID: \"$d_name\", $d_email, $d_status."
}

# Requires $NEW_ACCOUNT_ID to be set to a just-adopted/just-created account
# and verify_caller_identity_or_exit to have already run. Fetches a fresh
# describe-account, prints id/name/email/status, and aborts if the email
# doesn't match $ROOT_EMAIL case-insensitively -- regardless of how the
# account was adopted (found by lookup, waited-on request, or just
# created), the operator must see a wrong root email immediately.
adopt_and_verify_account_email_or_exit() {
  local describe_out d_id d_name d_email d_status
  describe_out=$(aws organizations describe-account --profile "$MGMT_PROFILE" \
    --account-id "$NEW_ACCOUNT_ID" --query 'Account.[Id,Name,Email,Status]' --output text)
  IFS=$'\t' read -r d_id d_name d_email d_status <<< "$describe_out"
  echo "  Account: $d_id  \"$d_name\"  $d_email  $d_status"
  if [[ "$(to_lower "$d_email")" != "$(to_lower "$ROOT_EMAIL")" ]]; then
    echo "error: account $d_id's root email is \"$d_email\", not the root email you gave ($ROOT_EMAIL); aborting so a wrong root email is never missed." >&2
    exit 1
  fi
}

# Steps 2 and 3 modify organization structure using $NEW_ACCOUNT_ID;
# refuse to act if it's still the unset placeholder or (defensively) the
# management account itself.
require_valid_target_account_or_exit() {
  if [[ -z "$NEW_ACCOUNT_ID" ]] || [[ "$NEW_ACCOUNT_ID" == "<NEW_ACCOUNT_ID>" ]] || [[ ! "$NEW_ACCOUNT_ID" =~ ^[0-9]{12}$ ]]; then
    echo "error: no valid target account id is set (got '$NEW_ACCOUNT_ID'); aborting rather than acting on a placeholder." >&2
    exit 1
  fi
  if [[ "$NEW_ACCOUNT_ID" == "$MGMT_ACCOUNT_ID" ]]; then
    echo "error: target account id is the management account ($MGMT_ACCOUNT_ID); refusing to move or modify it." >&2
    exit 1
  fi
}

step1_create_account() {
  show_step 1 "Find or create the \"$NEW_ACCOUNT_NAME\" member account"
  resolve_new_account_id

  show_command aws sts get-caller-identity --profile "$MGMT_PROFILE" --query '[Account,Arn]' --output text

  if [[ -n "$ACCOUNT_ID_OVERRIDE" ]]; then
    show_command aws organizations describe-account --profile "$MGMT_PROFILE" \
      --account-id "$NEW_ACCOUNT_ID" --query 'Account.[Id,Name,Email,Status]' --output text
  else
    show_command aws organizations list-accounts --profile "$MGMT_PROFILE" \
      --query 'Accounts[].[Id,Name,Email,Status]' --output text
    show_command aws organizations list-create-account-status --profile "$MGMT_PROFILE" \
      --query 'CreateAccountStatuses[].[Id,AccountName,State,AccountId,FailureReason,RequestedTimestamp]' --output text
    show_command aws organizations create-account --profile "$MGMT_PROFILE" \
      --email "$ROOT_EMAIL" --account-name "$NEW_ACCOUNT_NAME"
    show_command aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
      --create-account-request-id '<CREATE_ACCOUNT_REQUEST_ID>'
  fi

  [[ "$EXECUTE" == true ]] || return 0

  # Everything below is irreversible-adjacent (it decides whether a brand
  # new AWS account gets created), so first confirm we are even pointed at
  # the right management account before doing anything else.
  verify_caller_identity_or_exit

  if [[ -n "$ACCOUNT_ID_OVERRIDE" ]]; then
    verify_account_id_override_or_exit
    echo "  Using --account-id $NEW_ACCOUNT_ID; skipping lookup and create-account entirely."
    return
  fi

  local accounts_text
  accounts_text=$(aws organizations list-accounts --profile "$MGMT_PROFILE" \
    --query 'Accounts[].[Id,Name,Email,Status]' --output text)
  if [[ -z "$accounts_text" ]]; then
    echo "error: organizations list-accounts returned no output at all; the management account itself is always listed, so an empty result means the lookup failed, not that there are no accounts. Aborting rather than guessing." >&2
    exit 1
  fi

  local root_email_lower matches=()
  root_email_lower="$(to_lower "$ROOT_EMAIL")"
  local a_id a_name a_email a_status
  while IFS=$'\t' read -r a_id a_name a_email a_status; do
    [[ -n "$a_id" ]] || continue
    if [[ ! "$a_id" =~ ^[0-9]{12}$ ]] || [[ -z "$a_status" ]]; then
      echo "error: organizations list-accounts returned a row this script doesn't understand (expected a 12-digit Id, Name, Email and Status): '$a_id' / '$a_name' / '$a_email' / '$a_status'. Aborting rather than guessing." >&2
      exit 1
    fi
    if [[ "$a_name" == "$NEW_ACCOUNT_NAME" ]] || [[ "$(to_lower "$a_email")" == "$root_email_lower" ]]; then
      matches+=("$a_id|$a_name|$a_email|$a_status")
    fi
  done <<< "$accounts_text"

  if [[ "${#matches[@]}" -gt 1 ]]; then
    echo "error: found ${#matches[@]} accounts matching name \"$NEW_ACCOUNT_NAME\" or email $ROOT_EMAIL; aborting rather than guessing which one to use:" >&2
    local m m_id m_name m_email m_status
    for m in "${matches[@]}"; do
      IFS='|' read -r m_id m_name m_email m_status <<< "$m"
      echo "  - $m_id  \"$m_name\"  $m_email  $m_status" >&2
    done
    exit 1
  fi

  if [[ "${#matches[@]}" -eq 1 ]]; then
    local m_id m_name m_email m_status
    IFS='|' read -r m_id m_name m_email m_status <<< "${matches[0]}"
    if [[ "$m_status" != "ACTIVE" ]]; then
      echo "error: found account $m_id (\"$m_name\", $m_email) matching this name or email, but its status is $m_status, not ACTIVE; aborting rather than adopting it or creating a duplicate." >&2
      exit 1
    fi
    NEW_ACCOUNT_ID="$m_id"
    echo "  Found an existing ACTIVE account matching this name or email: $NEW_ACCOUNT_ID. Not creating a new one."
    adopt_and_verify_account_email_or_exit
    return
  fi

  # 0 matches by name/email: look at every create-account-status request
  # (ALL states -- no --states filter; auto-pagination preserved) for
  # "Portolan Tiles", so an in-progress or just-succeeded-but-not-yet-
  # visible request is never raced into a duplicate create-account.
  local requests_text
  requests_text=$(aws organizations list-create-account-status --profile "$MGMT_PROFILE" \
    --query 'CreateAccountStatuses[].[Id,AccountName,State,AccountId,FailureReason,RequestedTimestamp]' --output text)

  local in_progress_id="" in_progress_ts=""
  local unlisted_succeeded_id="" unlisted_succeeded_rid=""
  local last_failed_reason="" last_failed_ts=""
  if [[ -n "$requests_text" ]]; then
    local r_id r_name r_state r_acct r_reason r_ts
    while IFS=$'\t' read -r r_id r_name r_state r_acct r_reason r_ts; do
      [[ -n "$r_id" ]] || continue
      [[ "$r_name" == "$NEW_ACCOUNT_NAME" ]] || continue
      case "$r_state" in
        IN_PROGRESS)
          in_progress_id="$r_id"
          in_progress_ts="$r_ts"
          ;;
        SUCCEEDED)
          if ! account_id_in_list "$r_acct" "$accounts_text"; then
            unlisted_succeeded_id="$r_acct"
            unlisted_succeeded_rid="$r_id"
          fi
          ;;
        FAILED)
          if [[ -z "$last_failed_ts" ]] || [[ "$r_ts" > "$last_failed_ts" ]]; then
            last_failed_reason="$r_reason"
            last_failed_ts="$r_ts"
          fi
          ;;
      esac
    done <<< "$requests_text"
  fi

  if [[ -n "$unlisted_succeeded_id" ]]; then
    echo "error: account $unlisted_succeeded_id was created by request $unlisted_succeeded_rid but is not visible yet; wait a minute and re-run." >&2
    exit 1
  fi

  local create_id
  if [[ -n "$in_progress_id" ]]; then
    echo
    echo "  Found an in-progress create-account request: $in_progress_id (requested $in_progress_ts)."
    echo "  Organizations does not return the root email a create-account request"
    echo "  was made with (CreateAccountStatus has no Email field), so this script"
    echo "  cannot verify in advance that it matches $ROOT_EMAIL -- the account's"
    echo "  actual email is checked below once the request completes."
    if ! confirm_step "Wait on request $in_progress_id instead of starting another?"; then
      echo "Aborted: not waiting on the in-progress request, and not starting another." >&2
      exit 1
    fi
    create_id="$in_progress_id"
  else
    if [[ -n "$last_failed_reason" ]]; then
      echo "  (Most recent failed create-account request for \"$NEW_ACCOUNT_NAME\": $last_failed_reason)"
    fi
    echo
    echo "  This creates a brand new AWS account."
    echo "  - Management account: $CALLER_ACCOUNT_ID (profile $MGMT_PROFILE)"
    echo "  - New account name: $NEW_ACCOUNT_NAME"
    echo "  - Root email: $ROOT_EMAIL -- this can never be reused for another AWS account."
    echo "  - The account cannot be fully deleted for at least 90 days after creation."
    if ! confirm_step "Create the \"$NEW_ACCOUNT_NAME\" account with that root email in management account $CALLER_ACCOUNT_ID now?"; then
      echo "Aborted: no account created." >&2
      exit 1
    fi
    create_id=$(aws organizations create-account --profile "$MGMT_PROFILE" \
      --email "$ROOT_EMAIL" --account-name "$NEW_ACCOUNT_NAME" \
      --query 'CreateAccountStatus.Id' --output text)
    echo "  create-account request: $create_id"
  fi

  echo "  Waiting for account creation to finish..."
  local poll_interval="${BOOTSTRAP_CREATE_POLL_INTERVAL:-10}"
  local poll_max="${BOOTSTRAP_CREATE_POLL_MAX_ATTEMPTS:-180}"
  local attempts=0 status account_id failure_reason meaning
  while true; do
    status=$(aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
      --create-account-request-id "$create_id" \
      --query 'CreateAccountStatus.State' --output text)
    case "$status" in
      SUCCEEDED)
        account_id=$(aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
          --create-account-request-id "$create_id" \
          --query 'CreateAccountStatus.AccountId' --output text)
        break
        ;;
      FAILED)
        failure_reason=$(aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
          --create-account-request-id "$create_id" \
          --query 'CreateAccountStatus.FailureReason' --output text)
        meaning=""
        case "$failure_reason" in
          EMAIL_ALREADY_EXISTS) meaning=" -- another AWS account already uses this email" ;;
          ACCOUNT_LIMIT_EXCEEDED) meaning=" -- this organization has reached its account limit" ;;
          INVALID_EMAIL) meaning=" -- AWS rejected the email address as invalid" ;;
          CONCURRENT_ACCOUNT_MODIFICATION) meaning=" -- another operation modified the organization at the same time; safe to retry" ;;
          INTERNAL_FAILURE) meaning=" -- an AWS-side internal error; safe to retry" ;;
        esac
        echo "error: account creation failed: $failure_reason$meaning" >&2
        exit 1
        ;;
      *)
        attempts=$((attempts + 1))
        if (( attempts >= poll_max )); then
          echo "error: timed out waiting for create-account request $create_id to finish (still $status after $attempts checks)." >&2
          echo "Re-run with:" >&2
          print_rerun_command 1 >&2
          exit 1
        fi
        sleep "$poll_interval"
        ;;
    esac
  done
  NEW_ACCOUNT_ID="$account_id"
  echo "  Created account: $NEW_ACCOUNT_ID"
  adopt_and_verify_account_email_or_exit
}

step2_ou_and_move() {
  show_step 2 "Create the \"$OU_NAME\" OU (if needed) and move $NEW_ACCOUNT_NAME into it (if needed)"
  show_command aws organizations list-roots --profile "$MGMT_PROFILE"
  show_command aws organizations create-organizational-unit --profile "$MGMT_PROFILE" \
    --parent-id '<ROOT_ID>' --name "$OU_NAME"
  show_command aws organizations move-account --profile "$MGMT_PROFILE" \
    --account-id "$NEW_ACCOUNT_ID" --source-parent-id '<CURRENT_PARENT_ID>' --destination-parent-id '<OU_ID>'

  [[ "$EXECUTE" == true ]] || return 0

  require_valid_target_account_or_exit

  local root_id ou_id current_parent_id need_create_ou=false need_move=false

  root_id=$(aws organizations list-roots --profile "$MGMT_PROFILE" --query 'Roots[0].Id' --output text)

  ou_id=$(aws organizations list-organizational-units-for-parent --profile "$MGMT_PROFILE" \
    --parent-id "$root_id" --query "OrganizationalUnits[?Name=='${OU_NAME}'].Id | [0]" --output text)
  if [[ "$ou_id" == "None" ]] || [[ -z "$ou_id" ]]; then
    need_create_ou=true
    ou_id=""
  else
    echo "  Found existing OU \"$OU_NAME\": $ou_id"
  fi

  current_parent_id=$(aws organizations list-parents --profile "$MGMT_PROFILE" \
    --child-id "$NEW_ACCOUNT_ID" --query 'Parents[0].Id' --output text)

  if [[ "$need_create_ou" == true ]] || [[ "$current_parent_id" != "$ou_id" ]]; then
    need_move=true
  else
    echo "  Account $NEW_ACCOUNT_ID is already in OU $ou_id; nothing to move."
  fi

  if [[ "$need_create_ou" == false ]] && [[ "$need_move" == false ]]; then
    return
  fi

  echo
  echo "  About to:"
  [[ "$need_create_ou" == true ]] && echo "  - create OU \"$OU_NAME\" under root $root_id"
  if [[ "$need_move" == true ]]; then
    if [[ "$need_create_ou" == true ]]; then
      echo "  - move account $NEW_ACCOUNT_ID out of $current_parent_id into the new \"$OU_NAME\" OU (to be created)"
    else
      echo "  - move account $NEW_ACCOUNT_ID out of $current_parent_id into OU \"$OU_NAME\" ($ou_id)"
    fi
  fi
  if ! confirm_step "Apply the OU change(s) above?"; then
    echo "Aborted: no OU change made." >&2
    exit 1
  fi

  if [[ "$need_create_ou" == true ]]; then
    ou_id=$(aws organizations create-organizational-unit --profile "$MGMT_PROFILE" \
      --parent-id "$root_id" --name "$OU_NAME" --query 'OrganizationalUnit.Id' --output text)
    echo "  Created OU: $ou_id"
  fi
  if [[ "$need_move" == true ]]; then
    aws organizations move-account --profile "$MGMT_PROFILE" \
      --account-id "$NEW_ACCOUNT_ID" \
      --source-parent-id "$current_parent_id" \
      --destination-parent-id "$ou_id"
    echo "  Moved $NEW_ACCOUNT_ID into OU $ou_id"
  fi
}

step3_permission_set() {
  show_step 3 "Create an Identity Center permission set (if needed) and assign it to the account"
  show_command aws sso-admin list-instances --profile "$MGMT_PROFILE" \
    --query 'Instances[].[InstanceArn,IdentityStoreId]' --output text
  show_command aws sso-admin create-permission-set --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --name "$PERMISSION_SET_NAME" --session-duration PT4H
  show_command aws sso-admin attach-managed-policy-to-permission-set --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --permission-set-arn '<PERMISSION_SET_ARN>' \
    --managed-policy-arn arn:aws:iam::aws:policy/AdministratorAccess
  show_command aws sso-admin provision-permission-set --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --permission-set-arn '<PERMISSION_SET_ARN>' \
    --target-type ALL_PROVISIONED_ACCOUNTS
  show_command aws sso-admin describe-permission-set-provisioning-status --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --provision-permission-set-request-id '<PROVISION_REQUEST_ID>'
  if [[ -n "$PRINCIPAL_ID_OVERRIDE" ]]; then
    show_command aws identitystore describe-user --profile "$MGMT_PROFILE" \
      --identity-store-id '<IDENTITY_STORE_ID>' --user-id "$PRINCIPAL_ID_OVERRIDE" \
      --query '[UserName,DisplayName]' --output text
  else
    show_command aws identitystore list-users --profile "$MGMT_PROFILE" \
      --identity-store-id '<IDENTITY_STORE_ID>' --filters AttributePath=UserName,AttributeValue='<your-sso-username>'
  fi
  show_command aws sso-admin list-account-assignments --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --account-id "$NEW_ACCOUNT_ID" --permission-set-arn '<PERMISSION_SET_ARN>'
  show_command aws sso-admin create-account-assignment --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --target-id "$NEW_ACCOUNT_ID" --target-type AWS_ACCOUNT \
    --permission-set-arn '<PERMISSION_SET_ARN>' --principal-type USER \
    --principal-id '<YOUR_IDENTITY_CENTER_USER_ID>'

  [[ "$EXECUTE" == true ]] || return 0

  require_valid_target_account_or_exit

  # Resolve the single IAM Identity Center instance. No instance, more
  # than one instance, or a None/empty ARN or identity store id on the
  # one found are all treated as fatal -- never guess by picking [0].
  local instances_text
  instances_text=$(aws sso-admin list-instances --profile "$MGMT_PROFILE" \
    --query 'Instances[].[InstanceArn,IdentityStoreId]' --output text)
  local inst_rows=() i_arn i_store
  if [[ -n "$instances_text" ]]; then
    while IFS=$'\t' read -r i_arn i_store; do
      [[ -n "$i_arn" ]] || continue
      inst_rows+=("$i_arn|$i_store")
    done <<< "$instances_text"
  fi
  if [[ "${#inst_rows[@]}" -eq 0 ]]; then
    echo "error: no IAM Identity Center instance found in us-west-2 for profile $MGMT_PROFILE; aborting." >&2
    exit 1
  fi
  if [[ "${#inst_rows[@]}" -gt 1 ]]; then
    echo "error: found ${#inst_rows[@]} IAM Identity Center instances for profile $MGMT_PROFILE; aborting rather than guessing which to use:" >&2
    local inst_row
    for inst_row in "${inst_rows[@]}"; do
      IFS='|' read -r i_arn i_store <<< "$inst_row"
      echo "  - $i_arn  ($i_store)" >&2
    done
    exit 1
  fi
  local instance_arn identity_store_id
  IFS='|' read -r instance_arn identity_store_id <<< "${inst_rows[0]}"
  if [[ -z "$instance_arn" ]] || [[ "$instance_arn" == "None" ]] || [[ -z "$identity_store_id" ]] || [[ "$identity_store_id" == "None" ]]; then
    echo "error: no IAM Identity Center instance found in us-west-2 for profile $MGMT_PROFILE; aborting." >&2
    exit 1
  fi

  local ps_arn="" need_create_ps=false need_attach=false need_provision=false
  local arns_text arn name
  arns_text=$(aws sso-admin list-permission-sets --profile "$MGMT_PROFILE" \
    --instance-arn "$instance_arn" --query 'PermissionSets' --output text)
  if [[ -n "$arns_text" ]] && [[ "$arns_text" != "None" ]]; then
    for arn in $arns_text; do
      name=$(aws sso-admin describe-permission-set --profile "$MGMT_PROFILE" \
        --instance-arn "$instance_arn" --permission-set-arn "$arn" \
        --query 'PermissionSet.Name' --output text)
      if [[ "$name" == "$PERMISSION_SET_NAME" ]]; then
        ps_arn="$arn"
        break
      fi
    done
  fi

  if [[ -z "$ps_arn" ]]; then
    need_create_ps=true
  else
    echo "  Found existing permission set \"$PERMISSION_SET_NAME\": $ps_arn"
    local attached
    attached=$(aws sso-admin list-managed-policies-in-permission-set --profile "$MGMT_PROFILE" \
      --instance-arn "$instance_arn" --permission-set-arn "$ps_arn" \
      --query "AttachedManagedPolicies[?Arn=='arn:aws:iam::aws:policy/AdministratorAccess'] | [0]" --output text)
    if [[ "$attached" == "None" ]] || [[ -z "$attached" ]]; then
      # Attaching to a permission set that already existed before this
      # run means accounts it's already provisioned to (if any) have the
      # stale policy set until re-provisioned.
      need_attach=true
      need_provision=true
    fi
  fi

  if [[ "$need_create_ps" == true ]] || [[ "$need_attach" == true ]]; then
    echo
    echo "  About to:"
    [[ "$need_create_ps" == true ]] && echo "  - create permission set \"$PERMISSION_SET_NAME\""
    echo "  - attach AdministratorAccess to it"
    [[ "$need_provision" == true ]] && echo "  - provision the permission set to its already-assigned accounts"
    if ! confirm_step "Apply the permission set change(s) above?"; then
      echo "Aborted: no permission set change made." >&2
      exit 1
    fi
    if [[ "$need_create_ps" == true ]]; then
      ps_arn=$(aws sso-admin create-permission-set --profile "$MGMT_PROFILE" \
        --instance-arn "$instance_arn" --name "$PERMISSION_SET_NAME" --session-duration PT4H \
        --query 'PermissionSet.PermissionSetArn' --output text)
      echo "  Created permission set: $ps_arn"
    fi
    aws sso-admin attach-managed-policy-to-permission-set --profile "$MGMT_PROFILE" \
      --instance-arn "$instance_arn" --permission-set-arn "$ps_arn" \
      --managed-policy-arn arn:aws:iam::aws:policy/AdministratorAccess
    echo "  Attached AdministratorAccess to $ps_arn"

    if [[ "$need_provision" == true ]]; then
      local provision_request_id=""
      if ! provision_request_id=$(aws sso-admin provision-permission-set --profile "$MGMT_PROFILE" \
          --instance-arn "$instance_arn" --permission-set-arn "$ps_arn" \
          --target-type ALL_PROVISIONED_ACCOUNTS \
          --query 'PermissionSetProvisioningStatus.RequestId' --output text 2>/dev/null); then
        echo "warning: provisioning the permission set failed to start (it may have no provisioned accounts yet); continuing -- if a new account assignment is created below, that provisions it too, but if this account is already assigned, provision it manually: aws sso-admin provision-permission-set --profile $MGMT_PROFILE --instance-arn $instance_arn --permission-set-arn $ps_arn --target-type ALL_PROVISIONED_ACCOUNTS" >&2
      else
        local pv_interval="${BOOTSTRAP_PROVISION_POLL_INTERVAL:-5}"
        local pv_max="${BOOTSTRAP_PROVISION_POLL_MAX_ATTEMPTS:-60}"
        local pv_attempts=0 pv_status pv_reason
        while true; do
          pv_status=$(aws sso-admin describe-permission-set-provisioning-status --profile "$MGMT_PROFILE" \
            --instance-arn "$instance_arn" --provision-permission-set-request-id "$provision_request_id" \
            --query 'PermissionSetProvisioningStatus.Status' --output text)
          case "$pv_status" in
            SUCCEEDED)
              echo "  Permission set provisioned."
              break
              ;;
            FAILED)
              pv_reason=$(aws sso-admin describe-permission-set-provisioning-status --profile "$MGMT_PROFILE" \
                --instance-arn "$instance_arn" --provision-permission-set-request-id "$provision_request_id" \
                --query 'PermissionSetProvisioningStatus.FailureReason' --output text)
              echo "error: provisioning the permission set failed: $pv_reason" >&2
              exit 1
              ;;
            *)
              pv_attempts=$((pv_attempts + 1))
              if (( pv_attempts >= pv_max )); then
                echo "error: timed out waiting for permission set provisioning request $provision_request_id to finish (still $pv_status)." >&2
                echo "Re-run with:" >&2
                print_rerun_command 3 >&2
                exit 1
              fi
              sleep "$pv_interval"
              ;;
          esac
        done
      fi
    fi
  else
    echo "  Permission set \"$PERMISSION_SET_NAME\" already exists with AdministratorAccess attached; nothing to change."
  fi

  # --- Identity Center account assignment --------------------------------
  # Resolve the operator's Identity Center user from their SSO session ARN
  # (arn:...:assumed-role/AWSReservedSSO_<PermissionSet>_<hash>/<session
  # name>, where the session name is the user's UserName), unless
  # --principal-id was given (in which case it's looked up with
  # describe-user instead, so it can still be shown to the operator; a
  # failed lookup aborts -- an override that can't be shown is not
  # granted). If resolution isn't possible, or the resolved id doesn't
  # even look like an Identity Center user id, this prints the manual
  # commands and exits 0 rather than guessing.
  local principal_id="" principal_username="" principal_display=""
  local resolution_failed_reason=""

  if [[ -n "$PRINCIPAL_ID_OVERRIDE" ]]; then
    principal_id="$PRINCIPAL_ID_OVERRIDE"
    local describe_user_out=""
    if ! describe_user_out=$(aws identitystore describe-user --profile "$MGMT_PROFILE" \
        --identity-store-id "$identity_store_id" --user-id "$principal_id" \
        --query '[UserName,DisplayName]' --output text 2>/dev/null); then
      echo "error: no Identity Center user with id $principal_id (describe-user failed); aborting -- an override that cannot be shown to the operator is not granted." >&2
      exit 1
    fi
    IFS=$'\t' read -r principal_username principal_display <<< "$describe_user_out"
  elif [[ "$CALLER_ARN" =~ ^arn:aws:sts::[0-9]+:assumed-role/AWSReservedSSO_[^/]+/(.+)$ ]]; then
    local session_user_name="${BASH_REMATCH[1]}"
    local users_text=""
    users_text=$(aws identitystore list-users --profile "$MGMT_PROFILE" \
      --identity-store-id "$identity_store_id" \
      --filters AttributePath=UserName,AttributeValue="$session_user_name" \
      --query 'Users[].[UserId,UserName,DisplayName]' --output text 2>/dev/null) || users_text=""
    local u_rows=() u_id u_name u_disp
    if [[ -n "$users_text" ]]; then
      while IFS=$'\t' read -r u_id u_name u_disp; do
        [[ -n "$u_id" ]] || continue
        u_rows+=("$u_id|$u_name|$u_disp")
      done <<< "$users_text"
    fi
    if [[ "${#u_rows[@]}" -eq 0 ]]; then
      resolution_failed_reason="no Identity Center user found with UserName \"$session_user_name\""
    elif [[ "${#u_rows[@]}" -gt 1 ]]; then
      resolution_failed_reason="more than one Identity Center user matched UserName \"$session_user_name\""
    else
      IFS='|' read -r principal_id principal_username principal_display <<< "${u_rows[0]}"
    fi
  else
    resolution_failed_reason="the current session is not an Identity Center (AWSReservedSSO) role session, so the signed-in user could not be determined automatically"
  fi

  if [[ -n "$principal_id" ]] && ! is_valid_principal_id "$principal_id"; then
    resolution_failed_reason="the resolved principal id \"$principal_id\" does not look like an Identity Center user id"
    principal_id=""
  fi

  if [[ -z "$principal_id" ]]; then
    echo
    echo "  Could not automatically resolve your Identity Center user ($resolution_failed_reason)."
    echo "  This script does not create the account assignment automatically in this"
    echo "  case (aws sso-admin list-account-assignments will tell you if one already"
    echo "  exists). Look up your user id and run the assignment by hand, e.g.:"
    echo "    aws identitystore list-users --identity-store-id $identity_store_id --profile $MGMT_PROFILE \\"
    echo "      --filters AttributePath=UserName,AttributeValue=<your-sso-username>"
    echo "    aws sso-admin create-account-assignment --profile $MGMT_PROFILE \\"
    echo "      --instance-arn $instance_arn --target-id $NEW_ACCOUNT_ID --target-type AWS_ACCOUNT \\"
    echo "      --permission-set-arn $ps_arn --principal-type USER --principal-id <your-user-id>"
    echo "  (or re-run with --principal-id <your-user-id> to skip this lookup)."
    echo
    echo "  Then add the \"$WORKLOAD_PROFILE\" profile to ~/.aws/config, run"
    echo "  'aws sso login --profile $WORKLOAD_PROFILE', and re-run with:"
    print_rerun_command 4
    exit 0
  fi

  if [[ -z "$principal_display" ]] || [[ "$principal_display" == "None" ]]; then
    echo "  Identity Center user: $principal_username, id $principal_id"
  else
    echo "  Identity Center user: $principal_username ($principal_display), id $principal_id"
  fi

  local already_assigned
  already_assigned=$(aws sso-admin list-account-assignments --profile "$MGMT_PROFILE" \
    --instance-arn "$instance_arn" --account-id "$NEW_ACCOUNT_ID" --permission-set-arn "$ps_arn" \
    --query "AccountAssignments[?PrincipalId=='${principal_id}'] | [0]" --output text)
  if [[ "$already_assigned" != "None" ]] && [[ -n "$already_assigned" ]]; then
    echo "  $principal_username is already assigned AdministratorAccess on $NEW_ACCOUNT_ID; nothing to change."
  else
    if ! confirm_step "Grant AdministratorAccess on account $NEW_ACCOUNT_ID ($NEW_ACCOUNT_NAME) to this user via permission set $PERMISSION_SET_NAME?"; then
      echo "Aborted: no account assignment made." >&2
      exit 1
    fi
    local assignment_request_id
    assignment_request_id=$(aws sso-admin create-account-assignment --profile "$MGMT_PROFILE" \
      --instance-arn "$instance_arn" --target-id "$NEW_ACCOUNT_ID" --target-type AWS_ACCOUNT \
      --permission-set-arn "$ps_arn" --principal-type USER --principal-id "$principal_id" \
      --query 'AccountAssignmentCreationStatus.RequestId' --output text)

    local a_interval="${BOOTSTRAP_ASSIGNMENT_POLL_INTERVAL:-5}"
    local a_max="${BOOTSTRAP_ASSIGNMENT_POLL_MAX_ATTEMPTS:-60}"
    local a_attempts=0 a_status a_reason
    while true; do
      a_status=$(aws sso-admin describe-account-assignment-creation-status --profile "$MGMT_PROFILE" \
        --instance-arn "$instance_arn" --account-assignment-creation-request-id "$assignment_request_id" \
        --query 'AccountAssignmentCreationStatus.Status' --output text)
      case "$a_status" in
        SUCCEEDED)
          echo "  Assignment created."
          break
          ;;
        FAILED)
          a_reason=$(aws sso-admin describe-account-assignment-creation-status --profile "$MGMT_PROFILE" \
            --instance-arn "$instance_arn" --account-assignment-creation-request-id "$assignment_request_id" \
            --query 'AccountAssignmentCreationStatus.FailureReason' --output text)
          echo "error: account assignment failed: $a_reason" >&2
          exit 1
          ;;
        *)
          a_attempts=$((a_attempts + 1))
          if (( a_attempts >= a_max )); then
            echo "error: timed out waiting for account assignment request $assignment_request_id to finish (still $a_status)." >&2
            exit 1
          fi
          sleep "$a_interval"
          ;;
      esac
    done
  fi

  echo "  Then add the \"$WORKLOAD_PROFILE\" profile to ~/.aws/config and run"
  echo "  'aws sso login --profile $WORKLOAD_PROFILE' before step 4 -- see"
  echo "  docs/runbook/phase-0-account.md."
}

# Called before any step that uses the $WORKLOAD_PROFILE CLI profile
# (steps 4 and 5): that profile targets the new member account via SSO and
# this script never creates or edits it (~/.aws/config is never touched
# here). `aws configure list-profiles` / `aws configure get` only read
# local config files -- no network call, no credentials needed -- so it's
# safe to run even before step 3's Identity Center assignment exists.
# $1 is the step number to use in the printed re-run command.
require_workload_profile_or_exit() {
  local step="$1"
  show_command aws configure list-profiles
  show_command aws configure get sso_session --profile "$MGMT_PROFILE"

  [[ "$EXECUTE" == true ]] || return 0

  local profiles
  profiles=$(aws configure list-profiles)
  if grep -qxF "$WORKLOAD_PROFILE" <<< "$profiles"; then
    return
  fi

  local sso_session_name=""
  sso_session_name=$(aws configure get sso_session --profile "$MGMT_PROFILE" 2>/dev/null) || sso_session_name=""

  echo
  echo "  The \"$WORKLOAD_PROFILE\" AWS CLI profile does not exist yet. This script"
  echo "  never edits ~/.aws/config itself -- add this block by hand:"
  echo

  local sso_start_url_display
  if [[ -n "$SSO_START_URL" ]]; then
    sso_start_url_display="sso_start_url = $SSO_START_URL"
  else
    sso_start_url_display="sso_start_url = <SSO_START_URL>
# take this value from your organisation's IAM Identity Center settings"
  fi

  if [[ -n "$sso_session_name" ]]; then
    echo "  (your existing [sso-session $sso_session_name] is reused)"
    echo
    cat <<EOF
[profile $WORKLOAD_PROFILE]
sso_session = $sso_session_name
sso_account_id = $NEW_ACCOUNT_ID
sso_role_name = $PERMISSION_SET_NAME
region = us-west-2
EOF
  else
    cat <<EOF
[sso-session $WORKLOAD_PROFILE]
$sso_start_url_display
sso_region = us-west-2
sso_registration_scopes = sso:account:access

[profile $WORKLOAD_PROFILE]
sso_session = $WORKLOAD_PROFILE
sso_account_id = $NEW_ACCOUNT_ID
sso_role_name = $PERMISSION_SET_NAME
region = us-west-2
EOF
  fi

  echo
  echo "  Then run:"
  echo "    aws sso login --profile $WORKLOAD_PROFILE"
  echo
  echo "  and re-run this script with:"
  print_rerun_command "$step"
  exit 0
}

step4_lambda_quota() {
  show_step 4 "Check and raise the Lambda concurrent-executions quota"
  require_workload_profile_or_exit 4
  show_command aws service-quotas get-service-quota --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE"
  show_command aws lambda get-account-settings --profile "$WORKLOAD_PROFILE" --region us-west-2
  show_command aws service-quotas list-requested-service-quota-change-history-by-quota --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE"
  show_command aws service-quotas request-service-quota-increase --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" --desired-value "$TARGET_LAMBDA_CONCURRENCY"

  [[ "$EXECUTE" == true ]] || return 0

  # Nothing below may abort the whole run: a brand-new account can have no
  # applied service-quotas value yet (NoSuchResourceException), so this
  # falls back to the account-wide Lambda setting, and if neither call
  # succeeds with a plain numeric value, it warns and returns normally so
  # step 5 still runs. The only way this step stops the run is the
  # operator answering "no" below, which itself just skips the request.
  local manual_increase_cmd="aws service-quotas request-service-quota-increase --profile $WORKLOAD_PROFILE --region us-west-2 --service-code lambda --quota-code $LAMBDA_QUOTA_CODE --desired-value $TARGET_LAMBDA_CONCURRENCY"
  local current="" got_value=false used_fallback=false
  if current=$(aws service-quotas get-service-quota --profile "$WORKLOAD_PROFILE" --region us-west-2 \
      --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" --query 'Quota.Value' --output text 2>/dev/null); then
    got_value=true
  fi
  if [[ "$got_value" != true ]]; then
    if current=$(aws lambda get-account-settings --profile "$WORKLOAD_PROFILE" --region us-west-2 \
        --query 'AccountLimit.ConcurrentExecutions' --output text 2>/dev/null); then
      got_value=true
      used_fallback=true
    fi
  fi

  if [[ "$got_value" != true ]] || [[ ! "$current" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "warning: could not read the Lambda concurrent-executions quota (checked service-quotas get-service-quota and lambda get-account-settings); request the increase manually if needed:" >&2
    echo "  $manual_increase_cmd" >&2
    return
  fi

  echo "  Current Lambda concurrent-executions quota: $current"
  if [[ "$used_fallback" == true ]]; then
    echo "  (read from Lambda account settings; Service Quotas is not answering in this account yet -- a later increase request through it may also fail.)"
  fi
  if ! awk -v c="$current" -v t="$TARGET_LAMBDA_CONCURRENCY" 'BEGIN { exit !(c < t) }'; then
    echo "  Already at or above $TARGET_LAMBDA_CONCURRENCY; no request needed."
    return
  fi

  # A failure here (e.g. the same brand-new-account lag that can affect
  # the quota read above) must not abort the run either: treat it as
  # "could not tell" and fall through to offering the request, whose own
  # failure is already a warning -- AWS rejects a harmless duplicate.
  local open_request=""
  if ! open_request=$(aws service-quotas list-requested-service-quota-change-history-by-quota --profile "$WORKLOAD_PROFILE" --region us-west-2 \
      --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" \
      --query "Requests[?Status=='PENDING' || Status=='CASE_OPENED'] | [0].Id" --output text 2>/dev/null); then
    echo "warning: could not check for an open quota request; a duplicate request, if one exists, will be rejected by AWS and is harmless." >&2
    open_request=""
  fi
  if [[ "$open_request" != "None" ]] && [[ -n "$open_request" ]]; then
    echo "  An increase request is already open ($open_request); not requesting another."
    return
  fi

  echo
  echo "  About to request a quota increase to $TARGET_LAMBDA_CONCURRENCY."
  if ! confirm_step "Request this quota increase?"; then
    echo "Skipping: no quota increase requested." >&2
    return
  fi
  if aws service-quotas request-service-quota-increase --profile "$WORKLOAD_PROFILE" --region us-west-2 \
      --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" --desired-value "$TARGET_LAMBDA_CONCURRENCY"; then
    echo "  Requested an increase to $TARGET_LAMBDA_CONCURRENCY (AWS typically approves this within a few hours)."
  else
    echo "warning: the quota increase request failed; this does not block step 5. Re-run step 4 later with:" >&2
    print_rerun_command 4 >&2
  fi
}

step5_cdk_bootstrap() {
  show_step 5 "cdk bootstrap both workload regions in the new account"
  require_workload_profile_or_exit 5

  show_command pnpm --dir "$INFRA_DIR" install --frozen-lockfile
  local region
  for region in "${REGIONS[@]}"; do
    show_command "$CDK_SH" --profile "$WORKLOAD_PROFILE" bootstrap "aws://${NEW_ACCOUNT_ID}/${region}" \
      -c "account=${NEW_ACCOUNT_ID}" -c "alertEmail=${ALERT_EMAIL}"
  done

  [[ "$EXECUTE" == true ]] || return 0

  if [[ ! -x "$INFRA_DIR/node_modules/.bin/cdk" ]]; then
    echo
    echo "  infra/ dependencies are not installed ($INFRA_DIR/node_modules/.bin/cdk not found). Run:"
    echo "    pnpm --dir $INFRA_DIR install --frozen-lockfile"
    echo
    echo "  and re-run this script with:"
    print_rerun_command 5
    exit 0
  fi

  echo
  if ! confirm_step "Run cdk bootstrap for both regions above?"; then
    echo "Aborted: cdk bootstrap not run." >&2
    exit 1
  fi
  for region in "${REGIONS[@]}"; do
    if ! "$CDK_SH" --profile "$WORKLOAD_PROFILE" bootstrap "aws://${NEW_ACCOUNT_ID}/${region}" \
        -c "account=${NEW_ACCOUNT_ID}" -c "alertEmail=${ALERT_EMAIL}"; then
      echo "error: cdk bootstrap failed for region $region. Re-running --from-step 5 is safe (a region already bootstrapped is a no-op)." >&2
      exit 1
    fi
  done
}

# Called from main() when --execute and --from-step skips step 1 (which
# would otherwise have performed these checks itself): verifies the
# management account and the --account-id override (required by then --
# enforced at parse time). Exposed as its own function, not inlined in
# main(), so it can be exercised directly in tests without going through
# the tty gate that main() starts with.
preflight_resume_checks() {
  verify_caller_identity_or_exit
  verify_account_id_override_or_exit
}

main() {
  require_tty_if_executing

  if [[ "$EXECUTE" == true ]] && (( FROM_STEP > 1 )); then
    preflight_resume_checks
  fi

  (( FROM_STEP <= 1 )) && step1_create_account
  (( FROM_STEP <= 2 )) && step2_ou_and_move
  (( FROM_STEP <= 3 )) && step3_permission_set
  (( FROM_STEP <= 4 )) && step4_lambda_quota
  (( FROM_STEP <= 5 )) && step5_cdk_bootstrap

  echo
  echo "Phase 0 script steps done."
  echo "Next: the organization guard policies, DNS delegation at the"
  echo "registrar, and the checks that prove phase 0 is done -- see"
  echo "docs/runbook/phase-0-account.md -- then deploy the stacks per"
  echo "infra/README.md."
}

# Running directly executes main(); sourcing (scripts/tests/test-bootstrap-account.sh)
# only defines the functions and variables above, so tests can set state and
# call individual step functions without going through argument parsing,
# the tty gate, or any of the other steps.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  if [[ $# -lt 1 ]]; then
    usage >&2
    exit 1
  fi
  if [[ "$1" == "-h" ]] || [[ "$1" == "--help" ]]; then
    usage
    exit 0
  fi

  require_mgmt_account_id_or_exit

  ROOT_EMAIL="$1"
  shift

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --execute)
        EXECUTE=true
        ;;
      --account-id)
        shift
        if [[ $# -eq 0 ]] || [[ "$1" == -* ]]; then
          echo "error: --account-id requires a value" >&2
          exit 1
        fi
        ACCOUNT_ID_OVERRIDE="$1"
        if [[ ! "$ACCOUNT_ID_OVERRIDE" =~ ^[0-9]{12}$ ]]; then
          echo "error: --account-id must be exactly 12 digits, got: '$ACCOUNT_ID_OVERRIDE'" >&2
          exit 1
        fi
        ;;
      --from-step)
        shift
        if [[ $# -eq 0 ]] || [[ "$1" == -* ]]; then
          echo "error: --from-step requires a value" >&2
          exit 1
        fi
        FROM_STEP="$1"
        if [[ ! "$FROM_STEP" =~ ^[1-5]$ ]]; then
          echo "error: --from-step must be an integer from 1 to 5, got: '$FROM_STEP'" >&2
          exit 1
        fi
        ;;
      --alert-email)
        shift
        if [[ $# -eq 0 ]] || [[ "$1" == -* ]]; then
          echo "error: --alert-email requires a value" >&2
          exit 1
        fi
        ALERT_EMAIL_OVERRIDE="$1"
        if ! is_valid_email "$ALERT_EMAIL_OVERRIDE"; then
          echo "error: '$ALERT_EMAIL_OVERRIDE' does not look like a valid email address" >&2
          exit 1
        fi
        ;;
      --principal-id)
        shift
        if [[ $# -eq 0 ]] || [[ "$1" == -* ]]; then
          echo "error: --principal-id requires a value" >&2
          exit 1
        fi
        PRINCIPAL_ID_OVERRIDE="$1"
        if ! is_valid_principal_id "$PRINCIPAL_ID_OVERRIDE"; then
          echo "error: '$PRINCIPAL_ID_OVERRIDE' does not look like an Identity Center user id" >&2
          exit 1
        fi
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "error: unknown argument: $1" >&2
        usage >&2
        exit 1
        ;;
    esac
    shift
  done

  if ! is_valid_email "$ROOT_EMAIL"; then
    echo "error: '$ROOT_EMAIL' does not look like a valid email address" >&2
    exit 1
  fi

  ALERT_EMAIL="${ALERT_EMAIL_OVERRIDE:-$ROOT_EMAIL}"

  if (( FROM_STEP > 1 )) && [[ -z "$ACCOUNT_ID_OVERRIDE" ]]; then
    echo "error: --from-step $FROM_STEP requires --account-id in both dry-run and --execute mode (step 1, which would normally find or create the account id, is being skipped)" >&2
    exit 1
  fi

  # So every printed dry-run command shows the real id, not the placeholder.
  resolve_new_account_id

  if [[ "$EXECUTE" == true ]]; then
    echo "*** --execute given: the commands below WILL run against account $MGMT_ACCOUNT_ID (profile $MGMT_PROFILE). ***"
  else
    echo "*** Dry run: printing commands only. Nothing will be created or changed. Pass --execute to run them. ***"
  fi
  echo

  main
fi
