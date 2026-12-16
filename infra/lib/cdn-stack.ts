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
import {
  rasterViewerRequestCode,
  viewerRequestCode,
  viewerResponseCode,
} from "./edge-code";
import { supportsOriginShield } from "./origin-shield-regions";
import { SignedFunctionUrlOrigin } from "./signed-function-url-origin";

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
  /**
   * From each `RegionalGatewayStack` (Task 4), one entry per non-home
   * `gatewayRegions` entry, carried in via CDK's cross-region reference
   * machinery (both this stack and every `RegionalGatewayStack` set
   * `crossRegionReferences: true`). Empty when `gatewayRegions` has only
   * the home region.
   */
  readonly regionalGatewayFunctionUrls: ReadonlyArray<{
    readonly region: string;
    readonly functionUrl: lambda.IFunctionUrl;
  }>;
  /**
   * From RasterizerStack (Task 9, same region): the real FunctionUrl
   * object, only when `rasterizerImageTag` was set. Undefined otherwise --
   * see the module comment and the `/rendered/*` behaviour below for why
   * that, and `config.renderedRouting`, both gate whether this stack
   * builds anything from it.
   */
  readonly rasterizerFunctionUrl?: lambda.IFunctionUrl;
  /**
   * From RasterDataStack (Task 11, same region): the real FunctionUrl
   * object, only when `rasterDataImageTag` was set. Undefined otherwise --
   * same dark-by-default shape as `rasterizerFunctionUrl` above, for
   * `/raster/*` instead of `/rendered/*` (see the module comment and the
   * `/raster/*` behaviour below, and `config.rasterRouting`, both of which
   * gate whether this stack builds anything from it). Unlike
   * `renderedRouting`, `config.ts` does NOT reject `rasterRouting=on` with
   * no `rasterDataImageTag` set (controller note, Task 12) -- so the
   * `/raster/*` behaviour below checks both explicitly rather than
   * trusting an invariant `config.ts` does not actually enforce.
   */
  readonly rasterDataFunctionUrl?: lambda.IFunctionUrl;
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
 *
 * - Each regional gateway's origin (Task 4/7, D1) is a `SignedFunctionUrlOrigin`
 *   (`lib/signed-function-url-origin.ts`), not `FunctionUrlOrigin`: that
 *   helper's own OAC method would create the Lambda invoke permissions in
 *   *this* stack, which cannot name a function in another region.
 *   `SignedFunctionUrlOrigin` only attaches the custom-origin shape and a
 *   caller-supplied, shared `FunctionUrlOriginAccessControl` (one OAC signs
 *   for every regional origin, spike answer A1); each `RegionalGatewayStack`
 *   grants the invoke permissions itself, in the function's own region (see
 *   that file's module comment and infra/README.md, "Why each regional
 *   gateway's invoke permission is scoped to distribution/*").
 */
export class CdnStack extends Stack {
  public readonly distribution: cloudfront.Distribution;
  /**
   * The CloudFront KeyValueStore the viewer-request function's
   * `cf.kvs()` call reads (tileset/build key -> AWS region, docs/contracts.md
   * §11). Ships EMPTY -- no `importSource` -- which is what keeps this
   * feature dark until Task 10/12 write to it; consumed by Task 10's IAM
   * (grants to the sync job) and Task 12 (the actual writes). Its ARN and
   * Id are this property's `.keyValueStoreArn` / `.keyValueStoreId`.
   */
  public readonly routingKeyValueStore: cloudfront.KeyValueStore;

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
      regionalGatewayFunctionUrls,
      rasterizerFunctionUrl,
      rasterDataFunctionUrl,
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

    // The `/rendered/*` behaviour (Task 10) only exists when BOTH switches
    // are "on": `renderedRouting` (read here) and `rasterizerImageTag`
    // (read by RasterizerStack, which is what makes `rasterizerFunctionUrl`
    // defined at all -- config.ts already rejects renderedRouting=on with
    // no image tag, so "on" here always implies the prop is defined, but we
    // still check both explicitly rather than trust that invariant blindly).
    // Same-region function (Task 9's RasterizerStack deploys into
    // COMPUTE_REGION, same as this stack), so `FunctionUrlOrigin.
    // withOriginAccessControl()`'s in-stack permissions are correct -- see
    // the module comment at the top of this file. `readTimeout` 30s is
    // deliberately ABOVE the rasterizer Lambda's own 25s timeout
    // (rasterizer-stack.ts), not equal to it: CloudFront's own clock on
    // this origin starts before the Lambda's does, and BUFFERED invoke
    // mode delivers nothing to CloudFront until the full response is
    // ready, so a 25s origin read timeout could time out CloudFront on a
    // render that was about to succeed at ~24.7s -- turning a slow-but-
    // good render into a 504, and (with cdn-stack.ts's short error-caching
    // TTL) a re-hammer loop from any client retrying at that ceiling
    // (review round 1, controller ruling overriding the original plan
    // brief's 25s). No Origin Shield (no measurement exists for this
    // origin, unlike the gateway's).
    const rasterizerOrigin =
      config.renderedRouting === "on" && rasterizerFunctionUrl !== undefined
        ? origins.FunctionUrlOrigin.withOriginAccessControl(
            rasterizerFunctionUrl,
            {
              originId: "rasterizer",
              readTimeout: Duration.seconds(30),
              keepaliveTimeout: Duration.seconds(60),
            },
          )
        : undefined;

