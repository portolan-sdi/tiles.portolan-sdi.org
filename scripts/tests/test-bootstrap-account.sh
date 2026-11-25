#!/usr/bin/env bash
#
# Tests for scripts/bootstrap-account.sh. Real AWS is unreachable from
# here: a fake `aws` and a fake `pnpm` that only ever answer from canned,
# in-memory data are put first on PATH, AWS_PROFILE is unset, and
# AWS_CONFIG_FILE / AWS_SHARED_CREDENTIALS_FILE point at empty temp files
# -- so even a bug that slipped past the fakes would find no real
# credentials or config to use. No network access, no `aws`/`pnpm`/`cdk`
# command ever reaches a real endpoint.
#
# Each `(... source "$SCRIPT" ...)` subshell below sets variables (e.g.
# ROOT_EMAIL, EXECUTE) that bootstrap-account.sh consumes once sourced,
# which shellcheck cannot follow -- the `shellcheck disable=SC2030,SC2031,
# SC2034` comment immediately before each such subshell scopes that
# suppression to just that block, not the whole file.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/bootstrap-account.sh"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"

# --- fake aws -----------------------------------------------------------
# Records every invocation (one line per call) to $FAKE_AWS_LOG, then
# answers the fixed set of subcommands bootstrap-account.sh issues, driven
# by env vars the test sets beforehand. Anything else is a hard failure
# (so an unexpected real call is caught, not silently ignored).
cat > "$FAKE_BIN/aws" <<'FAKE_AWS_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${FAKE_AWS_LOG:?FAKE_AWS_LOG must be set by the test}"
printf '%s\n' "$*" >> "$FAKE_AWS_LOG"

joined=" $* "

