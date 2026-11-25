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

    this.webAcl = new wafv2.CfnWebACL(this, "WebAcl", {
      name: "tiles-portolan-sdi-org",
      scope: "CLOUDFRONT",
      defaultAction: { allow: {} },
      visibilityConfig: {
        sampledRequestsEnabled: true,
        cloudWatchMetricsEnabled: true,
        metricName: "tilesPortolanSdiOrg",
      },
      rules: [
        {
          name: "RateLimitPerIp",
          priority: 0,
          // Count mode: observe real traffic before this ever blocks anyone (plan.md component 8).
          action: { count: {} },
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
      ],
    });
  }
}
