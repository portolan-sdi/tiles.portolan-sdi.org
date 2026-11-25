#!/usr/bin/env bash
#
# One-time phase 0 account setup for tiles.portolan-sdi.org (docs/plan.md,
# "Phase 0 -- Foundation"). Run from the Radiant Earth management account
# (424242424242, AWS CLI profile "radiant-earth").
#
# Without --execute this prints every command it would run and changes
# nothing. With --execute, before doing anything irreversible it looks up
# whether that thing already exists (so re-running after a partial run, or
# after the account already exists, never creates a duplicate), prints
# exactly what it is about to do, and requires the operator to type the
# literal word "yes" -- anything else, including empty input or EOF, aborts
# with nothing changed. --execute also refuses to run at all unless stdin is
# an interactive terminal.
#
# This script does NOT cover: the organization guard policies, the
# ~/.aws/config profile block, DNS delegation at the registrar, or the
# checks that prove phase 0 is done -- see docs/runbook/phase-0-account.md
# for those.
set -euo pipefail

SCRIPT_NAME="$(basename "$0")"
MGMT_PROFILE="radiant-earth"
NEW_ACCOUNT_NAME="Portolan Tiles"
OU_NAME="Portolan"
PERMISSION_SET_NAME="PortolanTilesAdministrator"
WORKLOAD_PROFILE="portolan-tiles"
LAMBDA_QUOTA_CODE="L-B99A9384"
TARGET_LAMBDA_CONCURRENCY=1000
REGIONS=(us-west-2 us-east-1)

# Mutable state, given sane defaults here so this file can also be sourced
# (by scripts/tests/test-bootstrap-account.sh) without running argument
# parsing or main() -- see the "sourced vs. executed" guard at the bottom.
ROOT_EMAIL=""
EXECUTE=false
ACCOUNT_ID_OVERRIDE=""
FROM_STEP=1
NEW_ACCOUNT_ID="<NEW_ACCOUNT_ID>"

