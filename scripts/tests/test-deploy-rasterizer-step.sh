#!/usr/bin/env bash
#
# Tests for Task 11's rasterizer deploy-pipeline changes in
# .github/workflows/deploy.yml:
#   - "Pre-create the rasterizer ECR repository (RasterizerStack, no
#     image)": the very first RasterizerStack deploy, strictly before the
#     image push, with NO rasterizerImageTag/renderedRouting context --
#     creates only the portolan-rasterizer ECR repository. C1 (final
#     review): without this step, the first deploy after merge pushes to
#     a repository that does not exist yet (ECR never auto-creates one),
#     failing the push and, because this job's steps are sequential and
#     fail-fast, never reaching "Deploy CdnStack" or "Deploy OpsStack" --
#     where the new route grammar actually lives.
#     C1 ROUND 2 (final review, re-review): this deploy is NOT idempotent
#     once the Lambda already exists -- an unguarded `cdk deploy
#     RasterizerStack` with no image tag converges the live stack back
#     down to repository-only, DELETING the already-deployed Lambda/
#     function URL/alarms, and the tag-carrying deploy below then fails
#     trying to recreate the RETAINED log group (fail-fast leaves CdnStack
#     pointing at a deleted function URL). The step therefore runs the
#     deploy ONLY when `aws ecr describe-repositories` says the repository
#     does not exist yet; every later run (repository already exists)
#     skips the deploy entirely and leaves the live stack untouched.
#   - "Build and push the rasterizer image": logs into ECR, builds
#     engines/rasterizer, tags/pushes BOTH the commit SHA and `latest`,
#     and exports RASTERIZER_IMAGE_TAG (the SHA) to GITHUB_ENV.
#   - "Deploy RasterizerStack": the SECOND RasterizerStack deploy, strictly
#     after the image push, strictly before "Deploy CdnStack", passing
#     -c rasterizerImageTag=... through the existing
#     scripts/ci-cdk-context.sh mechanism.
#   - The existing "Deploy CdnStack" step gains the same rasterizerImageTag
#     context flag plus -c renderedRouting.
#
# This test asserts (bash 3.2, shellcheck-clean; a fake `pnpm`/`cdk` and a
# fake `aws` stand in for the real tools -- no REAL network/AWS/docker/cdk
# call is ever made):
#   0. C1 (final review), guard added in round 2: "Pre-create the
#      rasterizer ECR repository (RasterizerStack, no image)" exists, runs
#      strictly before "Build and push the rasterizer image", and its own
#      script neither reads nor needs a RASTERIZER_IMAGE_TAG or
#      RENDERED_ROUTING env entry. Run for real against a fake `aws`/
#      `pnpm` (the REAL ci-cdk-context.sh): (0a) when the ECR repository
#      does NOT exist, it deploys RasterizerStack with no
#      rasterizerImageTag context flag at all (config.ts's own
#      "repository only" mode); (0b) when the repository ALREADY exists
#      (the steady-state case, true on every push after the first), it
#      checks and then skips the deploy entirely -- pinning the exact
#      destructive bug the round-2 re-review found (an unguarded deploy
#      here would delete the live Lambda on every run after the first).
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
#   5. STRUCTURALLY (review round 1, C1): every `cdk deploy` step that
#      comes AFTER "Build and push the rasterizer image" -- not just
#      "Deploy RasterizerStack" and "Deploy CdnStack" by name, but ANY
#      such step, found generically by parsing the whole file -- carries
#      BOTH a RASTERIZER_IMAGE_TAG and a RENDERED_ROUTING entry in its
#      own `env:` block. Rationale: `cdk deploy <Stack>` also
#      resynthesizes and redeploys that stack's dependency stacks using
#      THAT step's own context (see scripts/ci-cdk-context.sh's header
#      comment and deploy.yml's job-level `env:` comment) -- "Deploy
#      OpsStack" depends on CdnStack (infra/lib/build-app.ts), so a
#      step that leaks RASTERIZER_IMAGE_TAG (via GITHUB_ENV, automatic
#      for every later step) without also carrying RENDERED_ROUTING
#      silently resynthesizes CdnStack with renderedRouting defaulted
#      back to "off" and pushes that diff, reverting the feature within
#      the same job run. A future step added after the image push would
#      fail this check too if it made the same mistake.
#
# Extraction and execution technique mirrors
# scripts/tests/test-deploy-regional-stacks.sh (indentation-tracking
# `run: |` block-scalar parsing; a fake `pnpm` on a reduced PATH logging
# every invocation's argv; the REAL scripts/ci-cdk-context.sh run as-is).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEPLOY_YML="$REPO_ROOT/.github/workflows/deploy.yml"