# --- sts get-caller-identity --------------------------------------------
# Controls: FAKE_CALLER_IDENTITY_EXIT_CODE (default 0),
# FAKE_CALLER_IDENTITY_ACCOUNT (default: the real management account id),
# FAKE_CALLER_IDENTITY_ARN (default: an AWSReservedSSO role session ARN
# for UserName "testuser", matching the default identitystore row below).
if [[ "$joined" == *" sts get-caller-identity "* ]]; then
  if [[ "${FAKE_CALLER_IDENTITY_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for sts get-caller-identity" >&2
    exit "${FAKE_CALLER_IDENTITY_EXIT_CODE}"
  fi
  printf '%s\t%s\n' \
    "${FAKE_CALLER_IDENTITY_ACCOUNT:-424242424242}" \
    "${FAKE_CALLER_IDENTITY_ARN:-arn:aws:sts::424242424242:assumed-role/AWSReservedSSO_PortolanTilesAdministrator_abc1234567890def/testuser}"
  exit 0
fi

# --- organizations list-accounts (Id,Name,Email,Status query) ----------
# Controls: FAKE_LIST_ACCOUNTS_EXIT_CODE (default 0), FAKE_LIST_ACCOUNTS_ROWS
# (if set at all -- even to the empty string -- used verbatim, one row per
# line, tab-separated Id/Name/Email/Status; if unset, defaults to a single
# row for the ever-present management account, which never matches
# "Portolan Tiles" by name or any test root email).
if [[ "$joined" == *" organizations list-accounts "* ]]; then
  if [[ "${FAKE_LIST_ACCOUNTS_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for organizations list-accounts" >&2
    exit "${FAKE_LIST_ACCOUNTS_EXIT_CODE}"
  fi
  if [[ -n "${FAKE_LIST_ACCOUNTS_ROWS+x}" ]]; then
    if [[ -n "$FAKE_LIST_ACCOUNTS_ROWS" ]]; then
      printf '%s\n' "$FAKE_LIST_ACCOUNTS_ROWS"
    fi
  else
    printf '424242424242\tRadiant Earth\tmanagement@example.org\tACTIVE\n'
  fi
  exit 0
fi

# --- organizations describe-account (override/adoption verification) ---
# Controls: FAKE_DESCRIBE_ACCOUNT_EXIT_CODE (default 0),
# FAKE_DESCRIBE_ACCOUNT_ROW (if set, used verbatim; otherwise defaults to a
# row that verifies cleanly, with the given root email, for whichever
# --account-id was passed -- read from FAKE_DESCRIBE_ACCOUNT_EMAIL or
# root@example.org).
if [[ "$joined" == *" organizations describe-account "* ]]; then
  if [[ "${FAKE_DESCRIBE_ACCOUNT_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for organizations describe-account" >&2
    exit "${FAKE_DESCRIBE_ACCOUNT_EXIT_CODE}"
  fi
  if [[ -n "${FAKE_DESCRIBE_ACCOUNT_ROW+x}" ]]; then
    printf '%s\n' "$FAKE_DESCRIBE_ACCOUNT_ROW"
  else
    acct_id=""
    prev=""
    for arg in "$@"; do
      [[ "$prev" == "--account-id" ]] && acct_id="$arg"
      prev="$arg"
    done
    printf '%s\tPortolan Tiles\t%s\tACTIVE\n' "$acct_id" "${FAKE_DESCRIBE_ACCOUNT_EMAIL:-root@example.org}"
  fi
  exit 0
fi

# --- organizations list-create-account-status (ALL states; no filter) --
# Controls: FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE (default 0),
# FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS (if set, used verbatim, one row per
# line, tab-separated Id/AccountName/State/AccountId/FailureReason/
# RequestedTimestamp; if unset, defaults to no rows at all -- no
# in-progress, succeeded, or failed requests).
if [[ "$joined" == *" organizations list-create-account-status "* ]]; then
  if [[ "${FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for organizations list-create-account-status" >&2
    exit "${FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE}"
  fi
  if [[ -n "${FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS+x}" ]] && [[ -n "$FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS" ]]; then
    printf '%s\n' "$FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS"
  fi
  exit 0
fi

if [[ "$joined" == *" organizations create-account "* ]]; then
  echo "${FAKE_CREATE_ACCOUNT_REQUEST_ID:-car-fake-1}"
  exit 0
fi

# --- organizations describe-create-account-status -----------------------
# Controls: FAKE_CREATE_ACCOUNT_STATUS (default SUCCEEDED),
# FAKE_CREATED_ACCOUNT_ID (default 222222222222),
# FAKE_CREATE_ACCOUNT_FAILURE_REASON (default INTERNAL_FAILURE, only used
# when FAKE_CREATE_ACCOUNT_STATUS=FAILED).
if [[ "$joined" == *" organizations describe-create-account-status "* ]]; then
  if [[ "$joined" == *"CreateAccountStatus.State"* ]]; then
    echo "${FAKE_CREATE_ACCOUNT_STATUS:-SUCCEEDED}"
  elif [[ "$joined" == *"CreateAccountStatus.AccountId"* ]]; then
    echo "${FAKE_CREATED_ACCOUNT_ID:-222222222222}"
  elif [[ "$joined" == *"CreateAccountStatus.FailureReason"* ]]; then
    echo "${FAKE_CREATE_ACCOUNT_FAILURE_REASON:-INTERNAL_FAILURE}"
  else
    echo "${FAKE_CREATE_ACCOUNT_STATUS:-SUCCEEDED}"
  fi
  exit 0
fi

# --- configure list-profiles (local-only, no creds/network) ------------
# Controls: FAKE_CONFIGURE_PROFILES (newline-separated profile names; if
# unset, defaults to no profiles at all -- i.e. "portolan-tiles" is absent).
if [[ "$joined" == *" configure list-profiles "* ]]; then
  if [[ -n "${FAKE_CONFIGURE_PROFILES+x}" ]] && [[ -n "$FAKE_CONFIGURE_PROFILES" ]]; then
    printf '%s\n' "$FAKE_CONFIGURE_PROFILES"
  fi
  exit 0
fi

# --- configure get sso_session (local-only) -----------------------------
# Controls: FAKE_SSO_SESSION_NAME. Unset/empty mimics the real CLI's
# behavior for an unset config key: no output, exit 1.
if [[ "$joined" == *" configure get sso_session "* ]]; then
  if [[ -n "${FAKE_SSO_SESSION_NAME:-}" ]]; then
    echo "$FAKE_SSO_SESSION_NAME"
    exit 0
  fi
  exit 1
fi

# --- sso-admin list-instances --------------------------------------------
# Controls: FAKE_SSO_INSTANCE_ARN, FAKE_IDENTITY_STORE_ID.
if [[ "$joined" == *" sso-admin list-instances "* ]]; then
  if [[ "$joined" == *"InstanceArn"* ]]; then
    echo "${FAKE_SSO_INSTANCE_ARN:-arn:aws:sso:::instance/ssoins-faketest}"
  elif [[ "$joined" == *"IdentityStoreId"* ]]; then
    echo "${FAKE_IDENTITY_STORE_ID:-d-faketest01}"
  fi
  exit 0
fi

# --- sso-admin list-permission-sets --------------------------------------
# Controls: FAKE_PERMISSION_SETS_ARNS (if set, even empty, used verbatim;
# if unset, defaults to one arn -- a pre-existing permission set).
if [[ "$joined" == *" sso-admin list-permission-sets "* ]]; then
  if [[ -n "${FAKE_PERMISSION_SETS_ARNS+x}" ]]; then
    [[ -n "$FAKE_PERMISSION_SETS_ARNS" ]] && printf '%s\n' "$FAKE_PERMISSION_SETS_ARNS"
  else
    echo "arn:aws:sso:::permissionSet/ssoins-faketest/ps-existing1"
  fi
  exit 0
fi

# --- sso-admin describe-permission-set -----------------------------------
# Controls: FAKE_PERMISSION_SET_NAME_RESULT (default: matches, so the
# existing permission set is found and nothing needs to be created).
if [[ "$joined" == *" sso-admin describe-permission-set "* ]]; then
  echo "${FAKE_PERMISSION_SET_NAME_RESULT:-PortolanTilesAdministrator}"
  exit 0
fi

# --- sso-admin list-managed-policies-in-permission-set --------------------
# Controls: FAKE_ATTACHED_POLICY (default: AdministratorAccess already
# attached, so nothing needs to be attached).
if [[ "$joined" == *" sso-admin list-managed-policies-in-permission-set "* ]]; then
  echo "${FAKE_ATTACHED_POLICY:-arn:aws:iam::aws:policy/AdministratorAccess}"
  exit 0
fi

if [[ "$joined" == *" sso-admin create-permission-set "* ]]; then
  echo "${FAKE_CREATED_PS_ARN:-arn:aws:sso:::permissionSet/ssoins-faketest/ps-created1}"
  exit 0
fi

if [[ "$joined" == *" sso-admin attach-managed-policy-to-permission-set "* ]]; then
  exit 0
fi

# --- identitystore list-users ---------------------------------------------
# Controls: FAKE_IDENTITYSTORE_EXIT_CODE (default 0),
# FAKE_IDENTITYSTORE_USERS_ROWS (if set, even empty, used verbatim,
# tab-separated UserId/UserName/DisplayName; if unset, defaults to exactly
# one user matching the default caller-identity session name "testuser").
if [[ "$joined" == *" identitystore list-users "* ]]; then
  if [[ "${FAKE_IDENTITYSTORE_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for identitystore list-users" >&2
    exit "${FAKE_IDENTITYSTORE_EXIT_CODE}"
  fi
  if [[ -n "${FAKE_IDENTITYSTORE_USERS_ROWS+x}" ]]; then
    [[ -n "$FAKE_IDENTITYSTORE_USERS_ROWS" ]] && printf '%s\n' "$FAKE_IDENTITYSTORE_USERS_ROWS"
  else
    printf 'u-faketest01\ttestuser\tTest User\n'
  fi
  exit 0
fi

# --- sso-admin list-account-assignments ------------------------------------
# Controls: FAKE_ACCOUNT_ASSIGNMENT_EXISTS (default false -> "None").
if [[ "$joined" == *" sso-admin list-account-assignments "* ]]; then
  if [[ "${FAKE_ACCOUNT_ASSIGNMENT_EXISTS:-false}" == "true" ]]; then
    echo "u-faketest01"
  else
    echo "None"
  fi
  exit 0
fi

# --- sso-admin create-account-assignment -----------------------------------
# Controls: FAKE_CREATE_ASSIGNMENT_EXIT_CODE (default 0),
# FAKE_ASSIGNMENT_REQUEST_ID (default asn-fake-req-1).
if [[ "$joined" == *" sso-admin create-account-assignment "* ]]; then
  if [[ "${FAKE_CREATE_ASSIGNMENT_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for sso-admin create-account-assignment" >&2
    exit "${FAKE_CREATE_ASSIGNMENT_EXIT_CODE}"
  fi
  echo "${FAKE_ASSIGNMENT_REQUEST_ID:-asn-fake-req-1}"
  exit 0
fi

# --- sso-admin describe-account-assignment-creation-status ------------------
# Controls: FAKE_ASSIGNMENT_STATUS (default SUCCEEDED),
# FAKE_ASSIGNMENT_FAILURE_REASON (default UnknownReason, only used when
# FAKE_ASSIGNMENT_STATUS=FAILED).
if [[ "$joined" == *" sso-admin describe-account-assignment-creation-status "* ]]; then
  if [[ "$joined" == *"AccountAssignmentCreationStatus.Status"* ]]; then
    echo "${FAKE_ASSIGNMENT_STATUS:-SUCCEEDED}"
  elif [[ "$joined" == *"AccountAssignmentCreationStatus.FailureReason"* ]]; then
    echo "${FAKE_ASSIGNMENT_FAILURE_REASON:-UnknownReason}"
  fi
  exit 0
fi

# --- service-quotas get-service-quota --------------------------------------
# Controls: FAKE_QUOTA_CURRENT_VALUE (default 10, i.e. below target 1000).
if [[ "$joined" == *" service-quotas get-service-quota "* ]]; then
  echo "${FAKE_QUOTA_CURRENT_VALUE:-10}"
  exit 0
fi

# --- service-quotas list-requested-service-quota-change-history-by-quota --
# Controls: FAKE_QUOTA_OPEN_REQUEST_ID (default None -- no open request).
if [[ "$joined" == *" service-quotas list-requested-service-quota-change-history-by-quota "* ]]; then
  echo "${FAKE_QUOTA_OPEN_REQUEST_ID:-None}"
  exit 0
fi

# --- service-quotas request-service-quota-increase --------------------------
# Controls: FAKE_QUOTA_REQUEST_EXIT_CODE (default 0).
if [[ "$joined" == *" service-quotas request-service-quota-increase "* ]]; then
  if [[ "${FAKE_QUOTA_REQUEST_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for service-quotas request-service-quota-increase" >&2
    exit "${FAKE_QUOTA_REQUEST_EXIT_CODE}"
  fi
  exit 0
fi

echo "fake aws: unhandled call, failing loudly: $joined" >&2
exit 1
FAKE_AWS_EOF
chmod +x "$FAKE_BIN/aws"

# --- fake pnpm ------------------------------------------------------------
# Records every invocation to $FAKE_PNPM_LOG. Controls: FAKE_PNPM_EXIT_CODE
# (default 0).
cat > "$FAKE_BIN/pnpm" <<'FAKE_PNPM_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${FAKE_PNPM_LOG:?FAKE_PNPM_LOG must be set by the test}"
printf '%s\n' "$*" >> "$FAKE_PNPM_LOG"
exit "${FAKE_PNPM_EXIT_CODE:-0}"
FAKE_PNPM_EOF
chmod +x "$FAKE_BIN/pnpm"

# --- make real AWS/pnpm/cdk unreachable ----------------------------------
export PATH="$FAKE_BIN:$PATH"
unset AWS_PROFILE 2>/dev/null || true
export AWS_CONFIG_FILE="$WORKDIR/empty-aws-config"
export AWS_SHARED_CREDENTIALS_FILE="$WORKDIR/empty-aws-credentials"
: > "$AWS_CONFIG_FILE"
: > "$AWS_SHARED_CREDENTIALS_FILE"

new_log() {
  FAKE_AWS_LOG="$WORKDIR/aws-calls-$$-$RANDOM.log"
  : > "$FAKE_AWS_LOG"
  export FAKE_AWS_LOG
}

new_pnpm_log() {
  FAKE_PNPM_LOG="$WORKDIR/pnpm-calls-$$-$RANDOM.log"
  : > "$FAKE_PNPM_LOG"
  export FAKE_PNPM_LOG
}

# A fake infra/ directory tree, used instead of the real repo's infra/ so
# tests can deterministically control whether node_modules/.bin/cdk
# exists, without touching (or depending on the state of) the real
# checkout. BOOTSTRAP_INFRA_DIR is bootstrap-account.sh's override point.
FAKE_INFRA_WITH_CDK="$WORKDIR/infra-with-cdk"
mkdir -p "$FAKE_INFRA_WITH_CDK/node_modules/.bin"
cat > "$FAKE_INFRA_WITH_CDK/node_modules/.bin/cdk" <<'FAKE_CDK_EOF'
#!/usr/bin/env bash
exit 0
FAKE_CDK_EOF
chmod +x "$FAKE_INFRA_WITH_CDK/node_modules/.bin/cdk"

FAKE_INFRA_WITHOUT_CDK="$WORKDIR/infra-without-cdk"
mkdir -p "$FAKE_INFRA_WITHOUT_CDK"

# --- tiny test harness ---------------------------------------------------
PASS=0
FAIL=0

ok() {
  PASS=$((PASS + 1))
  echo "ok - $1"
}

fail() {
  FAIL=$((FAIL + 1))
  echo "not ok - $1"
}

assert_eq() {
  local desc="$1" expected="$2" actual="$3"
  if [[ "$expected" == "$actual" ]]; then
    ok "$desc"
  else
    fail "$desc (expected [$expected], got [$actual])"
  fi
}

assert_contains() {
  local desc="$1" haystack="$2" needle="$3"
  if [[ "$haystack" == *"$needle"* ]]; then
    ok "$desc"
  else
    fail "$desc (did not find [$needle])"
  fi
}

assert_not_contains() {
  local desc="$1" haystack="$2" needle="$3"
  if [[ "$haystack" != *"$needle"* ]]; then
    ok "$desc"
  else
    fail "$desc (unexpectedly found [$needle])"
  fi
}

# Runs a command, capturing combined output to $1 and the exit code to
# $LAST_EXIT_CODE, without ever tripping this test script's own `set -e`
# (the command is the left side of `||`, which `-e` exempts).
run_capture() {
  local outfile="$1"
  shift
  LAST_EXIT_CODE=0
  "$@" > "$outfile" 2>&1 || LAST_EXIT_CODE=$?
}

# =========================================================================
# 1. Dry run makes no aws call at all, and prints all 5 steps.
# =========================================================================
new_log
run_capture "$WORKDIR/out1.txt" "$SCRIPT" "root@example.org" < /dev/null
assert_eq "dry run exits 0" "0" "$LAST_EXIT_CODE"
assert_eq "dry run makes no aws call" "" "$(cat "$FAKE_AWS_LOG")"
assert_contains "dry run prints step 1" "$(cat "$WORKDIR/out1.txt")" "Step 1"
assert_contains "dry run prints step 5" "$(cat "$WORKDIR/out1.txt")" "Step 5"
assert_contains "dry run says nothing changes" "$(cat "$WORKDIR/out1.txt")" "Nothing will be created or changed"

# =========================================================================
# 2. --execute with stdin answering no / empty / EOF makes no mutating
#    call. In this non-interactive test harness stdin is never a terminal,
#    so the top-level tty gate catches all three before anything (even a
#    read-only lookup) runs -- which still proves the required property:
#    no mutating call is made. The "yes" vs. "no" comparison itself (the
#    part the tty gate would otherwise mask) is unit-tested directly in
#    section 5 below, bypassing that gate by calling confirm_step().
# =========================================================================
for input_desc_pair in "no:no" "empty:" "eof:"; do
  desc="${input_desc_pair%%:*}"
  input="${input_desc_pair#*:}"
  new_log
  if [[ "$desc" == "eof" ]]; then
    run_capture "$WORKDIR/out2-$desc.txt" "$SCRIPT" "root@example.org" --execute < /dev/null
  else
    # A temp file redirected in, not a pipe: `run_capture` sets
    # LAST_EXIT_CODE in *this* shell only if it isn't forked into a
    # subshell for the right side of a pipeline.
    printf '%s\n' "$input" > "$WORKDIR/stdin-$desc.txt"
    run_capture "$WORKDIR/out2-$desc.txt" "$SCRIPT" "root@example.org" --execute < "$WORKDIR/stdin-$desc.txt"
  fi
  assert_eq "--execute with stdin=$desc exits non-zero" "1" "$LAST_EXIT_CODE"
  assert_eq "--execute with stdin=$desc makes no aws call" "" "$(cat "$FAKE_AWS_LOG")"
done

# =========================================================================
# 3. An existing ACTIVE account matching name or email in the canned
#    list-accounts output means create-account is never called (step1,
#    called directly, bypassing the top-level tty gate -- this is step1's
#    own idempotency logic, not the confirmation gate).
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_ACCOUNTS_ROWS=$'424242424242\tRadiant Earth\tmanagement@example.org\tACTIVE\n111111111111\tPortolan Tiles\troot@example.org\tACTIVE' \
    step1_create_account < /dev/null
  echo "NEW_ACCOUNT_ID=$NEW_ACCOUNT_ID" > "$WORKDIR/step1-existing-result.txt"
)
step1_existing_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "existing-account step1 exits 0" "0" "$step1_existing_exit"
assert_not_contains "existing-account step1 never calls create-account" "$log_contents" "organizations create-account"
assert_contains "existing-account step1 looked up list-accounts" "$log_contents" "list-accounts"
assert_eq "existing-account step1 reuses the found id" "NEW_ACCOUNT_ID=111111111111" "$(cat "$WORKDIR/step1-existing-result.txt")"

# =========================================================================
# 4. --account-id is verified via describe-account (must exist, be ACTIVE,
#    be named "Portolan Tiles", match the root email) before being
#    adopted; list-accounts and create-account are never called.
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="333333333333"
  step1_create_account < /dev/null
  echo "NEW_ACCOUNT_ID=$NEW_ACCOUNT_ID" > "$WORKDIR/step1-override-result.txt"
)
step1_override_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "--account-id step1 exits 0" "0" "$step1_override_exit"
assert_contains "--account-id step1 verifies via describe-account" "$log_contents" "describe-account"
assert_not_contains "--account-id step1 never calls list-accounts" "$log_contents" "list-accounts"
assert_not_contains "--account-id step1 never calls create-account" "$log_contents" "organizations create-account"
assert_eq "--account-id step1 uses the override" "NEW_ACCOUNT_ID=333333333333" "$(cat "$WORKDIR/step1-override-result.txt")"

# =========================================================================
# 5. confirm_step: literal "yes" accepted; "no", empty, and EOF all
#    rejected. Exercised directly, independent of the top-level tty gate.
# =========================================================================
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if printf 'yes\n' | confirm_step "x?"; then echo PASS; else echo FAIL; fi
) > "$WORKDIR/confirm-yes.txt"
assert_eq "confirm_step accepts literal yes" "PASS" "$(cat "$WORKDIR/confirm-yes.txt")"

# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if printf 'no\n' | confirm_step "x?"; then echo FAIL; else echo PASS; fi
) > "$WORKDIR/confirm-no.txt"
assert_eq "confirm_step rejects no" "PASS" "$(cat "$WORKDIR/confirm-no.txt")"

# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if printf '\n' | confirm_step "x?"; then echo FAIL; else echo PASS; fi
) > "$WORKDIR/confirm-empty.txt"
assert_eq "confirm_step rejects empty input" "PASS" "$(cat "$WORKDIR/confirm-empty.txt")"

# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if confirm_step "x?" < /dev/null; then echo FAIL; else echo PASS; fi
) > "$WORKDIR/confirm-eof.txt"
assert_eq "confirm_step rejects EOF" "PASS" "$(cat "$WORKDIR/confirm-eof.txt")"

# =========================================================================
# 6. Positive control: with no existing account, no override, and stdin
#    answering "yes", step1 DOES call create-account exactly once (proves
#    the fake and the harness aren't just vacuously passing because
#    nothing ever gets called).
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  # A here-string, not a pipe: step1_create_account must run in *this*
  # subshell (not a nested one spawned for the right side of a pipeline),
  # or its NEW_ACCOUNT_ID assignment below would be invisible to the echo
  # that follows.
  step1_create_account <<< "yes"
  echo "NEW_ACCOUNT_ID=$NEW_ACCOUNT_ID" > "$WORKDIR/step1-happy-result.txt"
) > "$WORKDIR/out-step1-happy.txt" 2>&1
step1_happy_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
create_account_calls="$(grep -c 'organizations create-account ' <<< "$log_contents" || true)"
assert_eq "happy-path step1 exits 0" "0" "$step1_happy_exit"
assert_eq "happy-path step1 calls create-account exactly once" "1" "$create_account_calls"
assert_eq "happy-path step1 picks up the created account id" "NEW_ACCOUNT_ID=222222222222" "$(cat "$WORKDIR/step1-happy-result.txt")"

# =========================================================================
# 7. Malformed emails are rejected (and well-formed ones are accepted),
#    both via the real CLI entry point and the is_valid_email() unit.
# =========================================================================
for bad_email in "not-an-email" "a@" "@b" "@" "a @b.com"; do
  new_log
  run_capture "$WORKDIR/out-bad-email.txt" "$SCRIPT" "$bad_email" < /dev/null
  assert_eq "CLI rejects malformed email '$bad_email'" "1" "$LAST_EXIT_CODE"
  assert_eq "CLI rejects malformed email '$bad_email' without any aws call" "" "$(cat "$FAKE_AWS_LOG")"
done

new_log
run_capture "$WORKDIR/out-good-email.txt" "$SCRIPT" "root@example.org" < /dev/null
assert_eq "CLI accepts a well-formed email" "0" "$LAST_EXIT_CODE"

for bad_email in "not-an-email" "a@" "@b" "@" "a @b.com"; do
  (
    # shellcheck source=/dev/null
    source "$SCRIPT"
    if is_valid_email "$bad_email"; then echo FAIL; else echo PASS; fi
  ) > "$WORKDIR/is-valid-bad.txt"
  assert_eq "is_valid_email rejects '$bad_email'" "PASS" "$(cat "$WORKDIR/is-valid-bad.txt")"
done

# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if is_valid_email "root@example.org"; then echo PASS; else echo FAIL; fi
) > "$WORKDIR/is-valid-good.txt"
assert_eq "is_valid_email accepts a well-formed email" "PASS" "$(cat "$WORKDIR/is-valid-good.txt")"

# =========================================================================
# 8. --account-id: must be exactly 12 digits; last-argument-with-no-value
#    and followed-by-another-flag are both usage errors (the latter used
#    to silently swallow the flag). Same checks for --from-step.
# =========================================================================
new_log
run_capture "$WORKDIR/out-accid-shortnum.txt" "$SCRIPT" "root@example.org" --account-id 123 < /dev/null
assert_eq "--account-id rejects a non-12-digit value" "1" "$LAST_EXIT_CODE"
assert_eq "--account-id rejects a non-12-digit value, no aws call" "" "$(cat "$FAKE_AWS_LOG")"

new_log
run_capture "$WORKDIR/out-accid-nonnum.txt" "$SCRIPT" "root@example.org" --account-id abcdefghijkl < /dev/null
assert_eq "--account-id rejects a non-numeric 12-char value" "1" "$LAST_EXIT_CODE"

new_log
run_capture "$WORKDIR/out-accid-lastarg.txt" "$SCRIPT" "root@example.org" --account-id < /dev/null
assert_eq "--account-id as the last argument (no value) is a usage error" "1" "$LAST_EXIT_CODE"
assert_eq "--account-id as the last argument, no aws call" "" "$(cat "$FAKE_AWS_LOG")"

new_log
run_capture "$WORKDIR/out-accid-swallow.txt" "$SCRIPT" "root@example.org" --account-id --execute < /dev/null
assert_eq "--account-id followed by --execute is a usage error (not swallowed)" "1" "$LAST_EXIT_CODE"
assert_eq "--account-id followed by --execute, no aws call" "" "$(cat "$FAKE_AWS_LOG")"

new_log
run_capture "$WORKDIR/out-fromstep-lastarg.txt" "$SCRIPT" "root@example.org" --from-step < /dev/null
assert_eq "--from-step as the last argument (no value) is a usage error" "1" "$LAST_EXIT_CODE"

new_log
run_capture "$WORKDIR/out-fromstep-swallow.txt" "$SCRIPT" "root@example.org" --from-step --execute < /dev/null
assert_eq "--from-step followed by --execute is a usage error (not swallowed)" "1" "$LAST_EXIT_CODE"
assert_contains "--from-step followed by --execute gives a clear message" "$(cat "$WORKDIR/out-fromstep-swallow.txt")" "requires a value"

new_log
run_capture "$WORKDIR/out-accid-good.txt" "$SCRIPT" "root@example.org" --account-id 123456789012 < /dev/null
assert_eq "--account-id accepts exactly 12 digits (dry run)" "0" "$LAST_EXIT_CODE"

# =========================================================================
# 9. Status-aware existing-account matching (step1, direct calls).
# =========================================================================

# 9a. A single match whose status is not ACTIVE aborts, naming the id and
#     status, and never calls create-account.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_ACCOUNTS_ROWS=$'424242424242\tRadiant Earth\tmanagement@example.org\tACTIVE\n111111111111\tPortolan Tiles\troot@example.org\tSUSPENDED' \
    step1_create_account < /dev/null
) > "$WORKDIR/out-status-suspended.txt" 2>&1
status_suspended_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "non-ACTIVE match aborts non-zero" "1" "$status_suspended_exit"
assert_not_contains "non-ACTIVE match never calls create-account" "$log_contents" "organizations create-account"
assert_contains "non-ACTIVE match names the account id" "$(cat "$WORKDIR/out-status-suspended.txt")" "111111111111"
assert_contains "non-ACTIVE match names the status" "$(cat "$WORKDIR/out-status-suspended.txt")" "SUSPENDED"

# 9b. More than one match aborts, listing them, and never calls create-account.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_ACCOUNTS_ROWS=$'111111111111\tPortolan Tiles\tother@example.org\tACTIVE\n444444444444\tSome Other Name\troot@example.org\tACTIVE' \
    step1_create_account < /dev/null
) > "$WORKDIR/out-multi-match.txt" 2>&1
multi_match_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "multiple matches aborts non-zero" "1" "$multi_match_exit"
assert_not_contains "multiple matches never calls create-account" "$log_contents" "organizations create-account"
assert_contains "multiple matches lists first id" "$(cat "$WORKDIR/out-multi-match.txt")" "111111111111"
assert_contains "multiple matches lists second id" "$(cat "$WORKDIR/out-multi-match.txt")" "444444444444"

# 9c. --account-id override verification failure: wrong name aborts and
#     shows what was found; list-accounts/create-account never called.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="555555555555"
  FAKE_DESCRIBE_ACCOUNT_ROW=$'555555555555\tSome Other Name\tother@example.org\tACTIVE' \
    step1_create_account < /dev/null
) > "$WORKDIR/out-override-wrongname.txt" 2>&1
override_wrongname_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "override with wrong name aborts non-zero" "1" "$override_wrongname_exit"
assert_not_contains "override with wrong name never calls create-account" "$log_contents" "organizations create-account"
assert_contains "override with wrong name shows what was found" "$(cat "$WORKDIR/out-override-wrongname.txt")" "Some Other Name"

# 9d. --account-id override verification failure: not ACTIVE aborts.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="666666666666"
  FAKE_DESCRIBE_ACCOUNT_ROW=$'666666666666\tPortolan Tiles\troot@example.org\tPENDING_CLOSURE' \
    step1_create_account < /dev/null
) > "$WORKDIR/out-override-notactive.txt" 2>&1
override_notactive_exit=$?
set -e
assert_eq "override with non-ACTIVE status aborts non-zero" "1" "$override_notactive_exit"
assert_contains "override with non-ACTIVE status shows the status" "$(cat "$WORKDIR/out-override-notactive.txt")" "PENDING_CLOSURE"

# 9e. --account-id override of the management account itself is refused.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="424242424242"
  step1_create_account < /dev/null
) > "$WORKDIR/out-override-mgmt.txt" 2>&1
override_mgmt_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "override of the management account aborts non-zero" "1" "$override_mgmt_exit"
assert_not_contains "override of the management account never calls describe-account" "$log_contents" "describe-account"

# =========================================================================
# 10. A failing lookup must abort -- proven directly, not relied on via
#     shell semantics.
# =========================================================================

# 10a. organizations list-accounts exits non-zero -> abort, no create-account.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_ACCOUNTS_EXIT_CODE=1 step1_create_account < /dev/null
) > "$WORKDIR/out-list-accounts-fail.txt" 2>&1
list_accounts_fail_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "list-accounts failure aborts non-zero" "1" "$list_accounts_fail_exit"
assert_not_contains "list-accounts failure never calls create-account" "$log_contents" "organizations create-account"

