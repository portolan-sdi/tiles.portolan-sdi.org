import { Match, Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

describe("RegionProbeStack", () => {
  const { regionProbes } = buildStacks();

  it("deploys one probe per gateway region, home region included", () => {
    expect(regionProbes).toHaveLength(2);
    const stackIds = regionProbes.map((stack) => stack.node.id);
    expect(stackIds).toEqual([
      "RegionProbeStack-us-west-2",
      "RegionProbeStack-eu-central-1",
    ]);
  });

  it("is a python3.13 arm64 function named portolan-region-probe", () => {
    for (const stack of regionProbes) {
      Template.fromStack(stack).hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: "portolan-region-probe",
        Runtime: "python3.13",
        Architectures: ["arm64"],
        Handler: "handler.handler",
        Timeout: 30,
        MemorySize: 256,
      });
    }
  });

  it("is invocable only by the sync role", () => {
    for (const stack of regionProbes) {
      const template = Template.fromStack(stack);
      const permissions = Object.values(
        template.findResources("AWS::Lambda::Permission"),
      ).map((p) => (p as { Properties: Record<string, unknown> }).Properties);

      expect(permissions).toHaveLength(1);
      expect(permissions[0]?.Action).toBe("lambda:InvokeFunction");
      expect(permissions[0]?.Principal).toBe(
        "arn:aws:iam::111111111111:role/gha-sync",
      );
    }
  });

  it("has no inline policy with a '*' resource", () => {
    for (const stack of regionProbes) {
      const template = Template.fromStack(stack);
      const policies = template.findResources("AWS::IAM::Policy");
      for (const policy of Object.values(policies)) {
        const statements = (
          policy as {
            Properties: {
              PolicyDocument: { Statement: Array<{ Resource: unknown }> };
            };
          }
        ).Properties.PolicyDocument.Statement;
        for (const statement of statements) {
          const resources = Array.isArray(statement.Resource)
            ? statement.Resource
            : [statement.Resource];
          for (const resource of resources) {
            expect(resource).not.toBe("*");
          }
        }
      }
    }
  });

  it("retains probe logs for 14 days", () => {
    for (const stack of regionProbes) {
      Template.fromStack(stack).hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: "/aws/lambda/portolan-region-probe",
        RetentionInDays: 14,
      });
    }
  });

  it("names the execution role per-region (IAM role names are global)", () => {
    const expectedNames = ["us-west-2", "eu-central-1"].map(
      (region) => `portolan-region-probe-execution-${region}`,
    );
    regionProbes.forEach((stack, index) => {
      Template.fromStack(stack).hasResourceProperties("AWS::IAM::Role", {
        RoleName: expectedNames[index],
      });
    });
  });

  it("attaches only the AWS-managed basic execution policy", () => {
    for (const stack of regionProbes) {
      Template.fromStack(stack).hasResourceProperties("AWS::IAM::Role", {
        ManagedPolicyArns: Match.arrayWith([
          Match.objectLike({
            "Fn::Join": Match.arrayWith([
              Match.arrayWith([
                Match.stringLikeRegexp("AWSLambdaBasicExecutionRole$"),
              ]),
            ]),
          }),
        ]),
      });
    }
  });
});
