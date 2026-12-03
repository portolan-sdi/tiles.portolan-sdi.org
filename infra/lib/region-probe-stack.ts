import * as path from "node:path";
import { Duration, Stack, type StackProps } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";

export interface RegionProbeStackProps extends StackProps {
  readonly config: AppConfig;
  /** The region this particular stack instance deploys into -- one entry of `config.gatewayRegions`. */
  readonly region: string;
}

/** Fixed per the plan's Global Constraints: used identically in every region's stack. */
export const REGION_PROBE_FUNCTION_NAME = "portolan-region-probe";

/**
 * One region-probe Lambda per entry in `gatewayRegions`, including the home
 * region (`infra/lib/build-app.ts` creates one `RegionProbeStack` per
 * entry). Each times short range reads of archive URLs from its own
 * region, so the sync job can measure which region reads a given storage
 * group fastest (multi-region gateway plan, Task 5/8/9).
 *
 * Invocable only by the sync job's `gha-sync` role. That role's name is
 * fixed in `oidc-stack.ts` (`roleName: "gha-sync"`), so this stack builds
 * the ARN directly from `config.account` instead of taking a cross-stack
 * reference to `OidcStack` -- deliberate, since `OidcStack` lives only in
 * `COMPUTE_REGION` while this stack is deployed once per gateway region.
 *
 * The probe function itself holds no AWS permissions beyond writing its
 * own CloudWatch Logs (`AWSLambdaBasicExecutionRole`) -- it never touches
 * S3 or any other AWS resource, only the archive URLs it's handed.
 */
export class RegionProbeStack extends Stack {
  public readonly probeFunction: lambda.Function;

  constructor(scope: Construct, id: string, props: RegionProbeStackProps) {
    super(scope, id, props);
    const { config, region } = props;

    // IAM role names are global across AWS, so a role deployed once per
    // region must carry the region in its name -- unlike the function name
    // itself, which only needs to be unique within a single region.
    const role = new iam.Role(this, "RegionProbeExecutionRole", {
      roleName: `portolan-region-probe-execution-${region}`,
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      description:
        "portolan-region-probe: no permissions beyond writing its own CloudWatch Logs.",
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          "service-role/AWSLambdaBasicExecutionRole",
        ),
      ],
    });

    const logGroup = new logs.LogGroup(this, "RegionProbeLogGroup", {
      logGroupName: `/aws/lambda/${REGION_PROBE_FUNCTION_NAME}`,
      retention: logs.RetentionDays.TWO_WEEKS,
    });

    this.probeFunction = new lambda.Function(this, "RegionProbeFunction", {
      functionName: REGION_PROBE_FUNCTION_NAME,
      description:
        "portolan-region-probe: times short range reads of archive URLs from this region.",
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: "handler.handler",
      // The whole deployment package: stdlib-only, no build step, no
      // third-party dependencies (see engines/region-probe/handler.py).
      code: lambda.Code.fromAsset(
        path.join(__dirname, "..", "..", "engines", "region-probe"),
      ),
      memorySize: 256,
      timeout: Duration.seconds(30),
      role,
      logGroup,
    });

    this.probeFunction.addPermission("InvokeFromSyncRole", {
      principal: new iam.ArnPrincipal(
        `arn:aws:iam::${config.account}:role/gha-sync`,
      ),
      action: "lambda:InvokeFunction",
    });
  }
}
