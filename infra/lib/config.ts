import type { App } from "aws-cdk-lib";

/**
 * Region that holds every stack except the ACM certificate and the WAFv2 web
 * ACL, which CloudFront requires to live in us-east-1.
 */
export const COMPUTE_REGION = "us-west-2";

/** Region required by CloudFront for certificates and CLOUDFRONT-scope WAF. */
export const EDGE_REGION = "us-east-1";

/**
 * Ceiling on `gatewayRegions.length`: the viewer-request CloudFront
 * Function embeds the region list and must stay under its 10 KB code
 * limit, and each region also carries its own fixed cost (a regional
 * gateway stack and probe function) -- see the multi-region gateway plan.
 */
export const MAX_GATEWAY_REGIONS = 6;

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
  /**
   * D1: the single ordered list everything else derives from. `[0]` is the
   * home region and always equals `COMPUTE_REGION`; every other entry gets
   * its own `RegionalGatewayStack`. Adding a region is: enable it if
   * opt-in, `cdk bootstrap` it once, add it here, merge. At most
   * `MAX_GATEWAY_REGIONS` entries.
   */
  readonly gatewayRegions: readonly string[];
  /**
   * Whether the viewer-request CloudFront Function consults the routing
   * KeyValueStore to send a gateway request to its region ("on", the
   * default) or always to the home region ("off"). The feature stays dark
   * regardless of this value until Task 12 populates the store -- an empty
   * store means every lookup falls back to the home region. Does not
   * affect which regions get stacks, only which one serves a request.
   */
  readonly gatewayRouting: "on" | "off";
  /**
   * Tag (or digest) of the image in the `portolan-rasterizer` ECR
   * repository to deploy as the rasterizer Lambda (Task 9/12's first
   * switch). Undefined (context unset or empty) means "repository only,
   * no function" -- the stack stays dark by default.
   */
  readonly rasterizerImageTag?: string;
  /**
   * Whether CdnStack (Task 10) routes `/rendered/*` at the rasterizer
   * function URL ("on") or not at all ("off", the default). A second,
   * independent switch from `rasterizerImageTag`: together they let the
   * image be deployed and warmed up before any traffic reaches it.
   */
  readonly renderedRouting: "on" | "off";
  /**
   * Optional reserved concurrency ceiling for the rasterizer Lambda.
   * Omitted by default -- mirrors `gatewayReservedConcurrency` exactly,
   * for the same reason: the account's Lambda concurrent-executions quota
   * is still 10 (as of this writing), and any reservation needs 10
   * unreserved, so a default here would fail every `RasterizerStack`
   * deploy once `rasterizerImageTag` is set. Until the quota is raised,
   * the active controls against a runaway rasterizer are the
   * `RenderedRateLimitPerIp` WAF rule (`EdgeStack`) and the
   * `HourlyRasterizerInvocationsAlarm`/`RasterizerErrorsAlarm`/
   * `RasterizerThrottlesAlarm`/`RasterizerP99DurationAlarm` alarms
   * (`OpsStack`/`RasterizerStack`), not this ceiling -- see
   * `infra/README.md`, "The rasterizer rollout".
   */
  readonly rasterizerReservedConcurrency?: number;
  /** Memory, in MB, for the rasterizer Lambda. Default 1536. */
  readonly rasterizerMemoryMb: number;
  /**
   * Tag (or digest) of the image in the `portolan-raster-data` ECR
   * repository to deploy as the raster-data Lambda (Task 11/14's first
   * switch, mirroring `rasterizerImageTag` exactly). Undefined (context
   * unset or empty) means "repository only, no function" -- the stack
   * stays dark by default.
   */
  readonly rasterDataImageTag?: string;
  /**
   * Whether CdnStack (Task 12) routes `/raster/*` at the raster-data
   * function URL ("on") or not at all ("off", the default). A second,
   * independent switch from `rasterDataImageTag`, exactly mirroring
   * `renderedRouting`/`rasterizerImageTag` -- except this stack (Task 11)
   * does not itself read this value or cross-validate it against
   * `rasterDataImageTag`: it exists only so Task 12's CdnStack wiring has
   * somewhere to read it from. The key stays dark (absent from every
   * route) regardless of this value until that wiring lands.
   */
  readonly rasterRouting: "on" | "off";
  /**
   * Optional reserved concurrency ceiling for the raster-data Lambda.
   * Omitted by default -- mirrors `rasterizerReservedConcurrency` exactly,
   * for the same reason: the account's Lambda concurrent-executions quota
   * is still 10 (as of this writing), and any reservation needs 10
   * unreserved, so a default here would fail every `RasterDataStack`
   * deploy once `rasterDataImageTag` is set. Until the quota is raised,
   * see infra/README.md, "The rasterizer rollout" (same posture).
   */
  readonly rasterDataReservedConcurrency?: number;
  /**
   * Memory, in MB, for the raster-data Lambda. Default 1536 -- Task 1
   * R3/R5's measured floor: whole-shard Zarr pulls run 64 MiB/band, and
   * the Italy level-0 store pulls up to 1 GiB at z18 (Task 8's ledger).
   * Validated range is narrower than `rasterizerMemoryMb`'s (512..10240,
   * not 128..10240): this function never has a reason to run under
   * 512 MB given that floor.
   */
  readonly rasterDataMemoryMb: number;
}