    // The `/raster/*` behaviour (Task 12) only exists when BOTH switches
    // are "on": `rasterRouting` (read here) and `rasterDataImageTag` (read
    // by RasterDataStack, which is what makes `rasterDataFunctionUrl`
    // defined at all). Unlike `renderedRouting`/`rasterizerImageTag`,
    // `config.ts` does NOT reject `rasterRouting=on` with no
    // `rasterDataImageTag` set (controller note) -- so this explicit
    // double check is load-bearing here, not just defensive. Same-region
    // function (Task 11's RasterDataStack deploys into COMPUTE_REGION,
    // same as this stack), so `FunctionUrlOrigin.withOriginAccessControl()`'s
    // in-stack permissions are correct -- see the module comment at the
    // top of this file.
    //
    // Timeout ladder (Task 11 review I3, made explicit per controller
    // ruling): app `TILE_TIMEOUT_S` 25s < Lambda timeout 29s < this
    // CloudFront origin read timeout 30s. Each layer leaves margin against
    // the one below it, so a slow-but-legitimate render is answered by its
    // own layer's honest error (raster-data's 502, contracts.md §17)
    // rather than raced out by a higher layer's impatience -- the same
    // reasoning as the rasterizer origin's 30s > 25s comment above, one
    // step removed because raster-data's own Lambda timeout (29s) already
    // sits between the app ceiling and this origin's read timeout.
    const rasterDataOrigin =
      config.rasterRouting === "on" && rasterDataFunctionUrl !== undefined
        ? origins.FunctionUrlOrigin.withOriginAccessControl(
            rasterDataFunctionUrl,
            {
              originId: "raster-data",
              readTimeout: Duration.seconds(30),
              keepaliveTimeout: Duration.seconds(60),
            },
          )
        : undefined;

    // A second, independent CloudFront Function, attached ONLY to
    // `/raster/*` (docs/contracts.md §5's "second viewer-request function"
    // subsection, phase 3): Task 1's measurement found no `/raster` branch
    // small enough to fit inside `edge/viewer-request.js`'s own headroom
    // gate. It does its own baseline validation (method, malformed URI,
    // segment grammar) and no KeyValueStore lookup -- never shares code or
    // state with `viewerRequestFunction` above. No viewer-response
    // association either: raster-data sets its own CORS headers on every
    // response (contracts.md §17), same as the rasterizer behaviour.
    // Built only alongside the origin above (dark by default): nothing
    // else on the distribution would ever reference this function.
    const rasterViewerRequestFunction = rasterDataOrigin
      ? new cloudfront.Function(this, "RasterViewerRequestFunction", {
          // CloudFront caps a function's Comment at 128 characters (the
          // first routing-on deploy, 2026-12-08, failed on a longer one);
          // the full explanation lives in docs/contracts.md §5's "second
          // viewer-request function" and Task 12.
          comment: "Baseline request validation for /raster/* only (contracts.md §5, Task 12).",
          runtime: cloudfront.FunctionRuntime.JS_2_0,
          code: cloudfront.FunctionCode.fromInline(rasterViewerRequestCode()),
        })
      : undefined;

