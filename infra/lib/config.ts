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
  /**
   * GitHub repo identifier used in the OIDC trust conditions: the part of
   * GitHub's OIDC `sub` claim between `repo:` and the next `:`. For a
   * repository with GitHub's immutable subject claims turned on (the
   * default for this repo), that is `owner@ownerId/name@repoId`; for a
   * repository without them, it is plain `owner/name`. Read it with
   * `gh api repos/OWNER/REPO/actions/oidc/customization/sub` (the
   * `sub_claim_prefix` field, minus its leading `repo:`).
   */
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
  /**
   * What the WAF per-IP rate rule (EdgeStack) does once its limit is hit:
   * "block" returns a 429 with a custom JSON body; "count" only observes
   * (today's rule, no request ever blocked). Default "block", at 3,000
   * requests per 5 minutes per IP -- decided by the user on 2026-11-27 in
   * place of the approved plan's observe-first "count" default (see
   * infra/README.md). `-c rateLimitAction=count` switches back to
   * observing only.
   */
  readonly rateLimitAction: "count" | "block";
  /**
   * Whether CloudFront Origin Shield (in `COMPUTE_REGION`) sits in front of
   * the gateway's Function URL origin (CdnStack). "on" (default) avoids
   * paying a fresh TCP+TLS connection setup to the Lambda origin on every
   * cache miss from a distant edge; "off" turns it off without a code
   * change. See infra/README.md.
   */
  readonly gatewayOriginShield: "on" | "off";
}

/** review C1b: anything else is a synth error. */
const RATE_LIMIT_ACTIONS = ["count", "block"] as const;

/** Mirrors RATE_LIMIT_ACTIONS: anything else is a synth error. */
const GATEWAY_ORIGIN_SHIELD_VALUES = ["on", "off"] as const;

/**
 * `githubRepo` is interpolated straight into an IAM `StringLike` trust
 * condition (see oidc-stack.ts), where `*` and `?` are wildcards and `:`
 * would shift which `sub` claim segment is matched -- so only GitHub's
 * allowed owner/repo characters (letters, digits, `-`, `_`, `.`) are
 * accepted, in either of GitHub's two subject-claim shapes.
 */
const GITHUB_REPO_SEGMENT = "[A-Za-z0-9._-]+";
const GITHUB_REPO_PLAIN_RE = new RegExp(
  `^${GITHUB_REPO_SEGMENT}/${GITHUB_REPO_SEGMENT}$`,
);
const GITHUB_REPO_IMMUTABLE_RE = new RegExp(
  `^${GITHUB_REPO_SEGMENT}@\\d+/${GITHUB_REPO_SEGMENT}@\\d+$`,
);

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
    "portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127";
  if (
    !GITHUB_REPO_PLAIN_RE.test(githubRepo) &&
    !GITHUB_REPO_IMMUTABLE_RE.test(githubRepo)
  ) {
    throw new Error(
      'CDK context "githubRepo" must be "owner/name", or ' +
        '"owner@ownerId/name@repoId" for a repository with GitHub\'s immutable ' +
        `subject claims, got: ${JSON.stringify(githubRepo)}`,
    );
  }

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

  // review C1a: when set, this is the documented kill switch (0 = no
  // gateway invocations at all) as well as the normal spend ceiling, so a
  // value that silently coerces to 0 (an empty string: Number("") === 0)
  // must be rejected with a clear error rather than quietly becoming the
  // kill switch. Omitted entirely (undefined) is the only way to mean "no
  // ceiling" -- the account's own Lambda concurrency limit is still 10
  // while a quota increase is pending, and AWS refuses any reservation
  // that leaves fewer than 10 unreserved, so infra/cdk.json must never
  // set a default here (see infra/README.md).
  const gatewayReservedConcurrencyRaw = app.node.tryGetContext(
    "gatewayReservedConcurrency",
  );
  let gatewayReservedConcurrency: number | undefined;
  if (gatewayReservedConcurrencyRaw !== undefined) {
    const trimmed = String(gatewayReservedConcurrencyRaw).trim();
    const parsed = Number(trimmed);
    if (trimmed === "" || !Number.isInteger(parsed) || parsed < 0) {
      throw new Error(
        'CDK context "gatewayReservedConcurrency" must be a non-negative integer when set ' +
          `(0 is the documented kill switch; omit it entirely for "no ceiling"), got: ` +
          `${JSON.stringify(gatewayReservedConcurrencyRaw)}`,
      );
    }
    gatewayReservedConcurrency = parsed;
  }

  const rateLimitActionRaw = app.node.tryGetContext("rateLimitAction");
  const rateLimitAction = rateLimitActionRaw ?? "block";
  if (!RATE_LIMIT_ACTIONS.includes(rateLimitAction)) {
    throw new Error(
      `CDK context "rateLimitAction" must be one of ${RATE_LIMIT_ACTIONS.join(", ")}, got: ` +
        `${JSON.stringify(rateLimitActionRaw)}`,
    );
  }

  const gatewayOriginShieldRaw = app.node.tryGetContext("gatewayOriginShield");
  const gatewayOriginShield = gatewayOriginShieldRaw ?? "on";
  if (!GATEWAY_ORIGIN_SHIELD_VALUES.includes(gatewayOriginShield)) {
    throw new Error(
      `CDK context "gatewayOriginShield" must be one of ${GATEWAY_ORIGIN_SHIELD_VALUES.join(", ")}, got: ` +
        `${JSON.stringify(gatewayOriginShieldRaw)}`,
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
    rateLimitAction,
    gatewayOriginShield,
  };
}
