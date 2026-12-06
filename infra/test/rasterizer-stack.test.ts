import { Match, Template } from "aws-cdk-lib/assertions";
import {
  RASTERIZER_FUNCTION_NAME,
  RASTERIZER_REPOSITORY_NAME,
} from "../lib/rasterizer-stack";
import { buildStacks } from "./helpers/build-app";

describe("RasterizerStack", () => {
  it("creates the ECR repository with image scanning and a keep-last-10 rule", () => {
    const { rasterizer } = buildStacks();
    const template = Template.fromStack(rasterizer);
    template.hasResourceProperties("AWS::ECR::Repository", {
      RepositoryName: RASTERIZER_REPOSITORY_NAME,
      ImageScanningConfiguration: { ScanOnPush: true },
      LifecyclePolicy: Match.objectLike({
        LifecyclePolicyText: Match.stringLikeRegexp('"countNumber":10'),
      }),
    });
  });

  it("creates no Lambda at all when rasterizerImageTag is unset", () => {
    const { rasterizer } = buildStacks();
    const template = Template.fromStack(rasterizer);
    expect(
      Object.keys(template.findResources("AWS::Lambda::Function")),
    ).toHaveLength(0);
    expect(
      Object.keys(template.findResources("AWS::Lambda::Url")),
    ).toHaveLength(0);
    expect(rasterizer.functionUrl).toBeUndefined();
  });

  describe("with rasterizerImageTag set", () => {
    const { rasterizer } = buildStacks({ rasterizerImageTag: "abc123" });
    const template = Template.fromStack(rasterizer);

    it("creates a container-image Lambda from the tagged image when it is set", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: RASTERIZER_FUNCTION_NAME,
        PackageType: "Image",
        MemorySize: 1536,
        Timeout: 25,
        Architectures: ["x86_64"],
        Code: Match.objectLike({
          ImageUri: Match.objectLike({
            "Fn::Join": Match.arrayWith([
              Match.arrayWith([Match.stringLikeRegexp(":abc123$")]),
            ]),
          }),
        }),
      });
      expect(rasterizer.functionUrl).toBeDefined();
    });

    // C2 (final review): no default reservation at all -- the account's
    // Lambda concurrency quota is still 10, and any reservation needs 10
    // unreserved, so a default here would get this stack's deploy
    // rejected. Mirrors the gateway's own gatewayReservedConcurrency.
    it("sets no reservedConcurrentExecutions by default", () => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      )[0] as { Properties: Record<string, unknown> };
      expect(fn.Properties).not.toHaveProperty("ReservedConcurrentExecutions");
    });

    it("sets the environment from contracts §14", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: RASTERIZER_FUNCTION_NAME,
        Environment: {
          Variables: Match.objectLike({
            PUBLIC_BASE: "https://tiles.portolan-sdi.org",
            CHIITILER_BASE: "http://127.0.0.1:3000",
            TILE_SIZE: "256",
            RENDER_TIMEOUT_MS: "20000",
            STYLE_FETCH_TIMEOUT_MS: "4000",
            MAX_IMAGE_BYTES: "4194304",
          }),
        },
      });

      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      )[0] as {
        Properties: { Environment: { Variables: Record<string, unknown> } };
      };
      const keys = Object.keys(fn.Properties.Environment.Variables);
      for (const key of keys) {
        expect(key).not.toMatch(/^AWS_/);
        expect(key).not.toMatch(/^CHIITILER_S3_/);
        expect(key).not.toMatch(/^CHIITILER_GCS_/);
      }
    });

    it("gives the execution role basic logging and nothing else", () => {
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
      // No inline policy on the role at all -- in particular, no s3:* and
      // no "*" resource anywhere.
      expect(
        Object.keys(template.findResources("AWS::IAM::Policy")),
      ).toHaveLength(0);
    });

    it("sets the function URL to AWS_IAM / BUFFERED", () => {
      template.hasResourceProperties("AWS::Lambda::Url", {
        AuthType: "AWS_IAM",
        InvokeMode: "BUFFERED",
      });
    });

    it("lets CloudFront invoke the function URL", () => {
      const permissions = Object.values(
        template.findResources("AWS::Lambda::Permission"),
      ) as Array<{ Properties: { Action: string; Principal: string } }>;
      const cloudfrontActions = permissions
        .filter((p) => p.Properties.Principal === "cloudfront.amazonaws.com")
        .map((p) => p.Properties.Action);
      expect(cloudfrontActions).toEqual(
        expect.arrayContaining([
          "lambda:InvokeFunctionUrl",
          "lambda:InvokeFunction",
        ]),
      );
    });

    it("retains rasterizer logs for 14 days", () => {
      template.hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: `/aws/lambda/${RASTERIZER_FUNCTION_NAME}`,
        RetentionInDays: 14,
      });
    });

    it("alarms on errors, throttles and p99 duration", () => {
      const alarms = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).map(
        (alarm) =>
          (alarm as { Properties: { MetricName: string } }).Properties
            .MetricName,
      );
      expect(alarms).toEqual(
        expect.arrayContaining(["Errors", "Throttles", "Duration"]),
      );
    });
  });

  // C2 (final review): an operator who has had the quota raised can still
  // opt back into a hard ceiling by passing the context value explicitly.
  it("sets reservedConcurrentExecutions when rasterizerReservedConcurrency is configured", () => {
    const { rasterizer } = buildStacks({
      rasterizerImageTag: "abc123",
      rasterizerReservedConcurrency: 10,
    });
    const template = Template.fromStack(rasterizer);
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: RASTERIZER_FUNCTION_NAME,
      ReservedConcurrentExecutions: 10,
    });
  });

  // I3 (final review): PUBLIC_BASE must track config.domainName, not a
  // hard-coded host -- deployed under any other domainName, a mismatch
  // makes the shim's own isOurStyleUrl check reject every request.
  it("derives PUBLIC_BASE from config.domainName, not a hard-coded host", () => {
    const { rasterizer } = buildStacks({
      domainName: "staging.example.org",
      rasterizerImageTag: "abc123",
    });
    const template = Template.fromStack(rasterizer);
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: RASTERIZER_FUNCTION_NAME,
      Environment: {
        Variables: Match.objectLike({
          PUBLIC_BASE: "https://staging.example.org",
        }),
      },
    });
  });
});