usage() {
  cat <<EOF
Usage: $SCRIPT_NAME <root-email> [--execute] [--account-id ID] [--from-step N]

  <root-email>    Root user email for the new "$NEW_ACCOUNT_NAME" AWS
                  account. Required. It can never be reused once the
                  account exists.
  --execute       Actually run the AWS CLI / cdk commands below, asking
                  for confirmation before each one. Without this flag
                  every command is printed and nothing changes. Requires
                  an interactive terminal on stdin.
  --account-id ID Use this existing account id instead of looking one up
                  or creating one. Required alongside --execute if
                  --from-step is greater than 1 (step 1 is what would
                  normally discover or create the account id).
  --from-step N   Resume from step N (1-5), skipping the earlier steps
                  entirely. Useful after a partial run.

Runs the one-time phase 0 steps from docs/plan.md against the Radiant
Earth management account (424242424242, AWS CLI profile "$MGMT_PROFILE"):
  1. Find or create the "$NEW_ACCOUNT_NAME" member account
  2. Create the "$OU_NAME" organizational unit (if needed) and move the
     account into it (if it isn't already there)
  3. Create an Identity Center permission set (if needed) and print the
     commands to finish assigning it to the account
  4. Check the new account's Lambda concurrent-executions quota and
     request an increase to $TARGET_LAMBDA_CONCURRENCY (if needed)
  5. cdk bootstrap both workload regions (${REGIONS[*]}) in the new account

Every step is safe to re-run: each looks up whether its work is already
done before proposing to do it, and a create-account request already in
progress is waited on instead of a new one being started. This script
never issues organizations create-account more than once across any
sequence of runs for the same root email / account name.

See docs/runbook/phase-0-account.md for the organization guard policies,
the ~/.aws/config profile block, DNS delegation at the registrar, and the
checks that prove phase 0 is done -- none of that is run by this script.
EOF
}

# A real (if minimal) shape check: non-empty local part, an "@", a domain
# with at least one dot, and no whitespace anywhere. Rejects "a@", "@b",
# bare "@", and anything containing a space.
is_valid_email() {
  [[ "$1" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]]
}

# Prints each argument individually shell-quoted (bash's own `%q` quoting
# via printf), so the line is literally copy-paste-safe even when an
# argument contains spaces (e.g. --account-name "Portolan Tiles").
show_command() {
  local out="  $" arg
  for arg in "$@"; do
    out+=" $(printf '%q' "$arg")"
  done
  printf '%s\n' "$out"
}

show_step() {
  echo "== Step $1: $2 =="
}

# Requires the literal word "yes" (case-sensitive) typed on its own line.
# Empty input and EOF both count as "no". Returns 0 for yes, 1 otherwise;
# never exits on its own, so callers decide what aborting means.
confirm_step() {
  local reply=""
  read -r -p "$1 Type exactly 'yes' to proceed: " reply || reply=""
  [[ "$reply" == "yes" ]]
}

# Called once, only from main() (never when a step function is unit-tested
# directly), immediately before anything mutating can run.
require_tty_if_executing() {
  if [[ "$EXECUTE" == true ]] && [[ ! -t 0 ]]; then
    echo "error: --execute requires an interactive terminal on stdin (refusing to run non-interactively)" >&2
    exit 1
  fi
}

step1_create_account() {
  show_step 1 "Find or create the \"$NEW_ACCOUNT_NAME\" member account"

  if [[ -n "$ACCOUNT_ID_OVERRIDE" ]]; then
    NEW_ACCOUNT_ID="$ACCOUNT_ID_OVERRIDE"
    echo "  Using --account-id $NEW_ACCOUNT_ID; skipping lookup and create-account entirely."
    return
  fi

  show_command aws organizations list-accounts --profile "$MGMT_PROFILE" \
    --query "Accounts[?Name=='${NEW_ACCOUNT_NAME}' || Email=='${ROOT_EMAIL}'].Id | [0]" --output text
  show_command aws organizations create-account --profile "$MGMT_PROFILE" \
    --email "$ROOT_EMAIL" --account-name "$NEW_ACCOUNT_NAME"
  show_command aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
    --create-account-request-id '<CREATE_ACCOUNT_REQUEST_ID>'

  [[ "$EXECUTE" == true ]] || return 0

  local existing_id
  existing_id=$(aws organizations list-accounts --profile "$MGMT_PROFILE" \
    --query "Accounts[?Name=='${NEW_ACCOUNT_NAME}' || Email=='${ROOT_EMAIL}'].Id | [0]" --output text)
  if [[ "$existing_id" != "None" ]] && [[ -n "$existing_id" ]]; then
    NEW_ACCOUNT_ID="$existing_id"
    echo "  Found an existing account matching this name or email: $NEW_ACCOUNT_ID. Not creating a new one."
    return
  fi

  local create_id
  create_id=$(aws organizations list-create-account-status --profile "$MGMT_PROFILE" \
    --states IN_PROGRESS \
    --query "CreateAccountStatuses[?AccountName=='${NEW_ACCOUNT_NAME}'].Id | [0]" --output text)
  if [[ "$create_id" != "None" ]] && [[ -n "$create_id" ]]; then
    echo "  Found an in-progress create-account request: $create_id. Waiting on it instead of starting another."
  else
    echo
    echo "  This creates a brand new AWS account."
    echo "  - Root email: $ROOT_EMAIL -- this can never be reused for another AWS account."
    echo "  - The account cannot be fully deleted for at least 90 days after creation."
    if ! confirm_step "Create the \"$NEW_ACCOUNT_NAME\" account with that root email now?"; then
      echo "Aborted: no account created." >&2
      exit 1
    fi
    create_id=$(aws organizations create-account --profile "$MGMT_PROFILE" \
      --email "$ROOT_EMAIL" --account-name "$NEW_ACCOUNT_NAME" \
      --query 'CreateAccountStatus.Id' --output text)
    echo "  create-account request: $create_id"
  fi

  echo "  Waiting for account creation to finish..."
  local status account_id failure_reason
  while true; do
    status=$(aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
      --create-account-request-id "$create_id" \
      --query 'CreateAccountStatus.State' --output text)
    case "$status" in
      SUCCEEDED)
        account_id=$(aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
          --create-account-request-id "$create_id" \
          --query 'CreateAccountStatus.AccountId' --output text)
        break
        ;;
      FAILED)
        failure_reason=$(aws organizations describe-create-account-status --profile "$MGMT_PROFILE" \
          --create-account-request-id "$create_id" \
          --query 'CreateAccountStatus.FailureReason' --output text)
        echo "error: account creation failed: $failure_reason" >&2
        exit 1
        ;;
      *)
        sleep 10
        ;;
    esac
  done
  NEW_ACCOUNT_ID="$account_id"
  echo "  Created account: $NEW_ACCOUNT_ID"
}

