#!/usr/bin/env bash
#
# Tests for Task 17: .github/workflows/ogc-ets.yml and scripts/ogc-ets.sh,
# the nightly ets-ogcapi-tiles10 conformance run against three fixed
# collections (docs/contracts.md section 16).
#
# Two kinds of coverage, same split as scripts/phase2-check.sh's own
# --self-test vs. its live run:
#
#   1. Static shape checks of the workflow file itself (schedule +
#      workflow_dispatch triggers, no pull_request trigger, no
#      continue-on-error anywhere, no bare GitHub-expression
#      interpolation in any run: block) -- same indentation-tracking
#      run:-block extraction technique as
#      scripts/tests/test-deploy-rasterizer-step.sh.
#
#   2. Functional checks of scripts/ogc-ets.sh itself, run for real under
#      a fake `curl` and a fake `java` placed first on a reduced PATH
#      (never the real Maven Central, never a real JRE) -- the download/
#      checksum/exactly-three-property-files/pass-fail-parsing logic that
#      is this script's entire reason to exist. OGC_ETS_TEST_JAR_SHA256_OVERRIDE
#      (documented in scripts/ogc-ets.sh's own header) lets the "checksum
#      matches" cases run without needing a SHA-256 preimage of the real
#      pinned constant; the "checksum mismatch" case needs no override at
#      all, since it only has to differ from the real pinned value.
#
# shellcheck disable=SC2016 # file-wide: this test passes literal shell
# source text (ogc-ets.sh snippets to assert_contains against, and
# single-quoted fake-`java` script bodies for make_fake_java() to splice
# in verbatim) through single-quoted strings on purpose, specifically so
# none of it expands here.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORKFLOW_YML="$REPO_ROOT/.github/workflows/ogc-ets.yml"
SCRIPT_SH="$REPO_ROOT/scripts/ogc-ets.sh"
PROPS_DIR="$REPO_ROOT/scripts/ogc-ets"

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
assert_not_contains() {
  local desc="$1" haystack="$2" needle="$3"
  if [[ "$haystack" != *"$needle"* ]]; then
    ok "$desc"
  else
    fail "$desc (unexpectedly found [$needle])"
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

WORKFLOW_TEXT="$(cat "$WORKFLOW_YML")"
SCRIPT_TEXT="$(cat "$SCRIPT_SH")"

# =========================================================================
# 1. Static shape of the workflow: triggers, no pull_request, no
#    continue-on-error, no bare GitHub-expression interpolation.
# =========================================================================

# The `on:` block only -- up to the next top-level (zero-indent) key, so a
# `pull_request` mentioned only in a comment elsewhere in the file (there
# is one, explaining why it's absent) can't produce a false negative.
ON_BLOCK="$(awk '
  /^on:/ { capture=1; print; next }
  capture && /^[A-Za-z]/ { exit }
  capture { print }
' "$WORKFLOW_YML")"

assert_contains "on: block has a schedule trigger" "$ON_BLOCK" "schedule:"
assert_contains "on: block pins the cron to 17 7 * * *" "$ON_BLOCK" '"17 7 * * *"'
assert_contains "on: block has a workflow_dispatch trigger" "$ON_BLOCK" "workflow_dispatch:"
assert_not_contains "on: block has no pull_request trigger" "$ON_BLOCK" "pull_request"

# A real `continue-on-error:` key, not a prose mention in a comment
# explaining why it's absent (the workflow's own header does exactly
# that).
if grep -qE '^\s*continue-on-error:\s' "$WORKFLOW_YML"; then
  fail "workflow never sets a continue-on-error: key"
else
  ok "workflow never sets a continue-on-error: key"
fi

count_leading_spaces() {
  local s="$1" n=0
  while [ "${s:$n:1}" = " " ]; do
    n=$((n + 1))
  done
  printf '%s' "$n"
}

# Extracts every `run: |` block's text from a workflow file, concatenated
# -- same technique as test-deploy-rasterizer-step.sh's
# extract_all_run_blocks().
extract_all_run_blocks() {
  local file="$1"
  local line indent trimmed
  local in_run=0 run_indent=-1
  local out=""
  while IFS= read -r line || [ -n "$line" ]; do
    indent="$(count_leading_spaces "$line")"
    if [ "$in_run" -eq 1 ]; then
      if [[ -n "${line//[[:space:]]/}" ]] && [ "$indent" -le "$run_indent" ]; then
        in_run=0
      else
        out="$out"$'\n'"$line"
        continue
      fi
    fi
    trimmed="${line#"${line%%[![:space:]]*}"}"
    case "$trimmed" in
      "run: |"*)
        in_run=1
        run_indent="$indent"
        ;;
    esac
  done < "$file"
  printf '%s\n' "$out"
}