REPO_ONLY_STEP="Pre-create the rasterizer ECR repository (RasterizerStack, no image)"
BUILD_STEP="Build and push the rasterizer image"
RASTERIZER_STEP="Deploy RasterizerStack"
CDN_STEP="Deploy CdnStack"
OPS_STEP="Deploy OpsStack"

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

# Parses $1, populating the global arrays STEP_NAMES, STEP_LINENOS,
# STEP_ENV_TEXT, STEP_RUN_TEXT -- one entry per `- name:` step in the
# file, in document order (steps with no `name:`, e.g. a bare `- uses:`,
# are skipped entirely). Same indentation-tracking technique as
# extract_step_script()/extract_all_run_blocks() above, generalized to
# track an `env:` mapping block alongside the `run: |` block scalar, so a
# later check can inspect what each step's own `env:` actually carries
# without re-parsing the file per step.
STEP_NAMES=()
STEP_LINENOS=()
STEP_ENV_TEXT=()
STEP_RUN_TEXT=()
parse_all_steps() {
  local file="$1"
  STEP_NAMES=()
  STEP_LINENOS=()
  STEP_ENV_TEXT=()
  STEP_RUN_TEXT=()

  local line indent trimmed lineno=0
  local in_env=0 env_indent=-1
  local in_run=0 run_indent=-1
  local have_step=0
  local cur_name="" cur_lineno=0 cur_env="" cur_run=""

  flush_current_step() {
    if [ "$have_step" -eq 1 ]; then
      STEP_NAMES+=("$cur_name")
      STEP_LINENOS+=("$cur_lineno")
      STEP_ENV_TEXT+=("$cur_env")
      STEP_RUN_TEXT+=("$cur_run")
    fi
  }

  while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    indent="$(count_leading_spaces "$line")"

    if [ "$in_run" -eq 1 ]; then
      if [[ -n "${line//[[:space:]]/}" ]] && [ "$indent" -le "$run_indent" ]; then
        in_run=0
      else
        cur_run="$cur_run"$'\n'"$line"
        continue
      fi
    fi
    if [ "$in_env" -eq 1 ]; then
      if [[ -n "${line//[[:space:]]/}" ]] && [ "$indent" -le "$env_indent" ]; then
        in_env=0
      else
        cur_env="$cur_env"$'\n'"$line"
        continue
      fi
    fi

    case "$line" in
      *"- name: "*)
        flush_current_step
        cur_name="${line#*- name: }"
        cur_lineno="$lineno"
        cur_env=""
        cur_run=""
        have_step=1
        ;;
    esac

    trimmed="${line#"${line%%[![:space:]]*}"}"
    case "$trimmed" in
      "env:"*)
        in_env=1
        env_indent="$indent"
        ;;
      "run: |"*)
        in_run=1
        run_indent="$indent"
        ;;
    esac
  done < "$file"
  flush_current_step
}

# =========================================================================
# 0. C1 (final review): "Pre-create the rasterizer ECR repository (RasterizerStack, no image)"
#    exists and runs strictly before the image push.
# =========================================================================
REPO_ONLY_LINE="$(step_line_number "$REPO_ONLY_STEP")"
if [ -n "$REPO_ONLY_LINE" ]; then
  ok "step \"$REPO_ONLY_STEP\" exists"
else
  fail "step \"$REPO_ONLY_STEP\" exists"
fi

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

