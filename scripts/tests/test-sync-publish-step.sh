#!/usr/bin/env bash
#
# Tests for the "Publish" step in .github/workflows/sync.yml (final fix
# wave, C1): a failed `uv run ... publish` must fail the STEP, not just
# get captured by `tee` and quietly disappear behind that pipe's own
# (always-0) exit status. Before this fix the step had no `shell:` key,
# so GitHub Actions ran it as `bash -e {0}` -- NO `pipefail` -- and
# `uv run ... | tee publish_output.txt` reported `tee`'s exit code,
# always 0, regardless of whether `publish` itself refused or failed.
#
# The step's own `run: |` script text is extracted VERBATIM from the real
# workflow file (never hand-copied, so this test can't drift from what CI
# actually runs) and executed under the same shell semantics GitHub
# Actions uses for a plain `run:` step with no `shell:` override --
# `bash --noprofile --norc -eo pipefail {0}` (confirmed in GitHub's own
# docs; NOT `-u`, so this test doesn't add a stricter mode than CI has) --
# same approach as scripts/tests/test-deploy-regional-stacks.sh.
#
# A fake `uv` (never the real one, never real AWS/S3/CloudFront) is placed
# first on a reduced PATH and records every invocation, answering with a
# controlled exit code and some canned stdout so the three cases below can
# assert exactly what the step did:
#   (a) `uv run ... publish` exits 0 -> the step exits 0, and
#       publish_output.txt holds what `uv` printed.
#   (b) `uv run ... publish` exits 1 -> the step exits 1 (the bug this
#       fixes: before the fix, this case exited 0).
#   (c) `uv run ... publish` exits 3 -> the step exits 3 (a different
#       nonzero code must survive too, not just "any failure" collapsed to
#       1).
# A fourth case confirms the step summary is written even when `uv` fails,
# per C1's "the summary block must be written on failure too".
#
# This file ALSO carries C1's generic guard: "fail if any `run:` block in
# any workflow contains a pipe into `tee` without `set -o pipefail`
# earlier in the same block" -- scanned across every file under
# .github/workflows/, not just sync.yml, so a future step can't
# reintroduce the same bug class anywhere.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYNC_YML="$REPO_ROOT/.github/workflows/sync.yml"
STEP_NAME="Publish"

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
# workflow file $1 (same indentation-tracking approach
# test-deploy-regional-stacks.sh / test-ci-cdk-context.sh use for the same
# kind of YAML block-scalar parsing). Prints the extracted shell text to
# stdout.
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

STEP_SCRIPT_TEXT="$(extract_step_script "$SYNC_YML" "$STEP_NAME")"
if [ -z "${STEP_SCRIPT_TEXT//[[:space:]]/}" ]; then
  fail "extracted a non-empty run: block for step \"$STEP_NAME\" from $SYNC_YML"
  echo
  echo "0 passed, 1 failed (could not extract the step; every other test skipped)"
  exit 1
fi
ok "extracted a non-empty run: block for step \"$STEP_NAME\" from $SYNC_YML"
assert_contains "extracted script still calls the publish command" "$STEP_SCRIPT_TEXT" "portolan-tiles-sync publish"
assert_contains "extracted script sets pipefail" "$STEP_SCRIPT_TEXT" "set -o pipefail"
# shellcheck disable=SC2016 # literal text to match, not expansion
assert_contains "extracted script ends by exiting the captured code" "$STEP_SCRIPT_TEXT" 'exit "$code"'
# The whole point of this step's fix, phrased negatively: the OLD,
# buggy form (`uv run ... | tee publish_output.txt` with no `if`/no
# `set -o pipefail` before it) must not have come back -- a bare pipe
# into tee as the step's very last meaningful line, un-guarded.
if printf '%s\n' "$STEP_SCRIPT_TEXT" | grep -qE '^\s*uv run .* \| tee publish_output\.txt\s*$'; then
  fail "the publish|tee pipeline is not left bare (must be the condition of an if, under set -o pipefail)"