# 10b. organizations list-create-account-status exits non-zero -> abort,
#      no create-account (list-accounts must have found 0 matches first).
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE=1 step1_create_account < /dev/null
) > "$WORKDIR/out-list-create-status-fail.txt" 2>&1
list_create_status_fail_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "list-create-account-status failure aborts non-zero" "1" "$list_create_status_fail_exit"
assert_not_contains "list-create-account-status failure never calls create-account" "$log_contents" "organizations create-account"

# 10c. organizations list-accounts returns empty output with exit 0 ->
#      this is NOT "no accounts" (the management account is always
#      listed), so it must abort, not proceed to create-account.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_ACCOUNTS_ROWS="" step1_create_account < /dev/null
) > "$WORKDIR/out-list-accounts-empty.txt" 2>&1
list_accounts_empty_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "empty list-accounts output (exit 0) aborts non-zero" "1" "$list_accounts_empty_exit"
assert_not_contains "empty list-accounts output never calls create-account" "$log_contents" "organizations create-account"

# 10d. organizations list-accounts returns malformed output (exit 0) ->
#      abort rather than guessing it means "no accounts".
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_ACCOUNTS_ROWS="not-tab-separated-garbage-from-a-cli-bug" step1_create_account < /dev/null
) > "$WORKDIR/out-list-accounts-malformed.txt" 2>&1
list_accounts_malformed_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "malformed list-accounts output aborts non-zero" "1" "$list_accounts_malformed_exit"
assert_not_contains "malformed list-accounts output never calls create-account" "$log_contents" "organizations create-account"

