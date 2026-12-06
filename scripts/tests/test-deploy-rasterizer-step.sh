#!/usr/bin/env bash
#
# Tests for Task 11's rasterizer deploy-pipeline changes in
# .github/workflows/deploy.yml:
#   - "Build and push the rasterizer image": logs into ECR, builds
#     engines/rasterizer, tags/pushes BOTH the commit SHA and `latest`,
#     and exports RASTERIZER_IMAGE_TAG (the SHA) to GITHUB_ENV.
#   - "Deploy RasterizerStack": strictly after the image push, strictly
#     before "Deploy CdnStack", passing -c rasterizerImageTag=... through
#     the existing scripts/ci-cdk-context.sh mechanism.
#   - The existing "Deploy CdnStack" step gains the same rasterizerImageTag
#     context flag plus -c renderedRouting.
#
# This test asserts (bash 3.2, shellcheck-clean, no network/AWS/docker/cdk
# ever invoked):
#   1. all three steps exist, in the required order (build-push step
#      strictly before "Deploy RasterizerStack", strictly before
#      "Deploy CdnStack").
#   2. no run: body anywhere in deploy.yml interpolates a GitHub expression
#      (`${{ ... }}`) directly -- every value crosses an `env:` block
#      first, matching the rest of this file's own discipline.
#   3. "Deploy RasterizerStack" and "Deploy CdnStack" pass the rasterizer
#      image tag as a `-c rasterizerImageTag=...` context flag (verified
#      by actually running each step's extracted script against a fake
#      `pnpm`/`cdk`, with the real scripts/ci-cdk-context.sh), and never
#      pass `latest` as that tag.
#   4. the build-and-push step's own script builds/tags/pushes `latest`
#      for convenience, but the value it exports to GITHUB_ENV as
#      RASTERIZER_IMAGE_TAG is never the literal "latest".
#
# Extraction and execution technique mirrors
# scripts/tests/test-deploy-regional-stacks.sh (indentation-tracking
# `run: |` block-scalar parsing; a fake `pnpm` on a reduced PATH logging
# every invocation's argv; the REAL scripts/ci-cdk-context.sh run as-is).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEPLOY_YML="$REPO_ROOT/.github/workflows/deploy.yml"

BUILD_STEP="Build and push the rasterizer image"
RASTERIZER_STEP="Deploy RasterizerStack"
CDN_STEP="Deploy CdnStack"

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

count_leading_spaces() {
  local s="$1" n=0
  while [ "${s:$n:1}" = " " ]; do
    n=$((n + 1))
  done
  printf '%s' "$n"
}

# Extracts the `run: |` block text of the step named exactly $2 from
# workflow file $1 (same indentation-tracking approach as
# test-deploy-regional-stacks.sh's extract_step_script()).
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

# Extracts the text of EVERY `run: |` block in the whole file, regardless
# of step, concatenated -- used only for the file-wide "no directly
# interpolated GitHub expression" check below.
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

step_line_number() {
  local wanted="$1"
  { grep -nF -- "- name: $wanted" "$DEPLOY_YML" || true; } | head -1 | cut -d: -f1
}

# =========================================================================
# 1. All three steps exist, in the required strict order.
# =========================================================================
BUILD_LINE="$(step_line_number "$BUILD_STEP")"
RASTERIZER_LINE="$(step_line_number "$RASTERIZER_STEP")"
CDN_LINE="$(step_line_number "$CDN_STEP")"

if [ -n "$BUILD_LINE" ]; then
  ok "step \"$BUILD_STEP\" exists"
else
  fail "step \"$BUILD_STEP\" exists"
fi
if [ -n "$RASTERIZER_LINE" ]; then
  ok "step \"$RASTERIZER_STEP\" exists"
else
  fail "step \"$RASTERIZER_STEP\" exists"
fi
if [ -n "$CDN_LINE" ]; then
  ok "step \"$CDN_STEP\" exists"
else
  fail "step \"$CDN_STEP\" exists"
fi

if [ -n "$BUILD_LINE" ] && [ -n "$RASTERIZER_LINE" ] && [ "$BUILD_LINE" -lt "$RASTERIZER_LINE" ]; then
  ok "\"$BUILD_STEP\" runs strictly before \"$RASTERIZER_STEP\""
else
  fail "\"$BUILD_STEP\" runs strictly before \"$RASTERIZER_STEP\" (lines: build=$BUILD_LINE, rasterizer=$RASTERIZER_LINE)"
fi
if [ -n "$RASTERIZER_LINE" ] && [ -n "$CDN_LINE" ] && [ "$RASTERIZER_LINE" -lt "$CDN_LINE" ]; then
  ok "\"$RASTERIZER_STEP\" runs strictly before \"$CDN_STEP\""
else
  fail "\"$RASTERIZER_STEP\" runs strictly before \"$CDN_STEP\" (lines: rasterizer=$RASTERIZER_LINE, cdn=$CDN_LINE)"
fi