else
  ok "the publish|tee pipeline is not left bare (must be the condition of an if, under set -o pipefail)"
fi

EXTRACTED_SCRIPT="$WORKDIR/extracted-step.sh"
{
  echo "#!/usr/bin/env bash"
  echo "set -eo pipefail"
  printf '%s\n' "$STEP_SCRIPT_TEXT"
} > "$EXTRACTED_SCRIPT"
chmod +x "$EXTRACTED_SCRIPT"

FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"

# Fake `uv`: only ever called as `uv run --project sync
# portolan-tiles-sync publish ...` by this step. Logs its invocation and
# answers with a controlled exit code and canned stdout (optionally
# including a "Gateway routing table publish:" line, same shape the real
# `publish` command prints, so the step's own summary-building `sed` has
# something to find).
#   UV_EXIT_CODE        exit code to return (default 0)
#   UV_STDOUT_FILE       file whose contents become uv's stdout
cat > "$FAKE_BIN/uv" <<'FAKE_UV_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${UV_LOG:?UV_LOG must be set by the test}"
printf '%s\n' "$*" >> "$UV_LOG"
if [ -n "${UV_STDOUT_FILE:-}" ]; then
  cat "$UV_STDOUT_FILE"
fi
exit "${UV_EXIT_CODE:-0}"
FAKE_UV_EOF
chmod +x "$FAKE_BIN/uv"

run_extracted_step() {
  # Runs the extracted step with a fresh, empty cwd (so publish_output.txt
  # lands somewhere this test controls) and a PATH reduced to the fake
  # bin dir plus the standard system directories -- never the inherited
  # PATH. Every env var the real step's env: block supplies is set
  # explicitly here, even when empty, so this test's environment can never
  # leak an ambient value into what's being exercised.
  local stepdir="$WORKDIR/step-$$-$RANDOM"
  mkdir -p "$stepdir"
  LAST_STEP_DIR="$stepdir"
  local outfile="$stepdir/out" errfile="$stepdir/err"
  LAST_EXIT_CODE=0
  (
    cd "$stepdir"
    env -i \
      PATH="$FAKE_BIN:/usr/bin:/bin:/usr/sbin:/sbin" \
      SITE_BUCKET_NAME="test-site-bucket" \
      DISTRIBUTION_ID="E1234567890" \
      ROUTING_KVS_ARN="${ROUTING_KVS_ARN:-}" \
      FORCE_DELETE="${FORCE_DELETE:-}" \
      FORCE_ROUTING="${FORCE_ROUTING:-}" \
      GITHUB_STEP_SUMMARY="$stepdir/step-summary.md" \
      UV_LOG="$UV_LOG" \
      UV_EXIT_CODE="${UV_EXIT_CODE:-0}" \
      UV_STDOUT_FILE="${UV_STDOUT_FILE:-}" \
      bash "$EXTRACTED_SCRIPT"
  ) > "$outfile" 2> "$errfile" || LAST_EXIT_CODE=$?
}

# =========================================================================
# (a) uv exits 0 -> the step exits 0, publish_output.txt is populated.
# =========================================================================
UV_LOG="$WORKDIR/uv-a.log"
: > "$UV_LOG"
UV_STDOUT_FILE="$WORKDIR/stdout-a.txt"
printf 'Published 42 objects.\nGateway routing table publish: 3 puts, 0 deletes.\n' > "$UV_STDOUT_FILE"
UV_EXIT_CODE=0
ROUTING_KVS_ARN="arn:aws:cloudfront::111111111111:key-value-store/abc"
run_extracted_step
assert_eq "(a) uv exit 0: step exits 0" "0" "$LAST_EXIT_CODE"
assert_contains "(a) uv exit 0: publish_output.txt was populated" \
  "$(cat "$LAST_STEP_DIR/publish_output.txt" 2>/dev/null || true)" "Published 42 objects."
assert_contains "(a) uv exit 0: step summary carries the routing publish block" \
  "$(cat "$LAST_STEP_DIR/step-summary.md" 2>/dev/null || true)" "Gateway routing table publish: 3 puts, 0 deletes."
