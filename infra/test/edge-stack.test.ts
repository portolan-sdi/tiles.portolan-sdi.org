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

  // review C1b: default is "block" (user decision, 2026-11-27), at 3,000
  // requests per 5 minutes per IP, with a custom 429 so cdn-stack.ts's
  // 403->404 remap can't rewrite it into a cached 404.
  it("defaults the per-IP rate rule to block mode with a 429 custom response, at 3,000 per 5 minutes", () => {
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
                Limit: 3000,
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
                Limit: 3000,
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
});
