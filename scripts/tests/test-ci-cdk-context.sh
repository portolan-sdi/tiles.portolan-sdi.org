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

assert_nonempty() {
  local desc="$1" actual="$2"
  if [[ -n "$actual" ]]; then
    ok "$desc"
  else
    fail "$desc (was empty)"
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
assert_nonempty "all-set: stdout is non-empty on a successful (exit 0) run" "$LAST_STDOUT"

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
# Invariant: a successful (exit 0) run is never empty-handed -- there are
# always at least the three required -c pairs to print.
assert_nonempty "optional-unset: stdout is non-empty on a successful run" "$LAST_STDOUT"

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
# 7. A value containing a newline or carriage return is refused (the
#    one-argument-per-line protocol can't represent it): non-zero exit,
#    stderr names only the VARIABLE, stdout stays empty, and the value
#    itself never appears in stderr. Covers a required variable
#    (ALERT_EMAIL) and an optional one (GATEWAY_RESERVED_CONCURRENCY), in
#    trailing-newline, embedded-newline, and bare-CR forms.
# =========================================================================
check_newline_rejected() {
  local desc="$1"
  assert_eq "$desc: exits non-zero" "1" "$LAST_EXIT_CODE"
  assert_eq "$desc: stdout is empty" "" "$LAST_STDOUT"
  assert_not_contains "$desc: stderr does not contain the rejected value" "$LAST_STDERR" "$NEWLINE_TEST_VALUE_MARKER"
}

# --- required variable (ALERT_EMAIL) ---
NEWLINE_TEST_VALUE_MARKER="ops@example.org"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org"$'\n' \
  GATEWAY_ASSET_PATH=y
check_newline_rejected "required var, trailing newline"
assert_contains "required var, trailing newline: stderr names ALERT_EMAIL" "$LAST_STDERR" "ALERT_EMAIL"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org"$'\n'"EVIL" \
  GATEWAY_ASSET_PATH=y
check_newline_rejected "required var, embedded newline"
assert_contains "required var, embedded newline: stderr names ALERT_EMAIL" "$LAST_STDERR" "ALERT_EMAIL"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org"$'\r' \
  GATEWAY_ASSET_PATH=y
check_newline_rejected "required var, bare CR"
assert_contains "required var, bare CR: stderr names ALERT_EMAIL" "$LAST_STDERR" "ALERT_EMAIL"

# --- optional variable (GATEWAY_RESERVED_CONCURRENCY) ---
NEWLINE_TEST_VALUE_MARKER="50"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_RESERVED_CONCURRENCY="50"$'\n'
check_newline_rejected "optional var, trailing newline"
assert_contains "optional var, trailing newline: stderr names GATEWAY_RESERVED_CONCURRENCY" "$LAST_STDERR" "GATEWAY_RESERVED_CONCURRENCY"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_RESERVED_CONCURRENCY="50"$'\n'"0"
check_newline_rejected "optional var, embedded newline"
assert_contains "optional var, embedded newline: stderr names GATEWAY_RESERVED_CONCURRENCY" "$LAST_STDERR" "GATEWAY_RESERVED_CONCURRENCY"

run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_RESERVED_CONCURRENCY="50"$'\r'
check_newline_rejected "optional var, bare CR"
assert_contains "optional var, bare CR: stderr names GATEWAY_RESERVED_CONCURRENCY" "$LAST_STDERR" "GATEWAY_RESERVED_CONCURRENCY"

# A clean value (no newline/CR) is unaffected by this check.
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_RESERVED_CONCURRENCY=50
assert_eq "clean optional value still exits 0" "0" "$LAST_EXIT_CODE"

# =========================================================================
# 7b. New optional context (D4, multi-region gateway plan): GATEWAY_ROUTING,
#     added only when set and non-empty -- same pattern as
#     GATEWAY_RESERVED_CONCURRENCY / RATE_LIMIT_ACTION above.
#
#     Review fix round 1, R1 (controller ruling): gatewayRegions has
#     exactly one source, the committed infra/cdk.json -- this script
#     deliberately does NOT read a GATEWAY_REGIONS variable. Section 8
#     below asserts neither workflow file mentions GATEWAY_REGIONS again.
# =========================================================================

# Unset: the argument does not appear (cdk.json's own default wins).
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y
assert_eq "gatewayRouting unset: exits 0" "0" "$LAST_EXIT_CODE"
assert_not_contains "gatewayRouting unset: no gatewayRouting" "$LAST_STDOUT" "gatewayRouting"
assert_not_contains "gatewayRouting unset: no gatewayRegions ever" "$LAST_STDOUT" "gatewayRegions"

# GATEWAY_ROUTING="off" -> "-c" then "gatewayRouting=off".
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_ROUTING="off"
assert_eq "GATEWAY_ROUTING set: exits 0" "0" "$LAST_EXIT_CODE"
split_into_args "$LAST_STDOUT"
assert_eq "GATEWAY_ROUTING set: exactly 8 arguments" "8" "${#RESULT_ARGS[@]}"
assert_eq "GATEWAY_ROUTING set: -c flag at index 6" "-c" "${RESULT_ARGS[6]:-}"
assert_eq "GATEWAY_ROUTING set: gatewayRouting=off at index 7" \
  "gatewayRouting=off" "${RESULT_ARGS[7]:-}"

# A value containing a newline is refused the same way as every other
# variable: non-zero exit, stderr names only the VARIABLE, stdout stays
# empty.
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_ROUTING="off"$'\n'
assert_eq "GATEWAY_ROUTING newline: exits non-zero" "1" "$LAST_EXIT_CODE"
assert_eq "GATEWAY_ROUTING newline: stdout is empty" "" "$LAST_STDOUT"
assert_contains "GATEWAY_ROUTING newline: stderr names GATEWAY_ROUTING" "$LAST_STDERR" "GATEWAY_ROUTING"

# A stray GATEWAY_REGIONS in the environment (e.g. left over from an
# operator's shell) must be silently ignored -- this script has no code
# path that reads it at all.
run_script \
  AWS_ACCOUNT_ID=123456789012 \
  ALERT_EMAIL="ops@example.org" \
  GATEWAY_ASSET_PATH=y \
  GATEWAY_REGIONS="us-west-2,eu-central-1"
assert_eq "stray GATEWAY_REGIONS: exits 0" "0" "$LAST_EXIT_CODE"
assert_not_contains "stray GATEWAY_REGIONS: never emitted as context" "$LAST_STDOUT" "gatewayRegions"

# =========================================================================
# 8. Every `cdk deploy` invocation in EVERY workflow under
#    .github/workflows/ uses this script correctly (so a future step
#    can't forget and silently regress to the original incident, and so a
#    step that calls the script but ALSO hard-codes its own -c/--context
#    flags, or a deploy line written as `npx cdk deploy ...` / split
#    across a line continuation, can't slip past the guard either).
#
#    check_workflow_file() is the guard, structured as a function taking
#    a file path precisely so the fixtures below exercise the same code
#    that checks the real workflows.
#
#    Parsing: tracks YAML `run:` block scalars by indentation (so only
#    actual shell-script text is ever considered -- not a job's own
#    display `name:` field, e.g. "build gateway, cdk deploy", and not an
#    `env:` block), joins backslash line-continuations within that shell
#    text into logical lines (so `cdk \` + `  deploy Foo` is still
#    recognized as one `cdk deploy` invocation), and skips `#` comments
#    and `echo ...` lines (prose, not invocations -- e.g. "required for
#    every cdk deploy step below" in an error message). Every remaining
#    logical line matching `cdk` immediately followed by `deploy` as a
#    word (`\bcdk[[:space:]]+deploy\b` -- matches a bare `cdk deploy`,
#    `pnpm exec cdk deploy`, `npx cdk deploy`, or any other prefix) must,
#    within its own step: pass `"${args[@]}"`, carry no hard-coded `-c`/
#    `--context` flag of its own, and have that step's own script read
#    `args` from a call to `ci-cdk-context.sh`.
# =========================================================================
check_workflow_file() {
  local file="$1"
  local step_name="(preamble)"
  local shell_text=""
  local in_run=0
  local run_indent=-1
  local bad=0
  local line indent trimmed

  count_leading_spaces() {
    local s="$1" n=0
    while [ "${s:$n:1}" = " " ]; do
      n=$((n + 1))
    done
    printf '%s' "$n"
  }

  check_step() {
    local name="$1" text="$2"
    if [ -z "$text" ]; then
      return 0
    fi
    local has_script=0
    if [[ "$text" == *"ci-cdk-context.sh"* ]]; then
      has_script=1
    fi

    # Join backslash line-continuations into logical lines.
    local joined=() cur="" jline
    while IFS= read -r jline || [ -n "$jline" ]; do
      if [ -n "$cur" ]; then
        jline="$cur $jline"
        cur=""
      fi
      case "$jline" in
        *\\) cur="${jline%\\}" ;;
        *) joined+=("$jline") ;;
      esac
    done <<< "$text"
    if [ -n "$cur" ]; then
      joined+=("$cur")
    fi

    local l ltrim step_bad=0
    for l in "${joined[@]}"; do
      ltrim="${l#"${l%%[![:space:]]*}"}"
      case "$ltrim" in
        "#"* | "echo "* | "echo")
          continue
          ;;
      esac
      if printf '%s' "$l" | grep -qE '\bcdk[[:space:]]+deploy\b'; then
        local has_args=0 has_flag=0
        # shellcheck disable=SC2016 # literal text to match, not expansion
        local args_literal='"${args[@]}"'
        if [[ "$l" == *"$args_literal"* ]]; then
          has_args=1
        fi
        if printf '%s' "$l" | grep -qE '(^|[[:space:]])(-c|--context)([[:space:]]|=|$)'; then
          has_flag=1
        fi
        if [ "$has_args" -ne 1 ] || [ "$has_flag" -eq 1 ] || [ "$has_script" -ne 1 ]; then
          echo "$file: step \"$name\" has a cdk deploy invocation not using scripts/ci-cdk-context.sh correctly: [$l]" >&2
          step_bad=1
        fi
      fi
    done
    return "$step_bad"
  }

  while IFS= read -r line || [ -n "$line" ]; do
    indent="$(count_leading_spaces "$line")"
    if [ "$in_run" -eq 1 ]; then
      if [[ -n "${line//[[:space:]]/}" ]] && [ "$indent" -le "$run_indent" ]; then
        in_run=0
        # Falls through: this line belongs to whatever comes next
        # (another step boundary, another `run:` key, or plain YAML),
        # not to the block scalar that just ended.
      else
        shell_text="$shell_text"$'\n'"$line"
        continue
      fi
    fi

    case "$line" in
      *"- name:"*)
        check_step "$step_name" "$shell_text" || bad=1
        step_name="${line#*- name:}"
        step_name="${step_name# }"
        shell_text=""
        ;;
    esac

    trimmed="${line#"${line%%[![:space:]]*}"}"
    case "$trimmed" in
      "run: |"* | "run: >"*)
        in_run=1
        run_indent="$indent"
        ;;
      "run: "*)
        shell_text="$shell_text"$'\n'"${trimmed#run: }"
        ;;
    esac
  done < "$file"
  check_step "$step_name" "$shell_text" || bad=1
  return "$bad"
}