unset ROUTING_KVS_ARN

# =========================================================================
# (b) uv exits 1 -> the step exits 1 (the bug: before the fix, this was 0
#     because `tee`'s own exit status, always 0, decided the step).
# =========================================================================
UV_LOG="$WORKDIR/uv-b.log"
: > "$UV_LOG"
UV_STDOUT_FILE="$WORKDIR/stdout-b.txt"
printf 'error: refusing to delete more than 10%% of objects in one run\n' > "$UV_STDOUT_FILE"
UV_EXIT_CODE=1
run_extracted_step
assert_eq "(b) uv exit 1: step exits 1" "1" "$LAST_EXIT_CODE"
assert_contains "(b) uv exit 1: uv was actually invoked once" \
  "$(wc -l < "$UV_LOG" | tr -d ' ')" "1"

# =========================================================================
# (c) uv exits 3 -> the step exits 3 (a distinct nonzero code survives,
#     not just collapsed to "1").
# =========================================================================
UV_LOG="$WORKDIR/uv-c.log"
: > "$UV_LOG"
UV_STDOUT_FILE="$WORKDIR/stdout-c.txt"
printf 'error: something else entirely\n' > "$UV_STDOUT_FILE"
UV_EXIT_CODE=3
run_extracted_step
assert_eq "(c) uv exit 3: step exits 3" "3" "$LAST_EXIT_CODE"

# =========================================================================
# (d) uv fails AND ROUTING_KVS_ARN is set -> the step summary is STILL
#     written (C1: "the summary block must be written on failure too"),
#     even though the step itself exits nonzero.
# =========================================================================
UV_LOG="$WORKDIR/uv-d.log"
: > "$UV_LOG"
UV_STDOUT_FILE="$WORKDIR/stdout-d.txt"
printf 'Gateway routing table publish: refused (blast radius).\n' > "$UV_STDOUT_FILE"
UV_EXIT_CODE=1
ROUTING_KVS_ARN="arn:aws:cloudfront::111111111111:key-value-store/abc"
run_extracted_step
assert_eq "(d) uv fails with routing configured: step still exits 1" "1" "$LAST_EXIT_CODE"
assert_contains "(d) uv fails with routing configured: summary written anyway" \
  "$(cat "$LAST_STEP_DIR/step-summary.md" 2>/dev/null || true)" "Gateway routing table publish: refused (blast radius)."
unset ROUTING_KVS_ARN

# =========================================================================
# Generic guard (C1): fail if any `run:` block in ANY workflow contains a
# pipe into `tee` without `set -o pipefail` earlier in the SAME block.
# Structured as a function taking a file path precisely so the fixtures
# below exercise the same code that checks the real workflows.
# =========================================================================
check_no_unguarded_tee_pipe() {
  local file="$1"
  local line indent trimmed step_name
  local in_step=0 in_run=0 run_indent=-1 has_pipefail=0
  local bad=0

  while IFS= read -r line || [ -n "$line" ]; do
    indent="$(count_leading_spaces "$line")"
    if [ "$in_run" -eq 1 ]; then
      if [[ -n "${line//[[:space:]]/}" ]] && [ "$indent" -le "$run_indent" ]; then
        in_run=0
        in_step=0
      else
        trimmed="${line#"${line%%[![:space:]]*}"}"
        case "$trimmed" in
          \#*) ;;
          *pipefail*)
            has_pipefail=1
            ;;
        esac
        if [[ "$trimmed" != \#* ]] && printf '%s' "$trimmed" | grep -qE '\|[[:space:]]*tee([[:space:]]|$)'; then
          if [ "$has_pipefail" -eq 0 ]; then
            bad=1
            echo "  $file: step \"$step_name\": pipe into tee with no set -o pipefail earlier in the block:" >&2
            echo "    $trimmed" >&2
          fi
        fi
        continue
      fi
    fi
    case "$line" in
      *"- name: "*)
        step_name="${line#*- name: }"
        in_step=1
        has_pipefail=0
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
  return "$bad"
}