/** review C1b: anything else is a synth error. */
const RATE_LIMIT_ACTIONS = ["count", "block"] as const;

/** Mirrors RATE_LIMIT_ACTIONS: anything else is a synth error. */
const GATEWAY_ORIGIN_SHIELD_VALUES = ["on", "off"] as const;

/** Mirrors RATE_LIMIT_ACTIONS: anything else is a synth error. */
const GATEWAY_ROUTING_VALUES = ["on", "off"] as const;

/** Mirrors RATE_LIMIT_ACTIONS: anything else is a synth error. */
const RENDERED_ROUTING_VALUES = ["on", "off"] as const;

/** Mirrors RATE_LIMIT_ACTIONS: anything else is a synth error. */
const RASTER_ROUTING_VALUES = ["on", "off"] as const;

/**
 * ECR/Docker image tag shape -- matches what `docker push`/`docker tag`
 * accept, and what Task 9's CI job (`rasterizer-image`) actually tags
 * images with (e.g. a git SHA).
 */
const RASTERIZER_IMAGE_TAG_RE = /^[A-Za-z0-9._-]{1,128}$/;

/** Mirrors RASTERIZER_IMAGE_TAG_RE exactly, for the raster-data image. */
const RASTER_DATA_IMAGE_TAG_RE = /^[A-Za-z0-9._-]{1,128}$/;

