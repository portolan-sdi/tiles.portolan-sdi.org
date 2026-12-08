import { Stack, type StackProps } from "aws-cdk-lib";
import type * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as iam from "aws-cdk-lib/aws-iam";
import type * as s3 from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";
import { REGION_PROBE_FUNCTION_NAME } from "./region-probe-stack";

export interface OidcStackProps extends StackProps {
  /**
   * CloudFront access-log bucket (DataStack). The sync job's stats step
   * reads `cloudfront-access-logs/*` from it; nothing here may write it.
   */
  readonly logBucket: s3.IBucket;
  readonly config: AppConfig;
  /** From DataStack (same region): read-only, for the gha-sync role's policy. */
  readonly siteBucket: s3.IBucket;
  /** From CdnStack (same region): read-only, for the gha-sync role's policy. */
  readonly distribution: cloudfront.IDistribution;
  /**
   * From CdnStack (same region): `cdn.routingKeyValueStore.keyValueStoreArn`
   * (Task 7/10). CdnStack already exists before OidcStack is built
   * (build-app.ts), so taking this ARN here is not a cycle.
   */
  readonly routingKeyValueStoreArn: string;
  /**
   * From RasterizerStack (same region): `rasterizer.repository.repositoryArn`
   * (Task 11). RasterizerStack already exists before OidcStack is built
   * (build-app.ts), so taking this ARN here is not a cycle. gha-deploy
   * builds and pushes the rasterizer image to exactly this repository
   * before deploying RasterizerStack itself.
   */
  readonly rasterizerRepositoryArn: string;
  /**
   * From RasterDataStack (same region): `rasterData.repository.repositoryArn`
   * (Task 11). RasterDataStack already exists before OidcStack is built
   * (build-app.ts), so taking this ARN here is not a cycle. gha-deploy
   * will build and push the raster-data image to exactly this
   * repository before deploying RasterDataStack itself (Task 14),
   * mirroring rasterizerRepositoryArn exactly.
   */
  readonly rasterDataRepositoryArn: string;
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
    const {
      config,
      siteBucket,
      logBucket,
      distribution,
      routingKeyValueStoreArn,
      rasterizerRepositoryArn,
      rasterDataRepositoryArn,
    } = props;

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

    // Task 11: deploy.yml's "Build and push the rasterizer image" step
    // runs as gha-deploy, before RasterizerStack is deployed -- so this
    // role (not a CDK bootstrap role) needs ECR push itself.
    // GetAuthorizationToken has no narrower resource to scope to (the ECR
    // API requires "*" for it; `aws ecr get-login-password` always calls
    // it unscoped). Push access is scoped to exactly the one
    // portolan-rasterizer repository ARN -- never "*" -- via
    // RasterizerStack's own repository (built before OidcStack in
    // build-app.ts, so this is not a cycle).
    deployRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "EcrGetAuthorizationToken",
        actions: ["ecr:GetAuthorizationToken"],
        resources: ["*"],
      }),
    );
    deployRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "PushRasterizerImage",
        actions: ["ecr:*"],
        resources: [rasterizerRepositoryArn],
      }),
    );

    // Task 11: mirrors PushRasterizerImage exactly, for Task 14's
    // "Build and push the raster-data image" deploy.yml step -- scoped
    // to exactly the one portolan-raster-data repository ARN, never "*".
    deployRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "PushRasterDataImage",
        actions: ["ecr:*"],
        resources: [rasterDataRepositoryArn],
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

    // Task 10 (multi-region gateway plan): the sync job diffs
    // manifest/routing.json against the KeyValueStore and applies the
    // result with optimistic concurrency (contracts.md §11). Scoped to
    // exactly this store's ARN -- never "*" -- matching the data-plane
    // actions routing_table.py calls (describe/list to read the current
    // table; put/delete/update to apply the diff). get/put/delete-key are
    // granted too even though the sync job only calls update-keys today,
    // since they're the same store and the same single-purpose role.
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadWriteRoutingKeyValueStore",
        actions: [
          "cloudfront-keyvaluestore:DescribeKeyValueStore",
          "cloudfront-keyvaluestore:ListKeys",
          "cloudfront-keyvaluestore:GetKey",
          "cloudfront-keyvaluestore:PutKey",
          "cloudfront-keyvaluestore:DeleteKey",
          "cloudfront-keyvaluestore:UpdateKeys",
        ],
        resources: [routingKeyValueStoreArn],
      }),
    );

    // Usage stats (contracts.md §13): the sync job's stats step reads the
    // CloudFront access logs and publishes aggregates to the site bucket.
    // Read-only, and only the access-log prefix: the log bucket must never
    // be writable or listable beyond it from CI.
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadAccessLogObjects",
        actions: ["s3:GetObject"],
        resources: [logBucket.arnForObjects("cloudfront-access-logs/*")],
      }),
    );
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "ListAccessLogPrefix",
        actions: ["s3:ListBucket"],
        resources: [logBucket.bucketArn],
        conditions: {
          StringLike: { "s3:prefix": "cloudfront-access-logs/*" },
        },
      }),
    );

    // Task 5/9/10: the region-probe Lambdas (contracts.md §10) already
    // grant this role lambda:InvokeFunction via a resource-based permission
    // (region-probe-stack.ts's addPermission, one per gatewayRegions
    // stack) -- sufficient on its own within one account. This identity-
    // policy statement is added in addition because Task 10's own brief
    // calls for it explicitly; region is wildcarded (one probe stack per
    // gatewayRegions entry, same fixed function name in each) rather than
    // listing specific regions, since OidcStack has no dependency on
    // config.gatewayRegions today and a wildcard here is already scoped
    // down to this one function name and this one account.
    syncRole.addToPolicy(
      new iam.PolicyStatement({
        sid: "InvokeRegionProbes",
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:aws:lambda:*:${config.account}:function:${REGION_PROBE_FUNCTION_NAME}`,
        ],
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