# C1 (final review): the ECR-repository-only deploy must run strictly
# before the image push, or the first deploy after merge fails the push
# (ECR never auto-creates a repository).
if [ -n "$REPO_ONLY_LINE" ] && [ -n "$BUILD_LINE" ] && [ "$REPO_ONLY_LINE" -lt "$BUILD_LINE" ]; then
  ok "\"$REPO_ONLY_STEP\" runs strictly before \"$BUILD_STEP\""
else
  fail "\"$REPO_ONLY_STEP\" runs strictly before \"$BUILD_STEP\" (lines: repo-only=$REPO_ONLY_LINE, build=$BUILD_LINE)"
fi

REPO_ONLY_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$REPO_ONLY_STEP")"
if [ -n "${REPO_ONLY_SCRIPT//[[:space:]]/}" ]; then
  ok "extracted a non-empty run: block for \"$REPO_ONLY_STEP\""
else
  fail "extracted a non-empty run: block for \"$REPO_ONLY_STEP\""
fi

BUILD_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$BUILD_STEP")"
RASTERIZER_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$RASTERIZER_STEP")"
CDN_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$CDN_STEP")"
OPS_SCRIPT="$(extract_step_script "$DEPLOY_YML" "$OPS_STEP")"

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

# C1 (final review): static shape of the repository-only deploy -- same
# ci-cdk-context.sh mechanism, no hard-coded -c flag, never mentions
# "latest" (it deploys no image at all).
assert_contains "$REPO_ONLY_STEP calls ci-cdk-context.sh" "$REPO_ONLY_SCRIPT" "ci-cdk-context.sh"
assert_contains "$REPO_ONLY_STEP deploys RasterizerStack" "$REPO_ONLY_SCRIPT" "cdk deploy RasterizerStack"
assert_not_contains "$REPO_ONLY_STEP script never mentions latest" "$REPO_ONLY_SCRIPT" "latest"

# C1 round 2 (final review, re-review): the step must actually run the
# existence guard, not just the deploy -- a plain `cdk deploy
# RasterizerStack` with no image tag is destructive once the Lambda
# already exists (see the functional (0a)/(0b) checks below).
assert_contains "$REPO_ONLY_STEP checks whether the ECR repository already exists" \
  "$REPO_ONLY_SCRIPT" "aws ecr describe-repositories"

# =========================================================================
# 5. STRUCTURAL (review round 1, C1): every `cdk deploy` step found AFTER
#    "Build and push the rasterizer image" in document order -- parsed
#    generically, by name pattern not a fixed list, so a future step
#    added after the image push is covered automatically -- carries BOTH
#    a RASTERIZER_IMAGE_TAG and a RENDERED_ROUTING entry in its own
#    `env:` block. Catches exactly the "Deploy OpsStack" gap from review
#    round 1: OpsStack depends on CdnStack (infra/lib/build-app.ts), so
#    `cdk deploy OpsStack` also resynthesizes and redeploys CdnStack with
#    OpsStack's own context -- if that context carries
#    RASTERIZER_IMAGE_TAG (leaked automatically via GITHUB_ENV to every
#    later step) without RENDERED_ROUTING, CdnStack gets silently
#    redeployed with renderedRouting defaulted back to "off".
# =========================================================================
parse_all_steps "$DEPLOY_YML"

BUILD_INDEX=-1
for i in "${!STEP_NAMES[@]}"; do
  if [ "${STEP_NAMES[$i]}" = "$BUILD_STEP" ]; then
    BUILD_INDEX="$i"
    break
  fi
done

if [ "$BUILD_INDEX" -ge 0 ]; then
  ok "found \"$BUILD_STEP\" while walking the parsed step list"
else
  fail "found \"$BUILD_STEP\" while walking the parsed step list"
fi