# =========================================================================
# 11. The workload-profile ("portolan-tiles") check: missing profile
#     prints a complete, pasteable ~/.aws/config block and exits 0 with
#     re-run instructions; existing profile passes through without
#     exiting. Both shapes of the profile block are covered.
# =========================================================================

# 11a. No existing [sso-session radiant-earth]: prints BOTH a new
#      [sso-session portolan-tiles] section and the profile section.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  NEW_ACCOUNT_ID="123456789012"
  EXECUTE=true
  step4_lambda_quota < /dev/null
) > "$WORKDIR/out-profile-missing.txt" 2>&1
profile_missing_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "missing workload profile exits 0" "0" "$profile_missing_exit"
assert_contains "missing workload profile prints the sso-session block" "$(cat "$WORKDIR/out-profile-missing.txt")" "[sso-session portolan-tiles]"
assert_contains "missing workload profile prints the start url" "$(cat "$WORKDIR/out-profile-missing.txt")" "https://d-1111111111.awsapps.com/start"
assert_contains "missing workload profile prints the profile block header" "$(cat "$WORKDIR/out-profile-missing.txt")" "[profile portolan-tiles]"
assert_contains "missing workload profile prints the real account id" "$(cat "$WORKDIR/out-profile-missing.txt")" "sso_account_id = 123456789012"
assert_contains "missing workload profile prints the role name" "$(cat "$WORKDIR/out-profile-missing.txt")" "sso_role_name = PortolanTilesAdministrator"
assert_contains "missing workload profile prints the region" "$(cat "$WORKDIR/out-profile-missing.txt")" "region = us-west-2"
assert_contains "missing workload profile says to run sso login" "$(cat "$WORKDIR/out-profile-missing.txt")" "aws sso login --profile portolan-tiles"
assert_contains "missing workload profile reconstructs the re-run command" "$(cat "$WORKDIR/out-profile-missing.txt")" "--from-step 4 --account-id 123456789012"
assert_not_contains "missing workload profile never calls service-quotas" "$log_contents" "service-quotas"

