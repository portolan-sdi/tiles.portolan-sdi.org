# Runbook: Phase 0 — account setup

One-time setup before anything in `infra/` is deployed. See `docs/plan.md`,
"Phase 0 — Foundation", for why; this is the how. Most of the AWS CLI calls
below are also what `scripts/bootstrap-account.sh` prints and (with
`--execute`) runs; this document additionally covers the organization guard
policies, the `~/.aws/config` profile block, DNS delegation, and the checks
that prove the phase is done — none of which the script does.

## Prerequisites

- A monitored email address for the new account's root user. It can never
  be reused for another AWS account once used here.
- The `radiant-earth` AWS CLI profile configured against the Radiant Earth
  management account (`<MGMT_ACCOUNT_ID>`, alias `radiantearth`), via IAM
  Identity Center: SSO region `us-west-2`, start URL `<SSO_START_URL>`
  (from your organisation's IAM Identity Center settings).
- A recent AWS CLI (old versions are missing commands used here).
- Copy `scripts/bootstrap-account.local.env.example` to
  `scripts/bootstrap-account.local.env` and fill in `MGMT_ACCOUNT_ID` (and,
  optionally, `SSO_START_URL`) with values from the organisation's AWS
  access portal / IAM Identity Center settings -- or export
  `PORTOLAN_MGMT_ACCOUNT_ID` / `PORTOLAN_SSO_START_URL` instead. Never
  commit `scripts/bootstrap-account.local.env` (it's git-ignored).

## Before you run it

- Run `aws sso login --profile radiant-earth` first — step 1 needs a live
  management-account session to look up or create the account.
- Run `pnpm --dir infra install --frozen-lockfile` so step 5's `cdk`
  binary exists (it checks for `infra/node_modules/.bin/cdk` and stops
  with this exact command if it's missing).
- Run the script once **without** `--execute` and read the output: it
  prints every AWS CLI / cdk command it would run, in order, before you
  commit to anything.
- Have the root email ready, and know it can never be reused for another
  AWS account once step 1 creates the account with it.
- Know that step 1 is irreversible: once `organizations create-account`
  succeeds, the account exists for at least 90 days no matter what you do
  next. Everything downstream (steps 2–5) is safe to re-run.
- The script may be run from any directory (it resolves `infra/` from its
  own location, not your current directory).

### If the verification email never arrives

AWS sends a verification email to the root email address as part of
account creation; if it doesn't show up:

- If the root email is a Google Group, check its pending-members /
  moderation queue and spam folder — group settings can silently hold or
  drop mail from senders outside the group. Confirm the group's "Who can
  post" setting allows anyone on the web (AWS's sending address isn't a
  group member).
- The account and the "Portolan Tiles" Identity Center permission set
  assignment both work in the meantime — steps 2–5 don't need the root
  email to be verified, only to have been entered correctly (which the
  script's own email-match check already confirms against `describe-
  account`).
- The root password itself can be set or reset later, whenever the
  verification email does arrive, from the sign-in page using "Forgot
  password" with that root email address — there's no deadline tied to
  phase 0 for doing this.

## 1–5. Create the account, OU, permission set, quota increase, cdk bootstrap

Run:

```sh
scripts/bootstrap-account.sh <root-email>          # dry run: prints every command
scripts/bootstrap-account.sh <root-email> --execute # runs them, pausing between steps
```

This creates the "Portolan Tiles" member account from the management
account, moves it into a new "Portolan" organizational unit, creates an
Identity Center permission set (`PortolanTilesAdministrator`,
`AdministratorAccess`), and grants your own Identity Center user
`AdministratorAccess` on the new account via that permission set.

**Finding or creating the account (step 1).** Before anything else in
`--execute` mode, the script runs `aws sts get-caller-identity --profile
radiant-earth` and aborts if that fails or returns anything other than
`<MGMT_ACCOUNT_ID>` — it refuses to guess which management account it's
pointed at. (If you resume from step 2 or later with `--account-id`, this
same check, plus the `--account-id` verification described next, runs as
a preflight before that step — step 1 isn't the only place it happens.)
It then looks up every account in the organization (name, email, and
**status**) and matches by exact name "Portolan Tiles" or by the given
root email (case-insensitive):
- one match with status `ACTIVE` → adopts it, creates nothing;
- a match whose status is **not** `ACTIVE` (e.g. `SUSPENDED` or
  `PENDING_CLOSURE`) → aborts, naming the account id and status;
- more than one match → aborts, listing every match;
- no match → checks every create-account request ever made for "Portolan
  Tiles" (all states, not just in-progress):
  - an `IN_PROGRESS` request → asks to wait on it instead of starting
    another (Organizations doesn't return the email a request was made
    with, so this can't be verified until the account exists);
  - a `SUCCEEDED` request whose account isn't visible in the lookup above
    yet → aborts ("wait a minute and re-run"), rather than racing a
    duplicate create;
  - otherwise → proceeds to create the account, after confirming (showing
    the management account id, the new account's name, and the root
    email together).

Whichever way the account is adopted (an existing match, a waited-on
request, a fresh create, or `--account-id`), the script fetches a fresh
`describe-account` and **aborts if its email doesn't match the root email
you gave** — a wrong root email on a 90-day-irreversible, never-reusable
resource is never allowed to pass silently.

If you pass `--account-id ID` (exactly 12 digits), it's verified the same
way — must exist, be `ACTIVE`, be named "Portolan Tiles", not be the
management account itself, and have the given root email — before being
adopted. `--from-step N` for `N` > 1 **requires** `--account-id` (in both
dry-run and `--execute` mode): step 1, which would otherwise discover it,
is being skipped, so every command the script prints needs the real id,
not a placeholder.

On a create-account `FAILED` result, the script names the AWS failure
reason (e.g. `EMAIL_ALREADY_EXISTS`, `ACCOUNT_LIMIT_EXCEEDED`) with a
one-line explanation. If it times out waiting for the account to finish
creating, it exits with the request id and the exact command to re-run
(re-running finds that same in-progress request rather than starting a
second one).

**The Identity Center account assignment (step 3).** If the permission set
already existed before this run and the script attaches
`AdministratorAccess` to it (as opposed to one it just created, which has
no provisioned accounts yet), it also runs `sso-admin
provision-permission-set --target-type ALL_PROVISIONED_ACCOUNTS` and waits
for it to finish, so any account it was already assigned to doesn't keep
the stale policy set. Then the script resolves your own Identity Center
user from your current SSO session (the ARN's session name is your
Identity Center `UserName`, or `aws identitystore describe-user` for
`--principal-id`) and, after confirming, grants it `AdministratorAccess`
on the new account — skipping if that assignment already exists. If it
can't resolve your user automatically (you're not signed in via SSO, the
lookup finds zero or multiple matches, or the resolved id doesn't look
like an Identity Center user id), it prints the two manual commands
instead, explains why, and exits 0 with the re-run hint for step 4 — pass
`--principal-id <your-identity-center-user-id>` to skip the lookup
entirely (the script then looks that id up with `describe-user` so it can
show you its name before granting anything; a lookup failure there
aborts, since an override it can't show you is not granted).

**The `portolan-tiles` profile (before steps 4 and 5).** Both steps run
against the new account via the `portolan-tiles` CLI profile, which this
script never creates or edits. Before either one, it checks (via `aws
configure list-profiles`, a purely local lookup) whether that profile
exists. If it doesn't, it prints a complete, pasteable `~/.aws/config`
block (see "Profile block" below, with the real account id filled in),
tells you to run `aws sso login --profile portolan-tiles`, and exits 0
with the exact re-run command (reconstructed from the arguments you
actually gave, e.g. `--from-step 4 --account-id <id>`, plus `--execute`,
`--alert-email`, or `--principal-id` if you used them).

Step 4 checks the new account's Lambda concurrent-executions quota and
requests an increase to 1,000 if needed. `aws service-quotas
get-service-quota` can return `NoSuchResourceException` in a brand-new
account before Service Quotas has caught up, so the script falls back to
the account-wide setting, which always works:

```sh
aws service-quotas get-service-quota --profile portolan-tiles --region us-west-2 \
  --service-code lambda --quota-code L-B99A9384
aws lambda get-account-settings --profile portolan-tiles --region us-west-2
aws service-quotas list-requested-service-quota-change-history-by-quota --profile portolan-tiles --region us-west-2 \
  --service-code lambda --quota-code L-B99A9384
aws service-quotas request-service-quota-increase --profile portolan-tiles --region us-west-2 \
  --service-code lambda --quota-code L-B99A9384 --desired-value 1000
```

When the value came from the fallback, the script says so ("read from
Lambda account settings; Service Quotas is not answering in this account
yet") so you understand why a later increase request through Service
Quotas might also fail. It skips the request if one is already open
(`PENDING` or `CASE_OPENED`); if it can't even check for an open request,
it warns and offers to request one anyway (a duplicate request is
rejected by AWS and is harmless). New accounts often start at 10, which
makes the gateway Lambda's reserved concurrency (a circuit breaker, see
`docs/plan.md` component 8) impossible to set usefully. AWS typically
approves the increase within a few hours. Nothing in step 4 aborts the
run any more except typing something other than "yes" at its confirmation
prompt, which itself just skips the request (not the whole run) — a
failed quota *read* (both the direct call and its fallback), a failed
*request*, and a failed open-request *check* are all warnings that let
step 5 run regardless.

Step 5 checks that `infra/node_modules/.bin/cdk` exists (stopping with
the `pnpm --dir infra install --frozen-lockfile` command and a re-run hint
if not), then runs `cdk bootstrap` in both workload regions (`us-west-2`
for everything except the certificate and WAF, which must be in
`us-east-1`) so CDK has the roles and S3/ECR assets it needs before any
`cdk deploy`. It does this through `scripts/cdk.sh` (`scripts/cdk.sh
--profile portolan-tiles bootstrap aws://<id>/<region> -c account=<id> -c
alertEmail=<addr>`), not by invoking `pnpm exec cdk --profile
portolan-tiles` directly — see `infra/README.md`, "Why a wrapper", for why:
cdk's own config loader couldn't reliably resolve every profile shape the
AWS CLI accepts. It passes `-c account=<id>` and `-c alertEmail=<addr>` on
every `cdk bootstrap` call, since `infra/lib/config.ts` requires both
context values; `alertEmail` defaults to the root email, or pass
`--alert-email ADDR` to the script to use a different address (validated
the same way as the root email). If one region's bootstrap fails, the
script exits non-zero naming it — re-running `--from-step 5` is safe (an
already-bootstrapped region is a no-op).

## Profile block

What the script prints before steps 4/5 if `portolan-tiles` doesn't exist
yet depends on whether `~/.aws/config` already has an `sso_session` set on
the `radiant-earth` profile:

- If it does, the script prints only the profile section, reusing that
  session name:

  ```ini
  [profile portolan-tiles]
  sso_session = radiant-earth
  sso_account_id = <NEW_ACCOUNT_ID>
  sso_role_name = PortolanTilesAdministrator
  region = us-west-2
  ```

- If it doesn't (e.g. `radiant-earth` is configured some other way), the
  script prints a new, self-contained session too:

  ```ini
  [sso-session portolan-tiles]
  sso_start_url = <SSO_START_URL>
  sso_region = us-west-2
  sso_registration_scopes = sso:account:access

  [profile portolan-tiles]
  sso_session = portolan-tiles
  sso_account_id = <NEW_ACCOUNT_ID>
  sso_role_name = PortolanTilesAdministrator
  region = us-west-2
  ```

  (If `SSO_START_URL` isn't configured, the script prints this same
  placeholder plus a line pointing at your organisation's IAM Identity
  Center settings, rather than guessing or erroring.)

Either way, add the printed block to `~/.aws/config` by hand (remove the
dead `portolan-cdn` stub entry if one is still present) — the script never
edits that file itself. Commands that need `us-east-1` (the certificate
and WAF) pass `--region us-east-1` explicitly rather than needing a
second profile.

If a brand-new `[sso-session portolan-tiles]` was added (the second shape
above, not reusing `radiant-earth`'s existing session), `aws sso login
--profile portolan-tiles` opens its **own** browser approval the first
time, separate from the one you already did for `radiant-earth` — it's a
distinct SSO session as far as the CLI and your browser are concerned,
even though it's the same IAM Identity Center instance and the same you
approving it.

## Organization guard policies

Attach these as Service Control Policies on the "Portolan" OU (not the
whole organization), so they bind the new account without touching any
other account under `radiant-earth`. All run with `--profile radiant-earth`.

**Deny public Lambda function URLs.** Every function URL origin behind
CloudFront in this account uses `AuthType AWS_IAM`; this policy makes it
impossible to accidentally expose one with `AuthType NONE`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyPublicFunctionUrls",
      "Effect": "Deny",
      "Action": ["lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig"],
      "Resource": "*",
      "Condition": {
        "StringEquals": { "lambda:FunctionUrlAuthType": "NONE" }
      }
    }
  ]
}
```

**Deny leaving the organization**, so the account cannot be detached
(accidentally or otherwise) without going through the management account:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyLeaveOrganization",
      "Effect": "Deny",
      "Action": "organizations:LeaveOrganization",
      "Resource": "*"
    }
  ]
}
```

**Region restriction**, limiting workloads to the two regions this project
uses (`us-west-2` and `us-east-1`), with the standard exceptions for global
services:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyOutsideApprovedRegions",
      "Effect": "Deny",
      "NotAction": [
        "iam:*",
        "organizations:*",
        "sts:*",
        "support:*",
        "budgets:*",
        "ce:*",
        "cloudfront:*",
        "route53:*",
        "route53domains:*",
        "waf:*",
        "wafv2:*",
        "servicequotas:*",
        "trustedadvisor:*",
        "a4b:*"
      ],
      "Resource": "*",
      "Condition": {
        "StringNotEquals": {
          "aws:RequestedRegion": ["us-west-2", "us-east-1"]
        }
      }
    }
  ]
}
```

