import * as fs from "node:fs";
import * as path from "node:path";
import { Match, Template } from "aws-cdk-lib/assertions";
import { App } from "aws-cdk-lib";
import { COMPUTE_REGION, loadConfig } from "../lib/config";
import { buildStacks } from "./helpers/build-app";

const CACHING_OPTIMIZED_POLICY_ID = "658327ea-f89d-4fab-a63d-7e88639e58f6";
const SIMPLE_CORS_POLICY_ID = "60669652-455b-4ae9-85a4-c4c02393f86c";

describe("CdnStack", () => {
  const { compute, cdn } = buildStacks();
  const template = Template.fromStack(cdn);

  it("sets the gateway function URL to AuthType AWS_IAM, invoke mode BUFFERED", () => {
    // The AWS::Lambda::Url resource itself is defined in ComputeStack (see its
    // module comment on why that does not create a cross-stack OAC cycle);
    // CdnStack only imports the resulting FunctionUrl to build the origin.
    Template.fromStack(compute).hasResourceProperties("AWS::Lambda::Url", {
      AuthType: "AWS_IAM",
      InvokeMode: "BUFFERED",
    });
  });

  it("grants CloudFront both lambda:InvokeFunctionUrl and lambda:InvokeFunction, scoped to the distribution", () => {
    const permissions = Object.values(
      template.findResources("AWS::Lambda::Permission"),
    ).map((p) => (p as { Properties: Record<string, unknown> }).Properties);

    const invokeUrlPermission = permissions.find(
      (p) => p.Action === "lambda:InvokeFunctionUrl",
    );
    const invokeFunctionPermission = permissions.find(
      (p) => p.Action === "lambda:InvokeFunction",
    );

    expect(invokeUrlPermission).toBeDefined();
    expect(invokeFunctionPermission).toBeDefined();

    for (const permission of [invokeUrlPermission, invokeFunctionPermission]) {
      expect(permission?.Principal).toBe("cloudfront.amazonaws.com");
      // Scoped to *this* distribution, not "*" - the SourceArn is built from
      // a same-stack Ref to the Distribution resource, never a literal "*".
      expect(JSON.stringify(permission?.SourceArn)).not.toBe('"*"');
      expect(JSON.stringify(permission?.SourceArn)).toContain("Distribution");
    }
  });

  it("never forwards query strings, cookies or headers on any behavior (managed CachingOptimized everywhere)", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          DefaultCacheBehavior: Match.objectLike({
            CachePolicyId: CACHING_OPTIMIZED_POLICY_ID,
          }),
          CacheBehaviors: Match.arrayWith([
            Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
            Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
            Match.objectLike({ CachePolicyId: CACHING_OPTIMIZED_POLICY_ID }),
          ]),
        }),
      }),
    );
  });

  it("orders behaviors *.json, /vector/*, /basemaps/tiles/*, with default falling through to the site bucket", () => {
    const distributions = template.findResources(
      "AWS::CloudFront::Distribution",
    );
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: { CacheBehaviors: Array<{ PathPattern: string }> };
      };
    }>;
    const pathPatterns =
      distribution.Properties.DistributionConfig.CacheBehaviors.map(
        (b) => b.PathPattern,
      );
    expect(pathPatterns).toEqual(["*.json", "/vector/*", "/basemaps/tiles/*"]);
  });

  it("puts the managed SimpleCORS response headers policy on the two site-bucket behaviors only", () => {
    const distributions = template.findResources(
      "AWS::CloudFront::Distribution",
    );
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: {
          DefaultCacheBehavior: { ResponseHeadersPolicyId?: string };
          CacheBehaviors: Array<{
            PathPattern: string;
            ResponseHeadersPolicyId?: string;
          }>;
        };
      };
    }>;
    const { DefaultCacheBehavior, CacheBehaviors } =
      distribution.Properties.DistributionConfig;

    expect(DefaultCacheBehavior.ResponseHeadersPolicyId).toBe(
      SIMPLE_CORS_POLICY_ID,
    );

    const byPattern = Object.fromEntries(
      CacheBehaviors.map((b) => [b.PathPattern, b.ResponseHeadersPolicyId]),
    );
    expect(byPattern["*.json"]).toBe(SIMPLE_CORS_POLICY_ID);
    expect(byPattern["/vector/*"]).toBeUndefined();
    expect(byPattern["/basemaps/tiles/*"]).toBeUndefined();
  });

  it("allows GET/HEAD/OPTIONS and caches OPTIONS on every behavior", () => {
    const distributions = template.findResources(
      "AWS::CloudFront::Distribution",
    );
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: {
          DefaultCacheBehavior: {
            AllowedMethods: string[];
            CachedMethods: string[];
          };
          CacheBehaviors: Array<{
            AllowedMethods: string[];
            CachedMethods: string[];
          }>;
        };
      };
    }>;
    const behaviors = [
      distribution.Properties.DistributionConfig.DefaultCacheBehavior,
      ...distribution.Properties.DistributionConfig.CacheBehaviors,
    ];
    for (const behavior of behaviors) {
      expect(behavior.AllowedMethods.slice().sort()).toEqual([
        "GET",
        "HEAD",
        "OPTIONS",
      ]);
      expect(behavior.CachedMethods.slice().sort()).toEqual([
        "GET",
        "HEAD",
        "OPTIONS",
      ]);
    }
  });

  it("redirects to HTTPS, serves HTTP/2+3, IPv6 and price class All", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          DefaultCacheBehavior: Match.objectLike({
            ViewerProtocolPolicy: "redirect-to-https",
          }),
          HttpVersion: "http2and3",
          IPV6Enabled: true,
          PriceClass: "PriceClass_All",
        }),
      }),
    );
  });

  it("applies a 5s error-caching TTL to the 5xx family", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          CustomErrorResponses: Match.arrayWith(
            [500, 502, 503, 504].map((code) =>
              Match.objectLike({ ErrorCode: code, ErrorCachingMinTTL: 5 }),
            ),
          ),
        }),
      }),
    );
  });

  it("maps a bare origin 403 (missing object) to a cached 404 with a JSON body, 300s TTL", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          CustomErrorResponses: Match.arrayWith([
            Match.objectLike({
              ErrorCode: 403,
              ResponseCode: 404,
              ResponsePagePath: "/errors/404.json",
              ErrorCachingMinTTL: 300,
            }),
          ]),
        }),
      }),
    );
  });

  it("sets a 10s origin response (read) timeout for the gateway origin", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          Origins: Match.arrayWith([
            Match.objectLike({
              CustomOriginConfig: Match.objectLike({ OriginReadTimeout: 10 }),
            }),
          ]),
        }),
      }),
    );
  });

  describe("gatewayOriginShield", () => {
    function origins(cdnStack: ReturnType<typeof buildStacks>["cdn"]) {
      const distributions = Template.fromStack(cdnStack).findResources(
        "AWS::CloudFront::Distribution",
      );
      const [distribution] = Object.values(distributions) as Array<{
        Properties: {
          DistributionConfig: {
            Origins: Array<{
              CustomOriginConfig?: Record<string, unknown>;
              OriginShield?: { Enabled: boolean; OriginShieldRegion: string };
            }>;
          };
        };
      }>;
      return distribution.Properties.DistributionConfig.Origins;
    }

    it("defaults to Origin Shield on, in the compute region, 60s keep-alive -- on the gateway origin only", () => {
      const { cdn } = buildStacks();
      const originList = origins(cdn);

      const gatewayOrigins = originList.filter(
        (o) => o.CustomOriginConfig !== undefined,
      );
      expect(gatewayOrigins).toHaveLength(1);
      expect(gatewayOrigins[0].OriginShield).toEqual({
        Enabled: true,
        OriginShieldRegion: COMPUTE_REGION,
      });
      expect(gatewayOrigins[0].CustomOriginConfig).toMatchObject({
        OriginKeepaliveTimeout: 60,
      });

      // The S3 (site) origin never gets Origin Shield or a CustomOriginConfig.
      const siteOrigins = originList.filter(
        (o) => o.CustomOriginConfig === undefined,
      );
      expect(siteOrigins.length).toBeGreaterThan(0);
      for (const siteOrigin of siteOrigins) {
        expect(siteOrigin.OriginShield).toBeUndefined();
      }
    });

    it("-c gatewayOriginShield=off synthesizes without Origin Shield but keeps the 60s keep-alive", () => {
      const { cdn } = buildStacks({ gatewayOriginShield: "off" });
      const originList = origins(cdn);

      const gatewayOrigins = originList.filter(
        (o) => o.CustomOriginConfig !== undefined,
      );
      expect(gatewayOrigins).toHaveLength(1);
      expect(gatewayOrigins[0].OriginShield).toBeUndefined();
      expect(gatewayOrigins[0].CustomOriginConfig).toMatchObject({
        OriginKeepaliveTimeout: 60,
      });
    });

    it("rejects a gatewayOriginShield value that is neither on nor off", () => {
      const app = new App({
        context: {
          account: "111111111111",
          domainName: "tiles.portolan-sdi.org",
          alertEmail: "alerts@example.com",
          gatewayOriginShield: "maybe",
        },
      });
      expect(() => loadConfig(app)).toThrow(/gatewayOriginShield/);
    });
  });

  it("logs to the log bucket", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          Logging: Match.objectLike({ Prefix: "cloudfront-access-logs/" }),
        }),
      }),
    );
  });

  it("uses the certificate and WAF web ACL from EdgeStack", () => {
    template.hasResourceProperties(
      "AWS::CloudFront::Distribution",
      Match.objectLike({
        DistributionConfig: Match.objectLike({
          ViewerCertificate: Match.objectLike({
            AcmCertificateArn: Match.anyValue(),
          }),
          WebACLId: Match.anyValue(),
        }),
      }),
    );
  });

  it("attaches the viewer-request CloudFront Function (runtime 2.0) to every behavior", () => {
    const distributions = template.findResources(
      "AWS::CloudFront::Distribution",
    );
    const [distribution] = Object.values(distributions) as Array<{
      Properties: {
        DistributionConfig: {
          DefaultCacheBehavior: {
            FunctionAssociations: Array<{ EventType: string }>;
          };
          CacheBehaviors: Array<{
            FunctionAssociations: Array<{ EventType: string }>;
          }>;
        };
      };
    }>;
    const behaviors = [
      distribution.Properties.DistributionConfig.DefaultCacheBehavior,
      ...distribution.Properties.DistributionConfig.CacheBehaviors,
    ];
    for (const behavior of behaviors) {
      expect(behavior.FunctionAssociations).toHaveLength(1);
      expect(behavior.FunctionAssociations[0].EventType).toBe("viewer-request");
    }

    template.hasResourceProperties("AWS::CloudFront::Function", {
      FunctionConfig: Match.objectLike({ Runtime: "cloudfront-js-2.0" }),
    });
  });

  it("the CloudFront Function code equals edge/viewer-request.js verbatim", () => {
    const expectedSource = fs.readFileSync(
      path.join(__dirname, "..", "..", "edge", "viewer-request.js"),
      "utf8",
    );
    template.hasResourceProperties("AWS::CloudFront::Function", {
      FunctionCode: expectedSource,
    });
  });

  it("creates the A and AAAA alias records here (not in DnsStack)", () => {
    template.resourceCountIs("AWS::Route53::RecordSet", 2);
    template.hasResourceProperties("AWS::Route53::RecordSet", { Type: "A" });
    template.hasResourceProperties("AWS::Route53::RecordSet", { Type: "AAAA" });
  });

  it("owns the single site-bucket policy: OAC allow, secure-transport deny, and a manifest deny for CloudFront", () => {
    const policies = Object.values(
      template.findResources("AWS::S3::BucketPolicy"),
    ) as Array<{
      Properties: {
        PolicyDocument: { Statement: Array<Record<string, unknown>> };
      };
    }>;
    expect(policies).toHaveLength(1);
    const statements = policies[0].Properties.PolicyDocument.Statement;
    expect(statements).toHaveLength(3);

    expect(statements).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          Effect: "Allow",
          Action: "s3:GetObject",
          Principal: { Service: "cloudfront.amazonaws.com" },
          Condition: expect.objectContaining({
            StringEquals: expect.objectContaining({
              "AWS:SourceArn": expect.anything(),
            }),
          }),
        }),
        expect.objectContaining({
          Effect: "Deny",
          Action: "s3:*",
          Principal: { AWS: "*" },
          Condition: { Bool: { "aws:SecureTransport": "false" } },
        }),
        expect.objectContaining({
          Effect: "Deny",
          Action: "s3:GetObject",
          Principal: { Service: "cloudfront.amazonaws.com" },
        }),
      ]),
    );

    // The manifest deny must be scoped to manifest/* specifically, not the
    // whole-bucket resource the other two statements use.
    const manifestDeny = statements.find(
      (s) =>
        s.Effect === "Deny" &&
        s.Action === "s3:GetObject" &&
        (s.Principal as { Service?: string })?.Service ===
          "cloudfront.amazonaws.com",
    ) as { Resource: unknown };
    expect(JSON.stringify(manifestDeny.Resource)).toContain("manifest/*");
  });

  it("is the only stack with a bucket policy for the site bucket (DataStack has none - see data-stack.test.ts)", () => {
    // Belt-and-suspenders for the critical finding: S3 allows exactly one
    // bucket policy per bucket, so a second one in another stack would
    // silently replace this one (or vice versa) on whichever deploys last.
    template.resourceCountIs("AWS::S3::BucketPolicy", 1);
  });
});