CHECKED_DEPLOY_STEPS=0
if [ "$BUILD_INDEX" -ge 0 ]; then
  for ((i = BUILD_INDEX + 1; i < ${#STEP_NAMES[@]}; i++)); do
    step_name="${STEP_NAMES[$i]}"
    step_run="${STEP_RUN_TEXT[$i]}"
    step_env="${STEP_ENV_TEXT[$i]}"
    if printf '%s' "$step_run" | grep -qE '\bcdk[[:space:]]+deploy\b'; then
      CHECKED_DEPLOY_STEPS=$((CHECKED_DEPLOY_STEPS + 1))
      assert_contains "step \"$step_name\" (after the image-push step) carries a RASTERIZER_IMAGE_TAG env entry" \
        "$step_env" "RASTERIZER_IMAGE_TAG"
      assert_contains "step \"$step_name\" (after the image-push step) carries a RENDERED_ROUTING env entry" \
        "$step_env" "RENDERED_ROUTING"
    fi
  done
fi
if [ "$CHECKED_DEPLOY_STEPS" -gt 0 ]; then
  ok "checked $CHECKED_DEPLOY_STEPS cdk-deploy step(s) after the image-push step for the context pair"
else
  fail "checked at least one cdk-deploy step after the image-push step for the context pair (found none)"
fi

# =========================================================================
# 6. Functional: run each extracted step script for real (fake pnpm/cdk,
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

# C1 round 2 (final review): a fake `aws` standing in for
# `aws ecr describe-repositories`, the existence guard the repository-only
# deploy step now runs through -- every invocation is logged so a test can
# also assert whether the guard ran `aws` at all.
#
# C1 round 3 (final review, re-review): FAKE_AWS_ECR_MODE has three
# values, not two, matching the three outcomes the round-3 fail-closed
# guard distinguishes:
#   - "exists": the describe call succeeds (exit 0) -- repository present.
#   - "not_found": the describe call fails with stderr naming
#     RepositoryNotFoundException -- the one unambiguous "truly absent"
#     signal the guard treats as safe to deploy against.
#   - "other_error": the describe call fails with a DIFFERENT error (here,
#     AccessDeniedException -- the GUARANTEED outcome until an
#     administrator's OidcStack redeploy grants gha-deploy any ecr:*
#     action at all) -- the guard must treat this as a hard failure, NOT
#     as "repository absent", since guessing wrong here would delete the
#     live rasterizer Lambda.
cat > "$FAKE_BIN/aws" <<'FAKE_AWS_EOF'
#!/usr/bin/env bash
set -euo pipefail
: "${FAKE_AWS_ECR_MODE:?FAKE_AWS_ECR_MODE must be set by the test (exists|not_found|other_error)}"
: "${AWS_LOG:?AWS_LOG must be set by the test}"
printf '%s\n' "$*" >> "$AWS_LOG"
if [ "$1" = "ecr" ] && [ "$2" = "describe-repositories" ]; then
  case "$FAKE_AWS_ECR_MODE" in
    exists)
      exit 0
      ;;
    not_found)
      echo "An error occurred (RepositoryNotFoundException) when calling the DescribeRepositories operation: The repository with name 'portolan-rasterizer' does not exist in the registry with id '123456789012'" >&2
      exit 254
      ;;
    other_error)
      echo "An error occurred (AccessDeniedException) when calling the DescribeRepositories operation: User: arn:aws:sts::123456789012:assumed-role/gha-deploy/GitHubActions is not authorized to perform: ecr:DescribeRepositories" >&2
      exit 255
      ;;
    *)
      echo "fake aws: unknown FAKE_AWS_ECR_MODE: $FAKE_AWS_ECR_MODE" >&2
      exit 1
      ;;
  esac
fi
echo "fake aws: unexpected invocation: $*" >&2
exit 1
FAKE_AWS_EOF
chmod +x "$FAKE_BIN/aws"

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
REPO_ONLY_ENV="$BASE_ENV AWS_REGION=us-west-2 ECR_REPOSITORY=portolan-rasterizer"

