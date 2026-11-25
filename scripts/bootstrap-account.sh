#!/usr/bin/env bash
#
# One-time phase 0 account setup for tiles.portolan-sdi.org (docs/plan.md,
# "Phase 0 -- Foundation"). Run from the Radiant Earth management account
# (424242424242, AWS CLI profile "radiant-earth").
#
# Without --execute this prints every command it would run and changes
# nothing. With --execute it runs each step for real and pauses for
# confirmation before moving on to the next one.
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

usage() {
  cat <<EOF
Usage: $SCRIPT_NAME <root-email> [--execute]

  <root-email>   Root user email for the new "$NEW_ACCOUNT_NAME" AWS
                 account. Required. It can never be reused once the
                 account exists.
  --execute      Actually run the AWS CLI / cdk commands below. Without
                 this flag every command is printed and nothing changes.

Runs the one-time phase 0 steps from docs/plan.md against the Radiant
Earth management account (424242424242, AWS CLI profile "$MGMT_PROFILE"):
  1. Create the "$NEW_ACCOUNT_NAME" member account
  2. Create the "$OU_NAME" organizational unit and move the account into it
  3. Create an Identity Center permission set and assign it to the account
  4. Check the new account's Lambda concurrent-executions quota and
     request an increase to $TARGET_LAMBDA_CONCURRENCY
  5. cdk bootstrap both workload regions (${REGIONS[*]}) in the new account

See docs/runbook/phase-0-account.md for the organization guard policies,
the ~/.aws/config profile block, DNS delegation at the registrar, and the
checks that prove phase 0 is done -- none of that is run by this script.
EOF
}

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

EXECUTE=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --execute)
      EXECUTE=true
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

if [[ "$ROOT_EMAIL" != *"@"* ]]; then
  echo "error: '$ROOT_EMAIL' does not look like an email address" >&2
  exit 1
fi

if [[ "$EXECUTE" == true ]]; then
  echo "*** --execute given: the commands below WILL run against account 424242424242 (profile $MGMT_PROFILE). ***"
else
  echo "*** Dry run: printing commands only. Nothing will be created or changed. Pass --execute to run them. ***"
fi
echo

STEP_NUM=0
NEW_ACCOUNT_ID="<NEW_ACCOUNT_ID>"

show_step() {
  STEP_NUM=$((STEP_NUM + 1))
  echo "== Step $STEP_NUM: $1 =="
}

show_command() {
  printf '  $ %s\n' "$*"
}

confirm_next_step() {
  echo
  if [[ "$EXECUTE" == true ]]; then
    read -r -p "Press Enter to continue to the next step (Ctrl-C to stop here)... " _
    echo
  fi
}

step1_create_account() {
  show_step "Create the \"$NEW_ACCOUNT_NAME\" member account"
  show_command aws organizations create-account \
    --profile "$MGMT_PROFILE" \
    --email "$ROOT_EMAIL" \
    --account-name "$NEW_ACCOUNT_NAME"
  show_command aws organizations describe-create-account-status \
    --profile "$MGMT_PROFILE" \
    --create-account-request-id '<CREATE_ACCOUNT_REQUEST_ID>'

  if [[ "$EXECUTE" == true ]]; then
    local create_id status account_id failure_reason
    create_id=$(aws organizations create-account \
      --profile "$MGMT_PROFILE" \
      --email "$ROOT_EMAIL" \
      --account-name "$NEW_ACCOUNT_NAME" \
      --query 'CreateAccountStatus.Id' --output text)
    echo "  create-account request: $create_id"
    echo "  Waiting for account creation to finish..."
    while true; do
      status=$(aws organizations describe-create-account-status \
        --profile "$MGMT_PROFILE" \
        --create-account-request-id "$create_id" \
        --query 'CreateAccountStatus.State' --output text)
      case "$status" in
        SUCCEEDED)
          account_id=$(aws organizations describe-create-account-status \
            --profile "$MGMT_PROFILE" \
            --create-account-request-id "$create_id" \
            --query 'CreateAccountStatus.AccountId' --output text)
          break
          ;;
        FAILED)
          failure_reason=$(aws organizations describe-create-account-status \
            --profile "$MGMT_PROFILE" \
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
  fi
  confirm_next_step
}

step2_ou_and_move() {
  show_step "Create the \"$OU_NAME\" OU and move $NEW_ACCOUNT_NAME into it"
  show_command aws organizations list-roots --profile "$MGMT_PROFILE"
  show_command aws organizations create-organizational-unit \
    --profile "$MGMT_PROFILE" --parent-id '<ROOT_ID>' --name "$OU_NAME"
  show_command aws organizations move-account \
    --profile "$MGMT_PROFILE" \
    --account-id "$NEW_ACCOUNT_ID" \
    --source-parent-id '<ROOT_ID>' \
    --destination-parent-id '<OU_ID>'

  if [[ "$EXECUTE" == true ]]; then
    local root_id ou_id
    root_id=$(aws organizations list-roots --profile "$MGMT_PROFILE" \
      --query 'Roots[0].Id' --output text)
    ou_id=$(aws organizations create-organizational-unit \
      --profile "$MGMT_PROFILE" --parent-id "$root_id" --name "$OU_NAME" \
      --query 'OrganizationalUnit.Id' --output text)
    aws organizations move-account \
      --profile "$MGMT_PROFILE" \
      --account-id "$NEW_ACCOUNT_ID" \
      --source-parent-id "$root_id" \
      --destination-parent-id "$ou_id"
    echo "  Moved $NEW_ACCOUNT_ID into OU $ou_id (under root $root_id)"
  fi
  confirm_next_step
}