    // Ships EMPTY -- no `importSource` -- which is what keeps the multi-
    // region routing feature dark until a later task writes to it (an
    // empty store means every lookup in edge/viewer-request.js's
    // applyRouting() rejects KeyNotFound, which falls through to the
    // default/home origin). A CloudFront KeyValueStore is a global
    // CloudFront resource, like the Distribution, Function and OAC above
    // it in this same stack -- confirmed by reading aws-cdk-lib@2.278.0's
    // KeyValueStore (extends the plain `Resource` base, with no
    // region-pinning of its own) and by this stack's own pre-existing
    // `cloudfront.Function` already deploying from COMPUTE_REGION
    // (us-west-2), not us-east-1 -- CloudFormation routes CloudFront API
    // calls to CloudFront's global endpoint regardless of the stack's
    // region. It is associated with the function below via the
    // `keyValueStore` prop, which CloudFormation projects into that
    // function's own `FunctionConfig.KeyValueStoreAssociations`.
    this.routingKeyValueStore = new cloudfront.KeyValueStore(
      this,
      "GatewayRouting",
      {
        keyValueStoreName: "portolan-tiles-gateway-routing",
        comment:
          "tileset key -> AWS region for the viewer-request function (docs/contracts.md §11)",
      },
    );

    const viewerRequestFunction = new cloudfront.Function(
      this,
      "ViewerRequestFunction",
      {
        comment:
          "Route table, request validation and rewrites from docs/contracts.md §2 and §5.",
        runtime: cloudfront.FunctionRuntime.JS_2_0,
        // Generated, not the raw committed file: fills in the ROUTING
        // marker with the full region list and gatewayRouting switch
        // (infra/lib/edge-code.ts), then strips comments/blank lines for
        // headroom under the 10 KB CloudFront Functions code limit (Review
        // Focus item 2). edge/test/viewer-request.test.js and
        // routing.test.js still guard the committed *source*; this
        // generated code's behavioural equivalence is guarded separately
        // in infra/test/edge-code-generated.test.ts.
        code: cloudfront.FunctionCode.fromInline(
          viewerRequestCode({
            regions: config.gatewayRegions,
            routing: config.gatewayRouting,
          }),
        ),
        keyValueStore: this.routingKeyValueStore,
      },
    );

