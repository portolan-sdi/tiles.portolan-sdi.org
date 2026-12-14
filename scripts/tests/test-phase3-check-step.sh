#!/usr/bin/env bash
#
# Tests for Task 18: .github/workflows/ci.yml's `phase-check` job gains a
# second script (scripts/phase3-check.sh, folded in next to Task 16's
# phase2-check.sh step), plus a `phase3-check.sh self-test` step in
# `lint-workflows`. Same structural-assertion pattern
# scripts/tests/test-deploy-raster-data-step.sh already uses for
# deploy.yml (indentation-tracking run:-block/job-block extraction, no
# real network/AWS call), since ci.yml's `phase-check` job has no prior
# dedicated test file of its own to extend.
#
# Two kinds of coverage:
#   1. Static shape of ci.yml: the `phase-check` job runs both
#      phase2-check.sh and phase3-check.sh as separate steps (so either
#      phase's log/exit code is independently readable), in that order,
#      neither with continue-on-error; the job summary step references
#      both logs and both steps' own exit-code outputs; the job is still
#      excluded from the `summary` job's `needs:` (it never gates a pull
#      request, same as before Task 18); `lint-workflows` runs
#      `phase3-check.sh --self-test`.
#   2. Functional: scripts/phase3-check.sh itself, run for real --
#      `--self-test` against its own committed fixture tree (no network
#      at all), plus its CLI argument handling (`--help`, an unknown
#      flag, `--self-test` combined with `--base`).
#
# shellcheck disable=SC2016 # file-wide: this test passes literal shell
# source text (phase3-check.sh snippets to assert_contains against)
# through single-quoted strings on purpose, specifically so none of it
# expands here -- same convention as test-ogc-ets-step.sh.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORKFLOW_YML="$REPO_ROOT/.github/workflows/ci.yml"
SCRIPT_SH="$REPO_ROOT/scripts/phase3-check.sh"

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
assert_eq() {
  local desc="$1" expected="$2" actual="$3"
  if [[ "$expected" == "$actual" ]]; then
    ok "$desc"
  else
    fail "$desc (expected [$expected], got [$actual])"
  fi
}

if [ ! -f "$WORKFLOW_YML" ]; then
  fail "$WORKFLOW_YML exists"
  echo
  echo "0 passed, 1 failed (workflow does not exist -- every other test skipped)"
  exit 1
fi
ok "$WORKFLOW_YML exists"

if [ ! -f "$SCRIPT_SH" ]; then
  fail "$SCRIPT_SH exists"
  echo
  echo "$PASS passed, $((FAIL + 1)) failed (script does not exist -- every other test skipped)"
  exit 1
fi
ok "$SCRIPT_SH exists"

SCRIPT_TEXT="$(cat "$SCRIPT_SH")"

count_leading_spaces() {
  local s="$1" n=0
  while [ "${s:$n:1}" = " " ]; do
    n=$((n + 1))
  done
  printf '%s' "$n"
}

# Extracts the text of the top-level job block named exactly $2 (e.g.
# "phase-check:", "lint-workflows:") from workflow file $1 -- from that
# key's own line up to (but not including) the next zero-indent line.
extract_job_block() {
  local file="$1" wanted="$2"
  local line
  local capture=0
  local out=""
  while IFS= read -r line || [ -n "$line" ]; do
    if [ "$capture" -eq 1 ]; then
      case "$line" in
      [A-Za-z]*)
        break
        ;;
      esac
      out="$out"$'\n'"$line"
      continue
    fi
    case "$line" in
    "$wanted")
      capture=1
      out="$line"
      ;;
    esac
  done <"$file"
  printf '%s\n' "$out"
}

# Extracts the `run: |` block text of the step named exactly $2 within
# job-block text $1 (same indentation-tracking approach as
# test-deploy-raster-data-step.sh's extract_step_script()).
extract_step_script() {
  local text="$1" wanted="$2"
  local line indent trimmed step_name
  local in_step=0 in_run=0 run_indent=-1
  local out=""
  while IFS= read -r line; do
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
  done <<<"$text"
  printf '%s\n' "$out"
}