# --- fixture: a bare pipe into tee, no pipefail anywhere -> caught ---
FIXTURE_BAD="$WORKDIR/fixture-bad-tee.yml"
cat > "$FIXTURE_BAD" <<'FIXTURE_EOF'
jobs:
  example:
    steps:
      - name: Unsafe tee
        run: |
          some-command --flag | tee output.txt
          echo "done"
FIXTURE_EOF
if check_no_unguarded_tee_pipe "$FIXTURE_BAD" 2>/dev/null; then
  fail "an unguarded pipe into tee is caught"
else
  ok "an unguarded pipe into tee is caught"
fi

# --- fixture: set -o pipefail earlier in the SAME block -> not flagged ---
FIXTURE_GOOD_PIPEFAIL="$WORKDIR/fixture-good-pipefail.yml"
cat > "$FIXTURE_GOOD_PIPEFAIL" <<'FIXTURE_EOF'
jobs:
  example:
    steps:
      - name: Safe tee with pipefail
        run: |
          set -o pipefail
          some-command --flag | tee output.txt
          echo "done"
FIXTURE_EOF
if check_no_unguarded_tee_pipe "$FIXTURE_GOOD_PIPEFAIL" 2>"$WORKDIR/fixture-good-pipefail-err.txt"; then
  ok "a pipe into tee guarded by an earlier set -o pipefail is not flagged"
else
  fail "a pipe into tee guarded by an earlier set -o pipefail is not flagged: $(cat "$WORKDIR/fixture-good-pipefail-err.txt")"
fi

# --- fixture: a DIFFERENT step's pipefail must not guard this step's tee
#     (pipefail is per-shell-invocation, i.e. per run: block) ---
FIXTURE_CROSS_STEP="$WORKDIR/fixture-cross-step.yml"
cat > "$FIXTURE_CROSS_STEP" <<'FIXTURE_EOF'
jobs:
  example:
    steps:
      - name: Sets pipefail
        run: |
          set -o pipefail
          echo "unrelated"
      - name: Unsafe tee in a later step
        run: |
          some-command --flag | tee output.txt
FIXTURE_EOF
if check_no_unguarded_tee_pipe "$FIXTURE_CROSS_STEP" 2>/dev/null; then
  fail "an earlier STEP's pipefail does not guard a later step's tee pipe"
else
  ok "an earlier STEP's pipefail does not guard a later step's tee pipe"
fi

# --- fixture: no tee at all -> not flagged ---
FIXTURE_NO_TEE="$WORKDIR/fixture-no-tee.yml"
cat > "$FIXTURE_NO_TEE" <<'FIXTURE_EOF'
jobs:
  example:
    steps:
      - name: No tee here
        run: |
          some-command --flag > output.txt 2>&1
          echo "done"
FIXTURE_EOF
if check_no_unguarded_tee_pipe "$FIXTURE_NO_TEE" 2>"$WORKDIR/fixture-no-tee-err.txt"; then
  ok "a step with no tee at all is not flagged"
else
  fail "a step with no tee at all is not flagged: $(cat "$WORKDIR/fixture-no-tee-err.txt")"
fi

# --- the real workflows: every file under .github/workflows/ must pass ---
WORKFLOWS_DIR="$REPO_ROOT/.github/workflows"
real_bad=0
real_err="$WORKDIR/real-workflows-err.txt"
: > "$real_err"
for real_file in "$WORKFLOWS_DIR"/*.yml "$WORKFLOWS_DIR"/*.yaml; do
  [ -e "$real_file" ] || continue
  if ! check_no_unguarded_tee_pipe "$real_file" 2>>"$real_err"; then
    real_bad=1
  fi
done
if [ "$real_bad" -eq 0 ]; then
  ok "every real workflow file under .github/workflows/ passes the unguarded-tee-pipe guard"
else
  fail "every real workflow file under .github/workflows/ passes the unguarded-tee-pipe guard: $(cat "$real_err")"
fi

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
