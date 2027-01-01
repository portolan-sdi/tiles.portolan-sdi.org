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
    // 404. The default is "block" -- decided by the user on 2026-11-27,
    // in place of the approved plan's observe-first "count" default
    // (plan.md component 8). Originally 3,000 requests per 5 minutes per
    // IP; all three ceilings were raised 4x on 2027-01-01 (user decision:
    // ordinary load testing kept tripping them) to 12,000 here, 48,000
    // for /raster/* and 2,400 for /rendered/*.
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
              limit: 12000,
              evaluationWindowSec: 300,
              aggregateKeyType: "IP",
              // `/raster/*` is carved out: without this, the unscoped 12,000
              // here would throttle an interactive raster session long
              // before RasterRateLimitPerIp's own ceiling below could, and
              // raising THIS limit for every route would weaken the guard
              // on documents and gateway tiles. Raster tiles answer only to
              // their own rule.
              scopeDownStatement: {
                notStatement: {
                  statement: {
                    byteMatchStatement: {
                      fieldToMatch: { uriPath: {} },
                      positionalConstraint: "STARTS_WITH",
                      searchString: "/raster/",
                      textTransformations: [{ priority: 0, type: "NONE" }],
                    },
                  },
                },
              },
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
        // Task 10: tighter than RateLimitPerIp above (2,400 vs 12,000 per 5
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
              limit: 2400,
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
        // 48,000 per 5 minutes per IP (160 req/s sustained). The original
        // 300 was sized for
        // docs/plan.md's WAF spike -- "a 20-layer QGIS project stays under
        // the per-IP limit" -- a slow pull pattern, and it 429'd real
        // browser sessions on day one of raster serving (2026-12-14): an
        // interactive web map shows ~24-100 tiles per viewport (retina
        // doubles the fetch), a pan-and-zoom session crosses 300 within a
        // minute or two, and WAF evaluates BEFORE the CloudFront cache, so
        // cache hits spend the budget too. The ceiling is sized for an
        // aggressive human session with several year-layers open, not for
        // scrapers: a full-pyramid bulk pull still trips it. Origin cost
        // never depended on this rule -- the CDN caches every tile
        // (path-only keys, contracts.md §18) and the raster Lambda's
        // concurrency caps spend. /raster/* is carved OUT of the general
        // RateLimitPerIp above for exactly this reason: tile browsing
        // answers to this rule alone. Scoped to `/raster/*` via the
        // byte-match scope-down statement, so it never throttles any other
        // route. Same rateLimitAction switch as the other two rules above
        // (count vs block with the same 429 custom response) --
        // deliberately not a separate knob.
        {
          name: "RasterRateLimitPerIp",
          priority: 3,
          action: rateLimitAction,
          statement: {
            rateBasedStatement: {
              limit: 48000,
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
