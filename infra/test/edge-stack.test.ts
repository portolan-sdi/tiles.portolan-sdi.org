import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { loadConfig } from "../lib/config";
import { buildStacks } from "./helpers/build-app";

describe("EdgeStack", () => {
  const { edge } = buildStacks();
  const template = Template.fromStack(edge);

  it("requests a certificate for the domain and its wildcard, validated via DNS", () => {
    template.hasResourceProperties("AWS::CertificateManager::Certificate", {
      DomainName: "tiles.portolan-sdi.org",
      SubjectAlternativeNames: ["*.tiles.portolan-sdi.org"],
      ValidationMethod: "DNS",
    });
  });

  it("creates a CLOUDFRONT-scope web ACL", () => {
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Scope: "CLOUDFRONT",
    });
  });

  // review C1b: default is "block" (user decision, 2026-11-27), at 12,000
  // requests per 5 minutes per IP, with a custom 429 so cdn-stack.ts's
  // 403->404 remap can't rewrite it into a cached 404.
  it("defaults the per-IP rate rule to block mode with a 429 custom response, at 12,000 per 5 minutes", () => {
    template.hasResourceProperties(
      "AWS::WAFv2::WebACL",
      Match.objectLike({
        CustomResponseBodies: {
          rateLimited: {
            ContentType: "APPLICATION_JSON",
            Content: '{"error":"rate limited"}',
          },
        },
        Rules: Match.arrayWith([
          Match.objectLike({
            Name: "RateLimitPerIp",
            Action: {
              Block: {
                CustomResponse: {
                  ResponseCode: 429,
                  CustomResponseBodyKey: "rateLimited",
                },
              },
            },
            Statement: {
              RateBasedStatement: Match.objectLike({
                Limit: 12000,
                EvaluationWindowSec: 300,
                AggregateKeyType: "IP",
              }),
            },
          }),
        ]),
      }),
    );
  });

  it("switches the per-IP rate rule to count-only (observe) mode via -c rateLimitAction=count", () => {
    const countTemplate = Template.fromStack(
      buildStacks({ rateLimitAction: "count" }).edge,
    );
    countTemplate.hasResourceProperties(
      "AWS::WAFv2::WebACL",
      Match.objectLike({
        Rules: Match.arrayWith([
          Match.objectLike({
            Name: "RateLimitPerIp",
            Action: { Count: {} },
            Statement: {
              RateBasedStatement: Match.objectLike({
                Limit: 12000,
                EvaluationWindowSec: 300,
                AggregateKeyType: "IP",
              }),
            },
          }),
        ]),
      }),
    );
  });

  it("rejects a rateLimitAction value that is neither count nor block", () => {
    const app = new App({
      context: {
        account: "111111111111",
        domainName: "tiles.portolan-sdi.org",
        alertEmail: "alerts@example.com",
        rateLimitAction: "observe-and-block-sometimes",
      },
    });
    expect(() => loadConfig(app)).toThrow(/rateLimitAction/);
  });

  it("includes the Amazon IP reputation managed rule group", () => {
    template.hasResourceProperties(
      "AWS::WAFv2::WebACL",
      Match.objectLike({
        Rules: Match.arrayWith([
          Match.objectLike({
            Name: "AmazonIpReputationList",
            Statement: {
              ManagedRuleGroupStatement: Match.objectLike({
                VendorName: "AWS",
                Name: "AWSManagedRulesAmazonIpReputationList",
              }),
            },
          }),
        ]),
      }),
    );
  });

  describe("/rendered-scoped rate rule (Task 10)", () => {
    it("adds a /rendered-scoped rate rule at priority 2, tighter than the global one", () => {
      template.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({
              Name: "RenderedRateLimitPerIp",
              Priority: 2,
              Action: {
                Block: {
                  CustomResponse: {
                    ResponseCode: 429,
                    CustomResponseBodyKey: "rateLimited",
                  },
                },
              },
              Statement: {
                RateBasedStatement: Match.objectLike({
                  Limit: 2400,
                  EvaluationWindowSec: 300,
                  AggregateKeyType: "IP",
                  ScopeDownStatement: {
                    ByteMatchStatement: Match.objectLike({
                      FieldToMatch: { UriPath: {} },
                      PositionalConstraint: "STARTS_WITH",
                      SearchString: "/rendered/",
                    }),
                  },
                }),
              },
              VisibilityConfig: Match.objectLike({
                MetricName: "RenderedRateLimitPerIp",
              }),
            }),
          ]),
        }),
      );
    });

    it("switches the /rendered-scoped rate rule to count-only mode via -c rateLimitAction=count, same as the global rule", () => {
      const countTemplate = Template.fromStack(
        buildStacks({ rateLimitAction: "count" }).edge,
      );
      countTemplate.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({
              Name: "RenderedRateLimitPerIp",
              Action: { Count: {} },
            }),
          ]),
        }),
      );
    });

    it("leaves the two existing rules and their priorities unchanged", () => {
      template.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({ Name: "RateLimitPerIp", Priority: 0 }),
            Match.objectLike({ Name: "AmazonIpReputationList", Priority: 1 }),
          ]),
        }),
      );
    });

    it("carves /raster/* out of the global rule, so tile browsing answers only to RasterRateLimitPerIp", () => {
      template.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({
              Name: "RateLimitPerIp",
              Statement: {
                RateBasedStatement: Match.objectLike({
                  ScopeDownStatement: {
                    NotStatement: {
                      Statement: {
                        ByteMatchStatement: Match.objectLike({
                          FieldToMatch: { UriPath: {} },
                          PositionalConstraint: "STARTS_WITH",
                          SearchString: "/raster/",
                        }),
                      },
                    },
                  },
                }),
              },
            }),
          ]),
        }),
      );
    });
  });

  describe("/raster-scoped rate rule (Task 12)", () => {
    // 48,000 per 5 minutes per IP: sized for an aggressive interactive
    // pan-and-zoom session (WAF counts cache hits too -- it evaluates
    // before CloudFront's cache), while a full-pyramid bulk pull still
    // trips it. The general RateLimitPerIp carves /raster/* out, so this
    // rule alone governs tile browsing; the old 300 (sized for a QGIS
    // pull pattern) 429'd real browser sessions on 2026-12-14.
    it("adds a /raster-scoped rate rule at priority 3 with its own higher ceiling", () => {
      template.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({
              Name: "RasterRateLimitPerIp",
              Priority: 3,
              Action: {
                Block: {
                  CustomResponse: {
                    ResponseCode: 429,
                    CustomResponseBodyKey: "rateLimited",
                  },
                },
              },
              Statement: {
                RateBasedStatement: Match.objectLike({
                  Limit: 48000,
                  EvaluationWindowSec: 300,
                  AggregateKeyType: "IP",
                  ScopeDownStatement: {
                    ByteMatchStatement: Match.objectLike({
                      FieldToMatch: { UriPath: {} },
                      PositionalConstraint: "STARTS_WITH",
                      SearchString: "/raster/",
                    }),
                  },
                }),
              },
              VisibilityConfig: Match.objectLike({
                MetricName: "RasterRateLimitPerIp",
              }),
            }),
          ]),
        }),
      );
    });

    it("switches the /raster-scoped rate rule to count-only mode via -c rateLimitAction=count, same as the global rule", () => {
      const countTemplate = Template.fromStack(
        buildStacks({ rateLimitAction: "count" }).edge,
      );
      countTemplate.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({
              Name: "RasterRateLimitPerIp",
              Action: { Count: {} },
            }),
          ]),
        }),
      );
    });

    it("leaves the three existing rules and their priorities unchanged", () => {
      template.hasResourceProperties(
        "AWS::WAFv2::WebACL",
        Match.objectLike({
          Rules: Match.arrayWith([
            Match.objectLike({ Name: "RateLimitPerIp", Priority: 0 }),
            Match.objectLike({ Name: "AmazonIpReputationList", Priority: 1 }),
            Match.objectLike({ Name: "RenderedRateLimitPerIp", Priority: 2 }),
          ]),
        }),
      );
    });
  });
});
