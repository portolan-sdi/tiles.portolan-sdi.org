import * as path from "node:path";
import { Duration, Stack, type StackProps } from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import type * as s3 from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";
import { COMPUTE_REGION } from "./config";
import { resolveGatewayAssetCode } from "./gateway-asset";
import {
  GATEWAY_FUNCTION_NAME,
  MANIFEST_KEY,
  gatewayEnvironment,
} from "./gateway-function";

export interface ComputeStackProps extends StackProps {
  readonly config: AppConfig;
  /** Read-only use: building this stack's own execution-role policy. */
  readonly manifestBucket: s3.IBucket;
}

// Moved to gateway-function.ts (shared with RegionalGatewayStack); re-exported
// here because other modules and tests import them from this file.
export { GATEWAY_FUNCTION_NAME, MANIFEST_KEY };

export class ComputeStack extends Stack {
  public readonly gatewayFunction: lambda.Function;
  public readonly gatewayFunctionUrl: lambda.FunctionUrl;

  constructor(scope: Construct, id: string, props: ComputeStackProps) {
    super(scope, id, props);
    const { config, manifestBucket } = props;

    const role = new iam.Role(this, "GatewayExecutionRole", {
      roleName: "pmtiles-gateway-execution",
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
        resources: [manifestBucket.arnForObjects(MANIFEST_KEY)],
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
      environment: gatewayEnvironment({
        manifestBucketName: manifestBucket.bucketName,
        region: COMPUTE_REGION,
      }),
    });

    // The function URL is defined here (not CdnStack) because aws-cdk-lib's
    // FunctionUrlOrigin.withOriginAccessControl() scopes the two invoke
    // permissions it grants to the *Distribution's* stack (CdnStack), not to
    // the function's stack - verified by reading
    // aws-cloudfront-origins/lib/function-url-origin.js in this package's
    // installed aws-cdk-lib@2.278.0. So there is no cross-stack cycle here.
    this.gatewayFunctionUrl = this.gatewayFunction.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.AWS_IAM,
      invokeMode: lambda.InvokeMode.BUFFERED,
    });

    // Self-contained circuit-breaker visibility; CdnStack/OpsStack do not need
    // to depend on this stack for these, so no action/topic is wired here.
    new cloudwatch.Alarm(this, "GatewayErrorsAlarm", {
      alarmDescription:
        "pmtiles-gateway is returning Lambda invocation errors.",
      metric: this.gatewayFunction.metricErrors({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "GatewayThrottlesAlarm", {
      alarmDescription: "pmtiles-gateway invocations are being throttled.",
      metric: this.gatewayFunction.metricThrottles({
        period: Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 3,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    });

    new cloudwatch.Alarm(this, "GatewayP99DurationAlarm", {
      alarmDescription:
        "pmtiles-gateway p99 duration is approaching its 9s timeout.",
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