# --- (0a) C1 (final review): the ECR-repository-only deploy, run on a
#     repository that does NOT exist yet (the true "first run ever" case)
#     -- must succeed, must actually call `aws ecr describe-repositories`
#     first, and (since the repository doesn't exist) must then run
#     `cdk deploy RasterizerStack` with no rasterizerImageTag flag, i.e.
#     config.ts's own "repository only" mode. ---
PNPM_LOG_0A="$WORKDIR/pnpm-0a.log"
AWS_LOG_0A="$WORKDIR/aws-0a.log"
: > "$PNPM_LOG_0A"
: > "$AWS_LOG_0A"
run_step_script "$REPO_ONLY_STEP (repository does not exist)" "$REPO_ONLY_SCRIPT" \
  "$REPO_ONLY_ENV PNPM_LOG=$PNPM_LOG_0A AWS_LOG=$AWS_LOG_0A FAKE_AWS_ECR_MODE=not_found"
assert_eq "(0a) $REPO_ONLY_STEP exits 0 when the repository does not exist" "0" "$LAST_EXIT_CODE"
if grep -q '^ecr describe-repositories ' "$AWS_LOG_0A"; then
  ok "(0a) $REPO_ONLY_STEP actually checks aws ecr describe-repositories"
else
  fail "(0a) $REPO_ONLY_STEP actually checks aws ecr describe-repositories"
fi
DEPLOY_LINE_0A="$(grep '^exec cdk deploy RasterizerStack ' "$PNPM_LOG_0A" || true)"
if [ -n "$DEPLOY_LINE_0A" ]; then
  ok "(0a) $REPO_ONLY_STEP deploys RasterizerStack when the repository does not exist"
else
  fail "(0a) $REPO_ONLY_STEP deploys RasterizerStack when the repository does not exist"
fi
assert_not_contains "(0a) $REPO_ONLY_STEP adds no rasterizerImageTag flag" \
  "$DEPLOY_LINE_0A" "rasterizerImageTag"
assert_not_contains "(0a) $REPO_ONLY_STEP adds no renderedRouting flag" \
  "$DEPLOY_LINE_0A" "renderedRouting"

# --- (0b) C1 ROUND 2 (final review, re-review): the SAME step, run on a
#     repository that ALREADY exists -- the steady-state case, true on
#     every ordinary push once the first deploy has landed. A plain,
#     unguarded `cdk deploy RasterizerStack` with no rasterizerImageTag
#     here is destructive: it converges the live stack back down to
#     repository-only, deleting the already-deployed Lambda/function
#     URL/alarms. The guard must therefore skip the deploy entirely once
#     the repository exists -- this is the assertion that would have
#     been RED against the round-1 (unguarded) shape of this step, since
#     that shape calls `cdk deploy RasterizerStack` unconditionally
#     regardless of FAKE_AWS_ECR_MODE. ---
PNPM_LOG_0B="$WORKDIR/pnpm-0b.log"
AWS_LOG_0B="$WORKDIR/aws-0b.log"
: > "$PNPM_LOG_0B"
: > "$AWS_LOG_0B"
run_step_script "$REPO_ONLY_STEP (repository already exists)" "$REPO_ONLY_SCRIPT" \
  "$REPO_ONLY_ENV PNPM_LOG=$PNPM_LOG_0B AWS_LOG=$AWS_LOG_0B FAKE_AWS_ECR_MODE=exists"
assert_eq "(0b) $REPO_ONLY_STEP exits 0 when the repository already exists" "0" "$LAST_EXIT_CODE"
if grep -q '^ecr describe-repositories ' "$AWS_LOG_0B"; then
  ok "(0b) $REPO_ONLY_STEP actually checks aws ecr describe-repositories"
else
  fail "(0b) $REPO_ONLY_STEP actually checks aws ecr describe-repositories"
fi
DEPLOY_LINE_0B="$(grep '^exec cdk deploy RasterizerStack ' "$PNPM_LOG_0B" || true)"
if [ -z "$DEPLOY_LINE_0B" ]; then
  ok "(0b) $REPO_ONLY_STEP does NOT redeploy RasterizerStack when the repository already exists (would delete the live Lambda)"
else
  fail "(0b) $REPO_ONLY_STEP does NOT redeploy RasterizerStack when the repository already exists (would delete the live Lambda) (deployed anyway: $DEPLOY_LINE_0B)"
fi

