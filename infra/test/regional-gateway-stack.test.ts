import { Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

describe("RegionalGatewayStack", () => {
  const { regionalGateways } = buildStacks({
    gatewayRegions: ["us-west-2", "eu-central-1"],
  });
  const template = Template.fromStack(regionalGateways[0]!);

  it("creates one stack per non-home region, in that region", () => {
    expect(regionalGateways).toHaveLength(1);
    expect(regionalGateways[0]?.gatewayRegion).toBe("eu-central-1");
    expect(regionalGateways[0]?.region).toBe("eu-central-1");
    expect(regionalGateways[0]?.node.id).toBe("GatewayStack-eu-central-1");
  });

  it("runs the same binary and sizing as the home gateway", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: "pmtiles-gateway",
      Runtime: "provided.al2023",
      Architectures: ["arm64"],
      MemorySize: 256,
      Timeout: 9,
    });
  });

  it("points the gateway at the home-region bucket and its region", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: "pmtiles-gateway",
      Environment: {
        Variables: {
          MANIFEST_BUCKET: "tiles-portolan-sdi-org-site",
          MANIFEST_KEY: "manifest/gateway.json",
          MANIFEST_REGION: "us-west-2",
          PORTOLAN_GATEWAY_REGION: "eu-central-1",
          DIRECTORY_CACHE_MB: "64",
        },
      },
    });
  });

  it("gives the regional role a region-suffixed, globally unique name", () => {
    template.hasResourceProperties("AWS::IAM::Role", {
      RoleName: "pmtiles-gateway-execution-eu-central-1",
    });
  });

  it("grants s3:GetObject on the manifest object only", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const statements = Object.values(policies).flatMap(
      (policy) =>
        (
          policy as {
            Properties: {
              PolicyDocument: { Statement: Array<{ Resource: unknown }> };
            };
          }
        ).Properties.PolicyDocument.Statement,
    );
    const resources = statements.flatMap((statement) =>
      Array.isArray(statement.Resource)
        ? statement.Resource
        : [statement.Resource],
    );
    expect(resources).toEqual(
      expect.arrayContaining([
        "arn:aws:s3:::tiles-portolan-sdi-org-site/manifest/gateway.json",
      ]),
    );
    for (const resource of resources) {
      expect(resource).not.toBe("*");
    }
  });

  it("sets the function URL to AWS_IAM / BUFFERED", () => {
    template.hasResourceProperties("AWS::Lambda::Url", {
      AuthType: "AWS_IAM",
      InvokeMode: "BUFFERED",
    });
  });

  it("lets CloudFront invoke the function URL from this account's distributions", () => {
    const permissions = Object.values(
      template.findResources("AWS::Lambda::Permission"),
    ).map((p) => (p as { Properties: Record<string, unknown> }).Properties);

    expect(permissions).toHaveLength(2);
    for (const permission of permissions) {
      expect(permission.Principal).toBe("cloudfront.amazonaws.com");
      expect(permission.SourceArn).toBe(
        "arn:aws:cloudfront::111111111111:distribution/*",
      );
    }
    const actions = permissions.map((p) => p.Action).sort();
    expect(actions).toEqual([
      "lambda:InvokeFunction",
      "lambda:InvokeFunctionUrl",
    ]);

    // Mirrors aws-cloudfront-origins' FunctionUrlOrigin.withOriginAccessControl()
    // addInvokePermission(): the lambda:InvokeFunction permission is also
    // marked InvokedViaFunctionUrl so CloudFront's OAC-signed request is
    // accepted at the function-url invocation path.
    const functionInvokePermission = permissions.find(
      (p) => p.Action === "lambda:InvokeFunction",
    );
    expect(functionInvokePermission?.InvokedViaFunctionUrl).toBe(true);
  });

  it("passes the reserved-concurrency ceiling through", () => {
    const { regionalGateways } = buildStacks({
      gatewayRegions: ["us-west-2", "eu-central-1"],
      gatewayReservedConcurrency: 5,
    });
    const template = Template.fromStack(regionalGateways[0]!);
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: "pmtiles-gateway",
      ReservedConcurrentExecutions: 5,
    });
  });

  it("alarms on errors, throttles and p99 duration", () => {
    const alarms = Object.values(
      template.findResources("AWS::CloudWatch::Alarm"),
    ).map(
      (alarm) =>
        (alarm as { Properties: { MetricName: string } }).Properties.MetricName,
    );
    expect(alarms).toEqual(
      expect.arrayContaining(["Errors", "Throttles", "Duration"]),
    );
  });

  it("creates no regional stack when the list is only the home region", () => {
    const { regionalGateways } = buildStacks({
      gatewayRegions: ["us-west-2"],
    });
    expect(regionalGateways).toHaveLength(0);
  });
});