# 11b. An existing [sso-session radiant-earth]: prints ONLY the profile
#      section, reusing that session name.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  NEW_ACCOUNT_ID="123456789012"
  EXECUTE=true
  export FAKE_SSO_SESSION_NAME="radiant-earth"
  step4_lambda_quota < /dev/null
) > "$WORKDIR/out-profile-missing-reuse.txt" 2>&1
set -e
assert_contains "profile block reuses an existing sso-session" "$(cat "$WORKDIR/out-profile-missing-reuse.txt")" "your existing [sso-session radiant-earth] is reused"
assert_contains "profile block (reuse) still has the profile section" "$(cat "$WORKDIR/out-profile-missing-reuse.txt")" "sso_session = radiant-earth"
assert_not_contains "profile block (reuse) does not print a new sso-session section" "$(cat "$WORKDIR/out-profile-missing-reuse.txt")" "[sso-session portolan-tiles]"

# 11c. An existing profile passes through without exiting early.
new_log
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  NEW_ACCOUNT_ID="123456789012"
  EXECUTE=true
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  require_workload_profile_or_exit 4 < /dev/null
  echo "REACHED_PAST_CHECK"
) > "$WORKDIR/out-profile-present.txt" 2>&1
assert_contains "existing workload profile does not exit early" "$(cat "$WORKDIR/out-profile-present.txt")" "REACHED_PAST_CHECK"

# =========================================================================
# 12. --alert-email: defaults to the root email, is validated like it, and
#     is passed to every cdk command alongside -c account=.
# =========================================================================
new_log
run_capture "$WORKDIR/out-alertemail-default.txt" "$SCRIPT" "root@example.org" < /dev/null
assert_eq "dry run with default alert email exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "dry run cdk bootstrap passes account context" "$(cat "$WORKDIR/out-alertemail-default.txt")" "-c account="
assert_contains "dry run cdk bootstrap defaults alertEmail to the root email" "$(cat "$WORKDIR/out-alertemail-default.txt")" "-c alertEmail=root@example.org"

new_log
run_capture "$WORKDIR/out-alertemail-override.txt" "$SCRIPT" "root@example.org" --alert-email "ops@example.org" < /dev/null
assert_eq "dry run with --alert-email exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "dry run cdk bootstrap uses --alert-email override" "$(cat "$WORKDIR/out-alertemail-override.txt")" "-c alertEmail=ops@example.org"
assert_not_contains "dry run cdk bootstrap does not also use the root email" "$(cat "$WORKDIR/out-alertemail-override.txt")" "-c alertEmail=root@example.org"

new_log
run_capture "$WORKDIR/out-alertemail-bad.txt" "$SCRIPT" "root@example.org" --alert-email "not-an-email" < /dev/null
assert_eq "--alert-email rejects a malformed address" "1" "$LAST_EXIT_CODE"
assert_eq "--alert-email rejects a malformed address, no aws call" "" "$(cat "$FAKE_AWS_LOG")"

# =========================================================================
# 13. The management-account caller-identity check: a failing or
#     wrong-account caller identity aborts before anything irreversible.
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_CALLER_IDENTITY_EXIT_CODE=1 step1_create_account < /dev/null
) > "$WORKDIR/out-caller-identity-fail.txt" 2>&1
caller_identity_fail_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "unreadable caller identity aborts non-zero" "1" "$caller_identity_fail_exit"
assert_not_contains "unreadable caller identity never calls create-account" "$log_contents" "organizations create-account"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_CALLER_IDENTITY_ACCOUNT="000000000000" step1_create_account < /dev/null
) > "$WORKDIR/out-caller-identity-wrong.txt" 2>&1
caller_identity_wrong_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "wrong-account caller identity aborts non-zero" "1" "$caller_identity_wrong_exit"
assert_not_contains "wrong-account caller identity never calls create-account" "$log_contents" "organizations create-account"
assert_contains "wrong-account caller identity names the unexpected account" "$(cat "$WORKDIR/out-caller-identity-wrong.txt")" "000000000000"

# The confirmation prompt for the irreversible create-account step shows
# the management account id, the account name, and the root email
# together in one place (checked against the happy-path output captured
# in section 6 above).
happy_path_confirm_output="$(cat "$WORKDIR/out-step1-happy.txt")"
assert_contains "create-account confirmation shows the management account id" "$happy_path_confirm_output" "424242424242"
assert_contains "create-account confirmation shows the account name" "$happy_path_confirm_output" "Portolan Tiles"
assert_contains "create-account confirmation shows the root email" "$happy_path_confirm_output" "root@example.org"