# --- (0c) C1 ROUND 3 (final review, re-review): the SAME step, run when
#     `aws ecr describe-repositories` fails for a reason OTHER than
#     RepositoryNotFoundException (here, AccessDeniedException -- the
#     GUARANTEED outcome until an administrator's OidcStack redeploy
#     grants gha-deploy any ecr:* action at all). The round-2 guard was
#     FAIL-OPEN: `if aws ...; then skip; else deploy; fi` cannot tell
#     AccessDenied apart from "repository truly absent" and takes the
#     destructive deploy branch regardless -- this is the assertion that
#     is RED against that fail-open shape (it deploys anyway) and GREEN
#     against the round-3 fail-closed shape (it exits non-zero and never
#     deploys). ---
PNPM_LOG_0C="$WORKDIR/pnpm-0c.log"
AWS_LOG_0C="$WORKDIR/aws-0c.log"
: > "$PNPM_LOG_0C"
: > "$AWS_LOG_0C"
run_step_script "$REPO_ONLY_STEP (describe-repositories fails for another reason)" "$REPO_ONLY_SCRIPT" \
  "$REPO_ONLY_ENV PNPM_LOG=$PNPM_LOG_0C AWS_LOG=$AWS_LOG_0C FAKE_AWS_ECR_MODE=other_error"
if [ "$LAST_EXIT_CODE" -ne 0 ]; then
  ok "(0c) $REPO_ONLY_STEP exits non-zero when describe-repositories fails for another reason"
else
  fail "(0c) $REPO_ONLY_STEP exits non-zero when describe-repositories fails for another reason (exited 0)"
fi
if grep -q '^ecr describe-repositories ' "$AWS_LOG_0C"; then
  ok "(0c) $REPO_ONLY_STEP actually checks aws ecr describe-repositories"
else
  fail "(0c) $REPO_ONLY_STEP actually checks aws ecr describe-repositories"
fi
DEPLOY_LINE_0C="$(grep '^exec cdk deploy RasterizerStack ' "$PNPM_LOG_0C" || true)"
if [ -z "$DEPLOY_LINE_0C" ]; then
  ok "(0c) $REPO_ONLY_STEP does NOT deploy RasterizerStack when it cannot tell whether the repository exists (would risk deleting the live Lambda on a wrong guess)"
else
  fail "(0c) $REPO_ONLY_STEP does NOT deploy RasterizerStack when it cannot tell whether the repository exists (deployed anyway: $DEPLOY_LINE_0C)"
fi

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

# --- (d) review round 1, C1: Deploy OpsStack also carries both flags.
#     OpsStack depends on CdnStack, so its own `cdk deploy OpsStack`
#     resynthesizes and redeploys CdnStack with THIS step's context --
#     if renderedRouting were missing here while rasterizerImageTag
#     leaked in (as it does, via GITHUB_ENV), CdnStack would get
#     silently redeployed with renderedRouting defaulted back to "off". ---
PNPM_LOG_D="$WORKDIR/pnpm-d.log"
: > "$PNPM_LOG_D"
run_step_script "Deploy OpsStack" "$OPS_SCRIPT" \
  "$BASE_ENV RASTERIZER_IMAGE_TAG=deadbeef1234 RENDERED_ROUTING=on PNPM_LOG=$PNPM_LOG_D"
assert_eq "(d) Deploy OpsStack exits 0 with RASTERIZER_IMAGE_TAG and RENDERED_ROUTING set" "0" "$LAST_EXIT_CODE"
DEPLOY_LINE_D="$(grep '^exec cdk deploy OpsStack ' "$PNPM_LOG_D" || true)"
assert_contains "(d) Deploy OpsStack passes rasterizerImageTag as a context flag" \
  "$DEPLOY_LINE_D" "rasterizerImageTag=deadbeef1234"
assert_contains "(d) Deploy OpsStack passes renderedRouting as a context flag" \
  "$DEPLOY_LINE_D" "renderedRouting=on"
assert_not_contains "(d) Deploy OpsStack never passes latest as the deployed tag" \
  "$DEPLOY_LINE_D" "rasterizerImageTag=latest"

# =========================================================================
echo
echo "$PASS passed, $FAIL failed"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