# Extracts the FULL text of the step named exactly $2 within job-block
# text $1, from its own `- name: $2` line up to (but not including) the
# next step at the same or lower indentation (any line starting with
# "- " there, not just another "- name:" -- a step can also start with
# "- uses:"). Unlike extract_step_script() above, this captures the
# step's OTHER top-level keys too (if:, id:, uses:), not just a
# `run: |` block's body. Review round 1, Important: the review found
# ci.yml's phase3-check.sh step missing `if: always()`, and noted the
# existing test only ever checked the step's run: BODY
# (extract_step_script()'s output), never its `if:` condition -- this
# function closes that gap.
extract_step_block() {
  local text="$1" wanted="$2"
  local line indent name_indent=-1 step_name trimmed
  local in_step=0
  local out=""
  while IFS= read -r line; do
    indent="$(count_leading_spaces "$line")"
    trimmed="${line:$indent}"
    if [[ "$trimmed" == "- "* ]]; then
      if [ "$in_step" -eq 1 ] && [ "$indent" -le "$name_indent" ]; then
        break
      fi
      if [[ "$trimmed" == "- name: "* ]]; then
        step_name="${trimmed#- name: }"
        if [ "$step_name" = "$wanted" ]; then
          in_step=1
          name_indent="$indent"
          out="$line"
          continue
        fi
      fi
    fi
    if [ "$in_step" -eq 1 ]; then
      out="$out"$'\n'"$line"
    fi
  done <<<"$text"
  printf '%s\n' "$out"
}

# =========================================================================
# 1. Static shape of ci.yml
# =========================================================================

PHASE_CHECK_BLOCK="$(extract_job_block "$WORKFLOW_YML" "  phase-check:")"
if [ -z "${PHASE_CHECK_BLOCK//[[:space:]]/}" ]; then
  fail "ci.yml has a 'phase-check:' job"
  echo
  echo "$PASS passed, $((FAIL + 1)) failed (phase-check job not found -- every other phase-check test skipped)"
  exit 1
fi
ok "ci.yml has a 'phase-check:' job"

assert_contains "phase-check job never runs on a pull_request" "$PHASE_CHECK_BLOCK" "if: github.event_name != 'pull_request'"

if grep -qE '^\s*continue-on-error:\s' <<<"$PHASE_CHECK_BLOCK"; then
  fail "phase-check job never sets a continue-on-error: key"
else
  ok "phase-check job never sets a continue-on-error: key"
fi

assert_contains "phase-check job has a 'phase2-check.sh' step" "$PHASE_CHECK_BLOCK" "- name: phase2-check.sh"
assert_contains "phase-check job has a 'phase3-check.sh' step" "$PHASE_CHECK_BLOCK" "- name: phase3-check.sh"

# Order: the phase2-check.sh step's own name must appear strictly before
# the phase3-check.sh step's -- a plain substring-index comparison on the
# already-extracted job block.
PHASE2_STEP_POS="${PHASE_CHECK_BLOCK%%- name: phase2-check.sh*}"
PHASE3_STEP_POS="${PHASE_CHECK_BLOCK%%- name: phase3-check.sh*}"
if [ "${#PHASE2_STEP_POS}" -lt "${#PHASE3_STEP_POS}" ]; then
  ok "the phase2-check.sh step comes strictly before the phase3-check.sh step"
else
  fail "the phase2-check.sh step comes strictly before the phase3-check.sh step"
fi

PHASE2_SCRIPT="$(extract_step_script "$PHASE_CHECK_BLOCK" "phase2-check.sh")"
assert_contains "the phase2-check.sh step runs 'bash scripts/phase2-check.sh'" "$PHASE2_SCRIPT" "bash scripts/phase2-check.sh"
assert_contains "the phase2-check.sh step writes its own exit_code output" "$PHASE2_SCRIPT" 'echo "exit_code=$code" >> "$GITHUB_OUTPUT"'

