import type { App } from "aws-cdk-lib";

/**
 * Region that holds every stack except the ACM certificate and the WAFv2 web
 * ACL, which CloudFront requires to live in us-east-1.
 */
export const COMPUTE_REGION = "us-west-2";

/** Region required by CloudFront for certificates and CLOUDFRONT-scope WAF. */
export const EDGE_REGION = "us-east-1";

/** Obviously-wrong placeholder so an un-set account fails loudly instead of deploying. */
const PLACEHOLDER_ACCOUNT = "REPLACE_WITH_AWS_ACCOUNT_ID";

/** Obviously-wrong placeholder so an un-set alert email fails loudly instead of deploying. */
const PLACEHOLDER_ALERT_EMAIL = "REPLACE_WITH_ALERT_EMAIL@example.invalid";

export interface AppConfig {
  /** AWS account ID every stack deploys into. Must be passed with -c account=... until phase 0 creates the real account. */
  readonly account: string;
  /** Public domain name, e.g. tiles.portolan-sdi.org. */
  readonly domainName: string;
  /** Email address subscribed to the ops SNS topic and the AWS Budget alerts. */
  readonly alertEmail: string;
  /** GitHub repo in "owner/name" form, used in the OIDC trust conditions. */
  readonly githubRepo: string;
  /** Monthly budget ceiling in USD (design target: 300). */
  readonly monthlyBudgetUsd: number;
  /**
   * Path to the pmtiles-gateway Lambda deployment package (a .zip for the
   * `provided.al2023` custom runtime), relative to infra/. Owned by a
   * different task; may not exist yet.
   */
  readonly gatewayAssetPath: string;
  /** Optional reserved concurrency ceiling for the gateway Lambda (circuit breaker). Omitted by default. */
  readonly gatewayReservedConcurrency?: number;
}

/**
 * Reads and validates CDK context (cdk.json, overridable with `-c`).
 * Throws with a clear, actionable message if `account` was never set to a
 * real value, rather than silently synthesizing an environment-agnostic
 * stack that could later be deployed to the wrong place.
 */
export function loadConfig(app: App): AppConfig {
  const account = app.node.tryGetContext("account");
  if (!account || account === PLACEHOLDER_ACCOUNT) {
    throw new Error(
      'Missing CDK context "account": pass -c account=<AWS_ACCOUNT_ID> (see infra/README.md). ' +
        "Refusing to synthesize an environment-agnostic stack. For a test/dry-run synth, pass " +
        "a dummy value such as -c account=111111111111.",
    );
  }
  if (!/^\d{12}$/.test(account)) {
    throw new Error(
      `CDK context "account" must be a 12-digit AWS account ID, got: ${account}`,
    );
  }

  const domainName = app.node.tryGetContext("domainName");
  if (!domainName) {
    throw new Error('Missing CDK context "domainName" (see cdk.json).');
  }

  const alertEmail = app.node.tryGetContext("alertEmail");
  if (!alertEmail || alertEmail === PLACEHOLDER_ALERT_EMAIL) {
    throw new Error(
      'Missing CDK context "alertEmail": pass -c alertEmail=<address> (see infra/README.md). ' +
        "OpsStack subscribes this address to budget and distribution alarms, so refusing to " +
        "synthesize with the placeholder silently in place.",
    );
  }

  const githubRepo =
    app.node.tryGetContext("githubRepo") ??
    "portolan-sdi/tiles.portolan-sdi.org";

  const monthlyBudgetUsdRaw = app.node.tryGetContext("monthlyBudgetUsd");
  const monthlyBudgetUsd =
    monthlyBudgetUsdRaw === undefined ? 300 : Number(monthlyBudgetUsdRaw);
  if (!Number.isFinite(monthlyBudgetUsd) || monthlyBudgetUsd <= 0) {
    throw new Error(
      `CDK context "monthlyBudgetUsd" must be a positive number, got: ${monthlyBudgetUsdRaw}`,
    );
  }

  const gatewayAssetPath =
    app.node.tryGetContext("gatewayAssetPath") ??
    "../engines/pmtiles-gateway/target/lambda/lambda/bootstrap.zip";

  const gatewayReservedConcurrencyRaw = app.node.tryGetContext(
    "gatewayReservedConcurrency",
  );
  const gatewayReservedConcurrency =
    gatewayReservedConcurrencyRaw === undefined
      ? undefined
      : Number(gatewayReservedConcurrencyRaw);
  if (
    gatewayReservedConcurrency !== undefined &&
    !Number.isFinite(gatewayReservedConcurrency)
  ) {
    throw new Error(
      `CDK context "gatewayReservedConcurrency" must be a number if set, got: ${gatewayReservedConcurrencyRaw}`,
    );
  }

  return {
    account,
    domainName,
    alertEmail,
    githubRepo,
    monthlyBudgetUsd,
    gatewayAssetPath,
    gatewayReservedConcurrency,
  };
}