Create and attach each (repeat for the other two files/names):

```sh
aws organizations create-policy --profile radiant-earth \
  --type SERVICE_CONTROL_POLICY \
  --name DenyPublicFunctionUrls \
  --description "Deny Lambda function URLs with AuthType NONE" \
  --content file://deny-public-function-urls.json

aws organizations attach-policy --profile radiant-earth \
  --policy-id <POLICY_ID> --target-id <PORTOLAN_OU_ID>
```

## DNS delegation

`portolan-sdi.org` is hosted at the registrar Spaceship. After `DnsStack`
is deployed (it creates a retained public hosted zone for
`tiles.portolan-sdi.org`), read its four name servers from the zone's
`NameServers` output or:

```sh
aws route53 get-hosted-zone --profile portolan-tiles --id <ZONE_ID> \
  --query 'DelegationSet.NameServers'
```

At Spaceship's DNS panel for `portolan-sdi.org`, add four **NS** records for
the host `tiles` — one per name server returned above. This delegates the
`tiles.portolan-sdi.org` subdomain to the new hosted zone. Wait for the
delegation to propagate (an `NS`-record lookup for `tiles.portolan-sdi.org`
from outside returns the same four servers) before deploying `EdgeStack`:
its ACM certificate uses DNS validation, which hangs until delegation is
live.