ALL_RUN_TEXT="$(extract_all_run_blocks "$WORKFLOW_YML")"
if [ -z "${ALL_RUN_TEXT//[[:space:]]/}" ]; then
  fail "extracted at least one non-empty run: block from $WORKFLOW_YML"
else
  ok "extracted at least one non-empty run: block from $WORKFLOW_YML"
fi
GITHUB_EXPRESSION_MARKER='${{'
if printf '%s' "$ALL_RUN_TEXT" | grep -qF "$GITHUB_EXPRESSION_MARKER"; then
  fail "no run: body in ogc-ets.yml interpolates a GitHub expression directly (found $GITHUB_EXPRESSION_MARKER)"
else
  ok "no run: body in ogc-ets.yml interpolates a GitHub expression directly"
fi

assert_contains "workflow invokes scripts/ogc-ets.sh" "$WORKFLOW_TEXT" "scripts/ogc-ets.sh"
assert_contains "workflow installs Temurin" "$WORKFLOW_TEXT" "temurin"
assert_contains "workflow uploads the TEAM Engine report as an artifact" "$WORKFLOW_TEXT" "upload-artifact"

# Every `uses:` must be pinned to a 40-hex-char commit SHA (never a bare
# tag/branch), same convention as every other workflow in this repo.
UNPINNED_USES="$(grep -nE '^\s*uses:\s' "$WORKFLOW_YML" | grep -vE '@[0-9a-f]{40}\b' || true)"
if [ -z "$UNPINNED_USES" ]; then
  ok "every 'uses:' in ogc-ets.yml is pinned to a 40-hex-char commit SHA"
else
  fail "every 'uses:' in ogc-ets.yml is pinned to a 40-hex-char commit SHA (found: $UNPINNED_USES)"
fi

# =========================================================================
# 2. Static shape of scripts/ogc-ets.sh: pins the ETS version, declares a
#    SHA-256-shaped pinned checksum, verifies it before running java, and
#    enforces exactly three property files.
# =========================================================================

assert_contains "ogc-ets.sh pins ETS_VERSION to 1.2" "$SCRIPT_TEXT" 'ETS_VERSION="1.2"'
assert_contains "ogc-ets.sh uses the aio classifier" "$SCRIPT_TEXT" 'ETS_CLASSIFIER="aio"'
assert_contains "ogc-ets.sh downloads from Maven Central" "$SCRIPT_TEXT" "repo1.maven.org/maven2"

PINNED_SHA_LINE="$(grep -E 'ETS_JAR_SHA256_PINNED="[0-9a-f]{64}"' "$SCRIPT_SH" || true)"
if [ -n "$PINNED_SHA_LINE" ]; then
  ok "ogc-ets.sh declares a 64-hex-char pinned SHA-256 constant"
else
  fail "ogc-ets.sh declares a 64-hex-char pinned SHA-256 constant"
fi

assert_contains "ogc-ets.sh computes the downloaded JAR's own SHA-256" "$SCRIPT_TEXT" "sha256_of"
assert_contains "ogc-ets.sh refuses to run a JAR whose checksum doesn't match" "$SCRIPT_TEXT" "mismatch"
assert_contains "ogc-ets.sh requires exactly three property files" "$SCRIPT_TEXT" '"$PROP_COUNT" -ne 3'
assert_contains "ogc-ets.sh fails on a nonzero ETS exit code" "$SCRIPT_TEXT" '"$ets_exit" -ne 0'
assert_contains "ogc-ets.sh fails on a reported testng FAIL" "$SCRIPT_TEXT" '"$failed" -gt 0'
# Same real-key-not-prose distinction as the workflow check above --
# scripts/ogc-ets.sh is a plain shell script, so "continue-on-error" can
# only ever appear there as a comment, but matched the same way for
# consistency and in case that ever changes.
if grep -qE '^\s*continue-on-error:\s' "$SCRIPT_SH"; then
  fail "ogc-ets.sh never sets a continue-on-error: key"
