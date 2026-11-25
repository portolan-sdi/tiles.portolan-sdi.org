#!/usr/bin/env bash
#
# Tests for scripts/cdk.sh. Real AWS is unreachable from here: a fake `aws`
# and a fake `pnpm` that only ever answer from canned, in-memory data are
# put first on PATH, and every AWS_*/PORTOLAN_TILES_PROFILE variable this
# test's own shell might have inherited is unset first -- so even a bug
# that slipped past the fakes would find no real credentials to use.
#
# scripts/cdk.sh resolves infra/ from its own location (${BASH_SOURCE[0]}),
# so each test runs a COPY of the real scripts/cdk.sh placed inside a fake
# repo tree ($FAKE_REPO_WITH_CDK or $FAKE_REPO_WITHOUT_CDK, each with its
# own infra/node_modules/.bin/cdk present or absent) -- this exercises the
# real path-resolution code, not a reimplementation of it, and lets tests
# control deterministically whether the cdk binary "exists" without
# touching the real checkout.
#
# The fake `pnpm` records two things per invocation, to two separate log
# files: the exact argv it received (ARGV log, \x1f-separated so arguments
# containing spaces/quotes round-trip byte-for-byte) and the sorted NAMES
# of every AWS_* variable present in its environment (ENV-NAMES log) --
# never any value. This is how tests confirm credentials reached the child
# without ever capturing (or risking printing) the credential values
# themselves.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CDK_SH_SRC="$REPO_ROOT/scripts/cdk.sh"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"

# --- fake aws -------------------------------------------------------------
# Records every invocation to $FAKE_AWS_LOG. Controls:
#   FAKE_EXPORT_CREDS_EXIT_CODE   (default 0)
#   FAKE_EXPORT_CREDS_OUTPUT      (if set, used verbatim as the entire
#                                  `aws configure export-credentials`
#                                  stdout; if unset, a valid default with
#                                  sentinel values is printed)
#   FAKE_CALLER_IDENTITY_EXIT_CODE (default 0)
#   FAKE_CALLER_ACCOUNT           (default 123456789012)
cat > "$FAKE_BIN/aws" <<'FAKE_AWS_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${FAKE_AWS_LOG:?FAKE_AWS_LOG must be set by the test}"
printf '%s\n' "$*" >> "$FAKE_AWS_LOG"
joined=" $* "

