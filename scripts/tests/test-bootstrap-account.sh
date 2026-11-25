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

if [[ "$joined" == *" organizations list-accounts "* ]]; then
  if [[ -n "${FAKE_EXISTING_ACCOUNT_ID:-}" ]]; then
    echo "$FAKE_EXISTING_ACCOUNT_ID"
  else
    echo "None"
  fi
  exit 0
fi

if [[ "$joined" == *" organizations list-create-account-status "* ]]; then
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
# 3. An existing account in the canned list-accounts output means
#    create-account is never called (step1, called directly, bypassing the
#    top-level tty gate -- this is step1's own idempotency logic, not the
#    confirmation gate).
# =========================================================================
new_log
set +e
(
  # shellcheck source=/dev/null
  source "$SCRIPT"
  ROOT_EMAIL="root@example.org"
  EXECUTE=true
  ACCOUNT_ID_OVERRIDE=""
  FAKE_EXISTING_ACCOUNT_ID="111111111111" step1_create_account < /dev/null
  echo "NEW_ACCOUNT_ID=$NEW_ACCOUNT_ID" > "$WORKDIR/step1-existing-result.txt"
)
step1_existing_exit=$?
set -e
log_contents="$(cat "$FAKE_AWS_LOG")"
assert_eq "existing-account step1 exits 0" "0" "$step1_existing_exit"
assert_not_contains "existing-account step1 never calls create-account" "$log_contents" "create-account"
assert_contains "existing-account step1 looked up list-accounts" "$log_contents" "list-accounts"
assert_eq "existing-account step1 reuses the found id" "NEW_ACCOUNT_ID=111111111111" "$(cat "$WORKDIR/step1-existing-result.txt")"

# =========================================================================
# 4. --account-id skips the lookup and create-account entirely.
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
assert_eq "--account-id step1 makes no aws call at all" "" "$log_contents"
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
)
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
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