# =========================================================================
# 14. CRITICAL fix: --from-step N>1 resolves NEW_ACCOUNT_ID at parse time
#     (not only inside step1, which is skipped), so every printed command
#     -- in dry run AND --execute -- shows the real id, and --from-step
#     without --account-id is a usage error in both modes.
# =========================================================================
new_log
run_capture "$WORKDIR/out-fromstep5-realid.txt" "$SCRIPT" "root@example.org" --from-step 5 --account-id 123456789012 < /dev/null
assert_eq "--from-step 5 --account-id dry run exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "--from-step 5 --account-id dry run shows the real id in cdk bootstrap" "$(cat "$WORKDIR/out-fromstep5-realid.txt")" "aws://123456789012/"
assert_not_contains "--from-step 5 --account-id dry run never shows the placeholder" "$(cat "$WORKDIR/out-fromstep5-realid.txt")" "<NEW_ACCOUNT_ID>"

for n in 2 3 4 5; do
  new_log
  run_capture "$WORKDIR/out-fromstep-$n-dryrun-noaccid.txt" "$SCRIPT" "root@example.org" --from-step "$n" < /dev/null
  assert_eq "--from-step $n without --account-id is a usage error (dry run)" "1" "$LAST_EXIT_CODE"

  new_log
  run_capture "$WORKDIR/out-fromstep-$n-execute-noaccid.txt" "$SCRIPT" "root@example.org" --execute --from-step "$n" < /dev/null
  assert_eq "--from-step $n without --account-id is a usage error (--execute)" "1" "$LAST_EXIT_CODE"
  assert_eq "--from-step $n without --account-id (--execute), no aws call" "" "$(cat "$FAKE_AWS_LOG")"
done

# =========================================================================
# 15. preflight_resume_checks (what runs before step N>1 in --execute when
#     step 1 is skipped): caller-identity and describe-account checks run
#     first, aborting on a wrong-name, non-ACTIVE, management-account, or
#     missing account, with no further calls.
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="777777777777"
  FAKE_DESCRIBE_ACCOUNT_ROW=$'777777777777\tWrong Name\troot@example.org\tACTIVE' \
    preflight_resume_checks < /dev/null
) > "$WORKDIR/out-preflight-wrongname.txt" 2>&1
preflight_wrongname_exit=$?
set -e
assert_eq "preflight: wrong name aborts non-zero" "1" "$preflight_wrongname_exit"
assert_contains "preflight: wrong name shown" "$(cat "$WORKDIR/out-preflight-wrongname.txt")" "Wrong Name"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="777777777777"
  FAKE_DESCRIBE_ACCOUNT_ROW=$'777777777777\tPortolan Tiles\troot@example.org\tSUSPENDED' \
    preflight_resume_checks < /dev/null
) > "$WORKDIR/out-preflight-notactive.txt" 2>&1
preflight_notactive_exit=$?
set -e
assert_eq "preflight: non-ACTIVE aborts non-zero" "1" "$preflight_notactive_exit"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="424242424242"
  preflight_resume_checks < /dev/null
) > "$WORKDIR/out-preflight-mgmt.txt" 2>&1
preflight_mgmt_exit=$?
set -e
assert_eq "preflight: management account id aborts non-zero" "1" "$preflight_mgmt_exit"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="888888888888"
  FAKE_DESCRIBE_ACCOUNT_EXIT_CODE=1 preflight_resume_checks < /dev/null
) > "$WORKDIR/out-preflight-missing.txt" 2>&1
preflight_missing_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "preflight: missing/undescribable account aborts non-zero" "1" "$preflight_missing_exit"
assert_not_contains "preflight: no step-5 pnpm/cdk call follows an abort" "$log_contents" "sso-admin"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE="999999999999"
  preflight_resume_checks < /dev/null
  echo "PREFLIGHT_OK"
) > "$WORKDIR/out-preflight-ok.txt" 2>&1
preflight_ok_exit=$?
set -e
assert_eq "preflight: a valid account verifies and passes through" "0" "$preflight_ok_exit"
assert_contains "preflight: a valid account verifies and passes through (marker)" "$(cat "$WORKDIR/out-preflight-ok.txt")" "PREFLIGHT_OK"

# =========================================================================
# 16. In-progress / recently-succeeded create-account requests (step1,
#     0-matches path).
# =========================================================================

# 16a. An IN_PROGRESS request: no create-account; waits after a typed
#      "yes"; aborts (not waiting, not creating) on anything else.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS=$'car-inprog1\tPortolan Tiles\tIN_PROGRESS\t\t\t2026-01-01T00:00:00Z' \
    step1_create_account <<< "yes"
  echo "NEW_ACCOUNT_ID=$NEW_ACCOUNT_ID" > "$WORKDIR/step1-inprogress-result.txt"
) > "$WORKDIR/out-inprogress-yes.txt" 2>&1
inprogress_yes_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "IN_PROGRESS + yes: exits 0" "0" "$inprogress_yes_exit"
assert_not_contains "IN_PROGRESS + yes: never calls create-account" "$log_contents" "organizations create-account"
assert_eq "IN_PROGRESS + yes: adopts the completed account" "NEW_ACCOUNT_ID=222222222222" "$(cat "$WORKDIR/step1-inprogress-result.txt")"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS=$'car-inprog1\tPortolan Tiles\tIN_PROGRESS\t\t\t2026-01-01T00:00:00Z' \
    step1_create_account <<< "no"
) > "$WORKDIR/out-inprogress-no.txt" 2>&1
inprogress_no_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "IN_PROGRESS + no: aborts non-zero" "1" "$inprogress_no_exit"
assert_not_contains "IN_PROGRESS + no: never calls create-account" "$log_contents" "organizations create-account"
assert_not_contains "IN_PROGRESS + no: never polls describe-create-account-status" "$log_contents" "describe-create-account-status"

# 16b. A SUCCEEDED request whose account isn't listed yet: abort, never
#      call create-account.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_LIST_CREATE_ACCOUNT_STATUS_ROWS=$'car-succ1\tPortolan Tiles\tSUCCEEDED\t555566667777\t\t2026-01-01T00:00:00Z' \
    step1_create_account < /dev/null
) > "$WORKDIR/out-succeeded-unlisted.txt" 2>&1
succeeded_unlisted_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "SUCCEEDED + unlisted account aborts non-zero" "1" "$succeeded_unlisted_exit"
assert_not_contains "SUCCEEDED + unlisted account never calls create-account" "$log_contents" "organizations create-account"
assert_contains "SUCCEEDED + unlisted account names the account id" "$(cat "$WORKDIR/out-succeeded-unlisted.txt")" "555566667777"

# =========================================================================
# 17. create-account FAILED: named reasons after the request itself
#     fails, and an unnamed reason still aborts with the raw text. Poll
#     timeout aborts non-zero with the request id, using the overridable
#     poll interval/max (so the test doesn't actually sleep).
# =========================================================================
for reason_pair in "EMAIL_ALREADY_EXISTS:already uses this email" \
                   "ACCOUNT_LIMIT_EXCEEDED:reached its account limit" \
                   "INVALID_EMAIL:rejected the email address" \
                   "CONCURRENT_ACCOUNT_MODIFICATION:safe to retry" \
                   "INTERNAL_FAILURE:AWS-side internal error"; do
  reason="${reason_pair%%:*}"
  expect_snippet="${reason_pair#*:}"
  new_log
  set +e
  (
    # shellcheck source=/dev/null
    source "$SCRIPT"
    ROOT_EMAIL="root@example.org"
    EXECUTE=true
    ACCOUNT_ID_OVERRIDE=""
    FAKE_CREATE_ACCOUNT_STATUS="FAILED" FAKE_CREATE_ACCOUNT_FAILURE_REASON="$reason" \
      step1_create_account <<< "yes"
  ) > "$WORKDIR/out-create-failed-$reason.txt" 2>&1
  failed_exit=$?
  set -e
  assert_eq "create-account FAILED ($reason) exits non-zero" "1" "$failed_exit"
  assert_contains "create-account FAILED ($reason) names the reason" "$(cat "$WORKDIR/out-create-failed-$reason.txt")" "$reason"
  assert_contains "create-account FAILED ($reason) explains it" "$(cat "$WORKDIR/out-create-failed-$reason.txt")" "$expect_snippet"
