#!/usr/bin/env bash
#
# Tests for the "Deploy regional gateway and probe stacks" step in
# .github/workflows/deploy.yml (review fix round 1, I1): the step must FAIL
# the job rather than silently deploy nothing when `cdk list` itself fails,
# or when its output contains no `RegionProbeStack-` line (one always
# exists, for the home region, so an empty filtered list means something
# is already wrong, never "there is nothing to deploy").
#
# The step's own `run: |` script text is extracted VERBATIM from the real
# workflow file (never hand-copied, so this test can't drift from what CI
# actually runs) and executed under the same shell semantics GitHub
# Actions uses for a plain `run:` step with no `shell:` override --
# `bash --noprofile --norc -eo pipefail {0}` (confirmed in GitHub's own
# docs; NOT `-u`, so this test doesn't add a stricter mode than CI has).
#
# A fake `pnpm` (never the real one, never real `cdk`/AWS) is placed first
# on a reduced PATH and logs every invocation's argv to a file so the
# three cases below can assert exactly what was (or was not) deployed:
#   (a) `cdk list` itself fails -> the step must fail, and `cdk deploy`
#       must never be called.
#   (b) `cdk list` succeeds but the filtered list has no RegionProbeStack-
#       line at all -> the step must fail with no `cdk deploy` call.
#   (c) `cdk list` lists three regional stacks -> all three are deployed,
#       in the order `cdk list` printed them, each carrying the exact
#       context arguments `scripts/ci-cdk-context.sh` produced.
#
# The REAL scripts/ci-cdk-context.sh is used as-is (run from its real
# location, with a controlled environment) rather than faked too -- it
# does no network/AWS/cdk work of its own, so there is nothing to stub.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEPLOY_YML="$REPO_ROOT/.github/workflows/deploy.yml"
STEP_NAME="Deploy regional gateway and probe stacks"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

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

count_leading_spaces() {
  local s="$1" n=0
  while [ "${s:$n:1}" = " " ]; do
    n=$((n + 1))
  done
  printf '%s' "$n"
}

# Extracts the `run: |` block text of the step named exactly $2 from
# workflow file $1, same indentation-tracking approach
# test-ci-cdk-context.sh's check_workflow_file() uses for the same kind of
# YAML block-scalar parsing. Prints the extracted shell text to stdout.
extract_step_script() {
  local file="$1" wanted="$2"
  local line indent trimmed step_name
  local in_step=0 in_run=0 run_indent=-1
  local out=""
  while IFS= read -r line || [ -n "$line" ]; do
    indent="$(count_leading_spaces "$line")"
    if [ "$in_run" -eq 1 ]; then
      if [[ -n "${line//[[:space:]]/}" ]] && [ "$indent" -le "$run_indent" ]; then
        in_run=0
        in_step=0
      else
        out="$out"$'\n'"$line"
        continue
      fi
    fi
    case "$line" in
      *"- name: "*)
        step_name="${line#*- name: }"
        if [ "$step_name" = "$wanted" ]; then
          in_step=1
        else
          in_step=0
        fi
        ;;
    esac
    trimmed="${line#"${line%%[![:space:]]*}"}"
    if [ "$in_step" -eq 1 ]; then
      case "$trimmed" in
        "run: |"*)
          in_run=1
          run_indent="$indent"
          ;;
      esac
    fi
  done < "$file"
  printf '%s\n' "$out"
}

STEP_SCRIPT_TEXT="$(extract_step_script "$DEPLOY_YML" "$STEP_NAME")"
if [ -z "${STEP_SCRIPT_TEXT//[[:space:]]/}" ]; then
  fail "extracted a non-empty run: block for step \"$STEP_NAME\" from $DEPLOY_YML"
  echo
  echo "0 passed, 1 failed (could not extract the step; every other test skipped)"
  exit 1
fi
ok "extracted a non-empty run: block for step \"$STEP_NAME\" from $DEPLOY_YML"
assert_contains "extracted script calls scripts/ci-cdk-context.sh" "$STEP_SCRIPT_TEXT" "ci-cdk-context.sh"
assert_contains "extracted script lists stacks via cdk list" "$STEP_SCRIPT_TEXT" "cdk list"
assert_contains "extracted script deploys via cdk deploy" "$STEP_SCRIPT_TEXT" "cdk deploy"