    // Issue #13: the managed SimpleCORS policy below only makes CloudFront
    // add Access-Control-Allow-Origin when the *request* carried an Origin
    // header (and the bucket has no CORS rule, so there is no Vary: Origin
    // either) -- a response cached by the browser from a request without
    // Origin is then reused for a later cross-origin fetch() and fails.
    // This viewer-response function sets the CORS headers unconditionally
    // on every response, overwriting whatever the policy/origin set
    // (docs/contracts.md §4/§5). Attached only to the two site behaviours
    // below, never to the gateway behaviours, which already set these
    // headers themselves on every response (contracts.md §4) and where
    // CloudFront rejects Access-Control-Allow-Origin as a response-headers-
    // policy custom header.
    const viewerResponseFunction = new cloudfront.Function(
      this,
      "ViewerResponseFunction",
      {
        comment:
          "Unconditional CORS headers on static documents (docs/contracts.md §4/§5, issue #13).",
        runtime: cloudfront.FunctionRuntime.JS_2_0,
        code: cloudfront.FunctionCode.fromInline(viewerResponseCode()),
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
      functionAssociations: [
        ...commonBehaviorOptions.functionAssociations,
        {
          function: viewerResponseFunction,
          eventType: cloudfront.FunctionEventType.VIEWER_RESPONSE,
        },
      ],
    };

    // One shared OAC for every regional gateway origin (spike answer A1:
    // a single shared OAC signs correctly for multiple Function URL
    // origins, including a second-region one). Not
    // `FunctionUrlOrigin.withOriginAccessControl()` -- see
    // signed-function-url-origin.ts's module comment for why that helper
    // cannot be used for a cross-region origin.
    const regionalGatewayOac = new cloudfront.FunctionUrlOriginAccessControl(
      this,
      "RegionalGatewayOac",
      {},
    );

    // One origin per non-home gatewayRegions entry, id `gateway-<region>`
    // -- the exact id edge/viewer-request.js's applyRouting() passes to
    // `cf.selectRequestOriginById('gateway-' + region)`. Origin Shield only
    // when gatewayOriginShield is "on" AND the region is in the measured
    // support table (origin-shield-regions.ts) -- a region outside that
    // table (e.g. af-south-1) gets no Origin Shield at all, never a synth
    // error (controller ruling 1 on this task).
    const regionalOrigins = regionalGatewayFunctionUrls.map(
      ({ region, functionUrl }) =>
        new SignedFunctionUrlOrigin(functionUrl, {
          originId: `gateway-${region}`,
          originAccessControlId: regionalGatewayOac.originAccessControlId,
          readTimeout: Duration.seconds(10),
          keepaliveTimeout: Duration.seconds(60),
          ...(config.gatewayOriginShield === "on" &&
          supportsOriginShield(region)
            ? { originShieldRegion: region }
            : {}),
        }),
    );

    // These behaviours are unreachable: the edge allowlist
    // (edge/viewer-request.js's route()) has no `/__origin/` route, so the
    // viewer-request function answers 404 before CloudFront ever uses
    // them. They exist only because cf.selectRequestOriginById() requires
    // the origin to already be declared on the distribution, and CDK
    // declares only the origins a behaviour actually references -- so each
    // regional origin needs a behaviour of its own to get declared at all.
    // Appended after the four existing keys (contracts.md §2's order for
    // real routes): CDK binds origins in behaviour-insertion order, so
    // appending here leaves today's Origin1/Origin2 ids untouched.
    const originDeclarationBehaviors = Object.fromEntries(
      regionalGatewayFunctionUrls.map(({ region }, index) => [
        `/__origin/${region}/*`,
        {
          origin: regionalOrigins[index],
          ...commonBehaviorOptions,
        },
      ]),
    );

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
        // contracts.md §2 "/thumbnails*": static PNGs the sync job's
        // thumbnails stage mirrored into the site bucket. Deliberately NO
        // viewer-request function: the shared function sits at its 10 KiB
        // size floor (edge-code-generated.test.ts's headroom gate -- the
        // same wall that forced /raster onto a second function), and these
        // keys need no rewriting or region routing. An unpublished path is
        // S3's 403, mapped to /errors/404.json by errorResponses below;
        // path traversal is normalized away by CloudFront before the
        // origin request, and manifest/* is denied to CloudFront by the
        // bucket policy regardless. The viewer-response function still
        // attaches, so responses carry the same CORS headers as every
        // other site document.
        // The pattern is "/thumbnails*" (no slash before the star) so the
        // BARE /thumbnails path lands here too and gets the same
        // S3-mapped 404 JSON as any other unpublished key, instead of
        // falling to the default behaviour's edge-function 404. The
        // discovery document lives at /thumbnails/index (contracts.md §2)
        // -- it cannot live at the bare key: S3 keys are flat, but the
        // sync job writes a local tree first, where a FILE named
        // "thumbnails" breaks every thumbnails/* write under it.
        "/thumbnails*": {
          origin: siteOrigin,
          ...siteBehaviorOptions,
          functionAssociations: [
            {
              function: viewerResponseFunction,
              eventType: cloudfront.FunctionEventType.VIEWER_RESPONSE,
            },
          ],
        },
        "/vector/*": {
          origin: gatewayOrigin,
          ...commonBehaviorOptions,
        },
        "/basemaps/tiles/*": {
          origin: gatewayOrigin,
          ...commonBehaviorOptions,
        },
        // Task 10: present only when rasterizerOrigin exists (both
        // switches "on" -- see where rasterizerOrigin is built above).
        // No origin-request policy: the rasterizer validates and forwards
        // the URI unchanged (contracts.md §4/§14) and never needs a query
        // string. No viewer-response function: like the gateway
        // behaviours, the rasterizer sets its own CORS headers on every
        // response (contracts.md §14).
        ...(rasterizerOrigin
          ? {
              "/rendered/*": {
                origin: rasterizerOrigin,
                ...commonBehaviorOptions,
              },
            }
          : {}),
        // Task 12: present only when rasterDataOrigin exists (both
        // switches "on" -- see where rasterDataOrigin is built above).
        // Declared after `/rendered/*` and before the `/__origin/*`
        // declarations (docs/contracts.md §2's fixed behaviour order).
        // No origin-request policy: raster-data validates and forwards
        // the URI unchanged and never needs a query string (contracts.md
        // §17), same as the rasterizer behaviour above. Query strings are
        // never part of the cache key on ANY behaviour here (managed
        // CachingOptimized everywhere) -- the edge clears them regardless.
        // `functionAssociations` is overridden (not inherited from
        // `commonBehaviorOptions`) to point at the second, independent
        // `rasterViewerRequestFunction` instead of the shared
        // `viewerRequestFunction` -- never the viewer-response function
        // (contracts.md §5's "second viewer-request function" subsection).
        ...(rasterDataOrigin && rasterViewerRequestFunction
          ? {
              "/raster/*": {
                origin: rasterDataOrigin,
                ...commonBehaviorOptions,
                functionAssociations: [
                  {
                    function: rasterViewerRequestFunction,
                    eventType: cloudfront.FunctionEventType.VIEWER_REQUEST,
                  },
                ],
              },
            }
          : {}),
        ...originDeclarationBehaviors,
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