if [[ "$joined" == *" configure export-credentials "* ]]; then
  if [[ "${FAKE_EXPORT_CREDS_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for configure export-credentials" >&2
    exit "${FAKE_EXPORT_CREDS_EXIT_CODE}"
  fi
  if [[ -n "${FAKE_EXPORT_CREDS_OUTPUT+x}" ]]; then
    printf '%s\n' "$FAKE_EXPORT_CREDS_OUTPUT"
  else
    cat <<CREDS
export AWS_ACCESS_KEY_ID=SENTINEL-ACCESS-KEY-VALUE
export AWS_SECRET_ACCESS_KEY=SENTINEL-SECRET-KEY-VALUE
export AWS_SESSION_TOKEN=SENTINEL-SESSION-TOKEN-VALUE
export AWS_CREDENTIAL_EXPIRATION=2026-11-25T12:00:00+00:00
CREDS
  fi
  exit 0
fi

if [[ "$joined" == *" sts get-caller-identity "* ]]; then
  if [[ "${FAKE_CALLER_IDENTITY_EXIT_CODE:-0}" != "0" ]]; then
    echo "fake aws: injected failure for sts get-caller-identity" >&2
    exit "${FAKE_CALLER_IDENTITY_EXIT_CODE}"
  fi
  echo "${FAKE_CALLER_ACCOUNT:-123456789012}"
  exit 0
fi

echo "fake aws: unhandled call, failing loudly: $joined" >&2
exit 1
FAKE_AWS_EOF
chmod +x "$FAKE_BIN/aws"

# --- fake pnpm --------------------------------------------------------------
# Controls: FAKE_PNPM_EXIT_CODE (default 0).
cat > "$FAKE_BIN/pnpm" <<'FAKE_PNPM_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${FAKE_PNPM_ARGV_LOG:?FAKE_PNPM_ARGV_LOG must be set by the test}"
: "${FAKE_PNPM_ENV_LOG:?FAKE_PNPM_ENV_LOG must be set by the test}"
printf '%s\x1f' "$@" > "$FAKE_PNPM_ARGV_LOG"
printf '\n' >> "$FAKE_PNPM_ARGV_LOG"
env | awk -F= '{print $1}' | grep '^AWS_' | sort > "$FAKE_PNPM_ENV_LOG" || true
exit "${FAKE_PNPM_EXIT_CODE:-0}"
FAKE_PNPM_EOF
chmod +x "$FAKE_BIN/pnpm"

# --- make real AWS/pnpm/cdk unreachable, and the test hermetic -------------
export PATH="$FAKE_BIN:$PATH"
unset AWS_PROFILE AWS_DEFAULT_PROFILE AWS_REGION AWS_DEFAULT_REGION \
  AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN \
  AWS_CREDENTIAL_EXPIRATION PORTOLAN_TILES_PROFILE 2>/dev/null || true
export AWS_CONFIG_FILE="$WORKDIR/empty-aws-config"
export AWS_SHARED_CREDENTIALS_FILE="$WORKDIR/empty-aws-credentials"
: > "$AWS_CONFIG_FILE"
: > "$AWS_SHARED_CREDENTIALS_FILE"

new_aws_log() {
  FAKE_AWS_LOG="$WORKDIR/aws-calls-$$-$RANDOM.log"
  : > "$FAKE_AWS_LOG"
  export FAKE_AWS_LOG
}

new_pnpm_logs() {
  FAKE_PNPM_ARGV_LOG="$WORKDIR/pnpm-argv-$$-$RANDOM.log"
  FAKE_PNPM_ENV_LOG="$WORKDIR/pnpm-env-$$-$RANDOM.log"
  : > "$FAKE_PNPM_ARGV_LOG"
  : > "$FAKE_PNPM_ENV_LOG"
  export FAKE_PNPM_ARGV_LOG FAKE_PNPM_ENV_LOG
}

# Fake repo trees: scripts/cdk.sh resolves infra/ from its own location, so
# each copy of it, placed at <tree>/scripts/cdk.sh, resolves <tree>/infra.
FAKE_REPO_WITH_CDK="$WORKDIR/repo-with-cdk"
mkdir -p "$FAKE_REPO_WITH_CDK/scripts" "$FAKE_REPO_WITH_CDK/infra/node_modules/.bin"
cp "$CDK_SH_SRC" "$FAKE_REPO_WITH_CDK/scripts/cdk.sh"
chmod +x "$FAKE_REPO_WITH_CDK/scripts/cdk.sh"
cat > "$FAKE_REPO_WITH_CDK/infra/node_modules/.bin/cdk" <<'FAKE_CDK_EOF'
#!/usr/bin/env bash
exit 0
FAKE_CDK_EOF
chmod +x "$FAKE_REPO_WITH_CDK/infra/node_modules/.bin/cdk"
WRAPPER="$FAKE_REPO_WITH_CDK/scripts/cdk.sh"

FAKE_REPO_WITHOUT_CDK="$WORKDIR/repo-without-cdk"
mkdir -p "$FAKE_REPO_WITHOUT_CDK/scripts" "$FAKE_REPO_WITHOUT_CDK/infra"
cp "$CDK_SH_SRC" "$FAKE_REPO_WITHOUT_CDK/scripts/cdk.sh"
chmod +x "$FAKE_REPO_WITHOUT_CDK/scripts/cdk.sh"
WRAPPER_NO_CDK="$FAKE_REPO_WITHOUT_CDK/scripts/cdk.sh"

SENTINEL_FILE="$WORKDIR/evil-sidefile-cdk-wrapper-test"

# --- tiny test harness ----------------------------------------------------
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

run_capture() {
  local outfile="$1"
  shift
  LAST_EXIT_CODE=0
  "$@" > "$outfile" 2>&1 || LAST_EXIT_CODE=$?
}

# =========================================================================
# 1. Happy path: credentials exported to the child, no --profile passed to
#    cdk, AWS_PROFILE unset in the child, arguments (including ones with
#    spaces and quote characters) passed through byte-for-byte, and (since
#    no account context was given) "-c account=<caller>" is appended.
# =========================================================================
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-happy.txt" "$WRAPPER" deploy DnsStack -c "alertEmail=ops@example.org" \
  "an arg with spaces" 'has"doublequote' "has'singlequote"
assert_eq "happy path exits 0" "0" "$LAST_EXIT_CODE"

expected_argv=$(printf '%s\x1f' "--dir" "$FAKE_REPO_WITH_CDK/infra" "exec" "cdk" \
  "deploy" "DnsStack" "-c" "alertEmail=ops@example.org" \
  "an arg with spaces" 'has"doublequote' "has'singlequote" \
  "-c" "account=123456789012")
assert_eq "happy path: argv reaches pnpm/cdk byte-for-byte, no --profile, account appended" \
  "$expected_argv" "$(cat "$FAKE_PNPM_ARGV_LOG")"

env_names="$(cat "$FAKE_PNPM_ENV_LOG")"
assert_contains "happy path: child env has AWS_ACCESS_KEY_ID" "$env_names" "AWS_ACCESS_KEY_ID"
assert_contains "happy path: child env has AWS_SECRET_ACCESS_KEY" "$env_names" "AWS_SECRET_ACCESS_KEY"
assert_contains "happy path: child env has AWS_SESSION_TOKEN" "$env_names" "AWS_SESSION_TOKEN"
assert_contains "happy path: child env has AWS_CREDENTIAL_EXPIRATION" "$env_names" "AWS_CREDENTIAL_EXPIRATION"
assert_not_contains "happy path: child env has no AWS_PROFILE" "$env_names" "AWS_PROFILE"
assert_not_contains "happy path: child env has no AWS_DEFAULT_PROFILE" "$env_names" "AWS_DEFAULT_PROFILE"

out_contents="$(cat "$WORKDIR/out-happy.txt")"
assert_not_contains "happy path: no credential value in stdout/stderr" "$out_contents" "SENTINEL-ACCESS-KEY-VALUE"
assert_not_contains "happy path: no secret value in stdout/stderr" "$out_contents" "SENTINEL-SECRET-KEY-VALUE"
assert_not_contains "happy path: no session token value in stdout/stderr" "$out_contents" "SENTINEL-SESSION-TOKEN-VALUE"

aws_log_contents="$(cat "$FAKE_AWS_LOG")"
assert_contains "happy path: exports credentials for the default profile" "$aws_log_contents" "configure export-credentials --profile portolan-tiles --format env"
assert_contains "happy path: checks the caller account" "$aws_log_contents" "sts get-caller-identity --query Account --output text"

# =========================================================================
# 2. export-credentials failure: non-zero exit, pnpm never called, message
#    names the login command. No partial run.
# =========================================================================
new_aws_log
new_pnpm_logs
export FAKE_EXPORT_CREDS_EXIT_CODE="1"
run_capture "$WORKDIR/out-export-fail.txt" "$WRAPPER" deploy DnsStack
unset FAKE_EXPORT_CREDS_EXIT_CODE
assert_eq "export-credentials failure exits non-zero" "1" "$LAST_EXIT_CODE"
assert_contains "export-credentials failure names the login command" "$(cat "$WORKDIR/out-export-fail.txt")" "aws sso login --profile portolan-tiles"
assert_eq "export-credentials failure: pnpm never called (argv log empty)" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"

# =========================================================================
# 3. Hostile export-credentials output is refused outright, never eval'd:
#    an unexpected variable, a value with a command substitution, a value
#    with a backtick, and a newline-injected second assignment. In every
#    case: non-zero exit, pnpm never called, and (where a side-effecting
#    payload was embedded) the side-effect file is never created.
# =========================================================================

# 3a. An extra, disallowed variable (PATH) alongside valid credentials.
new_aws_log
new_pnpm_logs
# shellcheck disable=SC2016 # single-quoted on purpose: must NOT expand here
export FAKE_EXPORT_CREDS_OUTPUT='export AWS_ACCESS_KEY_ID=SENTINEL-ACCESS-KEY-VALUE
export PATH=/tmp/evil-cdk-wrapper-test'
run_capture "$WORKDIR/out-hostile-extravar.txt" "$WRAPPER" deploy DnsStack
unset FAKE_EXPORT_CREDS_OUTPUT
assert_eq "hostile output (extra PATH var) refused: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_eq "hostile output (extra PATH var): pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"

# 3b. A value containing a command substitution.
new_aws_log
new_pnpm_logs
rm -f "$SENTINEL_FILE"
# shellcheck disable=SC2016 # single-quoted on purpose: must NOT expand here
export FAKE_EXPORT_CREDS_OUTPUT='export AWS_ACCESS_KEY_ID=SENTINEL-ACCESS-KEY-VALUE
export AWS_SESSION_TOKEN=abc$(touch '"$SENTINEL_FILE"')def'
run_capture "$WORKDIR/out-hostile-subshell.txt" "$WRAPPER" deploy DnsStack
unset FAKE_EXPORT_CREDS_OUTPUT
assert_eq "hostile output (command substitution) refused: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_eq "hostile output (command substitution): pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"
if [[ -e "$SENTINEL_FILE" ]]; then
  fail "hostile output (command substitution): nothing evaluated (side-effect file must not exist)"
else
  ok "hostile output (command substitution): nothing evaluated (side-effect file does not exist)"
fi

# 3c. A value containing a backtick command substitution.
new_aws_log
new_pnpm_logs
rm -f "$SENTINEL_FILE"
# shellcheck disable=SC2016 # single-quoted on purpose: must NOT expand here
export FAKE_EXPORT_CREDS_OUTPUT='export AWS_ACCESS_KEY_ID=SENTINEL-ACCESS-KEY-VALUE
export AWS_SESSION_TOKEN=abc`touch '"$SENTINEL_FILE"'`def'
run_capture "$WORKDIR/out-hostile-backtick.txt" "$WRAPPER" deploy DnsStack
unset FAKE_EXPORT_CREDS_OUTPUT
assert_eq "hostile output (backtick) refused: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_eq "hostile output (backtick): pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"
if [[ -e "$SENTINEL_FILE" ]]; then
  fail "hostile output (backtick): nothing evaluated (side-effect file must not exist)"
else
  ok "hostile output (backtick): nothing evaluated (side-effect file does not exist)"
fi

# 3d. A newline-injected second assignment smuggling in an extra variable.
new_aws_log
new_pnpm_logs
PATH_BEFORE="$PATH"
# shellcheck disable=SC2016 # single-quoted on purpose: must NOT expand here
export FAKE_EXPORT_CREDS_OUTPUT='export AWS_ACCESS_KEY_ID=SENTINEL-ACCESS-KEY-VALUE
export PATH=/tmp/evil-cdk-wrapper-test-newline'
run_capture "$WORKDIR/out-hostile-newline.txt" "$WRAPPER" deploy DnsStack
unset FAKE_EXPORT_CREDS_OUTPUT
assert_eq "hostile output (newline-injected PATH) refused: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_eq "hostile output (newline-injected PATH): pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"
assert_eq "hostile output (newline-injected PATH): this process's own PATH is unchanged" "$PATH_BEFORE" "$PATH"

# =========================================================================
# 4. Account mismatch is refused: via -c account=, via --context=account=,
#    and via an aws://<account>/<region> argument. pnpm never called.
# =========================================================================

# 4a. -c account=<mismatched>
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-mismatch-c.txt" "$WRAPPER" bootstrap "aws://123456789012/us-west-2" -c "account=999999999999"
assert_eq "account mismatch via -c account= refused" "1" "$LAST_EXIT_CODE"
assert_eq "account mismatch via -c account=: pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"
assert_contains "account mismatch via -c account=: shows both accounts" "$(cat "$WORKDIR/out-mismatch-c.txt")" "999999999999"
assert_contains "account mismatch via -c account=: shows the caller's account" "$(cat "$WORKDIR/out-mismatch-c.txt")" "123456789012"

# 4b. --context=account=<mismatched>
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-mismatch-contexteq.txt" "$WRAPPER" bootstrap --context=account=999999999999
assert_eq "account mismatch via --context=account= refused" "1" "$LAST_EXIT_CODE"
assert_eq "account mismatch via --context=account=: pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"
assert_contains "account mismatch via --context=account=: shows both accounts" "$(cat "$WORKDIR/out-mismatch-contexteq.txt")" "999999999999"

# 4c. aws://<mismatched>/<region>
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-mismatch-awsuri.txt" "$WRAPPER" bootstrap "aws://999999999999/us-west-2"
assert_eq "account mismatch via aws:// refused" "1" "$LAST_EXIT_CODE"
assert_eq "account mismatch via aws://: pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"
assert_contains "account mismatch via aws://: shows both accounts" "$(cat "$WORKDIR/out-mismatch-awsuri.txt")" "999999999999"

# 4d. An explicit, matching account is passed through unchanged (not
#     duplicated with an auto-appended one).
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-match.txt" "$WRAPPER" bootstrap "aws://123456789012/us-west-2" -c "account=123456789012"
assert_eq "matching explicit account exits 0" "0" "$LAST_EXIT_CODE"
expected_match_argv=$(printf '%s\x1f' "--dir" "$FAKE_REPO_WITH_CDK/infra" "exec" "cdk" \
  "bootstrap" "aws://123456789012/us-west-2" "-c" "account=123456789012")
assert_eq "matching explicit account: not duplicated" "$expected_match_argv" "$(cat "$FAKE_PNPM_ARGV_LOG")"

# =========================================================================
# 5. Missing infra/node_modules/.bin/cdk: prints the install line and
#    exits 1, before ever calling aws or pnpm.
# =========================================================================
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-no-cdk.txt" "$WRAPPER_NO_CDK" deploy DnsStack
assert_eq "missing cdk binary exits 1" "1" "$LAST_EXIT_CODE"
assert_contains "missing cdk binary prints the install line" "$(cat "$WORKDIR/out-no-cdk.txt")" "pnpm --dir $FAKE_REPO_WITHOUT_CDK/infra install --frozen-lockfile"
assert_eq "missing cdk binary: no aws call made" "" "$(cat "$FAKE_AWS_LOG")"
assert_eq "missing cdk binary: pnpm never called" "" "$(cat "$FAKE_PNPM_ARGV_LOG")"

# =========================================================================
# 6. --profile and $PORTOLAN_TILES_PROFILE are both respected, with the
#    --profile flag (first argument pair) taking precedence.
# =========================================================================
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-profile-flag.txt" "$WRAPPER" --profile other-profile deploy DnsStack
assert_eq "--profile flag: exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "--profile flag: used for export-credentials" "$(cat "$FAKE_AWS_LOG")" "configure export-credentials --profile other-profile --format env"

new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-profile-env.txt" env PORTOLAN_TILES_PROFILE="env-profile" "$WRAPPER" deploy DnsStack
assert_eq "PORTOLAN_TILES_PROFILE env var: exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "PORTOLAN_TILES_PROFILE env var: used for export-credentials" "$(cat "$FAKE_AWS_LOG")" "configure export-credentials --profile env-profile --format env"

new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-profile-both.txt" env PORTOLAN_TILES_PROFILE="env-profile" "$WRAPPER" --profile flag-profile deploy DnsStack
assert_eq "--profile flag overrides PORTOLAN_TILES_PROFILE: exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "--profile flag overrides PORTOLAN_TILES_PROFILE" "$(cat "$FAKE_AWS_LOG")" "configure export-credentials --profile flag-profile --format env"

# =========================================================================
# 7. No credential value ever appears in stdout/stderr, including when run
#    under `bash -x` (which would otherwise trace the captured values).
# =========================================================================
new_aws_log
new_pnpm_logs
bash -x "$WRAPPER" deploy DnsStack > "$WORKDIR/out-xtrace.txt" 2>&1
xtrace_exit=$?
assert_eq "bash -x run exits 0" "0" "$xtrace_exit"
xtrace_contents="$(cat "$WORKDIR/out-xtrace.txt")"
assert_not_contains "bash -x: no access key value" "$xtrace_contents" "SENTINEL-ACCESS-KEY-VALUE"
assert_not_contains "bash -x: no secret key value" "$xtrace_contents" "SENTINEL-SECRET-KEY-VALUE"
assert_not_contains "bash -x: no session token value" "$xtrace_contents" "SENTINEL-SESSION-TOKEN-VALUE"

# =========================================================================
# 8. --help and no arguments both print usage; --help exits 0.
# =========================================================================
new_aws_log
new_pnpm_logs
run_capture "$WORKDIR/out-noargs.txt" "$WRAPPER"
assert_eq "no arguments exits non-zero" "1" "$LAST_EXIT_CODE"
assert_contains "no arguments prints usage" "$(cat "$WORKDIR/out-noargs.txt")" "Usage:"
assert_eq "no arguments: no aws call made" "" "$(cat "$FAKE_AWS_LOG")"

new_aws_log
run_capture "$WORKDIR/out-help.txt" "$WRAPPER" --help
assert_eq "--help exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "--help prints usage" "$(cat "$WORKDIR/out-help.txt")" "Usage:"
assert_eq "--help: no aws call made" "" "$(cat "$FAKE_AWS_LOG")"

new_aws_log
run_capture "$WORKDIR/out-h.txt" "$WRAPPER" -h
assert_eq "-h exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "-h prints usage" "$(cat "$WORKDIR/out-h.txt")" "Usage:"

new_aws_log
run_capture "$WORKDIR/out-profile-help.txt" "$WRAPPER" --profile other --help
assert_eq "--profile other --help exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "--profile other --help prints usage" "$(cat "$WORKDIR/out-profile-help.txt")" "Usage:"

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