step3_permission_set() {
  show_step "Create an Identity Center permission set and assign it to the account"
  show_command aws sso-admin list-instances --profile "$MGMT_PROFILE"
  show_command aws sso-admin create-permission-set \
    --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' \
    --name "$PERMISSION_SET_NAME" \
    --session-duration PT4H
  show_command aws sso-admin attach-managed-policy-to-permission-set \
    --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' \
    --permission-set-arn '<PERMISSION_SET_ARN>' \
    --managed-policy-arn arn:aws:iam::aws:policy/AdministratorAccess
  show_command aws sso-admin create-account-assignment \
    --profile "$MGMT_PROFILE" \
    --instance-arn '<SSO_INSTANCE_ARN>' \
    --target-id "$NEW_ACCOUNT_ID" \
    --target-type AWS_ACCOUNT \
    --permission-set-arn '<PERMISSION_SET_ARN>' \
    --principal-type USER \
    --principal-id '<YOUR_IDENTITY_CENTER_USER_ID>'

  if [[ "$EXECUTE" == true ]]; then
    local instance_arn identity_store_id ps_arn
    instance_arn=$(aws sso-admin list-instances --profile "$MGMT_PROFILE" \
      --query 'Instances[0].InstanceArn' --output text)
    identity_store_id=$(aws sso-admin list-instances --profile "$MGMT_PROFILE" \
      --query 'Instances[0].IdentityStoreId' --output text)
    ps_arn=$(aws sso-admin create-permission-set \
      --profile "$MGMT_PROFILE" --instance-arn "$instance_arn" \
      --name "$PERMISSION_SET_NAME" --session-duration PT4H \
      --query 'PermissionSet.PermissionSetArn' --output text)
    aws sso-admin attach-managed-policy-to-permission-set \
      --profile "$MGMT_PROFILE" --instance-arn "$instance_arn" \
      --permission-set-arn "$ps_arn" \
      --managed-policy-arn arn:aws:iam::aws:policy/AdministratorAccess
    echo "  Created permission set: $ps_arn"
    echo "  This script does not know your Identity Center user id."
    echo "  Look it up and finish the assignment by hand, e.g.:"
    echo "    aws identitystore list-users --identity-store-id $identity_store_id --profile $MGMT_PROFILE"
    echo "    aws sso-admin create-account-assignment --profile $MGMT_PROFILE \\"
    echo "      --instance-arn $instance_arn --target-id $NEW_ACCOUNT_ID --target-type AWS_ACCOUNT \\"
    echo "      --permission-set-arn $ps_arn --principal-type USER --principal-id <your-user-id>"
    echo "  Then add the \"$WORKLOAD_PROFILE\" profile to ~/.aws/config and run"
    echo "  'aws sso login --profile $WORKLOAD_PROFILE' before step 4 -- see"
    echo "  docs/runbook/phase-0-account.md."
  fi
  confirm_next_step
}

step4_lambda_quota() {
  show_step "Check and raise the Lambda concurrent-executions quota"
  show_command aws service-quotas get-service-quota \
    --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE"
  show_command aws service-quotas request-service-quota-increase \
    --profile "$WORKLOAD_PROFILE" --region us-west-2 \
    --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" \
    --desired-value "$TARGET_LAMBDA_CONCURRENCY"

  if [[ "$EXECUTE" == true ]]; then
    local current
    current=$(aws service-quotas get-service-quota \
      --profile "$WORKLOAD_PROFILE" --region us-west-2 \
      --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" \
      --query 'Quota.Value' --output text)
    echo "  Current Lambda concurrent-executions quota: $current"
    if awk -v c="$current" -v t="$TARGET_LAMBDA_CONCURRENCY" 'BEGIN { exit !(c < t) }'; then
      aws service-quotas request-service-quota-increase \
        --profile "$WORKLOAD_PROFILE" --region us-west-2 \
        --service-code lambda --quota-code "$LAMBDA_QUOTA_CODE" \
        --desired-value "$TARGET_LAMBDA_CONCURRENCY"
      echo "  Requested an increase to $TARGET_LAMBDA_CONCURRENCY (AWS typically approves this within a few hours)."
    else
      echo "  Already at or above $TARGET_LAMBDA_CONCURRENCY; no request needed."
    fi
  fi
  confirm_next_step
}

step5_cdk_bootstrap() {
  show_step "cdk bootstrap both workload regions in the new account"
  for region in "${REGIONS[@]}"; do
    show_command pnpm --prefix infra exec cdk bootstrap \
      "aws://${NEW_ACCOUNT_ID}/${region}" \
      --profile "$WORKLOAD_PROFILE" \
      -c "account=${NEW_ACCOUNT_ID}"
  done

  if [[ "$EXECUTE" == true ]]; then
    for region in "${REGIONS[@]}"; do
      pnpm --prefix infra exec cdk bootstrap \
        "aws://${NEW_ACCOUNT_ID}/${region}" \
        --profile "$WORKLOAD_PROFILE" \
        -c "account=${NEW_ACCOUNT_ID}"
    done
  fi
  confirm_next_step
}

main() {
  step1_create_account
  step2_ou_and_move
  step3_permission_set
  step4_lambda_quota
  step5_cdk_bootstrap

  echo "Phase 0 script steps done."
  echo "Next: the organization guard policies, the ~/.aws/config profile"
  echo "block, DNS delegation at the registrar, and the checks that prove"
  echo "phase 0 is done -- see docs/runbook/phase-0-account.md -- then"
  echo "deploy the stacks per infra/README.md."
}

main