## GitHub `production` environment

Before `OidcStack` is deployed (or re-deployed), create a `production`
environment in the GitHub repository's settings (Settings → Environments)
and restrict its deployment branches to `main`. `deploy.yml`'s job declares
`environment: production`, which makes GitHub mint the `gha-deploy` OIDC
token's `sub` claim as
`repo:portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127:environment:production`
rather than the ref-based form `gha-sync` uses — `OidcStack` trusts exactly
that subject for `gha-deploy`, so deploys cannot assume that role until this
environment exists.

This repository has GitHub's immutable subject claims turned on, so that
`sub` claim carries the owner and repository IDs GitHub issued
(`owner@ownerId/name@repoId`), not plain `owner/name` — see
`infra/README.md`, "GitHub OIDC trust uses the repository's immutable
subject". If the repository is ever transferred or re-created, `githubRepo`
(`infra/cdk.json`) must be updated and `OidcStack` redeployed from a
workstation before any of the three GitHub Actions roles can be assumed
again.

## Checks that prove phase 0 is done

- The GitHub repository has a `production` environment restricted to the
  `main` branch (Settings → Environments), so `deploy.yml` can assume
  `gha-deploy`.
- `aws lambda get-account-settings --profile portolan-tiles --region us-west-2 --query AccountLimit.ConcurrentExecutions` reports `1000` — this is the check that works even in a fresh account, where `aws service-quotas get-service-quota --profile portolan-tiles --region us-west-2 --service-code lambda --quota-code L-B99A9384` can still return `NoSuchResourceException` for a while after the increase is applied. To see a still-pending increase request, use `aws service-quotas list-requested-service-quota-change-history-by-quota` with the same `--service-code`/`--quota-code` (status `CASE_OPENED` or `PENDING`, then `RESOLVED` once applied).
- Both regions are bootstrapped: `aws ssm get-parameter --profile portolan-tiles --region us-west-2 --name /cdk-bootstrap/hnb659fds/version` and the same with `--region us-east-1` both return a value.
- The three SCPs exist and are attached to the "Portolan" OU:
  `aws organizations list-policies-for-target --profile radiant-earth --target-id <PORTOLAN_OU_ID> --filter SERVICE_CONTROL_POLICY`.
- `dig NS tiles.portolan-sdi.org` (or equivalent) returns the four
  delegated name servers from any resolver, not just locally.
- After deploying every stack through `OpsStack` per `infra/README.md`:
  `https://tiles.portolan-sdi.org/` answers over HTTP/3 with a valid
  certificate; a budget test alert (confirm the SNS/Budget email
  subscriptions first) arrives at the alert address; a direct call to any
  Lambda function URL returns `403` (only CloudFront, via OAC, may invoke
  it).