# --- fixtures: each must be FLAGGED (check_workflow_file exits non-zero) ---

FIXTURE_BYPASS_A="$WORKDIR/fixture-bypass-a.yml"
cat > "$FIXTURE_BYPASS_A" <<'FIXTURE_EOF'
jobs:
  deploy:
    steps:
      - name: Deploy BadStackA
        run: |
          context_args="$(../scripts/ci-cdk-context.sh)"
          args=()
          while IFS= read -r arg || [ -n "$arg" ]; do
            args+=("$arg")
          done <<< "$context_args"
          pnpm exec cdk deploy BadStackA --require-approval never -c account=123456789012 "${args[@]}"
FIXTURE_EOF
if check_workflow_file "$FIXTURE_BYPASS_A" 2>/dev/null; then
  fail "bypass (a) [hard-coded -c alongside args] is caught"
else
  ok "bypass (a) [hard-coded -c alongside args] is caught"
fi

FIXTURE_BYPASS_B="$WORKDIR/fixture-bypass-b.yml"
cat > "$FIXTURE_BYPASS_B" <<'FIXTURE_EOF'
jobs:
  deploy:
    steps:
      - name: Deploy BadStackB
        run: |
          npx cdk deploy BadStackB --require-approval never -c account=123456789012 -c alertEmail="$ALERT_EMAIL"