step2_ou_and_move() {
  show_step 2 "Create the \"$OU_NAME\" OU (if needed) and move $NEW_ACCOUNT_NAME into it (if needed)"
  show_command aws organizations list-roots --profile "$MGMT_PROFILE"
  show_command aws organizations create-organizational-unit --profile "$MGMT_PROFILE" \
    --parent-id '<ROOT_ID>' --name "$OU_NAME"
  show_command aws organizations move-account --profile "$MGMT_PROFILE" \
    --account-id "$NEW_ACCOUNT_ID" --source-parent-id '<CURRENT_PARENT_ID>' --destination-parent-id '<OU_ID>'

  [[ "$EXECUTE" == true ]] || return 0

  local root_id ou_id current_parent_id need_create_ou=false need_move=false

  root_id=$(aws organizations list-roots --profile "$MGMT_PROFILE" --query 'Roots[0].Id' --output text)

  ou_id=$(aws organizations list-organizational-units-for-parent --profile "$MGMT_PROFILE" \
    --parent-id "$root_id" --query "OrganizationalUnits[?Name=='${OU_NAME}'].Id | [0]" --output text)
  if [[ "$ou_id" == "None" ]] || [[ -z "$ou_id" ]]; then
    need_create_ou=true
    ou_id=""
  else
    echo "  Found existing OU \"$OU_NAME\": $ou_id"
  fi

  current_parent_id=$(aws organizations list-parents --profile "$MGMT_PROFILE" \
    --child-id "$NEW_ACCOUNT_ID" --query 'Parents[0].Id' --output text)

  if [[ "$need_create_ou" == true ]] || [[ "$current_parent_id" != "$ou_id" ]]; then
    need_move=true
  else
    echo "  Account $NEW_ACCOUNT_ID is already in OU $ou_id; nothing to move."
  fi

  if [[ "$need_create_ou" == false ]] && [[ "$need_move" == false ]]; then
    return
  fi

  echo
  echo "  About to:"
  [[ "$need_create_ou" == true ]] && echo "  - create OU \"$OU_NAME\" under root $root_id"
  [[ "$need_move" == true ]] && echo "  - move account $NEW_ACCOUNT_ID out of $current_parent_id"
  if ! confirm_step "Apply the OU change(s) above?"; then
    echo "Aborted: no OU change made." >&2
    exit 1
  fi

  if [[ "$need_create_ou" == true ]]; then
    ou_id=$(aws organizations create-organizational-unit --profile "$MGMT_PROFILE" \
      --parent-id "$root_id" --name "$OU_NAME" --query 'OrganizationalUnit.Id' --output text)
    echo "  Created OU: $ou_id"
  fi
  if [[ "$need_move" == true ]]; then
    aws organizations move-account --profile "$MGMT_PROFILE" \
      --account-id "$NEW_ACCOUNT_ID" \
      --source-parent-id "$current_parent_id" \
      --destination-parent-id "$ou_id"
    echo "  Moved $NEW_ACCOUNT_ID into OU $ou_id"
  fi
}

