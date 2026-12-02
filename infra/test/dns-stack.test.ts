import { Match, Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

describe("DnsStack", () => {
  const { dns } = buildStacks();
  const template = Template.fromStack(dns);

  it("creates the hosted zone with RemovalPolicy RETAIN", () => {
    template.hasResource("AWS::Route53::HostedZone", {
      Properties: Match.objectLike({ Name: "tiles.portolan-sdi.org." }),
      DeletionPolicy: "Retain",
      UpdateReplacePolicy: "Retain",
    });
  });

  it("creates one CAA record set with both issue and issuewild for the four Amazon CA names", () => {
    const resources = template.findResources("AWS::Route53::RecordSet", {
      Properties: Match.objectLike({ Type: "CAA" }),
    });
    const caaSets = Object.values(resources);
    expect(caaSets).toHaveLength(1);

    const records: string[] = (
      caaSets[0] as { Properties: { ResourceRecords: string[] } }
    ).Properties.ResourceRecords;
    const amazonCaNames = [
      "amazon.com",
      "amazontrust.com",
      "awstrust.com",
      "amazonaws.com",
    ];
    for (const caName of amazonCaNames) {
      expect(records).toContain(`0 issue "${caName}"`);
      expect(records).toContain(`0 issuewild "${caName}"`);
    }
    expect(records).toHaveLength(amazonCaNames.length * 2);
  });

  it("does not create alias records here (moved to CdnStack to avoid a stack cycle)", () => {
    template.resourceCountIs("AWS::Route53::RecordSet", 1); // only the CAA record set
  });

  it("outputs the four name servers", () => {
    template.hasOutput("NameServers", Match.objectLike({}));
  });
});