FIXTURE_EOF
if check_workflow_file "$FIXTURE_BYPASS_B" 2>/dev/null; then
  fail "bypass (b) [npx cdk deploy, no script/args at all] is caught"
else
  ok "bypass (b) [npx cdk deploy, no script/args at all] is caught"
fi

FIXTURE_CONTINUATION="$WORKDIR/fixture-continuation.yml"
cat > "$FIXTURE_CONTINUATION" <<'FIXTURE_EOF'
jobs:
  deploy:
    steps:
      - name: Deploy BadStackContinuation
        run: |
          npx cdk \
            deploy BadStackContinuation --require-approval never \
            -c account=123456789012
FIXTURE_EOF
if check_workflow_file "$FIXTURE_CONTINUATION" 2>/dev/null; then
  fail "continuation-line form [cdk/deploy split across a line continuation] is caught"
else
  ok "continuation-line form [cdk/deploy split across a line continuation] is caught"
fi

FIXTURE_SECOND_FILE="$WORKDIR/fixture-second-workflow.yml"
cat > "$FIXTURE_SECOND_FILE" <<'FIXTURE_EOF'
name: Some Other Workflow
jobs:
  other:
    steps:
      - name: Unexpected deploy
        run: |
          cdk deploy StrayStack
FIXTURE_EOF
if check_workflow_file "$FIXTURE_SECOND_FILE" 2>/dev/null; then
  fail "a stray cdk deploy in a SECOND, unrelated workflow file is caught"
