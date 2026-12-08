import { Stack, type StackProps } from "aws-cdk-lib";
import * as acm from "aws-cdk-lib/aws-certificatemanager";
import type * as route53 from "aws-cdk-lib/aws-route53";
import * as wafv2 from "aws-cdk-lib/aws-wafv2";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";

export interface EdgeStackProps extends StackProps {
  readonly config: AppConfig;
  /** From DnsStack (us-west-2); used only for DNS validation of the certificate. */
  readonly hostedZone: route53.IHostedZone;
}

/**
 * us-east-1 stack: everything CloudFront requires to live in that region.
 * Depends on DnsStack (for DNS cert validation) across regions, so this and
 * DnsStack both need `crossRegionReferences: true`. Consumed in turn by
 * CdnStack (also cross-region).
 */
export class EdgeStack extends Stack {
  public readonly certificate: acm.ICertificate;
  public readonly webAcl: wafv2.CfnWebACL;

  constructor(scope: Construct, id: string, props: EdgeStackProps) {
    super(scope, id, { ...props, crossRegionReferences: true });
    const { config, hostedZone } = props;

    this.certificate = new acm.Certificate(this, "Certificate", {
      domainName: config.domainName,
      subjectAlternativeNames: [`*.${config.domainName}`],
      validation: acm.CertificateValidation.fromDns(hostedZone),
    });

    // review C1b: two modes, selected by -c rateLimitAction (config.ts
    // validates it to exactly "count" or "block"). "count" only observes
    // (today's rule, unchanged: no request is ever blocked). "block"
    // returns a 429 with a custom JSON body instead of CloudFront's
    // default block page -- a custom response is required here because
    // cdn-stack.ts remaps every origin 403 to /errors/404.json, and
    // without one a WAF block would be silently rewritten into a cached
    // 404. The default is "block", at 3,000 requests per 5 minutes per
    // IP -- decided by the user on 2026-11-27, in place of the approved
    // plan's observe-first "count" default (plan.md component 8).
    const rateLimitAction: wafv2.CfnWebACL.RuleActionProperty =
      config.rateLimitAction === "block"
        ? {
            block: {
              customResponse: {
                responseCode: 429,
                customResponseBodyKey: "rateLimited",
              },
            },
          }
        : { count: {} };

    this.webAcl = new wafv2.CfnWebACL(this, "WebAcl", {
      name: "tiles-portolan-sdi-org",
      scope: "CLOUDFRONT",
      defaultAction: { allow: {} },
      customResponseBodies: {
        rateLimited: {
          contentType: "APPLICATION_JSON",
          content: '{"error":"rate limited"}',
        },
      },
      visibilityConfig: {
        sampledRequestsEnabled: true,
        cloudWatchMetricsEnabled: true,
        metricName: "tilesPortolanSdiOrg",
      },
      rules: [
        {
          name: "RateLimitPerIp",
          priority: 0,
          action: rateLimitAction,
          statement: {
            rateBasedStatement: {
              limit: 3000,
              evaluationWindowSec: 300,
              aggregateKeyType: "IP",
            },
          },
          visibilityConfig: {
            sampledRequestsEnabled: true,
            cloudWatchMetricsEnabled: true,
            metricName: "RateLimitPerIp",
          },
        },
        {
          name: "AmazonIpReputationList",
          priority: 1,
          overrideAction: { none: {} },
          statement: {
            managedRuleGroupStatement: {
              vendorName: "AWS",
              name: "AWSManagedRulesAmazonIpReputationList",
            },
          },
          visibilityConfig: {
            sampledRequestsEnabled: true,
            cloudWatchMetricsEnabled: true,
            metricName: "AmazonIpReputationList",
          },
        },
        // Task 10: tighter than RateLimitPerIp above (600 vs 3,000 per 5
        // minutes per IP) because a rendered tile is far more expensive to
        // produce than a cached gateway tile -- scoped to `/rendered/*`
        // only via the byte-match scope-down statement, so it never
        // throttles any other route. Same rateLimitAction switch as
        // RateLimitPerIp (count vs block with the same 429 custom
        // response) -- deliberately not a separate knob.
        {
          name: "RenderedRateLimitPerIp",
          priority: 2,
          action: rateLimitAction,
          statement: {
            rateBasedStatement: {
              limit: 600,
              evaluationWindowSec: 300,
              aggregateKeyType: "IP",
              scopeDownStatement: {
                byteMatchStatement: {
                  fieldToMatch: { uriPath: {} },
                  positionalConstraint: "STARTS_WITH",
                  searchString: "/rendered/",
                  textTransformations: [{ priority: 0, type: "NONE" }],
                },
              },
            },
          },
          visibilityConfig: {
            sampledRequestsEnabled: true,
            cloudWatchMetricsEnabled: true,
            metricName: "RenderedRateLimitPerIp",
          },
        },
        // Task 12: HALF of RenderedRateLimitPerIp's 600 (300 vs 600 per 5
        // minutes per IP) -- a COG or Zarr tile costs more to produce than
        // a rendered vector tile (contracts.md §17's "Latency honesty"
        // note), so the per-IP ceiling is tighter. docs/plan.md's WAF
        // spike ("a 20-layer QGIS project stays under the per-IP limit")
        // is satisfied with room to spare at 300/5min/IP. Scoped to
        // `/raster/*` only via the byte-match scope-down statement, so it
        // never throttles any other route. Same rateLimitAction switch as
        // the other two rules above (count vs block with the same 429
        // custom response) -- deliberately not a separate knob.
        {
          name: "RasterRateLimitPerIp",
          priority: 3,
          action: rateLimitAction,
          statement: {
            rateBasedStatement: {
              limit: 300,
              evaluationWindowSec: 300,
              aggregateKeyType: "IP",
              scopeDownStatement: {
                byteMatchStatement: {
                  fieldToMatch: { uriPath: {} },
                  positionalConstraint: "STARTS_WITH",
                  searchString: "/raster/",
                  textTransformations: [{ priority: 0, type: "NONE" }],
                },
              },
            },
          },
          visibilityConfig: {
            sampledRequestsEnabled: true,
            cloudWatchMetricsEnabled: true,
            metricName: "RasterRateLimitPerIp",
          },
        },
      ],
    });
  }
}