/** AWS region name shape, e.g. `us-west-2` or `eu-central-1`. */
const GATEWAY_REGION_RE = /^[a-z]{2}(-[a-z]+)+-\d$/;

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

  // D1: accepts either a JSON array (cdk.json's native form) or a
  // comma-separated string (the `-c gatewayRegions=...` CLI form).
  const gatewayRegionsRaw = app.node.tryGetContext("gatewayRegions");
  let gatewayRegions: string[];
  if (gatewayRegionsRaw === undefined) {
    gatewayRegions = [COMPUTE_REGION, "eu-central-1"];
  } else if (Array.isArray(gatewayRegionsRaw)) {
    // Each element must already be a string: a bare `String(entry)` coercion
    // would silently turn a number, null, or even a single-element nested
    // array (`String(["eu-west-1"]) === "eu-west-1"`) into something that
    // looks like a valid region and slips through -- and these values are
    // later interpolated into stack names, IAM role names and generated
    // JavaScript, so a wrong type must be a loud error, not a coercion.
    gatewayRegions = gatewayRegionsRaw.map((entry, index) => {
      if (typeof entry !== "string") {
        throw new Error(
          `CDK context "gatewayRegions" entry ${index} must be a string, got: ${JSON.stringify(entry)}`,
        );
      }
      const trimmed = entry.trim();
      if (trimmed === "") {
        throw new Error(
          `CDK context "gatewayRegions" entry ${index} must not be empty or whitespace-only, got: ${JSON.stringify(entry)}`,
        );
      }
      return trimmed;
    });
  } else {
    gatewayRegions = String(gatewayRegionsRaw)
      .split(",")
      .map((entry) => entry.trim())
      .filter((entry) => entry !== "");
  }

  if (gatewayRegions.length === 0) {
    throw new Error(
      'CDK context "gatewayRegions" must list at least one region, got: ' +
        JSON.stringify(gatewayRegionsRaw),
    );
  }
  if (gatewayRegions[0] !== COMPUTE_REGION) {
    throw new Error(
      `CDK context "gatewayRegions" first entry (${gatewayRegions[0]}) must be the home region ${COMPUTE_REGION}`,
    );
  }
  if (gatewayRegions.length > MAX_GATEWAY_REGIONS) {
    throw new Error(
      `CDK context "gatewayRegions" must list at most ${MAX_GATEWAY_REGIONS} regions, got ${gatewayRegions.length}: ${JSON.stringify(gatewayRegions)}`,
    );
  }
  for (const region of gatewayRegions) {
    if (!GATEWAY_REGION_RE.test(region)) {
      throw new Error(
        `CDK context "gatewayRegions" entry "${region}" is not a valid AWS region name`,
      );
    }
  }
  if (new Set(gatewayRegions).size !== gatewayRegions.length) {
    throw new Error(
      `CDK context "gatewayRegions": duplicate region in list: ${JSON.stringify(gatewayRegions)}`,
    );
  }

  const gatewayRoutingRaw = app.node.tryGetContext("gatewayRouting");
  const gatewayRouting = gatewayRoutingRaw ?? "on";
  if (!GATEWAY_ROUTING_VALUES.includes(gatewayRouting)) {
    throw new Error(
      `CDK context "gatewayRouting" must be one of ${GATEWAY_ROUTING_VALUES.join(", ")}, got: ` +
        `${JSON.stringify(gatewayRoutingRaw)}`,
    );
  }

  // Empty string and absent are both "no function yet" -- the documented
  // dark-by-default state (Task 9/12) -- so neither is validated against
  // the tag shape below; anything else must look like a real tag.
  const rasterizerImageTagRaw = app.node.tryGetContext("rasterizerImageTag");
  const rasterizerImageTag =
    rasterizerImageTagRaw === undefined || rasterizerImageTagRaw === ""
      ? undefined
      : String(rasterizerImageTagRaw);
  if (
    rasterizerImageTag !== undefined &&
    !RASTERIZER_IMAGE_TAG_RE.test(rasterizerImageTag)
  ) {
    throw new Error(
      `CDK context "rasterizerImageTag" must match ${RASTERIZER_IMAGE_TAG_RE}, got: ` +
        `${JSON.stringify(rasterizerImageTagRaw)}`,
    );
  }

  const renderedRoutingRaw = app.node.tryGetContext("renderedRouting");
  const renderedRouting = renderedRoutingRaw ?? "off";
  if (!RENDERED_ROUTING_VALUES.includes(renderedRouting)) {
    throw new Error(
      `CDK context "renderedRouting" must be one of ${RENDERED_ROUTING_VALUES.join(", ")}, got: ` +
        `${JSON.stringify(renderedRoutingRaw)}`,
    );
  }

  // Review round 1: "on" with no image deployed would have CdnStack
  // (Task 10) wire /rendered/* at a rasterizer function that RasterizerStack
  // (Task 9) never actually created -- reject the combination here, at
  // config load, rather than letting it surface downstream as a missing
  // origin.
  if (renderedRouting === "on" && rasterizerImageTag === undefined) {
    throw new Error(
      'CDK context "renderedRouting" is "on" but "rasterizerImageTag" is unset: ' +
        "routing /rendered/* at a rasterizer image that was never deployed. " +
        "Set rasterizerImageTag to the pushed image tag, or leave renderedRouting " +
        "unset/off until it is.",
    );
  }

  // C2 (final review): mirrors gatewayReservedConcurrency exactly --
  // omitted (undefined) is the only way to mean "no ceiling", because the
  // account's Lambda concurrency limit is still 10 while a quota increase
  // is pending and AWS refuses any reservation that leaves fewer than 10
  // unreserved. infra/cdk.json must never set a default here either.
  const rasterizerReservedConcurrencyRaw = app.node.tryGetContext(
    "rasterizerReservedConcurrency",
  );
  let rasterizerReservedConcurrency: number | undefined;
  if (rasterizerReservedConcurrencyRaw !== undefined) {
    const trimmed = String(rasterizerReservedConcurrencyRaw).trim();
    const parsed = Number(trimmed);
    if (trimmed === "" || !Number.isInteger(parsed) || parsed < 0) {
      throw new Error(
        'CDK context "rasterizerReservedConcurrency" must be a non-negative integer when set ' +
          '(omit it entirely for "no ceiling"), got: ' +
          `${JSON.stringify(rasterizerReservedConcurrencyRaw)}`,
      );
    }
    rasterizerReservedConcurrency = parsed;
  }

  const rasterizerMemoryMbRaw = app.node.tryGetContext("rasterizerMemoryMb");
  let rasterizerMemoryMb = 1536;
  if (rasterizerMemoryMbRaw !== undefined) {
    const trimmed = String(rasterizerMemoryMbRaw).trim();
    const parsed = Number(trimmed);
    if (
      trimmed === "" ||
      !Number.isInteger(parsed) ||
      parsed < 128 ||
      parsed > 10240
    ) {
      throw new Error(
        'CDK context "rasterizerMemoryMb" must be an integer between 128 and 10240, got: ' +
          `${JSON.stringify(rasterizerMemoryMbRaw)}`,
      );
    }
    rasterizerMemoryMb = parsed;
  }

  // Empty string and absent are both "no function yet" -- same convention
  // as rasterizerImageTag above.
  const rasterDataImageTagRaw = app.node.tryGetContext("rasterDataImageTag");
  const rasterDataImageTag =
    rasterDataImageTagRaw === undefined || rasterDataImageTagRaw === ""
      ? undefined
      : String(rasterDataImageTagRaw);
  if (
    rasterDataImageTag !== undefined &&
    !RASTER_DATA_IMAGE_TAG_RE.test(rasterDataImageTag)
  ) {
    throw new Error(
      `CDK context "rasterDataImageTag" must match ${RASTER_DATA_IMAGE_TAG_RE}, got: ` +
        `${JSON.stringify(rasterDataImageTagRaw)}`,
    );
  }

  const rasterRoutingRaw = app.node.tryGetContext("rasterRouting");
  const rasterRouting = rasterRoutingRaw ?? "off";
  if (!RASTER_ROUTING_VALUES.includes(rasterRouting)) {
    throw new Error(
      `CDK context "rasterRouting" must be one of ${RASTER_ROUTING_VALUES.join(", ")}, got: ` +
        `${JSON.stringify(rasterRoutingRaw)}`,
    );
  }

  // Task 13 polish (review): mirrors the renderedRouting/rasterizerImageTag
  // throw above exactly -- rasterRouting="on" with no rasterDataImageTag
  // would have CdnStack (Task 12) wire /raster/* at a function that was
  // never deployed. Closes the gap scripts/ci-cdk-context.sh's own header
  // comment disclosed (it does not itself enforce this pairing -- this is
  // the one place that actually can).
  if (rasterRouting === "on" && rasterDataImageTag === undefined) {
    throw new Error(
      'CDK context "rasterRouting" is "on" but "rasterDataImageTag" is unset: ' +
        "routing /raster/* at a raster-data image that was never deployed. " +
        "Set rasterDataImageTag to the pushed image tag, or leave rasterRouting " +
        "unset/off until it is.",
    );
  }

  // Mirrors rasterizerReservedConcurrency exactly -- see that field's
  // comment and rasterDataReservedConcurrency's own doc comment above.
  const rasterDataReservedConcurrencyRaw = app.node.tryGetContext(
    "rasterDataReservedConcurrency",
  );
  let rasterDataReservedConcurrency: number | undefined;
  if (rasterDataReservedConcurrencyRaw !== undefined) {
    const trimmed = String(rasterDataReservedConcurrencyRaw).trim();
    const parsed = Number(trimmed);
    if (trimmed === "" || !Number.isInteger(parsed) || parsed < 0) {
      throw new Error(
        'CDK context "rasterDataReservedConcurrency" must be a non-negative integer when set ' +
          '(omit it entirely for "no ceiling"), got: ' +
          `${JSON.stringify(rasterDataReservedConcurrencyRaw)}`,
      );
    }
    rasterDataReservedConcurrency = parsed;
  }

  const rasterDataMemoryMbRaw = app.node.tryGetContext("rasterDataMemoryMb");
  // 3008, not 1536, since the task-14 rollout measurement (2026-12-08,
  // direct invoke): the Italy z18 Zarr tile rendered in 11.3 s at 3008 MB
  // (~1.7 vCPU). Lambda CPU scales with memory, so 1536 MB roughly doubles
  // that to ~22 s against the 25 s TILE_TIMEOUT_S -- the duration
  // measurement decides here, not peak memory (886 MB, 58% of 1536, under
  // the runbook's 80% bump rule on its own).
  let rasterDataMemoryMb = 3008;
  if (rasterDataMemoryMbRaw !== undefined) {
    const trimmed = String(rasterDataMemoryMbRaw).trim();
    const parsed = Number(trimmed);
    if (
      trimmed === "" ||
      !Number.isInteger(parsed) ||
      parsed < 512 ||
      parsed > 10240
    ) {
      throw new Error(
        'CDK context "rasterDataMemoryMb" must be an integer between 512 and 10240, got: ' +
          `${JSON.stringify(rasterDataMemoryMbRaw)}`,
      );
    }
    rasterDataMemoryMb = parsed;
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
    gatewayRegions,
    gatewayRouting,
    rasterizerImageTag,
    renderedRouting,
    rasterizerReservedConcurrency,
    rasterizerMemoryMb,
    rasterDataImageTag,
    rasterRouting,
    rasterDataReservedConcurrency,
    rasterDataMemoryMb,
  };
}

/**
 * Every region in `gatewayRegions` except the home region (index 0) --
 * the regions that get their own `RegionalGatewayStack`.
 */
export function nonHomeGatewayRegions(config: AppConfig): string[] {
  return config.gatewayRegions.slice(1);
}
