import { Duration, RemovalPolicy, Stack, type StackProps } from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";

export interface RasterizerStackProps extends StackProps {
  readonly config: AppConfig;
}

export const RASTERIZER_FUNCTION_NAME = "portolan-rasterizer";
export const RASTERIZER_REPOSITORY_NAME = "portolan-rasterizer";

/**
 * Environment for the rasterizer Lambda (docs/contracts.md section 14,
 * and engines/rasterizer/src/config.js's own defaults, which these
 * values match exactly). Deliberately excludes anything AWS_ (credential
 * shaped) and any CHIITILER_S3_ or CHIITILER_GCS_ key: the shim fetches
 * styles and source tiles over plain HTTPS from PUBLIC_BASE and never
 * talks to S3/GCS directly. Lambda Web Adapter's own AWS_LWA_
 * configuration lives baked into the image
 * (engines/rasterizer/Dockerfile), not here.
 *
 * I3 (final review): `PUBLIC_BASE` is derived from `config.domainName`,
 * the same way every other stack derives host names (`config.ts:166-169`
 * validates it) -- never hard-coded. Deployed under any other
 * `domainName`, a hard-coded value here would make the shim build style
 * URLs for the wrong host, and `isOurStyleUrl` would then reject every
 * request (404 on all of `/rendered/*`, `style_url_check_failed`).
 */
function rasterizerEnvironment(domainName: string): Record<string, string> {
  return {
    PUBLIC_BASE: `https://${domainName}`,
    CHIITILER_BASE: "http://127.0.0.1:3000",
    TILE_SIZE: "256",
    RENDER_TIMEOUT_MS: "20000",
    STYLE_FETCH_TIMEOUT_MS: "4000",
    MAX_IMAGE_BYTES: "4194304",
  };
}

/**
 * ECR repository + (conditionally) the rasterizer Lambda, its function
 * URL, and everything that watches it.
 *
 * Two independent switches drive the staged rollout this stack exists
 * for (Task 12 depends on both existing as separate knobs):
 *  - `config.rasterizerImageTag` is read *here*: unset/empty means this
 *    stack creates the ECR repository only -- no function, no function
 *    URL, no alarms -- so a plain `cdk deploy` of this stack is always
 *    safe to run before any image has ever been pushed.
 *  - `config.renderedRouting` is *not* read here at all; it is read by
 *    CdnStack (Task 10), which decides whether to actually route
 *    `/rendered/*` at `functionUrl` once it exists. Keeping the two
 *    switches independent means the image can be deployed and smoke
 *    tested (by invoking the function URL directly) before any real
 *    traffic is routed to it.
 */
export class RasterizerStack extends Stack {
  public readonly repository: ecr.Repository;
  public readonly functionUrl?: lambda.IFunctionUrl;

