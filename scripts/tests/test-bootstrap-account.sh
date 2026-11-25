#!/usr/bin/env bash
#
# Tests for scripts/bootstrap-account.sh. Real AWS is unreachable from
# here: a fake `aws` that only ever answers from canned, in-memory data is
# put first on PATH, AWS_PROFILE is unset, and AWS_CONFIG_FILE /
# AWS_SHARED_CREDENTIALS_FILE point at empty temp files -- so even a bug
# that slipped past the fake would find no real credentials or config to
# use. No network access, no `aws`/`pnpm`/`cdk` command ever reaches a real
# endpoint.
#
# (ROOT_EMAIL / EXECUTE / ACCOUNT_ID_OVERRIDE assignments below are
# consumed by bootstrap-account.sh after it's sourced via the $SCRIPT
# variable, which shellcheck cannot follow -- disabled just below.)
# shellcheck disable=SC2034
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/bootstrap-account.sh"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"

# --- fake aws -----------------------------------------------------------
# Records every invocation (one line per call) to $FAKE_AWS_LOG, then
# answers the small, fixed set of subcommands bootstrap-account.sh issues,
# driven by env vars the test sets beforehand. Anything else is a hard
# failure (so an unexpected real call is caught, not silently ignored).
cat > "$FAKE_BIN/aws" <<'FAKE_AWS_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${FAKE_AWS_LOG:?FAKE_AWS_LOG must be set by the test}"
printf '%s\n' "$*" >> "$FAKE_AWS_LOG"

joined=" $* "

# --- sts get-caller-identity --------------------------------------------
# Controls: FAKE_CALLER_IDENTITY_EXIT_CODE (default 0),
# FAKE_CALLER_IDENTITY_ACCOUNT (default: the real management account id,
# so tests that don't care about this check get a passing default).
if [[ "$joined" == *" sts get-caller-identity "* ]]; then
  if [[ "${FAKE_CALLER_IDENTITY_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for sts get-caller-identity" >&2
    exit "${FAKE_CALLER_IDENTITY_EXIT_CODE}"
  fi
  echo "${FAKE_CALLER_IDENTITY_ACCOUNT:-424242424242}"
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

# --- organizations describe-account (override verification) -----------
# Controls: FAKE_DESCRIBE_ACCOUNT_EXIT_CODE (default 0),
# FAKE_DESCRIBE_ACCOUNT_ROW (if set, used verbatim; otherwise defaults to a
# row that verifies cleanly for whichever --account-id was passed).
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
    printf '%s\tPortolan Tiles\troot@example.org\tACTIVE\n' "$acct_id"
  fi
  exit 0
fi

# --- organizations list-create-account-status (in-progress check) ------
# Controls: FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE (default 0).
if [[ "$joined" == *" organizations list-create-account-status "* ]]; then
  if [[ "${FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for organizations list-create-account-status" >&2
    exit "${FAKE_LIST_CREATE_ACCOUNT_STATUS_EXIT_CODE}"
  fi
  echo "None"
  exit 0
fi

if [[ "$joined" == *" organizations create-account "* ]]; then
  echo "${FAKE_CREATE_ACCOUNT_REQUEST_ID:-car-fake-1}"
  exit 0
fi

if [[ "$joined" == *" organizations describe-create-account-status "* ]]; then
  if [[ "$joined" == *"CreateAccountStatus.State"* ]]; then
    echo "SUCCEEDED"
  elif [[ "$joined" == *"CreateAccountStatus.AccountId"* ]]; then
    echo "${FAKE_CREATED_ACCOUNT_ID:-222222222222}"
  else
    echo "SUCCEEDED"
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

echo "fake aws: unhandled call, failing loudly: $joined" >&2
exit 1
FAKE_AWS_EOF
chmod +x "$FAKE_BIN/aws"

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
#    be named "Portolan Tiles") before being adopted; list-accounts and
#    create-account are never called.
# =========================================================================
new_log
set +e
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
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if printf 'yes\n' | confirm_step "x?"; then echo PASS; else echo FAIL; fi
) > "$WORKDIR/confirm-yes.txt"
assert_eq "confirm_step accepts literal yes" "PASS" "$(cat "$WORKDIR/confirm-yes.txt")"

(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if printf 'no\n' | confirm_step "x?"; then echo FAIL; else echo PASS; fi
) > "$WORKDIR/confirm-no.txt"
assert_eq "confirm_step rejects no" "PASS" "$(cat "$WORKDIR/confirm-no.txt")"

(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if printf '\n' | confirm_step "x?"; then echo FAIL; else echo PASS; fi
) > "$WORKDIR/confirm-empty.txt"
assert_eq "confirm_step rejects empty input" "PASS" "$(cat "$WORKDIR/confirm-empty.txt")"

(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  if confirm_step "x?" < /dev/null; then echo FAIL; else echo PASS; fi
) > "$WORKDIR/confirm-eof.txt"
assert_eq "confirm_step rejects EOF" "PASS" "$(cat "$WORKDIR/confirm-eof.txt")"

# =========================================================================
# 6. Positive control: with no existing account, no override, and stdin
#    answering "yes", step1 DOES call create-account exactly once (proves
#    the fake and the harness aren't just vacuously passing section 3/4
#    because nothing ever gets called).
# =========================================================================
new_log
set +e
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

# =========================================================================
# 10. A failing lookup must abort -- proven directly, not relied on via
#     shell semantics.
# =========================================================================

# 10a. organizations list-accounts exits non-zero -> abort, no create-account.
new_log
set +e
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
#     prints the exact ~/.aws/config block and exits 0 with re-run
#     instructions; existing profile passes through without exiting.
# =========================================================================
new_log
set +e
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
assert_contains "missing workload profile prints the profile block header" "$(cat "$WORKDIR/out-profile-missing.txt")" "[profile portolan-tiles]"
assert_contains "missing workload profile prints the real account id" "$(cat "$WORKDIR/out-profile-missing.txt")" "sso_account_id = 123456789012"
assert_contains "missing workload profile prints the sso session name" "$(cat "$WORKDIR/out-profile-missing.txt")" "sso_session = radiant-earth"
assert_contains "missing workload profile prints the role name" "$(cat "$WORKDIR/out-profile-missing.txt")" "sso_role_name = PortolanTilesAdministrator"
assert_contains "missing workload profile prints the region" "$(cat "$WORKDIR/out-profile-missing.txt")" "region = us-west-2"
assert_contains "missing workload profile says to run sso login" "$(cat "$WORKDIR/out-profile-missing.txt")" "aws sso login --profile portolan-tiles"
assert_contains "missing workload profile says to re-run with --from-step" "$(cat "$WORKDIR/out-profile-missing.txt")" "--from-step 4 --account-id 123456789012"
assert_not_contains "missing workload profile never calls service-quotas" "$log_contents" "service-quotas"

new_log
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  NEW_ACCOUNT_ID="123456789012"
  EXECUTE=true
  export FAKE_CONFIGURE_PROFILES="portolan-tiles"
  require_workload_profile_or_exit < /dev/null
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
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