else
  ok "a stray cdk deploy in a SECOND, unrelated workflow file is caught"
fi

# --- control: a compliant fixture must NOT be flagged ---
FIXTURE_GOOD="$WORKDIR/fixture-good.yml"
cat > "$FIXTURE_GOOD" <<'FIXTURE_EOF'
jobs:
  deploy:
    steps:
      - name: Deploy GoodStack
        run: |
          context_args="$(../scripts/ci-cdk-context.sh)"
          args=()
          while IFS= read -r arg || [ -n "$arg" ]; do
            args+=("$arg")
          done <<< "$context_args"
          pnpm exec cdk deploy GoodStack --require-approval never "${args[@]}"
FIXTURE_EOF
if check_workflow_file "$FIXTURE_GOOD" 2>"$WORKDIR/fixture-good-err.txt"; then
  ok "a compliant fixture is not flagged"
else
  fail "a compliant fixture is not flagged: $(cat "$WORKDIR/fixture-good-err.txt")"
fi

# --- the real workflows: every file under .github/workflows/, not just
#     deploy.yml, must pass. ---
WORKFLOWS_DIR="$REPO_ROOT/.github/workflows"
real_bad=0
real_err="$WORKDIR/real-workflows-err.txt"
: > "$real_err"
for real_file in "$WORKFLOWS_DIR"/*.yml "$WORKFLOWS_DIR"/*.yaml; do
  [ -e "$real_file" ] || continue
  if ! check_workflow_file "$real_file" 2>>"$real_err"; then
    real_bad=1
  fi
done
if [ "$real_bad" -eq 0 ]; then
  ok "every real workflow file under .github/workflows/ passes the guard"
else
  fail "every real workflow file under .github/workflows/ passes the guard: $(cat "$real_err")"
fi

# =========================================================================
# 9. Review fix round 1, R1 (controller ruling): gatewayRegions has
#    exactly ONE source, the committed infra/cdk.json. Neither
#    deploy.yml nor sync.yml may mention GATEWAY_REGIONS again (it is not
#    a repository variable any more), and sync.yml's own region source
#    must visibly be infra/cdk.json, so a future change can't silently
#    reintroduce a second, divergent source for the region list.
# =========================================================================
DEPLOY_YML="$REPO_ROOT/.github/workflows/deploy.yml"
SYNC_YML="$REPO_ROOT/.github/workflows/sync.yml"

if grep -q "GATEWAY_REGIONS" "$DEPLOY_YML" "$SYNC_YML" 2>/dev/null; then
  fail "neither deploy.yml nor sync.yml mentions GATEWAY_REGIONS: $(grep -n "GATEWAY_REGIONS" "$DEPLOY_YML" "$SYNC_YML" 2>/dev/null)"
else
  ok "neither deploy.yml nor sync.yml mentions GATEWAY_REGIONS"
fi

if grep -q "infra/cdk\.json" "$SYNC_YML"; then
  ok "sync.yml's region source is visibly infra/cdk.json"
else
  fail "sync.yml's region source is visibly infra/cdk.json (no mention of infra/cdk.json found)"
fi

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
