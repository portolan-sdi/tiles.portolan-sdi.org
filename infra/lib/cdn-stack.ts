import * as path from "node:path";
import { Duration, Stack, type StackProps } from "aws-cdk-lib";
import type * as acm from "aws-cdk-lib/aws-certificatemanager";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as iam from "aws-cdk-lib/aws-iam";
import type * as lambda from "aws-cdk-lib/aws-lambda";
import * as route53 from "aws-cdk-lib/aws-route53";
import * as targets from "aws-cdk-lib/aws-route53-targets";
import * as s3 from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import { COMPUTE_REGION, type AppConfig } from "./config";

export interface CdnStackProps extends StackProps {
  readonly config: AppConfig;
  /** From DnsStack (same region): read-only, and for the alias records (see module comment). */
  readonly hostedZone: route53.IHostedZone;
  /** From EdgeStack (us-east-1, cross-region). */
  readonly certificate: acm.ICertificate;
  /** From EdgeStack (us-east-1, cross-region); ARN string, not the CfnWebACL object. */
  readonly webAclArn: string;
  /** From DataStack (same region). Only read: .bucketArn/.bucketName/.bucketRegionalDomainName. */
  readonly siteBucket: s3.IBucket;
  /** From DataStack (same region). Only read, passed straight through to Distribution.logBucket. */
  readonly logBucket: s3.IBucket;
  /** From ComputeStack (same region): the real FunctionUrl object. See module comment on why this is safe. */
  readonly gatewayFunctionUrl: lambda.IFunctionUrl;
}

/**
 * The one CloudFront distribution: site bucket + pmtiles-gateway origins,
 * behaviors in contracts.md §2 order, the viewer-request CloudFront Function,
 * and the A/AAAA alias records (moved here from DnsStack; see dns-stack.ts).
 *
 * Origin Access Control and cross-stack cycles
 * ---------------------------------------------
 * aws-cdk-lib's two OAC helpers behave differently when the origin resource
 * lives in a different stack than the Distribution:
 *
 * - `FunctionUrlOrigin.withOriginAccessControl()` grants both
 *   `lambda:InvokeFunctionUrl` and `lambda:InvokeFunction` by creating the two
 *   `AWS::Lambda::Permission` resources in the *scope passed to bind()*, which
 *   is the Distribution's own stack (CdnStack) - confirmed by reading
 *   aws-cloudfront-origins/lib/function-url-origin.js in the installed
 *   aws-cdk-lib@2.278.0. So passing ComputeStack's real FunctionUrl straight
 *   into this stack is safe: no cycle, and (contrary to older CDK versions)
 *   both permissions are already emitted - we only assert this in tests.
 *
 * - `S3BucketOrigin.withOriginAccessControl()` instead grants access by
 *   calling `bucket.addToResourcePolicy()`, which attaches the new
 *   `AWS::S3::BucketPolicy` to the *bucket's own* stack (DataStack). Doing
 *   that here would make DataStack depend on CdnStack's distribution ARN,
 *   while CdnStack already depends on DataStack for the bucket itself -
 *   a real stack cycle that `cdk synth` refuses to resolve.
 *
 *   The fix: import the site bucket into *this* stack via
 *   `Bucket.fromBucketAttributes(this, ...)` before handing it to
 *   `S3BucketOrigin.withOriginAccessControl()`. CDK deliberately treats an
 *   imported bucket's resource policy as unmanaged (it warns "Cannot update
 *   bucket policy of an imported bucket" instead of writing to DataStack), so
 *   we add the equivalent policy statement ourselves, as a plain
 *   `CfnBucketPolicy` scoped to this stack. That is the "merge the minimum
 *   number of resources into CdnStack" escape hatch the task brief allows.
 */
export class CdnStack extends Stack {
  public readonly distribution: cloudfront.Distribution;