done

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_CREATE_ACCOUNT_STATUS="FAILED" FAKE_CREATE_ACCOUNT_FAILURE_REASON="SOME_UNNAMED_REASON" \
    step1_create_account <<< "yes"
) > "$WORKDIR/out-create-failed-unnamed.txt" 2>&1
failed_unnamed_exit=$?
set -e
assert_eq "create-account FAILED (unnamed reason) exits non-zero" "1" "$failed_unnamed_exit"
assert_contains "create-account FAILED (unnamed reason) prints it raw" "$(cat "$WORKDIR/out-create-failed-unnamed.txt")" "SOME_UNNAMED_REASON"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  BOOTSTRAP_CREATE_POLL_INTERVAL=0 BOOTSTRAP_CREATE_POLL_MAX_ATTEMPTS=2 \
    FAKE_CREATE_ACCOUNT_STATUS="IN_PROGRESS" \
    step1_create_account <<< "yes"
) > "$WORKDIR/out-create-timeout.txt" 2>&1
create_timeout_exit=$?
set -e
assert_eq "create-account poll timeout exits non-zero" "1" "$create_timeout_exit"
assert_contains "create-account poll timeout names the request id" "$(cat "$WORKDIR/out-create-timeout.txt")" "car-fake-1"
assert_contains "create-account poll timeout prints a re-run command" "$(cat "$WORKDIR/out-create-timeout.txt")" "root@example.org"

# =========================================================================
# 18. Adopted account with a different root email aborts -- checked for
#     the lookup-found path and the waited-on-request path.
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  export FAKE_DESCRIBE_ACCOUNT_EMAIL="other@example.org"
  FAKE_LIST_ACCOUNTS_ROWS=$'424242424242\tRadiant Earth\tmanagement@example.org\tACTIVE\n111111111111\tPortolan Tiles\tother@example.org\tACTIVE' \
    step1_create_account < /dev/null
) > "$WORKDIR/out-lookup-email-mismatch.txt" 2>&1
lookup_email_mismatch_exit=$?
set -e
assert_eq "lookup-found account with mismatched email aborts non-zero" "1" "$lookup_email_mismatch_exit"
assert_contains "lookup-found account with mismatched email names the email" "$(cat "$WORKDIR/out-lookup-email-mismatch.txt")" "other@example.org"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_DESCRIBE_ACCOUNT_EMAIL="different@example.org" \
    FAKE_CREATE_ACCOUNT_STATUS="SUCCEEDED" \
    step1_create_account <<< "yes"
) > "$WORKDIR/out-created-email-mismatch.txt" 2>&1
created_email_mismatch_exit=$?
set -e
assert_eq "just-created account with mismatched email aborts non-zero" "1" "$created_email_mismatch_exit"
assert_contains "just-created account with mismatched email names the email" "$(cat "$WORKDIR/out-created-email-mismatch.txt")" "different@example.org"

# =========================================================================
# 19. Identity Center account assignment (step3, direct calls). CALLER_ARN
#     is set explicitly (step3 doesn't call verify_caller_identity_or_exit
#     itself -- that's step1's/preflight's job).
# =========================================================================
DEFAULT_SSO_ARN="arn:aws:sts::424242424242:assumed-role/AWSReservedSSO_PortolanTilesAdministrator_abc1234567890def/testuser"

# 19a. Happy path: exactly one create-account-assignment call, after "yes".
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="$DEFAULT_SSO_ARN"
  step3_permission_set <<< "yes"
) > "$WORKDIR/out-assignment-happy.txt" 2>&1
assignment_happy_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assignment_calls="$(grep -c 'sso-admin create-account-assignment ' <<< "$log_contents" || true)"
assert_eq "assignment happy path exits 0" "0" "$assignment_happy_exit"
assert_eq "assignment happy path calls create-account-assignment exactly once" "1" "$assignment_calls"
assert_contains "assignment happy path shows the resolved user" "$(cat "$WORKDIR/out-assignment-happy.txt")" "testuser"

# 19b. Already assigned: zero create-account-assignment calls.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="$DEFAULT_SSO_ARN"
  export FAKE_ACCOUNT_ASSIGNMENT_EXISTS="true"
  step3_permission_set < /dev/null
) > "$WORKDIR/out-assignment-already.txt" 2>&1
assignment_already_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assignment_calls="$(grep -c 'sso-admin create-account-assignment ' <<< "$log_contents" || true)"
assert_eq "already-assigned path exits 0" "0" "$assignment_already_exit"
assert_eq "already-assigned path calls create-account-assignment zero times" "0" "$assignment_calls"
assert_contains "already-assigned path says nothing to change" "$(cat "$WORKDIR/out-assignment-already.txt")" "already assigned"

# 19c. Unresolvable user (not an SSO role session): zero
#      create-account-assignment calls, manual commands printed, exit 0.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="arn:aws:iam::424242424242:user/not-an-sso-session"
  step3_permission_set < /dev/null
) > "$WORKDIR/out-assignment-unresolvable.txt" 2>&1
assignment_unresolvable_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assignment_calls="$(grep -c 'sso-admin create-account-assignment ' <<< "$log_contents" || true)"
assert_eq "unresolvable user exits 0" "0" "$assignment_unresolvable_exit"
assert_eq "unresolvable user calls create-account-assignment zero times" "0" "$assignment_calls"
assert_contains "unresolvable user prints the manual commands" "$(cat "$WORKDIR/out-assignment-unresolvable.txt")" "aws sso-admin create-account-assignment"
assert_contains "unresolvable user explains why" "$(cat "$WORKDIR/out-assignment-unresolvable.txt")" "not an Identity Center"

# 19d. Zero identitystore matches is also unresolvable (not just >1).
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="$DEFAULT_SSO_ARN"
  export FAKE_IDENTITYSTORE_USERS_ROWS=""
  step3_permission_set < /dev/null
) > "$WORKDIR/out-assignment-zero-users.txt" 2>&1
assignment_zero_users_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assignment_calls="$(grep -c 'sso-admin create-account-assignment ' <<< "$log_contents" || true)"
assert_eq "zero identitystore matches exits 0" "0" "$assignment_zero_users_exit"
assert_eq "zero identitystore matches calls create-account-assignment zero times" "0" "$assignment_calls"

# 19e. More than one identitystore match is also unresolvable.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="$DEFAULT_SSO_ARN"
  export FAKE_IDENTITYSTORE_USERS_ROWS=$'u-1\ttestuser\tOne\nu-2\ttestuser\tTwo'
  step3_permission_set < /dev/null
) > "$WORKDIR/out-assignment-multi-users.txt" 2>&1
assignment_multi_users_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assignment_calls="$(grep -c 'sso-admin create-account-assignment ' <<< "$log_contents" || true)"
assert_eq "multiple identitystore matches exits 0" "0" "$assignment_multi_users_exit"
assert_eq "multiple identitystore matches calls create-account-assignment zero times" "0" "$assignment_calls"

# 19f. --principal-id override skips automatic resolution entirely.
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="arn:aws:iam::424242424242:user/irrelevant"
  PRINCIPAL_ID_OVERRIDE="abc1234567-89abcdef-0123-4567-89ab-cdef01234567"
  step3_permission_set <<< "yes"
) > "$WORKDIR/out-assignment-principal-override.txt" 2>&1
assignment_principal_override_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "--principal-id override exits 0" "0" "$assignment_principal_override_exit"
assert_not_contains "--principal-id override never calls identitystore list-users" "$log_contents" "identitystore list-users"
assert_contains "--principal-id override is used in create-account-assignment" "$log_contents" "abc1234567-89abcdef-0123-4567-89ab-cdef01234567"

# 19g. --principal-id validation: rejects a malformed value.
new_log
run_capture "$WORKDIR/out-principalid-bad.txt" "$SCRIPT" "root@example.org" --principal-id "not valid!" < /dev/null
assert_eq "--principal-id rejects a malformed value" "1" "$LAST_EXIT_CODE"
assert_eq "--principal-id rejects a malformed value, no aws call" "" "$(cat "$FAKE_AWS_LOG")"

