import { Stack, type StackProps } from "aws-cdk-lib";
import type * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as iam from "aws-cdk-lib/aws-iam";
import type * as s3 from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";

export interface OidcStackProps extends StackProps {
  readonly config: AppConfig;
  /** From DataStack (same region): read-only, for the gha-sync role's policy. */
  readonly siteBucket: s3.IBucket;
  /** From CdnStack (same region): read-only, for the gha-sync role's policy. */
  readonly distribution: cloudfront.IDistribution;
}

const GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com";
const GITHUB_OIDC_AUDIENCE = "sts.amazonaws.com";

/**
 * GitHub Actions OIDC trust and the three CI roles. Depends on DataStack and
 * CdnStack (for exact resource ARNs instead of a `*` resource); nothing
 * depends on this stack in return, so that is not a cycle. In practice an
 * administrator deploys this (and re-deploys it after the other stacks
 * exist) with their own credentials - GitHub Actions never needs to
 * bootstrap this role itself.
 */
export class OidcStack extends Stack {
  constructor(scope: Construct, id: string, props: OidcStackProps) {
    super(scope, id, props);
    const { config, siteBucket, distribution } = props;

    const provider = new iam.OpenIdConnectProvider(this, "GithubOidcProvider", {
      url: GITHUB_OIDC_URL,
      clientIds: [GITHUB_OIDC_AUDIENCE],
    });

    const githubPrincipal = (subClaims: string[]) =>
      new iam.FederatedPrincipal(
        provider.openIdConnectProviderArn,
        {
          StringEquals: {
            "token.actions.githubusercontent.com:aud": GITHUB_OIDC_AUDIENCE,
          },
          StringLike: { "token.actions.githubusercontent.com:sub": subClaims },
        },
        "sts:AssumeRoleWithWebIdentity",
      );

    // gha-deploy: may only assume the CDK bootstrap roles (cdk-<qualifier>-*-role-<account>-<region>).
    // Everything it actually does to deploy happens as those roles, not as itself.
    //
    // Trusted by GitHub's `environment:production` subject, not `ref:refs/heads/main`:
    // deploy.yml's job declares `environment: production` (so that GitHub
    // environment protection rules can gate it), and GitHub changes the OIDC
    // token's `sub` claim to `repo:<repo>:environment:<name>` whenever a job
    // references an environment -- it no longer includes the ref at all. A
    // `ref:refs/heads/main` trust condition would make this role impossible
    // for that job to assume. (Review finding, round 1: fixed.)
    const deployRole = new iam.Role(this, "GhaDeployRole", {
      roleName: "gha-deploy",
      description:
        "GitHub Actions: deploy tiles.portolan-sdi.org, by assuming CDK bootstrap roles only.",
      assumedBy: githubPrincipal([
        `repo:${config.githubRepo}:environment:production`,
      ]),
    });
    deployRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "AssumeCdkBootstrapRolesOnly",
        actions: ["sts:AssumeRole"],
        resources: [`arn:aws:iam::${config.account}:role/cdk-*`],
      }),
    );

    // gha-sync: the sync job writes the generated site and invalidates the one distribution.
    const syncRole = new iam.Role(this, "GhaSyncRole", {
      roleName: "gha-sync",
      description:
        "GitHub Actions: sync job writes the site bucket and invalidates the CDN.",
      assumedBy: githubPrincipal([
        `repo:${config.githubRepo}:ref:refs/heads/main`,
      ]),
    });
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadWriteSiteBucketObjects",
        actions: ["s3:PutObject", "s3:DeleteObject", "s3:GetObject"],
        resources: [siteBucket.arnForObjects("*")],
      }),
    );
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ListSiteBucket",
        actions: ["s3:ListBucket"],
        resources: [siteBucket.bucketArn],
      }),
    );
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "InvalidateDistribution",
        actions: [
          "cloudfront:CreateInvalidation",
          "cloudfront:GetInvalidation",
        ],
        resources: [distribution.distributionArn],
      }),
    );

    // gha-plan: read-only `cdk diff`, pull-request subjects only. No managed
    // policy (the account-wide AWS-managed ReadOnlyAccess is far broader than
    // `cdk diff` needs for a role reachable from a PR); inline policy limited
    // to exactly what `cdk diff` does: read the stacks/changeset, read the
    // CDK bootstrap SSM parameter, confirm its own identity, and assume the
    // CDK lookup role (never the deploy/file-publishing roles). Review
    // finding (round 1).
    const planRole = new iam.Role(this, "GhaPlanRole", {
      roleName: "gha-plan",
      description: "GitHub Actions: read-only `cdk diff` on pull requests.",
      assumedBy: githubPrincipal([`repo:${config.githubRepo}:pull_request`]),
    });
    planRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadCloudFormationStacks",
        actions: [
          "cloudformation:DescribeStacks",
          "cloudformation:GetTemplate",
          "cloudformation:DescribeStackResources",
          "cloudformation:ListStacks",
          "cloudformation:DescribeChangeSet",
          "cloudformation:ListStackResources",
        ],
        // CloudFormation's list/describe actions do not support resource-level
        // permissions; AWS's own read-only guidance for these uses "*".
        resources: ["*"],
      }),
    );
    planRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadCdkBootstrapParameter",
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:aws:ssm:*:${config.account}:parameter/cdk-bootstrap/*`,
        ],
      }),
    );
    planRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "GetCallerIdentity",
        actions: ["sts:GetCallerIdentity"],
        resources: ["*"],
      }),
    );
    planRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "AssumeCdkLookupRoleOnly",
        actions: ["sts:AssumeRole"],
        resources: [`arn:aws:iam::${config.account}:role/cdk-*-lookup-role-*`],
      }),
    );
  }
}