step3_permission_set() {
  show_step 3 "Create an Identity Center permission set (if needed) and assign it to the account"
  show_command aws sso-admin list-instances --profile "$MGMT_PROFILE"
  show_command aws sso-admin create-permission-set --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --name "$PERMISSION_SET_NAME" --session-duration PT4H
  show_command aws sso-admin attach-managed-policy-to-permission-set --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --permission-set-arn '<PERMISSION_SET_ARN>' \
    --managed-policy-arn arn:aws:iam::aws:policy/AdministratorAccess
  show_command aws sso-admin create-account-assignment --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' --target-id "$NEW_ACCOUNT_ID" --target-type AWS_ACCOUNT \
    --permission-set-arn '<PERMISSION_SET_ARN>' --principal-type USER \
    --principal-id '<YOUR_IDENTITY_CENTER_USER_ID>'

  [[ "$EXECUTE" == true ]] || return 0

  local instance_arn identity_store_id ps_arn need_create_ps=false need_attach=false

  instance_arn=$(aws sso-admin list-instances --profile "$MGMT_PROFILE" \
    --query 'Instances[0].InstanceArn' --output text)
  identity_store_id=$(aws sso-admin list-instances --profile "$MGMT_PROFILE" \
    --query 'Instances[0].IdentityStoreId' --output text)

  ps_arn=""
  local arns_text arn name
  arns_text=$(aws sso-admin list-permission-sets --profile "$MGMT_PROFILE" \
    --instance-arn "$instance_arn" --query 'PermissionSets' --output text)
  for arn in $arns_text; do
    name=$(aws sso-admin describe-permission-set --profile "$MGMT_PROFILE" \
      --instance-arn "$instance_arn" --permission-set-arn "$arn" \
      --query 'PermissionSet.Name' --output text)
    if [[ "$name" == "$PERMISSION_SET_NAME" ]]; then
      ps_arn="$arn"
      break
    fi
  done

  if [[ -z "$ps_arn" ]]; then
    need_create_ps=true
  else
    echo "  Found existing permission set \"$PERMISSION_SET_NAME\": $ps_arn"
    local attached
    attached=$(aws sso-admin list-managed-policies-in-permission-set --profile "$MGMT_PROFILE" \
      --instance-arn "$instance_arn" --permission-set-arn "$ps_arn" \
      --query "AttachedManagedPolicies[?Arn=='arn:aws:iam::aws:policy/AdministratorAccess'] | [0]" --output text)
    if [[ "$attached" == "None" ]] || [[ -z "$attached" ]]; then
      need_attach=true
    fi
  fi

  if [[ "$need_create_ps" == true ]] || [[ "$need_attach" == true ]]; then
    echo
    echo "  About to:"
    [[ "$need_create_ps" == true ]] && echo "  - create permission set \"$PERMISSION_SET_NAME\""
    echo "  - attach AdministratorAccess to it"
    if ! confirm_step "Apply the permission set change(s) above?"; then
      echo "Aborted: no permission set change made." >&2
      exit 1
    fi
    if [[ "$need_create_ps" == true ]]; then
      ps_arn=$(aws sso-admin create-permission-set --profile "$MGMT_PROFILE" \
        --instance-arn "$instance_arn" --name "$PERMISSION_SET_NAME" --session-duration PT4H \
        --query 'PermissionSet.PermissionSetArn' --output text)
      echo "  Created permission set: $ps_arn"
    fi
    aws sso-admin attach-managed-policy-to-permission-set --profile "$MGMT_PROFILE" \
      --instance-arn "$instance_arn" --permission-set-arn "$ps_arn" \
      --managed-policy-arn arn:aws:iam::aws:policy/AdministratorAccess
    echo "  Attached AdministratorAccess to $ps_arn"
  else
    echo "  Permission set \"$PERMISSION_SET_NAME\" already exists with AdministratorAccess attached; nothing to change."
  fi

  echo "  This script does not know your Identity Center user id, and does not"
  echo "  create the account assignment automatically (aws sso-admin"
  echo "  list-account-assignments will tell you if one already exists). Look"
  echo "  up the user id and run the assignment by hand, e.g.:"
  echo "    aws identitystore list-users --identity-store-id $identity_store_id --profile $MGMT_PROFILE"
  echo "    aws sso-admin create-account-assignment --profile $MGMT_PROFILE \\"
  echo "      --instance-arn $instance_arn --target-id $NEW_ACCOUNT_ID --target-type AWS_ACCOUNT \\"
  echo "      --permission-set-arn $ps_arn --principal-type USER --principal-id <your-user-id>"
  echo "  Then add the \"$WORKLOAD_PROFILE\" profile to ~/.aws/config and run"
  echo "  'aws sso login --profile $WORKLOAD_PROFILE' before step 4 -- see"
  echo "  docs/runbook/phase-0-account.md."
}