BUILD_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$BUILD_STEP")"
RASTERIZER_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$RASTERIZER_STEP")"
CDN_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$CDN_STEP")"

if [ -n "${BUILD_SCRIPT//[[:space:]]/}" ]; then
  ok "extracted a non-empty run: block for \"$BUILD_STEP\""
else
  fail "extracted a non-empty run: block for \"$BUILD_STEP\""
fi
if [ -n "${RASTERIZER_SCRIPT//[[:space:]]/}" ]; then
  ok "extracted a non-empty run: block for \"$RASTERIZER_STEP\""
else
  fail "extracted a non-empty run: block for \"$RASTERIZER_STEP\""
fi
if [ -n "${CDN_SCRIPT//[[:space:]]/}" ]; then
  ok "extracted a non-empty run: block for \"$CDN_STEP\""
else
  fail "extracted a non-empty run: block for \"$CDN_STEP\""
fi

# =========================================================================
# 2. No run: body anywhere in deploy.yml interpolates a GitHub expression
#    directly -- every value must cross an env: block first.
# =========================================================================
ALL_RUN_TEXT="$(extract_all_run_blocks "$DEPLOY_YML")"
# shellcheck disable=SC2016 # literal text to match, not expansion
GITHUB_EXPRESSION_MARKER='${{'
if printf '%s' "$ALL_RUN_TEXT" | grep -qF "$GITHUB_EXPRESSION_MARKER"; then
  fail "no run: body in deploy.yml interpolates a GitHub expression directly (found $GITHUB_EXPRESSION_MARKER)"
else
  ok "no run: body in deploy.yml interpolates a GitHub expression directly"
fi

# =========================================================================
# 3. Shape of the build-and-push step: logs into ECR, builds
#    engines/rasterizer, tags/pushes BOTH the sha and latest, and exports
#    RASTERIZER_IMAGE_TAG -- but never the literal "latest" -- to
#    GITHUB_ENV.
# =========================================================================
assert_contains "build step logs into ECR" "$BUILD_SCRIPT" "aws ecr get-login-password"
assert_contains "build step builds engines/rasterizer" "$BUILD_SCRIPT" "engines/rasterizer"
assert_contains "build step runs docker build" "$BUILD_SCRIPT" "docker build"
assert_contains "build step runs docker push" "$BUILD_SCRIPT" "docker push"
assert_contains "build step tags/pushes latest" "$BUILD_SCRIPT" "latest"
assert_contains "build step exports RASTERIZER_IMAGE_TAG to GITHUB_ENV" "$BUILD_SCRIPT" "GITHUB_ENV"
assert_contains "build step exports RASTERIZER_IMAGE_TAG by name" "$BUILD_SCRIPT" "RASTERIZER_IMAGE_TAG="
assert_not_contains "build step never exports RASTERIZER_IMAGE_TAG=latest" "$BUILD_SCRIPT" "RASTERIZER_IMAGE_TAG=latest"
assert_not_contains "build step never interpolates github.sha directly" "$BUILD_SCRIPT" "github.sha"

# =========================================================================
# 4. Static shape of "Deploy RasterizerStack" and "Deploy CdnStack": both
#    use scripts/ci-cdk-context.sh (never a hard-coded -c flag of their
#    own -- test-ci-cdk-context.sh's check_workflow_file() already
#    enforces that repo-wide), and neither script text ever mentions
#    "latest".
# =========================================================================
assert_contains "Deploy RasterizerStack calls ci-cdk-context.sh" "$RASTERIZER_SCRIPT" "ci-cdk-context.sh"
assert_contains "Deploy RasterizerStack deploys RasterizerStack" "$RASTERIZER_SCRIPT" "cdk deploy RasterizerStack"
assert_not_contains "Deploy RasterizerStack script never mentions latest" "$RASTERIZER_SCRIPT" "latest"
assert_contains "Deploy CdnStack calls ci-cdk-context.sh" "$CDN_SCRIPT" "ci-cdk-context.sh"
assert_contains "Deploy CdnStack deploys CdnStack" "$CDN_SCRIPT" "cdk deploy CdnStack"
assert_not_contains "Deploy CdnStack script never mentions latest" "$CDN_SCRIPT" "latest"

# =========================================================================
# 5. Functional: run each extracted step script for real (fake pnpm/cdk,
#    the REAL scripts/ci-cdk-context.sh) and inspect exactly what context
#    reached `cdk deploy`.
# =========================================================================
FAKE_BIN="$WORKDIR/bin"
mkdir -p "$FAKE_BIN"
cat > "$FAKE_BIN/pnpm" <<'FAKE_PNPM_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${PNPM_LOG:?PNPM_LOG must be set by the test}"
printf '%s\n' "$*" >> "$PNPM_LOG"
if [ "$1" = "exec" ] && [ "$2" = "cdk" ] && [ "$3" = "deploy" ]; then
  exit 0
fi
echo "fake pnpm: unexpected invocation: $*" >&2
exit 1
FAKE_PNPM_EOF
chmod +x "$FAKE_BIN/pnpm"