  constructor(scope: Construct, id: string, props: CdnStackProps) {
    super(scope, id, { ...props, crossRegionReferences: true });
    const {
      config,
      hostedZone,
      certificate,
      webAclArn,
      siteBucket,
      logBucket,
      gatewayFunctionUrl,
    } = props;

    const importedSiteBucket = s3.Bucket.fromBucketAttributes(
      this,
      "ImportedSiteBucket",
      {
        bucketArn: siteBucket.bucketArn,
        bucketName: siteBucket.bucketName,
      },
    );

    const siteOrigin =
      origins.S3BucketOrigin.withOriginAccessControl(importedSiteBucket);
    const gatewayOrigin = origins.FunctionUrlOrigin.withOriginAccessControl(
      gatewayFunctionUrl,
      {
        readTimeout: Duration.seconds(10),
        // issue #4 finding: ~480ms of every cold-tile request from a
        // distant edge is CloudFront opening a fresh TCP+TLS connection to
        // this origin (keep-alive defaults to 5s, well under the gap
        // between requests through a normal edge). 60s is CloudFront's
        // origin keep-alive maximum without a quota increase.
        keepaliveTimeout: Duration.seconds(60),
        // Switchable via `-c gatewayOriginShield=off` (config.ts) without a
        // code change; see infra/README.md for the measurement and cost.
        ...(config.gatewayOriginShield === "on"
          ? { originShieldRegion: COMPUTE_REGION }
          : {}),
      },
    );

    const viewerRequestFunction = new cloudfront.Function(
      this,
      "ViewerRequestFunction",
      {
        comment:
          "Route table, request validation and rewrites from docs/contracts.md §2 and §5.",
        runtime: cloudfront.FunctionRuntime.JS_2_0,
        code: cloudfront.FunctionCode.fromFile({
          filePath: path.join(
            __dirname,
            "..",
            "..",
            "edge",
            "viewer-request.js",
          ),
        }),
      },
    );

    const commonBehaviorOptions = {
      allowedMethods: cloudfront.AllowedMethods.ALLOW_GET_HEAD_OPTIONS,
      cachedMethods: cloudfront.CachedMethods.CACHE_GET_HEAD_OPTIONS,
      viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      cachePolicy: cloudfront.CachePolicy.CACHING_OPTIMIZED,
      compress: true,
      functionAssociations: [
        {
          function: viewerRequestFunction,
          eventType: cloudfront.FunctionEventType.VIEWER_REQUEST,
        },
      ],
    };

    const siteBehaviorOptions: cloudfront.AddBehaviorOptions = {
      ...commonBehaviorOptions,
      responseHeadersPolicy:
        cloudfront.ResponseHeadersPolicy.CORS_ALLOW_ALL_ORIGINS,
    };

    this.distribution = new cloudfront.Distribution(this, "Distribution", {
      comment: `${config.domainName} - public CDN + tile service`,
      domainNames: [config.domainName],
      certificate,
      webAclId: webAclArn,
      defaultBehavior: {
        origin: siteOrigin,
        ...siteBehaviorOptions,
      },
      // Order matters: evaluated top to bottom, first match wins (contracts.md §2).
      additionalBehaviors: {
        "*.json": {
          origin: siteOrigin,
          ...siteBehaviorOptions,
        },
        "/vector/*": {
          origin: gatewayOrigin,
          ...commonBehaviorOptions,
        },
        "/basemaps/tiles/*": {
          origin: gatewayOrigin,
          ...commonBehaviorOptions,
        },
      },
      errorResponses: [
        // review I5 ruling: this 5s error-caching TTL applies even to the
        // gateway's own 502/503 (whose Cache-Control is `no-store`) --
        // CloudFront's error cache is a distinct layer from the origin's
        // Cache-Control, and this is the only damping on an error storm.
        // contracts.md §4 states this explicitly; kept at 5s (CloudFront's
        // own default for an unconfigured 5xx is 10s, so this already
        // shortens it) rather than narrowed to 500/504 only.
        ...[500, 502, 503, 504].map((httpStatus) => ({
          httpStatus,
          ttl: Duration.seconds(5),
        })),
        {
          // The gateway's execution role only has s3:GetObject on the
          // manifest key (and the site bucket policy above now explicitly
          // denies CloudFront itself on manifest/*), so a request that
          // passed the edge allowlist but has no object at that key gets a
          // bare S3 403, not a 404. Remap it to a real, cacheable 404
          // instead of leaking S3's XML error body. The sync job publishes
          // this page (see README, "Site bucket contents the sync job must
          // provide").
          httpStatus: 403,
          responseHttpStatus: 404,
          responsePagePath: "/errors/404.json",
          ttl: Duration.seconds(300),
        },
      ],
      httpVersion: cloudfront.HttpVersion.HTTP2_AND_3,
      enableIpv6: true,
      priceClass: cloudfront.PriceClass.PRICE_CLASS_ALL,
      enableLogging: true,
      logBucket,
      logFilePrefix: "cloudfront-access-logs/",
    });

    // The one AWS::S3::BucketPolicy for the site bucket. S3 allows exactly
    // one per bucket, so DataStack deliberately does not create one of its
    // own (enforceSSL: false there) - this includes the equivalent
    // secure-transport deny that `enforceSSL: true` would otherwise have
    // added. Not auto-added by the OAC origin helper because the bucket we
    // handed it is an imported reference - see the module-level comment.
    new s3.CfnBucketPolicy(this, "SiteBucketOacPolicy", {
      bucket: importedSiteBucket.bucketName,
      policyDocument: new iam.PolicyDocument({
        statements: [
          new iam.PolicyStatement({
            sid: "AllowCloudFrontServicePrincipalReadOnly",
            effect: iam.Effect.ALLOW,
            principals: [new iam.ServicePrincipal("cloudfront.amazonaws.com")],
            actions: ["s3:GetObject"],
            resources: [importedSiteBucket.arnForObjects("*")],
            conditions: {
              StringEquals: {
                "AWS:SourceArn": this.distribution.distributionArn,
              },
            },
          }),
          new iam.PolicyStatement({
            sid: "DenyInsecureTransport",
            effect: iam.Effect.DENY,
            principals: [new iam.AnyPrincipal()],
            actions: ["s3:*"],
            resources: [
              importedSiteBucket.bucketArn,
              importedSiteBucket.arnForObjects("*"),
            ],
            conditions: {
              Bool: { "aws:SecureTransport": "false" },
            },
          }),
          new iam.PolicyStatement({
            // The manifest objects are the gateway's private config, read
            // through its own execution role (ComputeStack), never through
            // the CDN. This explicit deny keeps them private even if the
            // edge allowlist (edge/viewer-request.js) ever regressed to
            // route /manifest/* somewhere that reaches this origin.
            sid: "DenyCloudFrontManifestAccess",
            effect: iam.Effect.DENY,
            principals: [new iam.ServicePrincipal("cloudfront.amazonaws.com")],
            actions: ["s3:GetObject"],
            resources: [importedSiteBucket.arnForObjects("manifest/*")],
          }),
        ],
      }).toJSON(),
    });

    new route53.ARecord(this, "AliasA", {
      zone: hostedZone,
      recordName: config.domainName,
      target: route53.RecordTarget.fromAlias(
        new targets.CloudFrontTarget(this.distribution),
      ),
    });
    new route53.AaaaRecord(this, "AliasAAAA", {
      zone: hostedZone,
      recordName: config.domainName,
      target: route53.RecordTarget.fromAlias(
        new targets.CloudFrontTarget(this.distribution),
      ),
    });
  }
}
