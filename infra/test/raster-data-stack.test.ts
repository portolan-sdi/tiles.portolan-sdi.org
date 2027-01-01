import { Match, Template } from "aws-cdk-lib/assertions";
import {
  MOSAIC_OBJECT_KEY_PATTERN,
  MOSAIC_SHARD_OBJECT_KEY_PATTERN,
  RASTER_DATA_FUNCTION_NAME,
  RASTER_DATA_REPOSITORY_NAME,
} from "../lib/raster-data-stack";
import { buildStacks } from "./helpers/build-app";

// An IAM Resource ARN's "*" is a glob, not a regex "any char" -- but it
// spans "/" (the reasoning infra/lib/raster-data-stack.ts's own comments
// give). Convert the suffix literally the way IAM itself matches it:
// escape every regex-special character, then turn `*` into `.*`, rather
// than reasoning about the claim.
function ARN_SUFFIX_MATCHER(pattern: string): RegExp {
  const escaped = pattern.replace(/[.+^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`^${escaped.replace(/\*/g, ".*")}$`);
}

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
        MemorySize: 3008,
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

    it("sets the environment from contracts §17/§18 (final review, C1/C3: S3, not a public URL)", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: RASTER_DATA_FUNCTION_NAME,
        Environment: {
          Variables: Match.objectLike({
            PUBLIC_BASE: "https://tiles.portolan-sdi.org",
            RASTER_DOCUMENTS_BUCKET: "tiles-portolan-sdi-org-site",
            RASTER_MANIFEST_KEY: "manifest/raster.json",
            DATASET_CACHE_SIZE: "32",
            TILE_TIMEOUT_S: "25",
            MANIFEST_REFRESH_S: "60",
            MAX_IMAGE_BYTES: "4194304",
            GDAL_DISABLE_READDIR_ON_OPEN: "EMPTY_DIR",
          }),
        },
      });

      const fnVars = Object.values(
        template.findResources("AWS::Lambda::Function"),
      )[0] as {
        Properties: { Environment: { Variables: Record<string, string> } };
      };
      // Never the old, unreachable-in-production URL shape -- see this
      // function's own docstring for why RASTER_MANIFEST_URL never
      // actually worked here.
      expect(fnVars.Properties.Environment.Variables).not.toHaveProperty(
        "RASTER_MANIFEST_URL",
      );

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

    // REVIEW FOCUS 1: the execution role may read these three S3 key
    // patterns and nothing else -- no s3:*, no "*" resource, no
    // ListBucket. The mosaic globs are C3's own addition (final review)
    // plus #42's shard twin: the manifest, every cog-mosaic record's
    // root mosaic.json and its quadkey-prefix shards are the only
    // engine-internal documents read directly via S3. The globs match
    // across `/` (so they cover more than the keys sync writes, as
    // MOSAIC_SHARD_OBJECT_KEY_PATTERN's comment records); this test
    // pins the patterns and the absence of a wildcard resource, which
    // is what a reader of the policy needs to trust.
    it("grants s3:GetObject on exactly manifest/raster.json, raster/*/mosaic.json and raster/*/mosaic/*.json, nothing else", () => {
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
      expect(resources).toHaveLength(3);
      const [manifestResource, mosaicResource, shardResource] =
        resources as Array<string | { "Fn::Join": [string, unknown[]] }>;
      for (const resource of [
        manifestResource,
        mosaicResource,
        shardResource,
      ]) {
        expect(resource).not.toBe("*");
        // `siteBucket.arnForObjects(...)` renders as an `Fn::Join` of the
        // bucket ARN import plus this literal suffix -- never a bare
        // string in a cross-stack reference, so assert on the join's own
        // trailing segment rather than a flattened string.
        expect(typeof resource).toBe("object");
      }
      const manifestJoin = (
        manifestResource as { "Fn::Join": [string, unknown[]] }
      )["Fn::Join"];
      expect(manifestJoin[1].at(-1)).toBe("/manifest/raster.json");
      const mosaicJoin = (
        mosaicResource as { "Fn::Join": [string, unknown[]] }
      )["Fn::Join"];
      expect(mosaicJoin[1].at(-1)).toBe("/raster/*/mosaic.json");
      const shardJoin = (shardResource as { "Fn::Join": [string, unknown[]] })[
        "Fn::Join"
      ];
      expect(shardJoin[1].at(-1)).toBe("/raster/*/mosaic/*.json");

      for (const s of statements) {
        const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
        expect(actions).not.toContain("s3:*");
        expect(actions).not.toContain("s3:ListBucket");
      }
    });

    // Task 12 step 1: a deep, multi-asset mosaic id (one more path
    // segment than a plain single-asset record, per the multi-asset RGB
    // mosaic SDD) must still fall under the mosaic glob -- assert the
    // IAM "*" really does span "/" for this literal key, rather than
    // trusting the constant's own docstring reasoning.
    it("matches a band-group mosaic's deep root and shard keys against the IAM globs", () => {
      const deepRoot =
        "raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/mosaic.json";
      const deepShard =
        "raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/mosaic/3a.json";

      expect(ARN_SUFFIX_MATCHER(MOSAIC_OBJECT_KEY_PATTERN).test(deepRoot)).toBe(
        true,
      );
      expect(
        ARN_SUFFIX_MATCHER(MOSAIC_SHARD_OBJECT_KEY_PATTERN).test(deepShard),
      ).toBe(true);

      // A plain single-asset record (one fewer path segment) still
      // matches too -- the deep id is an extension, not a replacement.
      const plainRoot = "raster/some-catalog/some-collection/mosaic.json";
      expect(
        ARN_SUFFIX_MATCHER(MOSAIC_OBJECT_KEY_PATTERN).test(plainRoot),
      ).toBe(true);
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

  it("derives PUBLIC_BASE and RASTER_DOCUMENTS_BUCKET from config.domainName, not a hard-coded host", () => {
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
          RASTER_DOCUMENTS_BUCKET: "staging-example-org-site",
          RASTER_MANIFEST_KEY: "manifest/raster.json",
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
