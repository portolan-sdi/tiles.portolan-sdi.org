import { Template } from "aws-cdk-lib/assertions";
import { buildStacks } from "./helpers/build-app";

/**
 * Regression guard for the drift the review caught: the test helper used to
 * duplicate bin/app.ts's wiring by hand and had silently stopped applying
 * `Tags.of(app).add('project', 'portolan-tiles')`. Both now call the same
 * `buildApp()` from lib/, so this asserts the tag actually lands on real
 * resources, in every stack, through that shared path.
 */
describe("project tag", () => {
  const {
    dns,
    edge,
    data,
    compute,
    cdn,
    ops,
    oidc,
    regionProbes,
    regionalGateways,
    rasterizer,
    rasterData,
  } = buildStacks({
    gatewayRegions: ["us-west-2", "eu-central-1"],
    rasterizerImageTag: "abc123",
    rasterDataImageTag: "abc123",
  });

  // CloudFront Distribution does not support CFN-level tags at all via its
  // DistributionConfig; it is tagged through the generic `AWS::CloudFront::Distribution`
  // `Tags` top-level property instead (same shape as everything else here except
  // HostedZone, which uses the differently-named `HostedZoneTags`).
  const representative: Record<
    string,
    { resourceType: string; tagsProperty: string }
  > = {
    DnsStack: {
      resourceType: "AWS::Route53::HostedZone",
      tagsProperty: "HostedZoneTags",
    },
    EdgeStack: { resourceType: "AWS::WAFv2::WebACL", tagsProperty: "Tags" },
    DataStack: { resourceType: "AWS::S3::Bucket", tagsProperty: "Tags" },
    ComputeStack: {
      resourceType: "AWS::Lambda::Function",
      tagsProperty: "Tags",
    },
    CdnStack: {
      resourceType: "AWS::CloudFront::Distribution",
      tagsProperty: "Tags",
    },
    OpsStack: { resourceType: "AWS::SNS::Topic", tagsProperty: "Tags" },
    OidcStack: { resourceType: "AWS::IAM::Role", tagsProperty: "Tags" },
    RasterizerStack: {
      resourceType: "AWS::Lambda::Function",
      tagsProperty: "Tags",
    },
    RasterDataStack: {
      resourceType: "AWS::Lambda::Function",
      tagsProperty: "Tags",
    },
  };

  const stacksByName = {
    DnsStack: dns,
    EdgeStack: edge,
    DataStack: data,
    ComputeStack: compute,
    CdnStack: cdn,
    OpsStack: ops,
    OidcStack: oidc,
    RasterizerStack: rasterizer,
    RasterDataStack: rasterData,
  };

  it.each(Object.entries(stacksByName))(
    "tags a representative resource in %s with project=portolan-tiles",
    (name, stack) => {
      const template = Template.fromStack(stack);
      const { resourceType, tagsProperty } = representative[name];
      const resources = Object.values(
        template.findResources(resourceType),
      ) as Array<{
        Properties?: Record<
          string,
          Array<{ Key: string; Value: string }> | undefined
        >;
      }>;
      expect(resources.length).toBeGreaterThan(0);
      const tagged = resources.some((resource) =>
        (resource.Properties?.[tagsProperty] ?? []).some(
          (tag) => tag.Key === "project" && tag.Value === "portolan-tiles",
        ),
      );
      expect(tagged).toBe(true);
    },
  );

  // One RegionProbeStack per gateway region (an array, not a single named
  // stack like the others above), so checked separately: every stack
  // instance must get the tag through the same `Tags.of(app)` path.
  it.each(regionProbes.map((stack) => [stack.node.id, stack] as const))(
    "tags the probe Lambda function in %s with project=portolan-tiles",
    (_id, stack) => {
      const template = Template.fromStack(stack);
      const resources = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ) as Array<{
        Properties?: { Tags?: Array<{ Key: string; Value: string }> };
      }>;
      expect(resources.length).toBeGreaterThan(0);
      const tagged = resources.some((resource) =>
        (resource.Properties?.Tags ?? []).some(
          (tag) => tag.Key === "project" && tag.Value === "portolan-tiles",
        ),
      );
      expect(tagged).toBe(true);
    },
  );

  // One RegionalGatewayStack per non-home gateway region -- checked
  // separately for the same reason as regionProbes above.
  it.each(regionalGateways.map((stack) => [stack.node.id, stack] as const))(
    "tags the gateway Lambda function in %s with project=portolan-tiles",
    (_id, stack) => {
      const template = Template.fromStack(stack);
      const resources = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ) as Array<{
        Properties?: { Tags?: Array<{ Key: string; Value: string }> };
      }>;
      expect(resources.length).toBeGreaterThan(0);
      const tagged = resources.some((resource) =>
        (resource.Properties?.Tags ?? []).some(
          (tag) => tag.Key === "project" && tag.Value === "portolan-tiles",
        ),
      );
      expect(tagged).toBe(true);
    },
  );
});