  constructor(scope: Construct, id: string, props: RasterizerStackProps) {
    super(scope, id, props);
    const { config } = props;

    // The repository holds built chiitiler+shim images (CI's
    // rasterizer-image job) and outlives any one Lambda deploy -- RETAIN,
    // the same convention DataStack uses for its durable S3 buckets, so
    // deleting this stack never silently drops pushed images.
    this.repository = new ecr.Repository(this, "RasterizerRepository", {
      repositoryName: RASTERIZER_REPOSITORY_NAME,
      imageScanOnPush: true,
      removalPolicy: RemovalPolicy.RETAIN,
      lifecycleRules: [
        {
          description: "Keep the 10 most recently pushed images.",
          rulePriority: 1,
          tagStatus: ecr.TagStatus.ANY,
          maxImageCount: 10,
        },
      ],
    });

    if (!config.rasterizerImageTag) {
      return;
    }

    const role = new iam.Role(this, "RasterizerExecutionRole", {
      roleName: "portolan-rasterizer-execution",
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      description:
        "portolan-rasterizer: CloudWatch Logs only -- the shim talks HTTPS to PUBLIC_BASE, never an AWS API.",
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "service-role/AWSLambdaBasicExecutionRole",
        ),
      ],
    });

    const logGroup = new logs.LogGroup(this, "RasterizerLogGroup", {
      logGroupName: `/aws/lambda/${RASTERIZER_FUNCTION_NAME}`,
      retention: logs.RetentionDays.TWO_WEEKS,
    });

    const rasterizerFunction = new lambda.DockerImageFunction(
      this,
      "RasterizerFunction",
      {
        functionName: RASTERIZER_FUNCTION_NAME,
        description:
          "portolan-rasterizer: renders PNG/WebP/JPEG map tiles from PMTiles-backed styles via chiitiler, behind Lambda Web Adapter.",
        code: lambda.DockerImageCode.fromEcr(this.repository, {
          tagOrDigest: config.rasterizerImageTag,
        }),
        // linux/amd64 (engines/rasterizer/Dockerfile) -- Lambda X86_64.
        architecture: lambda.Architecture.X86_64,
        memorySize: config.rasterizerMemoryMb,
        timeout: Duration.seconds(25),
        role,
        logGroup,
        // C2 (final review): omitted (undefined) by default -- the
        // account's Lambda concurrency quota is still 10 (as of this
        // writing) and any reservation needs 10 unreserved, so setting
        // this unconditionally would get RasterizerStack's deploy
        // rejected. Mirrors the gateway's own `gatewayReservedConcurrency`
        // exactly (`compute-stack.ts`/`regional-gateway-stack.ts`). Until
        // the quota is raised (infra/README.md, "Manual steps outside
        // CDK"), the ACTIVE controls against a runaway rasterizer are the
        // `RenderedRateLimitPerIp` WAF rate rule (`EdgeStack`) and the
        // invocation/error/throttle/duration alarms below plus
        // `HourlyRasterizerInvocationsAlarm` (`OpsStack`) -- not this
        // ceiling, which stays unset until an operator explicitly passes
        // `-c rasterizerReservedConcurrency=<N>`.
        reservedConcurrentExecutions: config.rasterizerReservedConcurrency,
        environment: rasterizerEnvironment(config.domainName),
      },
    );

    const functionUrl = rasterizerFunction.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.AWS_IAM,
      invokeMode: lambda.InvokeMode.BUFFERED,
    });
    this.functionUrl = functionUrl;

    // CdnStack (Task 10) will depend on this stack for `functionUrl`, so
    // this stack must not depend back on CdnStack just to scope
    // `sourceArn` to the real distribution ARN -- that would be a cycle.
    // Same reasoning, and the same cycle-free fix, as
    // RegionalGatewayStack's own hand-built permissions (see the longer
    // comment there): the account holds exactly one CloudFront
    // distribution, so the wildcard resource plus the
    // cloudfront.amazonaws.com service principal is the cycle-free
    // equivalent of scoping to it. These two statements mirror exactly
    // what aws-cloudfront-origins' FunctionUrlOrigin.withOriginAccessControl()
    // creates (its addInvokePermission(), aws-cdk-lib@2.278.0) once
    // CdnStack does build that origin -- built by hand here because that
    // helper isn't reachable yet (no CdnStack reference exists in this
    // stack).
    const sourceArn = `arn:aws:cloudfront::${config.account}:distribution/*`;
    new lambda.CfnPermission(this, "InvokeFunctionUrlFromCloudFront", {
      principal: "cloudfront.amazonaws.com",
      action: "lambda:InvokeFunctionUrl",
      functionName: functionUrl.functionArn,
      sourceArn,
    });
    new lambda.CfnPermission(this, "InvokeFunctionFromCloudFront", {
      principal: "cloudfront.amazonaws.com",
      action: "lambda:InvokeFunction",
      functionName: functionUrl.functionArn,
      sourceArn,
      invokedViaFunctionUrl: true,
    });

    // Self-contained circuit-breaker visibility; CdnStack/OpsStack do not
    // need to depend on this stack for these, so no action/topic is wired
    // here (matches ComputeStack's own alarms).
    new cloudwatch.Alarm(this, "RasterizerErrorsAlarm", {
      alarmDescription:
        "portolan-rasterizer is returning Lambda invocation errors.",
      metric: rasterizerFunction.metricErrors({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "RasterizerThrottlesAlarm", {
      alarmDescription: "portolan-rasterizer invocations are being throttled.",
      metric: rasterizerFunction.metricThrottles({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "RasterizerP99DurationAlarm", {
      alarmDescription:
        "portolan-rasterizer p99 duration is approaching its 25s timeout.",
      metric: rasterizerFunction.metricDuration({
        period: Duration.minutes(5),
        statistic: "p99",
      }),
      threshold: Duration.seconds(20).toMilliseconds(),
      evaluationPeriods: 3,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
    });
  }
}