PHASE3_SCRIPT="$(extract_step_script "$PHASE_CHECK_BLOCK" "phase3-check.sh")"
assert_contains "the phase3-check.sh step runs 'bash scripts/phase3-check.sh'" "$PHASE3_SCRIPT" "bash scripts/phase3-check.sh"
assert_not_contains "the phase3-check.sh step never runs --self-test against the live service" "$PHASE3_SCRIPT" "--self-test"
assert_contains "the phase3-check.sh step writes its own exit_code output" "$PHASE3_SCRIPT" 'echo "exit_code=$code" >> "$GITHUB_OUTPUT"'

# Review round 1, Important: without `if: always()`, the default
# `success()` step condition means a live phase2-check.sh failure above
# skips this step entirely, never producing phase3-check.log at all --
# contradicting the step's own comment that either phase's log/exit
# code can be read independently. Checked on the FULL step block (not
# PHASE3_SCRIPT, which is only the run: body and never contained this
# key in the first place), so this specific regression can't creep back
# in unnoticed.
PHASE3_STEP_BLOCK="$(extract_step_block "$PHASE_CHECK_BLOCK" "phase3-check.sh")"
assert_contains "the phase3-check.sh step sets if: always() (runs even if phase2-check.sh failed)" "$PHASE3_STEP_BLOCK" "if: always()"

SUMMARY_SCRIPT="$(extract_step_script "$PHASE_CHECK_BLOCK" "Job summary")"
assert_contains "the job summary reports phase2-check.sh's own exit code" "$SUMMARY_SCRIPT" "steps.check.outputs.exit_code"
assert_contains "the job summary cats phase2-check.log" "$SUMMARY_SCRIPT" "cat phase2-check.log"
assert_contains "the job summary reports phase3-check.sh's own exit code" "$SUMMARY_SCRIPT" "steps.check3.outputs.exit_code"
assert_contains "the job summary cats phase3-check.log" "$SUMMARY_SCRIPT" "cat phase3-check.log"
# Review round 1, Important (continued): the Job summary step's `run:`
# defaults to `bash -eo pipefail`, so a bare `cat` on a log that was
# never produced (either check step skipped, or failed before writing
# its log) would abort this step instead of printing a summary. Both
# cats must tolerate that.
assert_contains "the job summary's phase2-check.log cat tolerates a missing log" "$SUMMARY_SCRIPT" "cat phase2-check.log 2>/dev/null ||"
assert_contains "the job summary's phase3-check.log cat tolerates a missing log" "$SUMMARY_SCRIPT" "cat phase3-check.log 2>/dev/null ||"

# phase-check must stay out of the `summary` job's `needs:` list -- it
# never gates a pull request (same rule Task 16 already established for
# phase2-check.sh; Task 18 must not change it).
SUMMARY_JOB_BLOCK="$(extract_job_block "$WORKFLOW_YML" "  summary:")"
assert_not_contains "the 'summary' job's needs: list does not name phase-check" "$SUMMARY_JOB_BLOCK" "phase-check"

LINT_BLOCK="$(extract_job_block "$WORKFLOW_YML" "  lint-workflows:")"
assert_contains "lint-workflows has a 'phase3-check.sh self-test' step" "$LINT_BLOCK" "- name: phase3-check.sh self-test"
# This step is a single-line `run: ...` (same style as the pre-existing
# "phase2-check.sh self-test" step right above it), not a `run: |` block
# -- extract_step_script() only handles the latter, so the line right
# after the step's own `- name:` line is checked directly instead.
LINT_SELFTEST_RUN_LINE="$(printf '%s\n' "$LINT_BLOCK" | grep -A1 -F -- '- name: phase3-check.sh self-test' | tail -1 | sed -E 's/^[[:space:]]+//')"
assert_eq "the lint-workflows self-test step runs 'bash scripts/phase3-check.sh --self-test'" "run: bash scripts/phase3-check.sh --self-test" "$LINT_SELFTEST_RUN_LINE"