# Runs extracted script $2 (named $1, for messages) with cwd=infra/ (so its
# own relative ../scripts/ci-cdk-context.sh resolves to the REAL script)
# and a PATH reduced to the fake bin dir plus the standard system
# directories, with the env assignments given in $3 (a single string,
# NAME=VALUE pairs separated by spaces -- none of this test's values
# contain spaces) layered on top of a minimal base environment.
run_step_script() {
  local script_text="$2" extra_env="$3"
  local script_file="$WORKDIR/step.sh"
  {
    echo "#!/usr/bin/env bash"
    echo "set -eo pipefail"
    printf '%s\n' "$script_text"
  } > "$script_file"
  chmod +x "$script_file"
  local outfile="$WORKDIR/out" errfile="$WORKDIR/err"
  LAST_EXIT_CODE=0
  (
    cd "$REPO_ROOT/infra"
    # shellcheck disable=SC2086 # intentional word-splitting of NAME=VALUE pairs
    env -i PATH="$FAKE_BIN:/usr/bin:/bin:/usr/sbin:/sbin" $extra_env bash "$script_file"
  ) > "$outfile" 2> "$errfile" || LAST_EXIT_CODE=$?
}

BASE_ENV='AWS_ACCOUNT_ID=123456789012 ALERT_EMAIL=ops@example.org GATEWAY_ASSET_PATH=y'

# --- (a) Deploy RasterizerStack, image tag set: tag reaches cdk deploy ---
PNPM_LOG_A="$WORKDIR/pnpm-a.log"
: > "$PNPM_LOG_A"
run_step_script "Deploy RasterizerStack" "$RASTERIZER_SCRIPT" \
  "$BASE_ENV RASTERIZER_IMAGE_TAG=deadbeef1234 PNPM_LOG=$PNPM_LOG_A"
assert_eq "(a) Deploy RasterizerStack exits 0 with RASTERIZER_IMAGE_TAG set" "0" "$LAST_EXIT_CODE"
DEPLOY_LINE_A="$(grep '^exec cdk deploy RasterizerStack ' "$PNPM_LOG_A" || true)"
assert_contains "(a) Deploy RasterizerStack passes rasterizerImageTag as a context flag" \
  "$DEPLOY_LINE_A" "rasterizerImageTag=deadbeef1234"
assert_not_contains "(a) Deploy RasterizerStack never passes latest as the deployed tag" \
  "$DEPLOY_LINE_A" "rasterizerImageTag=latest"

# --- (b) Deploy CdnStack, image tag + renderedRouting=on: both reach cdk deploy ---
PNPM_LOG_B="$WORKDIR/pnpm-b.log"
: > "$PNPM_LOG_B"
run_step_script "Deploy CdnStack" "$CDN_SCRIPT" \
  "$BASE_ENV RASTERIZER_IMAGE_TAG=deadbeef1234 RENDERED_ROUTING=on PNPM_LOG=$PNPM_LOG_B"
assert_eq "(b) Deploy CdnStack exits 0 with RASTERIZER_IMAGE_TAG and RENDERED_ROUTING set" "0" "$LAST_EXIT_CODE"
DEPLOY_LINE_B="$(grep '^exec cdk deploy CdnStack ' "$PNPM_LOG_B" || true)"
assert_contains "(b) Deploy CdnStack passes rasterizerImageTag as a context flag" \
  "$DEPLOY_LINE_B" "rasterizerImageTag=deadbeef1234"
assert_contains "(b) Deploy CdnStack passes renderedRouting as a context flag" \
  "$DEPLOY_LINE_B" "renderedRouting=on"
assert_not_contains "(b) Deploy CdnStack never passes latest as the deployed tag" \
  "$DEPLOY_LINE_B" "rasterizerImageTag=latest"

# --- (c) First-ever run / rollback: image tag and renderedRouting both
#     unset (e.g. a step running before the image was ever pushed, or the
#     RENDERED_ROUTING repository variable never configured) -> the step
#     still succeeds, and neither flag is added (infra/lib/config.ts's own
#     defaults -- undefined tag, "off" routing -- win, which never trips
#     its cross-field validation). ---
PNPM_LOG_C="$WORKDIR/pnpm-c.log"
: > "$PNPM_LOG_C"
run_step_script "Deploy CdnStack (no rasterizer context at all)" "$CDN_SCRIPT" \
  "$BASE_ENV PNPM_LOG=$PNPM_LOG_C"
assert_eq "(c) Deploy CdnStack still exits 0 with no rasterizer context at all" "0" "$LAST_EXIT_CODE"
DEPLOY_LINE_C="$(grep '^exec cdk deploy CdnStack ' "$PNPM_LOG_C" || true)"
assert_not_contains "(c) Deploy CdnStack adds no rasterizerImageTag flag when unset" \
  "$DEPLOY_LINE_C" "rasterizerImageTag"
assert_not_contains "(c) Deploy CdnStack adds no renderedRouting flag when unset" \
  "$DEPLOY_LINE_C" "renderedRouting"

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
