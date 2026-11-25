import { Match, Template } from "aws-cdk-lib/assertions";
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

  it("puts the per-IP rate rule in count mode at 3,000 per 5 minutes", () => {
    template.hasResourceProperties(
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
