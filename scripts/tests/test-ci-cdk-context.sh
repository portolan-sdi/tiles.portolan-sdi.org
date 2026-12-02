#!/usr/bin/env bash
#
# Tests for scripts/ci-cdk-context.sh: the script that builds the -c/--
# context arguments EVERY `cdk deploy` step in .github/workflows/deploy.yml
# must pass (see that script's own header comment, and
# .superpowers/sdd/2026-11-25-phase-1-vector-basemaps/deploy-context-brief.md
# for the incident it fixes).
#
# No network access, no `aws`/`cdk` ever invoked: the script under test
# only reads environment variables and prints to stdout/stderr.
#
# Each test runs the script in a subshell with only that test's
# environment variables exported (`env -i ... "$SCRIPT"`, listing every
# variable explicitly), so one test's environment can never leak into
# another's and so the script's own behavior under a *clean* environment
# (no ambient AWS_ACCOUNT_ID etc. from this test runner's own shell) is
# what gets exercised.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/ci-cdk-context.sh"
DEPLOY_YML="$REPO_ROOT/.github/workflows/deploy.yml"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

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
    fail "$desc (did not find [$needle] in [$haystack])"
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

# Runs the script under a deliberately minimal environment: only the
# listed VAR=value pairs (any number, including zero) plus PATH, nothing
# this test runner's own shell might otherwise have set. Captures stdout
# and stderr separately, and the exit code, into LAST_*.
run_script() {
  local outfile="$WORKDIR/out" errfile="$WORKDIR/err"
  LAST_EXIT_CODE=0
  env -i PATH="$PATH" "$@" "$SCRIPT" >"$outfile" 2>"$errfile" || LAST_EXIT_CODE=$?
  LAST_STDOUT="$(cat "$outfile")"
  LAST_STDERR="$(cat "$errfile")"
}

# Reads $1 (one argument per line, as the script prints it) into the
# global array RESULT_ARGS, the exact way deploy.yml's own steps do: a
# plain `while read` loop over a captured variable, no re-splitting, no
# eval. `|| [ -n "$arg" ]` picks up a final line with no trailing newline.
split_into_args() {
  RESULT_ARGS=()
  local arg
  while IFS= read -r arg || [ -n "$arg" ]; do
    RESULT_ARGS+=("$arg")
  done <<< "$1"
}

# =========================================================================
# 1. All set (required + both optional): exact expected argument list.
# =========================================================================
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH="../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip" \
  GATEWAY_RESERVED_CONCURRENCY=50 \
  RATE_LIMIT_ACTION=count

