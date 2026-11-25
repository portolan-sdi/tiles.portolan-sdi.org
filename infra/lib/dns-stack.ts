import {
  CfnOutput,
  Fn,
  RemovalPolicy,
  Stack,
  type StackProps,
} from "aws-cdk-lib";
import * as route53 from "aws-cdk-lib/aws-route53";
import type { Construct } from "constructs";
import type { AppConfig } from "./config";

export interface DnsStackProps extends StackProps {
  readonly config: AppConfig;
}

/**
 * The four Amazon-operated CA names ACM recommends restricting issuance to.
 * See https://docs.aws.amazon.com/acm/latest/userguide/setup-caa.html
 */
const AMAZON_CA_NAMES = [
  "amazon.com",
  "amazontrust.com",
  "awstrust.com",
  "amazonaws.com",
];

/**
 * Public hosted zone for the service domain.
 *
 * Deliberately does not create the A/AAAA alias records to the distribution:
 * that would make this stack depend on CdnStack while EdgeStack (in turn)
 * depends on this stack for DNS-validating the ACM certificate, which would
 * make DnsStack -> CdnStack -> EdgeStack -> DnsStack a cycle. The alias
 * records are created in CdnStack instead (see its module comment).
 */
export class DnsStack extends Stack {
  public readonly hostedZone: route53.IHostedZone;

  constructor(scope: Construct, id: string, props: DnsStackProps) {
    super(scope, id, props);
    const { config } = props;

    const zone = new route53.PublicHostedZone(this, "HostedZone", {
      zoneName: config.domainName,
      comment: `Public hosted zone for ${config.domainName} (tiles.portolan-sdi.org infra)`,
    });
    zone.applyRemovalPolicy(RemovalPolicy.RETAIN);

    new route53.CaaRecord(this, "CaaAmazonCertificateAuthorities", {
      zone,
      values: AMAZON_CA_NAMES.flatMap((caName) => [
        { flag: 0, tag: route53.CaaTag.ISSUE, value: caName },
        { flag: 0, tag: route53.CaaTag.ISSUEWILD, value: caName },
      ]),
      comment:
        "Restrict certificate issuance (incl. wildcard) to Amazon-operated CAs, per ACM guidance.",
    });

    new CfnOutput(this, "NameServers", {
      description: `Delegate these four NS records for ${config.domainName} at the registrar.`,
      value: Fn.join(", ", zone.hostedZoneNameServers as string[]),
    });

    this.hostedZone = zone;
  }
}