new_log
run_capture "$WORKDIR/out-principalid-good.txt" "$SCRIPT" "root@example.org" --principal-id "abc1234567-89abcdef-0123-4567-89ab-cdef01234567" < /dev/null
assert_eq "--principal-id accepts a well-formed value (dry run)" "0" "$LAST_EXIT_CODE"

# 19h. Assignment creation FAILED aborts non-zero with the reason; poll
#      timeout also aborts non-zero (overridable interval/max).
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="$DEFAULT_SSO_ARN"
  FAKE_ASSIGNMENT_STATUS="FAILED" FAKE_ASSIGNMENT_FAILURE_REASON="DUPLICATE_REQUEST" \
    step3_permission_set <<< "yes"
) > "$WORKDIR/out-assignment-failed.txt" 2>&1
assignment_failed_exit=$?
set -e
assert_eq "assignment FAILED aborts non-zero" "1" "$assignment_failed_exit"
assert_contains "assignment FAILED names the reason" "$(cat "$WORKDIR/out-assignment-failed.txt")" "DUPLICATE_REQUEST"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  CALLER_ARN="$DEFAULT_SSO_ARN"
  BOOTSTRAP_ASSIGNMENT_POLL_INTERVAL=0 BOOTSTRAP_ASSIGNMENT_POLL_MAX_ATTEMPTS=2 \
    FAKE_ASSIGNMENT_STATUS="IN_PROGRESS" \
    step3_permission_set <<< "yes"
) > "$WORKDIR/out-assignment-timeout.txt" 2>&1
assignment_timeout_exit=$?
set -e
assert_eq "assignment poll timeout aborts non-zero" "1" "$assignment_timeout_exit"

# =========================================================================
# 20. require_valid_target_account_or_exit guards steps 2 and 3.
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="<NEW_ACCOUNT_ID>"
  step2_ou_and_move < /dev/null
) > "$WORKDIR/out-step2-placeholder.txt" 2>&1
step2_placeholder_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "step2 with a placeholder account id aborts non-zero" "1" "$step2_placeholder_exit"
assert_eq "step2 with a placeholder account id makes no aws call" "" "$log_contents"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="424242424242"
  step3_permission_set < /dev/null
) > "$WORKDIR/out-step3-mgmt.txt" 2>&1
step3_mgmt_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "step3 targeting the management account aborts non-zero" "1" "$step3_mgmt_exit"
assert_eq "step3 targeting the management account makes no aws call" "" "$log_contents"

# =========================================================================
# 21. Step 4: an already-open quota increase request is not duplicated; a
#     failed quota request does not block the step from completing
#     normally (so step 5 still runs in main()).
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  export FAKE_QUOTA_OPEN_REQUEST_ID="case-already-open-1"
  step4_lambda_quota < /dev/null
) > "$WORKDIR/out-quota-open.txt" 2>&1
quota_open_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "open quota request: step4 exits 0" "0" "$quota_open_exit"
assert_not_contains "open quota request: no new request is made" "$log_contents" "service-quotas request-service-quota-increase"
assert_contains "open quota request: mentions the open request" "$(cat "$WORKDIR/out-quota-open.txt")" "case-already-open-1"

new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  export FAKE_QUOTA_REQUEST_EXIT_CODE="1"
  step4_lambda_quota <<< "yes"
  echo "STEP4_RETURNED_NORMALLY"
) > "$WORKDIR/out-quota-failed.txt" 2>&1
quota_failed_exit=$?
set -e
assert_eq "failed quota request: step4 still exits 0 (does not block step 5)" "0" "$quota_failed_exit"
assert_contains "failed quota request: step4 returns normally" "$(cat "$WORKDIR/out-quota-failed.txt")" "STEP4_RETURNED_NORMALLY"
assert_contains "failed quota request: warns but continues" "$(cat "$WORKDIR/out-quota-failed.txt")" "does not block step 5"

# =========================================================================
# 22. Step 5: works from any directory (BOOTSTRAP_INFRA_DIR override);
#     missing infra/node_modules/.bin/cdk stops with the install line and
#     the reconstructed --from-step 5 command; both cdk bootstrap calls
#     carry the real account id and both context values when the fake cdk
#     IS present.
# =========================================================================
new_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  ALERT_EMAIL="root@example.org"
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  BOOTSTRAP_INFRA_DIR="$FAKE_INFRA_WITHOUT_CDK" INFRA_DIR="$FAKE_INFRA_WITHOUT_CDK" \
    step5_cdk_bootstrap < /dev/null
) > "$WORKDIR/out-step5-no-cdk.txt" 2>&1
step5_no_cdk_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "missing infra/node_modules/.bin/cdk exits 0" "0" "$step5_no_cdk_exit"
assert_contains "missing cdk prints the pnpm install line" "$(cat "$WORKDIR/out-step5-no-cdk.txt")" "pnpm --dir $FAKE_INFRA_WITHOUT_CDK install --frozen-lockfile"
assert_contains "missing cdk reconstructs the --from-step 5 command" "$(cat "$WORKDIR/out-step5-no-cdk.txt")" "--from-step 5 --account-id 123456789012"

new_log
new_pnpm_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  ALERT_EMAIL="ops@example.org"
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  INFRA_DIR="$FAKE_INFRA_WITH_CDK" step5_cdk_bootstrap <<< "yes"
) > "$WORKDIR/out-step5-with-cdk.txt" 2>&1
step5_with_cdk_exit=$?
set -e
pnpm_log_contents="$(cat "$FAKE_PNPM_LOG")"
cdk_calls="$(grep -c 'exec cdk bootstrap' <<< "$pnpm_log_contents" || true)"
assert_eq "present cdk: step5 exits 0" "0" "$step5_with_cdk_exit"
assert_eq "present cdk: calls cdk bootstrap exactly twice (two regions)" "2" "$cdk_calls"
assert_contains "present cdk: us-west-2 call carries the real id" "$pnpm_log_contents" "aws://123456789012/us-west-2"
assert_contains "present cdk: us-east-1 call carries the real id" "$pnpm_log_contents" "aws://123456789012/us-east-1"
assert_contains "present cdk: carries -c account=" "$pnpm_log_contents" "-c account=123456789012"
assert_contains "present cdk: carries -c alertEmail=" "$pnpm_log_contents" "-c alertEmail=ops@example.org"

# A region failure exits non-zero and says re-running --from-step 5 is safe.
new_log
new_pnpm_log
set +e
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  NEW_ACCOUNT_ID="123456789012"
  ALERT_EMAIL="root@example.org"
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  export FAKE_PNPM_EXIT_CODE="1"
  INFRA_DIR="$FAKE_INFRA_WITH_CDK" step5_cdk_bootstrap <<< "yes"
) > "$WORKDIR/out-step5-region-fail.txt" 2>&1
step5_region_fail_exit=$?
set -e
assert_eq "cdk bootstrap region failure aborts non-zero" "1" "$step5_region_fail_exit"
assert_contains "cdk bootstrap region failure names the region" "$(cat "$WORKDIR/out-step5-region-fail.txt")" "us-west-2"
assert_contains "cdk bootstrap region failure says re-running --from-step 5 is safe" "$(cat "$WORKDIR/out-step5-region-fail.txt")" "--from-step 5 is safe"

# =========================================================================
# 23. print_rerun_command: the reconstructed command round-trips through
#     `eval set --` to the same arguments (root email, --execute,
#     --from-step N, --account-id, and --alert-email).
# =========================================================================
# shellcheck disable=SC2030,SC2031,SC2034
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ALERT_EMAIL_OVERRIDE="ops@example.org"
  NEW_ACCOUNT_ID="123456789012"
  line="$(print_rerun_command 4)"
  quoted="${line#  \$ }"
  eval "set -- $quoted"
  printf 'ARGS=%s\n' "$*"
) > "$WORKDIR/out-rerun-roundtrip.txt" 2>&1
roundtrip_out="$(cat "$WORKDIR/out-rerun-roundtrip.txt")"
assert_contains "re-run round-trip includes the root email" "$roundtrip_out" "root@example.org"
assert_contains "re-run round-trip includes --execute" "$roundtrip_out" "--execute"
assert_contains "re-run round-trip includes --from-step 4" "$roundtrip_out" "--from-step 4"
assert_contains "re-run round-trip includes --account-id" "$roundtrip_out" "--account-id 123456789012"
assert_contains "re-run round-trip includes --alert-email" "$roundtrip_out" "--alert-email ops@example.org"

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