EXTRACTED_SCRIPT="$WORKDIR/extracted-step.sh"
{
  echo "#!/usr/bin/env bash"
  echo "set -eo pipefail"
  printf '%s\n' "$STEP_SCRIPT_TEXT"
} > "$EXTRACTED_SCRIPT"
chmod +x "$EXTRACTED_SCRIPT"

FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"

# Fake `pnpm`: only ever called as `pnpm exec cdk list ...` or `pnpm exec
# cdk deploy <stack> ...` by this step. Logs every invocation's argv
# (one line, space-joined -- none of this test's stack names or context
# values contain spaces) to $PNPM_LOG. Controlled by:
#   PNPM_LIST_EXIT_CODE   exit code for `cdk list` (default 0)
#   PNPM_LIST_OUTPUT_FILE file whose contents become `cdk list`'s stdout
cat > "$FAKE_BIN/pnpm" <<'FAKE_PNPM_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${PNPM_LOG:?PNPM_LOG must be set by the test}"
printf '%s\n' "$*" >> "$PNPM_LOG"
if [ "$1" = "exec" ] && [ "$2" = "cdk" ] && [ "$3" = "list" ]; then
  code="${PNPM_LIST_EXIT_CODE:-0}"
  if [ "$code" != "0" ]; then
    echo "fake pnpm: simulated cdk list failure" >&2
    exit "$code"
  fi
  if [ -n "${PNPM_LIST_OUTPUT_FILE:-}" ]; then
    cat "$PNPM_LIST_OUTPUT_FILE"
  fi
  exit 0
fi
if [ "$1" = "exec" ] && [ "$2" = "cdk" ] && [ "$3" = "deploy" ]; then
  exit 0
fi
echo "fake pnpm: unexpected invocation: $*" >&2
exit 1
FAKE_PNPM_EOF
chmod +x "$FAKE_BIN/pnpm"

run_extracted_step() {
  # Runs the extracted step with cwd=infra/ (the step's own
  # working-directory, so its relative `../scripts/ci-cdk-context.sh`
  # resolves to the REAL script) and a PATH reduced to the fake bin dir
  # plus the standard system directories -- never the inherited PATH.
  local outfile="$WORKDIR/out" errfile="$WORKDIR/err"
  LAST_EXIT_CODE=0
  (
    cd "$REPO_ROOT/infra"
    env -i \
      PATH="$FAKE_BIN:/usr/bin:/bin:/usr/sbin:/sbin" \
      AWS_ACCOUNT_ID=123456789012 \
      ALERT_EMAIL="ops@example.org" \
      GATEWAY_ASSET_PATH="y" \
      PNPM_LOG="$PNPM_LOG" \
      PNPM_LIST_EXIT_CODE="${PNPM_LIST_EXIT_CODE:-0}" \
      PNPM_LIST_OUTPUT_FILE="${PNPM_LIST_OUTPUT_FILE:-}" \
      bash "$EXTRACTED_SCRIPT"
  ) > "$outfile" 2> "$errfile" || LAST_EXIT_CODE=$?
}

# =========================================================================
# (a) cdk list itself fails -> the step fails, cdk deploy is never called.
# =========================================================================
PNPM_LOG="$WORKDIR/pnpm-a.log"
: > "$PNPM_LOG"
PNPM_LIST_EXIT_CODE=1
PNPM_LIST_OUTPUT_FILE=""
run_extracted_step
assert_eq "(a) cdk list failing: step exits non-zero" "1" "$LAST_EXIT_CODE"
LOG_CONTENTS="$(cat "$PNPM_LOG")"
if printf '%s' "$LOG_CONTENTS" | grep -q 'cdk deploy'; then
  fail "(a) cdk list failing: cdk deploy is never called"
else
  ok "(a) cdk list failing: cdk deploy is never called"
fi
unset PNPM_LIST_EXIT_CODE PNPM_LIST_OUTPUT_FILE