# Every `uses:` must be pinned to a 40-hex-char commit SHA -- unchanged
# repo-wide convention; phase-check's own checkout step included.
UNPINNED_USES="$(grep -nE '^\s*uses:\s' "$WORKFLOW_YML" | grep -vE '@[0-9a-f]{40}\b' || true)"
if [ -z "$UNPINNED_USES" ]; then
  ok "every 'uses:' in ci.yml is pinned to a 40-hex-char commit SHA"
else
  fail "every 'uses:' in ci.yml is pinned to a 40-hex-char commit SHA (found: $UNPINNED_USES)"
fi

# =========================================================================
# 2. Static shape of scripts/phase3-check.sh
# =========================================================================

assert_contains "phase3-check.sh is bash with set -euo pipefail" "$SCRIPT_TEXT" "set -euo pipefail"
assert_contains "phase3-check.sh supports --self-test" "$SCRIPT_TEXT" $'\t--self-test)'
assert_contains "phase3-check.sh supports --base" "$SCRIPT_TEXT" $'\t--base)'
assert_contains "phase3-check.sh checks the COG route global-data/ftw-raster-2024/natural" "$SCRIPT_TEXT" 'RASTER_ID="global-data/ftw-raster-2024"'
assert_contains "phase3-check.sh checks for the 'lambda-url' substring" "$SCRIPT_TEXT" "lambda-url"
assert_contains "phase3-check.sh enforces TILE_TIMEOUT_S=25" "$SCRIPT_TEXT" "TILE_TIMEOUT_S=25"
assert_contains "phase3-check.sh distinguishes a 429 (WAF rate limit) from other failures" "$SCRIPT_TEXT" '"$status" = "429"'
assert_contains "phase3-check.sh checks the statistics route 404s" "$SCRIPT_TEXT" "/statistics"
assert_contains "phase3-check.sh checks a foreign raster-ID path 404s" "$SCRIPT_TEXT" "evil.test"

# =========================================================================
# 3. Functional: scripts/phase3-check.sh run for real
# =========================================================================

if bash "$SCRIPT_SH" --self-test >/tmp/phase3-check-self-test.out 2>&1; then
  ok "'phase3-check.sh --self-test' exits 0 against its own fixture tree"
else
  fail "'phase3-check.sh --self-test' exits 0 against its own fixture tree (output follows)"
  cat /tmp/phase3-check-self-test.out >&2
fi
assert_contains "'phase3-check.sh --self-test' output reports OK" "$(cat /tmp/phase3-check-self-test.out)" "OK"
# 18, not 16: assertion 10 (mosaic zoom range, #40) has always run under
# --self-test, so its two tiles have always been in the self-test tally.
# This assertion was left at 16 when #49 added them and has been failing
# ever since (reproduced on origin/main); corrected here because #50 makes
# 18 the live default too.
assert_contains "'phase3-check.sh --self-test' reports a request tally within the WAF budget" "$(cat /tmp/phase3-check-self-test.out)" "requests:    18 "
rm -f /tmp/phase3-check-self-test.out

if bash "$SCRIPT_SH" --help >/dev/null 2>&1; then
  ok "'phase3-check.sh --help' exits 0"
else
  fail "'phase3-check.sh --help' exits 0"
fi

if bash "$SCRIPT_SH" --self-test --base "https://example.com" >/dev/null 2>&1; then
  fail "'phase3-check.sh --self-test --base URL' is rejected (the fixture tree is fixed)"
else
  ok "'phase3-check.sh --self-test --base URL' is rejected (the fixture tree is fixed)"
fi

if bash "$SCRIPT_SH" --not-a-real-flag >/dev/null 2>&1; then
  fail "'phase3-check.sh --not-a-real-flag' exits non-zero"
else
  ok "'phase3-check.sh --not-a-real-flag' exits non-zero"
fi

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
