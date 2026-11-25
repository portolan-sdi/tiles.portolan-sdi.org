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
  management account (`424242424242`, alias `radiantearth`), via IAM
  Identity Center: SSO region `us-west-2`, start URL
  `https://d-1111111111.awsapps.com/start`.
- A recent AWS CLI (old versions are missing commands used here).

## 1–5. Create the account, OU, permission set, quota increase, cdk bootstrap

Run:

```sh
scripts/bootstrap-account.sh <root-email>          # dry run: prints every command
scripts/bootstrap-account.sh <root-email> --execute # runs them, pausing between steps
```

This creates the "Portolan Tiles" member account from the management
account, moves it into a new "Portolan" organizational unit, creates an
Identity Center permission set (`PortolanTilesAdministrator`,
`AdministratorAccess`) and starts — but cannot finish unattended — its
account assignment (it does not know your Identity Center user id; the
script prints the two commands needed to look it up and complete the
assignment by hand).

Once the assignment exists, add a profile for the new account to
`~/.aws/config` (see "Profile block" below) and run
`aws sso login --profile portolan-tiles` before continuing: step 4 (the
Lambda quota check) and step 5 (`cdk bootstrap`) both run as that profile,
inside the new account, not as `radiant-earth`.

Step 4 checks the new account's Lambda concurrent-executions quota and
requests an increase if it is below 1,000:

```sh
aws service-quotas get-service-quota --profile portolan-tiles --region us-west-2 \
  --service-code lambda --quota-code L-B99A9384
aws service-quotas request-service-quota-increase --profile portolan-tiles --region us-west-2 \
  --service-code lambda --quota-code L-B99A9384 --desired-value 1000
```

New accounts often start at 10, which makes the gateway Lambda's reserved
concurrency (a circuit breaker, see `docs/plan.md` component 8) impossible
to set usefully. AWS typically approves this request within a few hours;
do not proceed to deploying `ComputeStack` until `get-service-quota` shows
the quota at 1,000 (or the request is at least `CASE_OPENED`).

Step 5 runs `cdk bootstrap` in both workload regions (`us-west-2` for
everything except the certificate and WAF, which must be in `us-east-1`)
so CDK has the roles and S3/ECR assets it needs before any `cdk deploy`.

## Profile block

Add to `~/.aws/config` (remove the dead `portolan-cdn` stub entry if one is
still present):

```ini
[profile portolan-tiles]
sso_session = radiant-earth
sso_account_id = <NEW_ACCOUNT_ID>
sso_role_name = PortolanTilesAdministrator
region = us-west-2
```

(Reuse the existing `[sso-session radiant-earth]` block if `~/.aws/config`
already has one for the `radiant-earth` profile; otherwise add one pointing
at `https://d-1111111111.awsapps.com/start` in `us-west-2`.) Commands that
need `us-east-1` (the certificate and WAF) pass `--region us-east-1`
explicitly rather than needing a second profile.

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
token's `sub` claim as `repo:portolan-sdi/tiles.portolan-sdi.org:environment:production`
rather than the ref-based form `gha-sync` uses — `OidcStack` trusts exactly
that subject for `gha-deploy`, so deploys cannot assume that role until this
environment exists.

## Checks that prove phase 0 is done

- The GitHub repository has a `production` environment restricted to the
  `main` branch (Settings → Environments), so `deploy.yml` can assume
  `gha-deploy`.
- `aws service-quotas get-service-quota --profile portolan-tiles --region us-west-2 --service-code lambda --quota-code L-B99A9384` reports `Value: 1000.0` (or the request shows `CASE_OPENED`/`RESOLVED` via `list-requested-service-quota-change-history`).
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