assert_eq "all-set: exits 0" "0" "$LAST_EXIT_CODE"
split_into_args "$LAST_STDOUT"
EXPECTED_ALL_SET=(
  -c "account=123456789012"
  -c "alertEmail=ops@example.org"
  -c "gatewayAssetPath=../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip"
  -c "gatewayReservedConcurrency=50"
  -c "rateLimitAction=count"
)
if [[ "${#RESULT_ARGS[@]}" -eq "${#EXPECTED_ALL_SET[@]}" ]]; then
  all_match=1
  for ((i = 0; i < ${#EXPECTED_ALL_SET[@]}; i++)); do
    if [[ "${RESULT_ARGS[$i]}" != "${EXPECTED_ALL_SET[$i]}" ]]; then
      all_match=0
    fi
  done
  assert_eq "all-set: argument list matches exactly" "1" "$all_match"
else
  fail "all-set: argument list matches exactly (expected ${#EXPECTED_ALL_SET[@]} args, got ${#RESULT_ARGS[@]})"
fi
assert_eq "all-set: stderr is empty" "" "$LAST_STDERR"

# =========================================================================
# 2. Optional unset: only the three required -c pairs, nothing else.
# =========================================================================
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH="../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip"

assert_eq "optional-unset: exits 0" "0" "$LAST_EXIT_CODE"
split_into_args "$LAST_STDOUT"
assert_eq "optional-unset: exactly 6 arguments (3 required pairs)" "6" "${#RESULT_ARGS[@]}"
assert_not_contains "optional-unset: no gatewayReservedConcurrency" "$LAST_STDOUT" "gatewayReservedConcurrency"
assert_not_contains "optional-unset: no rateLimitAction" "$LAST_STDOUT" "rateLimitAction"

# =========================================================================
# 3. Optional set but empty: same as unset -- never becomes "-c key=" with
#    an empty value (which would coerce to 0 / override the default).
# =========================================================================
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH="../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip" \
  GATEWAY_RESERVED_CONCURRENCY="" \
  RATE_LIMIT_ACTION=""

assert_eq "optional-empty: exits 0" "0" "$LAST_EXIT_CODE"
split_into_args "$LAST_STDOUT"
assert_eq "optional-empty: exactly 6 arguments" "6" "${#RESULT_ARGS[@]}"
assert_not_contains "optional-empty: no gatewayReservedConcurrency" "$LAST_STDOUT" "gatewayReservedConcurrency"
assert_not_contains "optional-empty: no rateLimitAction" "$LAST_STDOUT" "rateLimitAction"

# =========================================================================
# 4. Each required variable missing (one at a time): exits non-zero,
#    stderr names exactly that variable, stdout is empty.
# =========================================================================
run_script \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH="../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip"
assert_eq "missing AWS_ACCOUNT_ID: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_contains "missing AWS_ACCOUNT_ID: stderr names it" "$LAST_STDERR" "AWS_ACCOUNT_ID"
assert_eq "missing AWS_ACCOUNT_ID: stdout is empty" "" "$LAST_STDOUT"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  GATEWAY_ASSET_PATH="../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip"
assert_eq "missing ALERT_EMAIL: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_contains "missing ALERT_EMAIL: stderr names it" "$LAST_STDERR" "ALERT_EMAIL"
assert_eq "missing ALERT_EMAIL: stdout is empty" "" "$LAST_STDOUT"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org"
assert_eq "missing GATEWAY_ASSET_PATH: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_contains "missing GATEWAY_ASSET_PATH: stderr names it" "$LAST_STDERR" "GATEWAY_ASSET_PATH"
assert_eq "missing GATEWAY_ASSET_PATH: stdout is empty" "" "$LAST_STDOUT"

# Empty (not just unset) required variables are refused the same way.
run_script \
  AWS_ACCOUNT_ID="" \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH="../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip"
assert_eq "empty AWS_ACCOUNT_ID: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_contains "empty AWS_ACCOUNT_ID: stderr names it" "$LAST_STDERR" "AWS_ACCOUNT_ID"

# =========================================================================
# 5. Values with spaces and shell metacharacters are passed through as a
#    single, untouched argument -- round-tripped exactly the way
#    deploy.yml's own steps consume this script's output -- and nothing in
#    them is ever split or executed.
# =========================================================================
HOSTILE_EMAIL="ops team <ops@example.org>; ; \$(touch $WORKDIR/pwned-subst) \`touch $WORKDIR/pwned-backtick\`"
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="$HOSTILE_EMAIL" \
  GATEWAY_ASSET_PATH="a path/with spaces/and \"quotes\".zip"
assert_eq "hostile values: exits 0" "0" "$LAST_EXIT_CODE"
split_into_args "$LAST_STDOUT"
assert_eq "hostile values: alertEmail argument round-trips byte-for-byte" \
  "alertEmail=$HOSTILE_EMAIL" "${RESULT_ARGS[3]}"
assert_eq "hostile values: gatewayAssetPath argument round-trips byte-for-byte" \
  'gatewayAssetPath=a path/with spaces/and "quotes".zip' "${RESULT_ARGS[5]}"
assert_eq "hostile values: no file created by an embedded \$(...)" \
  "0" "$( [ -e "$WORKDIR/pwned-subst" ] && echo 1 || echo 0 )"
assert_eq "hostile values: no file created by an embedded \`...\`" \
  "0" "$( [ -e "$WORKDIR/pwned-backtick" ] && echo 1 || echo 0 )"

# =========================================================================
# 6. --help / -h print usage and exit 0, same style as the other scripts
#    in this directory.
# =========================================================================
"$SCRIPT" --help >"$WORKDIR/help.txt" 2>&1
help_exit=$?
assert_eq "--help exits 0" "0" "$help_exit"
assert_contains "--help prints usage" "$(cat "$WORKDIR/help.txt")" "Usage:"

"$SCRIPT" -h >"$WORKDIR/h.txt" 2>&1
h_exit=$?
assert_eq "-h exits 0" "0" "$h_exit"
assert_contains "-h prints usage" "$(cat "$WORKDIR/h.txt")" "Usage:"

# =========================================================================
# 7. Every `cdk deploy` step in deploy.yml uses this script (so a future
#    step can't forget and silently regress to the original incident).
#    Parses the workflow by step (a line matching `- name:` at any
#    indentation starts a new step), and fails if any step's accumulated
#    text contains an actual `cdk deploy` invocation (matched as "exec cdk
#    deploy", the exact command text every real invocation in this
#    workflow uses -- not just any mention of the words "cdk deploy",
#    which also appears in the job's own display `name:` ("build gateway,
#    cdk deploy") and in prose ("required for every cdk deploy step
#    below")) without also containing "ci-cdk-context.sh".
# =========================================================================
check_deploy_yml_steps() {
  local file="$1"
  local step_name="(preamble)"
  local block=""
  local bad=0
  local line

  check_block() {
    if [[ "$block" == *"exec cdk deploy"* ]] && [[ "$block" != *"ci-cdk-context.sh"* ]]; then
      echo "deploy.yml step \"$step_name\" runs \`cdk deploy\` without using scripts/ci-cdk-context.sh" >&2
      bad=1
    fi
  }

  while IFS= read -r line; do
    case "$line" in
      *"- name:"*)
        check_block
        step_name="${line#*- name:}"
        step_name="${step_name# }"
        block=""
        ;;
    esac
    block="$block"$'\n'"$line"
  done < "$file"
  check_block
  return "$bad"
}

if check_deploy_yml_steps "$DEPLOY_YML" 2>"$WORKDIR/deploy-yml-check.txt"; then
  ok "every cdk deploy step in deploy.yml uses scripts/ci-cdk-context.sh"
else
  fail "every cdk deploy step in deploy.yml uses scripts/ci-cdk-context.sh: $(cat "$WORKDIR/deploy-yml-check.txt")"
fi

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
