import { Match, Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

describe("ComputeStack", () => {
  const { compute } = buildStacks();
  const template = Template.fromStack(compute);

  it("runs the gateway on provided.al2023/arm64 with the documented sizing", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: "pmtiles-gateway",
      Runtime: "provided.al2023",
      Architectures: ["arm64"],
      MemorySize: 256,
      Timeout: 9,
      Environment: {
        Variables: Match.objectLike({
          MANIFEST_KEY: "manifest/gateway.json",
          DIRECTORY_CACHE_MB: "64",
        }),
      },
    });
  });

  it("retains gateway logs for 14 days", () => {
    template.hasResourceProperties("AWS::Logs::LogGroup", {
      LogGroupName: "/aws/lambda/pmtiles-gateway",
      RetentionInDays: 14,
    });
  });

  it("creates alarms on errors, throttles and p99 duration", () => {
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

  it("attaches the AWS-managed AWSLambdaBasicExecutionRole for CloudWatch Logs (intended, not checked below)", () => {
    // This managed policy's own statements (not synthesized into this
    // template - only its ARN is referenced) do use a "*" resource, which is
    // standard and expected for CreateLogGroup/CreateLogStream/PutLogEvents.
    // The inline-policy-only check in the next test is deliberately scoped
    // to what this stack actually writes itself.
    template.hasResourceProperties("AWS::IAM::Role", {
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
  });

  it("keeps the existing logical IDs for the function and its URL", () => {
    // Today's synthesized IDs - verified by `cdk synth ComputeStack`. If a
    // change makes this test fail, the live function would be *replaced*
    // on deploy: stop and report, do not change this test to make it pass.
    expect(
      Object.keys(template.findResources("AWS::Lambda::Function")),
    ).toEqual(["GatewayFunctionA7138035"]);
    expect(Object.keys(template.findResources("AWS::Lambda::Url"))).toEqual([
      "GatewayFunctionFunctionUrl0AEBD54A",
    ]);
  });

  it('every statement in the execution role\'s own inline policy avoids a "*" resource', () => {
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
  });
});