else
  ok "ogc-ets.sh never sets a continue-on-error: key"
fi

# scripts/ogc-ets/ itself must hold exactly three property files -- the
# fixed count this task's brief specifies.
PROP_FILE_COUNT=0
for f in "$PROPS_DIR"/*.xml; do
  [ -e "$f" ] || continue
  PROP_FILE_COUNT=$((PROP_FILE_COUNT + 1))
done
assert_eq "scripts/ogc-ets/ holds exactly three *.xml property files" "3" "$PROP_FILE_COUNT"

# ETS triage #3 (ets-triage.md) and round 2 (ets-triage-round2.md, #1):
# MandatoryCore.verifyMinimalConformance reads urltemplatefortiles and
# tilematrixsetdefinitionuri verbatim and asserts the former contains
# either "/tiles/" + the resolved tileMatrixSetId in full, or the exact
# literal substring "/tiles/{tileMatrixSetId}" (decompiled bytecode:
# the leading slash and literal path segment "tiles" immediately before
# the brace/id are both required -- the bare token "{tileMatrixSetId}"
# anywhere in the string is NOT enough). Our real, correct
# single-tile-matrix-set route (contracts.md §16: WebMercatorQuad only)
# contains neither, so every urltemplatefortiles value here must carry
# an inert, query-string suffix containing the literal
# "/tiles/{tileMatrixSetId}" that the edge discards (contracts.md §2:
# "the path only: no query strings") without touching the real
# tile-fetch route Requirements 5/6 also drive from this same property.
for f in "$PROPS_DIR"/*.xml; do
  [ -e "$f" ] || continue
  URL_LINE="$(grep -E '<entry key="urltemplatefortiles">' "$f" || true)"
  assert_contains "$(basename "$f"): urltemplatefortiles carries the literal /tiles/{tileMatrixSetId}" \
    "$URL_LINE" '/tiles/{tileMatrixSetId}'
  assert_contains "$(basename "$f"): urltemplatefortiles's real tile route is unchanged before the ?" \
    "$URL_LINE" '{tileMatrix}/{tileCol}/{tileRow}.mvt?etsProbe=/tiles/{tileMatrixSetId}'
done

# =========================================================================
# 3. Functional: run scripts/ogc-ets.sh for real against a fake `curl`
#    and a fake `java` on a reduced PATH.
# =========================================================================

FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"

# Fake `curl`: ignores the URL, writes a fixed small blob to the file
# named after `-o`. Its SHA-256 is computed once below and used as the
# OGC_ETS_TEST_JAR_SHA256_OVERRIDE for every "checksum matches" case.
cat > "$FAKE_BIN/curl" <<'FAKE_CURL_EOF'
#!/usr/bin/env bash
set -euo pipefail
outfile=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [ "${args[$i]}" = "-o" ]; then
    outfile="${args[$((i + 1))]}"
  fi
done
: "${outfile:?curl fake invoked with no -o}"
printf 'fake-ets-ogcapi-tiles10-jar-bytes' > "$outfile"
FAKE_CURL_EOF
chmod +x "$FAKE_BIN/curl"

FAKE_JAR_SHA256="$(python3 -I -c '
import hashlib
print(hashlib.sha256(b"fake-ets-ogcapi-tiles10-jar-bytes").hexdigest())
')"

# Fake `java`: writes a testng-results.xml (or nothing, or exits nonzero)
# into the directory named after `-o`, driven entirely by the last
# argument (the property file path) so each of the three real property
# files can be steered independently within one run. Logs every
# invocation's property-file argument to $JAVA_LOG.
make_fake_java() {
  # $1 = script body deciding, per invocation, what to write/exit --
  # written once per scenario below rather than parameterized further,
  # since each scenario's logic differs in kind, not just in values.
  cat > "$FAKE_BIN/java" <<FAKE_JAVA_EOF
#!/usr/bin/env bash
set -euo pipefail
args=("\$@")
outdir=""
propsfile="\${args[\${#args[@]}-1]}"
for ((i = 0; i < \${#args[@]}; i++)); do
  if [ "\${args[\$i]}" = "-o" ]; then
    outdir="\${args[\$((i + 1))]}"
  fi
done
: "\${JAVA_LOG:?JAVA_LOG must be set by the test}"
printf '%s\\n' "\$propsfile" >> "\$JAVA_LOG"
mkdir -p "\$outdir"
$1
FAKE_JAVA_EOF
  chmod +x "$FAKE_BIN/java"
}

run_ogc_ets() {
  # $1 = output dir. Runs the real scripts/ogc-ets.sh under env -i with
  # the fake bin dir first on PATH, the computed fake-JAR SHA-256 as the
  # test-only override, and JAVA_LOG pointed at a scratch file. Captures
  # stdout+stderr and the exit code into LAST_OUT / LAST_EXIT_CODE.
  local outdir="$1"
  LAST_JAVA_LOG="$WORKDIR/java-invocations-$$-$RANDOM.log"
  : > "$LAST_JAVA_LOG"
  LAST_EXIT_CODE=0
  LAST_OUT="$(
    env -i \
      PATH="$FAKE_BIN:/usr/bin:/bin:/usr/sbin:/sbin" \
      HOME="$HOME" \
      OGC_ETS_TEST_JAR_SHA256_OVERRIDE="${JAR_SHA256_OVERRIDE:-}" \
      JAVA_LOG="$LAST_JAVA_LOG" \
      bash "$SCRIPT_SH" --out "$outdir" 2>&1
  )" || LAST_EXIT_CODE=$?
}

# --- (a) all three collections pass -> exit 0 ---------------------------
make_fake_java 'cat > "$outdir/testng-results.xml" <<XML
<testng-results ignored="0" total="5" passed="5" failed="0" skipped="0"></testng-results>
XML
exit 0'
JAR_SHA256_OVERRIDE="$FAKE_JAR_SHA256"
run_ogc_ets "$WORKDIR/out-a"
assert_eq "(a) three clean runs: exit 0" "0" "$LAST_EXIT_CODE"
assert_eq "(a) three clean runs: java invoked exactly 3 times" "3" "$(wc -l < "$LAST_JAVA_LOG" | tr -d ' ')"
assert_contains "(a) three clean runs: summary reports 0 failures" "$LAST_OUT" "failures: 0 (of 3 collections)"

# --- (b) checksum mismatch -> exit nonzero, java never invoked ----------
JAR_SHA256_OVERRIDE=""
run_ogc_ets "$WORKDIR/out-b"
if [ "$LAST_EXIT_CODE" -ne 0 ]; then
  ok "(b) checksum mismatch: exit nonzero"
else
  fail "(b) checksum mismatch: exit nonzero (got 0)"
fi
assert_eq "(b) checksum mismatch: java never invoked" "0" "$(wc -l < "$LAST_JAVA_LOG" | tr -d ' ')"
assert_contains "(b) checksum mismatch: reports a SHA-256 mismatch" "$LAST_OUT" "mismatch"

# --- (c) one collection reports a testng FAIL -> exit nonzero -----------
make_fake_java 'case "$propsfile" in
  *gaul*)
    cat > "$outdir/testng-results.xml" <<XML
<testng-results ignored="0" total="5" passed="4" failed="1" skipped="0"></testng-results>
XML
    ;;
  *)
    cat > "$outdir/testng-results.xml" <<XML
<testng-results ignored="0" total="5" passed="5" failed="0" skipped="0"></testng-results>
XML
    ;;
esac
exit 0'
JAR_SHA256_OVERRIDE="$FAKE_JAR_SHA256"
run_ogc_ets "$WORKDIR/out-c"
if [ "$LAST_EXIT_CODE" -ne 0 ]; then
  ok "(c) a reported FAIL: exit nonzero"
else
  fail "(c) a reported FAIL: exit nonzero (got 0)"
fi
assert_contains "(c) a reported FAIL: failures count is 1" "$LAST_OUT" "failures: 1 (of 3 collections)"

# --- (d) one collection's ETS process exits nonzero (even with a clean
#     testng-results.xml) -> exit nonzero -------------------------------
make_fake_java 'cat > "$outdir/testng-results.xml" <<XML
<testng-results ignored="0" total="5" passed="5" failed="0" skipped="0"></testng-results>
XML
case "$propsfile" in
  *hydroatlas*) exit 7 ;;
  *) exit 0 ;;
esac'
JAR_SHA256_OVERRIDE="$FAKE_JAR_SHA256"
run_ogc_ets "$WORKDIR/out-d"
if [ "$LAST_EXIT_CODE" -ne 0 ]; then
  ok "(d) a nonzero ETS exit code: the step exits nonzero"
else
  fail "(d) a nonzero ETS exit code: the step exits nonzero (got 0)"
fi
assert_contains "(d) a nonzero ETS exit code: failures count is 1" "$LAST_OUT" "failures: 1 (of 3 collections)"

# --- (e) one collection produces no testng-results.xml at all -> exit
#     nonzero, never silently treated as a pass --------------------------
make_fake_java 'case "$propsfile" in
  *fieldmaps*) exit 0 ;;
  *)
    cat > "$outdir/testng-results.xml" <<XML
<testng-results ignored="0" total="5" passed="5" failed="0" skipped="0"></testng-results>
XML
    ;;
esac'
JAR_SHA256_OVERRIDE="$FAKE_JAR_SHA256"
run_ogc_ets "$WORKDIR/out-e"
if [ "$LAST_EXIT_CODE" -ne 0 ]; then
  ok "(e) no testng-results.xml produced: exit nonzero"
else
  fail "(e) no testng-results.xml produced: exit nonzero (got 0)"
fi
assert_contains "(e) no testng-results.xml produced: reported as such" "$LAST_OUT" "no testng-results.xml"

# --- (f) fallback path: root has no summary attributes at all, but DOES
#     have passing <test-method> children -> OK (review round 1: adds
#     coverage of parse_testng_results()'s per-<test-method>-counting
#     fallback, which scenarios (a)-(e) above never exercise -- all of
#     them use a root that already carries passed/failed/skipped/total).
make_fake_java 'cat > "$outdir/testng-results.xml" <<XML
<testng-results>
  <suite>
    <test>
      <class name="x">
        <test-method status="PASS" name="t1"/>
        <test-method status="PASS" name="t2"/>
      </class>
    </test>
  </suite>
</testng-results>
XML
exit 0'
JAR_SHA256_OVERRIDE="$FAKE_JAR_SHA256"
run_ogc_ets "$WORKDIR/out-f"
assert_eq "(f) fallback path, no root attributes but passing test-method children: exit 0" "0" "$LAST_EXIT_CODE"
assert_contains "(f) fallback path, passing children: summary reports 0 failures" "$LAST_OUT" "failures: 0 (of 3 collections)"

# --- (g) fallback path: root has no summary attributes AND no
#     <test-method> children at all -> FAIL. Review round 1, Important:
#     before this fix, this parsed to failed=0/passed=0/total=0 and the
#     script reported the collection OK -- zero evidence of any test
#     having run was treated as a clean pass. A run with total==0 is now
#     always a failure, in both the attribute path and this fallback
#     path (the check lives after both paths converge on $total).
make_fake_java 'cat > "$outdir/testng-results.xml" <<XML
<testng-results></testng-results>
XML
exit 0'
JAR_SHA256_OVERRIDE="$FAKE_JAR_SHA256"
run_ogc_ets "$WORKDIR/out-g"
if [ "$LAST_EXIT_CODE" -ne 0 ]; then
  ok "(g) fallback path, zero test-method children and no attributes: exit nonzero (a zero-test run is a failure, not a pass)"
else
  fail "(g) fallback path, zero test-method children and no attributes: exit nonzero (got 0 -- a zero-test run was reported OK)"
fi
assert_contains "(g) zero-test run: all three collections counted as failures" "$LAST_OUT" "failures: 3 (of 3 collections)"
assert_contains "(g) zero-test run: reported as 0 total tests" "$LAST_OUT" "0 total tests"

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