# =========================================================================
# (b) cdk list succeeds but lists no RegionProbeStack- line -> the step
#     fails (one always exists, for the home region), cdk deploy is never
#     called.
# =========================================================================
PNPM_LOG="$WORKDIR/pnpm-b.log"
: > "$PNPM_LOG"
LIST_OUTPUT_B="$WORKDIR/list-output-b.txt"
printf '%s\n' DnsStack EdgeStack DataStack ComputeStack CdnStack OpsStack > "$LIST_OUTPUT_B"
PNPM_LIST_EXIT_CODE=0
PNPM_LIST_OUTPUT_FILE="$LIST_OUTPUT_B"
run_extracted_step
assert_eq "(b) no RegionProbeStack- line: step exits non-zero" "1" "$LAST_EXIT_CODE"
LOG_CONTENTS="$(cat "$PNPM_LOG")"
if printf '%s' "$LOG_CONTENTS" | grep -q 'cdk deploy'; then
  fail "(b) no RegionProbeStack- line: cdk deploy is never called"
else
  ok "(b) no RegionProbeStack- line: cdk deploy is never called"
fi
unset PNPM_LIST_EXIT_CODE PNPM_LIST_OUTPUT_FILE

# =========================================================================
# (c) cdk list lists three regional stacks (the real default-config
#     shape: one GatewayStack-<region> and two RegionProbeStack-<region>)
#     -> all three are deployed, in cdk list's own order, each carrying
#     the shared context args scripts/ci-cdk-context.sh produced.
# =========================================================================
PNPM_LOG="$WORKDIR/pnpm-c.log"
: > "$PNPM_LOG"
LIST_OUTPUT_C="$WORKDIR/list-output-c.txt"
printf '%s\n' DnsStack GatewayStack-eu-central-1 RegionProbeStack-us-west-2 \
  RegionProbeStack-eu-central-1 CdnStack OpsStack > "$LIST_OUTPUT_C"
PNPM_LIST_EXIT_CODE=0
PNPM_LIST_OUTPUT_FILE="$LIST_OUTPUT_C"
run_extracted_step
assert_eq "(c) three regional stacks: step exits 0" "0" "$LAST_EXIT_CODE"

DEPLOY_LINES="$(grep '^exec cdk deploy ' "$PNPM_LOG" || true)"
DEPLOY_COUNT="$(printf '%s\n' "$DEPLOY_LINES" | grep -c '^exec cdk deploy ' || true)"
assert_eq "(c) exactly 3 cdk deploy calls" "3" "$DEPLOY_COUNT"

FIRST_DEPLOY="$(printf '%s\n' "$DEPLOY_LINES" | sed -n '1p')"
SECOND_DEPLOY="$(printf '%s\n' "$DEPLOY_LINES" | sed -n '2p')"
THIRD_DEPLOY="$(printf '%s\n' "$DEPLOY_LINES" | sed -n '3p')"
assert_contains "(c) deploy #1 targets GatewayStack-eu-central-1, in cdk list order" \
  "$FIRST_DEPLOY" "exec cdk deploy GatewayStack-eu-central-1 "
assert_contains "(c) deploy #2 targets RegionProbeStack-us-west-2, in cdk list order" \
  "$SECOND_DEPLOY" "exec cdk deploy RegionProbeStack-us-west-2 "
assert_contains "(c) deploy #3 targets RegionProbeStack-eu-central-1, in cdk list order" \
  "$THIRD_DEPLOY" "exec cdk deploy RegionProbeStack-eu-central-1 "
assert_contains "(c) deploy #1 carries the shared context (account)" "$FIRST_DEPLOY" "account=123456789012"
assert_contains "(c) deploy #1 carries the shared context (alertEmail)" "$FIRST_DEPLOY" "alertEmail=ops@example.org"
assert_contains "(c) deploy #2 carries the shared context (account)" "$SECOND_DEPLOY" "account=123456789012"
assert_contains "(c) deploy #3 carries the shared context (account)" "$THIRD_DEPLOY" "account=123456789012"
assert_contains "(c) deploy calls pass --require-approval never" "$FIRST_DEPLOY" "--require-approval never"
unset PNPM_LIST_EXIT_CODE PNPM_LIST_OUTPUT_FILE

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
