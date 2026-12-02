import * as path from "node:path";
import { Duration, Stack, type StackProps } from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";
import { siteBucketName } from "./data-stack";
import { resolveGatewayAssetCode } from "./gateway-asset";
import {
  GATEWAY_FUNCTION_NAME,
  MANIFEST_KEY,
  gatewayEnvironment,
} from "./gateway-function";

export interface RegionalGatewayStackProps extends StackProps {
  readonly config: AppConfig;
  /** The region this particular stack instance deploys into -- one entry of `nonHomeGatewayRegions(config)`. */
  readonly region: string;
}

/**
 * One pmtiles-gateway Lambda per non-home entry in `gatewayRegions`
 * (`infra/lib/build-app.ts` creates one `RegionalGatewayStack` per entry),
 * running the same Rust binary and sizing as the home-region `ComputeStack`
 * but reading the gateway manifest cross-region from the home-region site
 * bucket (multi-region gateway plan, Task 4).
 *
 * The site bucket is referenced by name only (`siteBucketName`), not by
 * object: a `DataStack` object reference would be a cross-region stack
 * reference (DataStack lives only in `COMPUTE_REGION`), and the IAM policy
 * resource ARN below is region-agnostic, so no such reference is needed.
 *
 * IAM role names are global across AWS, so a role deployed once per region
 * must carry the region in its name -- same reasoning as
 * `RegionProbeStack`'s `RegionProbeExecutionRole`.
 *
 * `crossRegionReferences: true` (Task 7): `CdnStack` (in `COMPUTE_REGION`)
 * reads this stack's `gatewayFunctionUrl` to build a per-region origin.
 * CDK's cross-region reference machinery requires the flag on *both* the
 * producing stack (here) and the consuming stack (`CdnStack` already sets
 * it) -- confirmed by reading the `crossRegionReferences` doc comment on
 * `StackProps` in the installed `aws-cdk-lib@2.278.0` ("creates a
 * CloudFormation custom resource in *both* the producing stack and
 * consuming stack"). See this task's report for exactly what that adds to
 * each synthesized template.
 */
export class RegionalGatewayStack extends Stack {
  public readonly gatewayFunction: lambda.Function;
  public readonly gatewayFunctionUrl: lambda.FunctionUrl;
  public readonly gatewayRegion: string;

  constructor(scope: Construct, id: string, props: RegionalGatewayStackProps) {
    super(scope, id, { ...props, crossRegionReferences: true });
    const { config, region } = props;
    this.gatewayRegion = region;

    const manifestBucketName = siteBucketName(config.domainName);

    const role = new iam.Role(this, "GatewayExecutionRole", {
      roleName: `pmtiles-gateway-execution-${region}`,
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      description:
        "pmtiles-gateway: read-only access to the gateway manifest object only.",
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "service-role/AWSLambdaBasicExecutionRole",
        ),
      ],
    });
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: "ReadGatewayManifest",
        actions: ["s3:GetObject"],
        // Region-agnostic ARN: the home-region bucket, named rather than
        // referenced as an object (see class comment).
        resources: [`arn:aws:s3:::${manifestBucketName}/${MANIFEST_KEY}`],
      }),
    );

    const logGroup = new logs.LogGroup(this, "GatewayLogGroup", {
      logGroupName: `/aws/lambda/${GATEWAY_FUNCTION_NAME}`,
      retention: logs.RetentionDays.TWO_WEEKS,
    });

    this.gatewayFunction = new lambda.Function(this, "GatewayFunction", {
      functionName: GATEWAY_FUNCTION_NAME,
      description:
        "pmtiles-gateway: serves vector/raster tiles out of remote PMTiles archives.",
      runtime: lambda.Runtime.PROVIDED_AL2023,
      architecture: lambda.Architecture.ARM_64,
      handler: "bootstrap",
      code: resolveGatewayAssetCode(
        config.gatewayAssetPath,
        path.join(__dirname, ".."),
      ),
      memorySize: 256,
      timeout: Duration.seconds(9),
      role,
      logGroup,
      reservedConcurrentExecutions: config.gatewayReservedConcurrency,
      environment: gatewayEnvironment({ manifestBucketName, region }),
    });

    // The function URL is defined here (not CdnStack), same reasoning as
    // ComputeStack -- but for a cross-region origin, CDK's own
    // FunctionUrlOrigin.withOriginAccessControl() cannot be used at all:
    // it would create the invoke permissions below in the *Distribution's*
    // stack (CdnStack, in COMPUTE_REGION), and an AWS::Lambda::Permission
    // naming a function in another region cannot work. So this stack
    // grants them itself, in the function's own region (confirmed against
    // real AWS: a CloudFront Function can select a second-region Lambda
    // Function URL origin and OAC signature verification succeeds there,
    // provided the function's resource policy allows CloudFront to invoke
    // it -- spike answer A1). Task 7 builds the CdnStack origins by hand
    // for this reason.
    this.gatewayFunctionUrl = this.gatewayFunction.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.AWS_IAM,
      invokeMode: lambda.InvokeMode.BUFFERED,
    });

    // Scoping sourceArn to the exact distribution ARN would make this stack
    // depend on CdnStack, while CdnStack depends on this stack (its Function
    // URL) -- a cycle. The account holds exactly one CloudFront
    // distribution, so the wildcard resource plus the cloudfront.amazonaws.com
    // service principal is the cycle-free equivalent of scoping to it.
    //
    // Built as two raw CfnPermissions, mirroring exactly what
    // aws-cloudfront-origins' FunctionUrlOrigin.withOriginAccessControl()
    // creates in aws-cdk-lib@2.278.0's addInvokePermission() (read from
    // node_modules/aws-cdk-lib/aws-cloudfront-origins/lib/function-url-origin.js)
    // -- the shape the spike proved OAC accepts for a cross-region origin
    // (answer A1) -- rather than via FunctionUrlOrigin itself, which would
    // create these permissions in the *Distribution's* stack (CdnStack, in
    // COMPUTE_REGION) and so cannot name a function in another region.
    const sourceArn = `arn:aws:cloudfront::${config.account}:distribution/*`;
    new lambda.CfnPermission(this, "InvokeFunctionUrlFromCloudFront", {
      principal: "cloudfront.amazonaws.com",
      action: "lambda:InvokeFunctionUrl",
      functionName: this.gatewayFunctionUrl.functionArn,
      sourceArn,
    });
    new lambda.CfnPermission(this, "InvokeFunctionFromCloudFront", {
      principal: "cloudfront.amazonaws.com",
      action: "lambda:InvokeFunction",
      functionName: this.gatewayFunctionUrl.functionArn,
      sourceArn,
      invokedViaFunctionUrl: true,
    });

    // Self-contained circuit-breaker visibility; CdnStack/OpsStack do not need
    // to depend on this stack for these, so no action/topic is wired here.
    new cloudwatch.Alarm(this, "GatewayErrorsAlarm", {
      alarmDescription: `pmtiles-gateway (${region}) is returning Lambda invocation errors.`,
      metric: this.gatewayFunction.metricErrors({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "GatewayThrottlesAlarm", {
      alarmDescription: `pmtiles-gateway (${region}) invocations are being throttled.`,
      metric: this.gatewayFunction.metricThrottles({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "GatewayP99DurationAlarm", {
      alarmDescription: `pmtiles-gateway (${region}) p99 duration is approaching its 9s timeout.`,
      metric: this.gatewayFunction.metricDuration({
        period: Duration.minutes(5),
        statistic: "p99",
      }),
      threshold: Duration.seconds(7).toMilliseconds(),
      evaluationPeriods: 3,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
    });
  }
}