step4_lambda_quota() {
  show_step 4 "Check and raise the Lambda concurrent-executions quota"
  show_command aws service-quotas get-service-quota --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE"
  show_command aws service-quotas request-service-quota-increase --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" --desired-value "$TARGET_LAMBDA_CONCURRENCY"

  [[ "$EXECUTE" == true ]] || return 0

  local current
  current=$(aws service-quotas get-service-quota --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" --query 'Quota.Value' --output text)
  echo "  Current Lambda concurrent-executions quota: $current"
  if awk -v c="$current" -v t="$TARGET_LAMBDA_CONCURRENCY" 'BEGIN { exit !(c < t) }'; then
    echo
    echo "  About to request a quota increase to $TARGET_LAMBDA_CONCURRENCY."
    if ! confirm_step "Request this quota increase?"; then
      echo "Aborted: no quota increase requested." >&2
      exit 1
    fi
    aws service-quotas request-service-quota-increase --profile "$WORKLOAD_PROFILE" --region us-west-2 \
      --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" --desired-value "$TARGET_LAMBDA_CONCURRENCY"
    echo "  Requested an increase to $TARGET_LAMBDA_CONCURRENCY (AWS typically approves this within a few hours)."
  else
    echo "  Already at or above $TARGET_LAMBDA_CONCURRENCY; no request needed."
  fi
}

step5_cdk_bootstrap() {
  show_step 5 "cdk bootstrap both workload regions in the new account"
  local region
  for region in "${REGIONS[@]}"; do
    show_command pnpm --prefix infra exec cdk bootstrap "aws://${NEW_ACCOUNT_ID}/${region}" \
      --profile "$WORKLOAD_PROFILE" -c "account=${NEW_ACCOUNT_ID}"
  done

  [[ "$EXECUTE" == true ]] || return 0

  echo
  if ! confirm_step "Run cdk bootstrap for both regions above?"; then
    echo "Aborted: cdk bootstrap not run." >&2
    exit 1
  fi
  for region in "${REGIONS[@]}"; do
    pnpm --prefix infra exec cdk bootstrap "aws://${NEW_ACCOUNT_ID}/${region}" \
      --profile "$WORKLOAD_PROFILE" -c "account=${NEW_ACCOUNT_ID}"
  done
}

main() {
  require_tty_if_executing

  (( FROM_STEP <= 1 )) && step1_create_account
  (( FROM_STEP <= 2 )) && step2_ou_and_move
  (( FROM_STEP <= 3 )) && step3_permission_set
  (( FROM_STEP <= 4 )) && step4_lambda_quota
  (( FROM_STEP <= 5 )) && step5_cdk_bootstrap

  echo
  echo "Phase 0 script steps done."
  echo "Next: the organization guard policies, the ~/.aws/config profile"
  echo "block, DNS delegation at the registrar, and the checks that prove"
  echo "phase 0 is done -- see docs/runbook/phase-0-account.md -- then"
  echo "deploy the stacks per infra/README.md."
}

# Running directly executes main(); sourcing (scripts/tests/test-bootstrap-account.sh)
# only defines the functions and variables above, so tests can set state and
# call individual step functions without going through argument parsing,
# the tty gate, or any of the other steps.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  if [[ $# -lt 1 ]]; then
    usage >&2
    exit 1
  fi
  if [[ "$1" == "-h" ]] || [[ "$1" == "--help" ]]; then
    usage
    exit 0
  fi

  ROOT_EMAIL="$1"
  shift

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --execute)
        EXECUTE=true
        ;;
      --account-id)
        shift
        [[ $# -gt 0 ]] || { echo "error: --account-id requires a value" >&2; exit 1; }
        ACCOUNT_ID_OVERRIDE="$1"
        ;;
      --from-step)
        shift
        [[ $# -gt 0 ]] || { echo "error: --from-step requires a value" >&2; exit 1; }
        FROM_STEP="$1"
        if [[ ! "$FROM_STEP" =~ ^[1-5]$ ]]; then
          echo "error: --from-step must be an integer from 1 to 5, got: $FROM_STEP" >&2
          exit 1
        fi
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "error: unknown argument: $1" >&2
        usage >&2
        exit 1
        ;;
    esac
    shift
  done

  if ! is_valid_email "$ROOT_EMAIL"; then
    echo "error: '$ROOT_EMAIL' does not look like a valid email address" >&2
    exit 1
  fi

  if (( FROM_STEP > 1 )) && [[ "$EXECUTE" == true ]] && [[ -z "$ACCOUNT_ID_OVERRIDE" ]]; then
    echo "error: --from-step $FROM_STEP with --execute also requires --account-id (step 1, which would normally find or create the account id, is being skipped)" >&2
    exit 1
  fi

  if [[ "$EXECUTE" == true ]]; then
    echo "*** --execute given: the commands below WILL run against account 424242424242 (profile $MGMT_PROFILE). ***"
  else
    echo "*** Dry run: printing commands only. Nothing will be created or changed. Pass --execute to run them. ***"
  fi
  echo

  main
fi
