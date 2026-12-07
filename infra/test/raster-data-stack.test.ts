import { Match, Template } from "aws-cdk-lib/assertions";
import {
  RASTER_DATA_FUNCTION_NAME,
  RASTER_DATA_REPOSITORY_NAME,
} from "../lib/raster-data-stack";
import { buildStacks } from "./helpers/build-app";

describe("RasterDataStack", () => {
  it("creates the ECR repository with image scanning and a keep-last-10 rule", () => {
    const { rasterData } = buildStacks();
    const template = Template.fromStack(rasterData);
    template.hasResourceProperties("AWS::ECR::Repository", {
      RepositoryName: RASTER_DATA_REPOSITORY_NAME,
      ImageScanningConfiguration: { ScanOnPush: true },
      LifecyclePolicy: Match.objectLike({
        LifecyclePolicyText: Match.stringLikeRegexp('"countNumber":10'),
      }),
    });
  });

  it("creates no Lambda at all when rasterDataImageTag is unset", () => {
    const { rasterData } = buildStacks();
    const template = Template.fromStack(rasterData);
    expect(
      Object.keys(template.findResources("AWS::Lambda::Function")),
    ).toHaveLength(0);
    expect(
      Object.keys(template.findResources("AWS::Lambda::Url")),
    ).toHaveLength(0);
    expect(rasterData.functionUrl).toBeUndefined();
  });

  describe("with rasterDataImageTag set", () => {
    const { rasterData } = buildStacks({ rasterDataImageTag: "abc123" });
    const template = Template.fromStack(rasterData);

    it("creates the function from the tagged artifact when it is set", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: RASTER_DATA_FUNCTION_NAME,
        PackageType: "Image",
        MemorySize: 1536,
        Timeout: 29,
        Architectures: ["arm64"],
        Code: Match.objectLike({
          ImageUri: Match.objectLike({
            "Fn::Join": Match.arrayWith([
              Match.arrayWith([Match.stringLikeRegexp(":abc123$")]),
            ]),
          }),
        }),
      });
      expect(rasterData.functionUrl).toBeDefined();
    });

    it("sets no reservedConcurrentExecutions by default", () => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      )[0] as { Properties: Record<string, unknown> };
      expect(fn.Properties).not.toHaveProperty("ReservedConcurrentExecutions");
    });

    it("sets the environment from contracts §17", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: RASTER_DATA_FUNCTION_NAME,
        Environment: {
          Variables: Match.objectLike({
            PUBLIC_BASE: "https://tiles.portolan-sdi.org",
            RASTER_MANIFEST_URL:
              "https://tiles.portolan-sdi.org/manifest/raster.json",
            DATASET_CACHE_SIZE: "8",
            TILE_TIMEOUT_S: "25",
            MANIFEST_REFRESH_S: "60",
            MAX_IMAGE_BYTES: "4194304",
            GDAL_DISABLE_READDIR_ON_OPEN: "EMPTY_DIR",
          }),
        },
      });

      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      )[0] as {
        Properties: { Environment: { Variables: Record<string, string> } };
      };
      const vars = fn.Properties.Environment.Variables;
      const keys = Object.keys(vars);
      for (const key of keys) {
        expect(key).not.toMatch(/^AWS_ACCESS_KEY/);
      }
      expect(keys).not.toContain("AWS_PROFILE");
      expect(vars.GDAL_HTTP_UNSAFESSL).not.toBe("YES");
      // "the GDAL_* set" -- at least one GDAL_ key beyond the one asserted
      // by name above must be present.
      expect(
        keys.filter((key) => key.startsWith("GDAL_")).length,
      ).toBeGreaterThan(1);
    });

    // REVIEW FOCUS 1: the execution role may read exactly this one S3 key
    // and nothing else -- no s3:*, no "*" resource, no ListBucket.
    it("grants s3:GetObject on exactly manifest/raster.json and nothing else", () => {
      const policies = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ) as Array<{
        Properties: {
          PolicyDocument: {
            Statement: Array<{
              Action: string | string[];
              Resource: string | string[];
            }>;
          };
        };
      }>;
      const statements = policies.flatMap(
        (policy) => policy.Properties.PolicyDocument.Statement,
      );
      expect(statements).toHaveLength(1);
      const [statement] = statements;
      expect(statement.Action).toBe("s3:GetObject");

      const resources = Array.isArray(statement.Resource)
        ? statement.Resource
        : [statement.Resource];
      expect(resources).toHaveLength(1);
      const [resource] = resources as Array<
        string | { "Fn::Join": [string, unknown[]] }
      >;
      expect(resource).not.toBe("*");
      // `siteBucket.arnForObjects("manifest/raster.json")` renders as an
      // `Fn::Join` of the bucket ARN import plus this literal suffix --
      // never a bare string in a cross-stack reference, so assert on the
      // join's own trailing segment rather than a flattened string.
      expect(typeof resource).toBe("object");
      const join = (resource as { "Fn::Join": [string, unknown[]] })[
        "Fn::Join"
      ];
      expect(join[1].at(-1)).toBe("/manifest/raster.json");

      for (const s of statements) {
        const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
        expect(actions).not.toContain("s3:*");
        expect(actions).not.toContain("s3:ListBucket");
      }
    });

    it("gives the execution role basic logging and that one grant", () => {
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
      expect(
        Object.keys(template.findResources("AWS::IAM::Policy")),
      ).toHaveLength(1);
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

    it("retains raster-data logs for 14 days", () => {
      template.hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: `/aws/lambda/${RASTER_DATA_FUNCTION_NAME}`,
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

  it("sets reservedConcurrentExecutions when rasterDataReservedConcurrency is configured", () => {
    const { rasterData } = buildStacks({
      rasterDataImageTag: "abc123",
      rasterDataReservedConcurrency: 4,
    });
    const template = Template.fromStack(rasterData);
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: RASTER_DATA_FUNCTION_NAME,
      ReservedConcurrentExecutions: 4,
    });
  });

  it("derives PUBLIC_BASE and RASTER_MANIFEST_URL from config.domainName, not a hard-coded host", () => {
    const { rasterData } = buildStacks({
      domainName: "staging.example.org",
      rasterDataImageTag: "abc123",
    });
    const template = Template.fromStack(rasterData);
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: RASTER_DATA_FUNCTION_NAME,
      Environment: {
        Variables: Match.objectLike({
          PUBLIC_BASE: "https://staging.example.org",
          RASTER_MANIFEST_URL:
            "https://staging.example.org/manifest/raster.json",
        }),
      },
    });
  });

  it("uses MemorySize from config.rasterDataMemoryMb", () => {
    const { rasterData } = buildStacks({
      rasterDataImageTag: "abc123",
      rasterDataMemoryMb: 3008,
    });
    const template = Template.fromStack(rasterData);
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: RASTER_DATA_FUNCTION_NAME,
      MemorySize: 3008,
    });
  });
});
