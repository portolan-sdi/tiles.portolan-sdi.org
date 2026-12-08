import { Tags, type App } from "aws-cdk-lib";
import { CdnStack } from "./cdn-stack";
import type { AppConfig } from "./config";
import { COMPUTE_REGION, EDGE_REGION, nonHomeGatewayRegions } from "./config";
import { ComputeStack } from "./compute-stack";
import { DataStack } from "./data-stack";
import { DnsStack } from "./dns-stack";
import { EdgeStack } from "./edge-stack";
import { OidcStack } from "./oidc-stack";
import { OpsStack } from "./ops-stack";
import { RasterDataStack } from "./raster-data-stack";
import { RasterizerStack } from "./rasterizer-stack";
import { RegionalGatewayStack } from "./regional-gateway-stack";
import { RegionProbeStack } from "./region-probe-stack";

/**
 * Builds and wires every stack onto `app`. This is the single source of
 * truth for how the stacks fit together - both `bin/app.ts` (the real CDK
 * entrypoint) and `test/helpers/build-app.ts` (the test harness) call this,
 * so they cannot drift apart the way they once did (a review caught the
 * test helper silently missing the `project` tag that only `bin/app.ts`
 * applied by hand).
 */
export function buildApp(app: App, config: AppConfig) {
  const computeEnv = { account: config.account, region: COMPUTE_REGION };
  const edgeEnv = { account: config.account, region: EDGE_REGION };

  const dns = new DnsStack(app, "DnsStack", { config, env: computeEnv });

  const edge = new EdgeStack(app, "EdgeStack", {
    config,
    env: edgeEnv,
    hostedZone: dns.hostedZone,
    crossRegionReferences: true,
  });

  const data = new DataStack(app, "DataStack", { config, env: computeEnv });

  const compute = new ComputeStack(app, "ComputeStack", {
    config,
    env: computeEnv,
    manifestBucket: data.siteBucket,
  });

  // Dark by default (Task 9): ECR repository always; the Lambda, its
  // function URL, and its alarms only when `rasterizerImageTag` is set.
  // Built after compute, before cdn -- Task 10 wires CdnStack to its
  // `functionUrl`, so this stack must exist (and be free of any
  // dependency on CdnStack) before that.
  const rasterizer = new RasterizerStack(app, "RasterizerStack", {
    config,
    env: computeEnv,
  });

  // Task 11: same dark-by-default shape as RasterizerStack above, for
  // /raster (contracts.md §17) instead of /rendered. Built after
  // rasterizer, before cdn -- Task 12 wires CdnStack to its `functionUrl`,
  // so this stack must exist (and be free of any dependency on CdnStack)
  // before that. Depends on DataStack's siteBucket (already built above)
  // for its execution role's one-key read grant.
  const rasterData = new RasterDataStack(app, "RasterDataStack", {
    config,
    env: computeEnv,
    siteBucket: data.siteBucket,
  });

  // One regional gateway stack per non-home gateway region, each reading
  // the gateway manifest cross-region from the home-region site bucket
  // (D1: Task 4).
  const regionalGateways = nonHomeGatewayRegions(config).map(
    (region) =>
      new RegionalGatewayStack(app, `GatewayStack-${region}`, {
        config,
        region,
        env: { account: config.account, region },
      }),
  );

  const cdn = new CdnStack(app, "CdnStack", {
    config,
    env: computeEnv,
    crossRegionReferences: true,
    hostedZone: dns.hostedZone,
    certificate: edge.certificate,
    webAclArn: edge.webAcl.attrArn,
    siteBucket: data.siteBucket,
    logBucket: data.logBucket,
    gatewayFunctionUrl: compute.gatewayFunctionUrl,
    // Task 7: one entry per non-home region, carried in via CDK's
    // cross-region reference machinery (both this stack and each
    // RegionalGatewayStack set crossRegionReferences: true).
    regionalGatewayFunctionUrls: regionalGateways.map((stack) => ({
      region: stack.gatewayRegion,
      functionUrl: stack.gatewayFunctionUrl,
    })),
    // Task 10: same-region (both COMPUTE_REGION), so this is a plain
    // same-stack-set reference, not a cross-region one -- RasterizerStack
    // already exists above, so this is not a cycle.
    rasterizerFunctionUrl: rasterizer.functionUrl,
    // Task 12: same reasoning as rasterizerFunctionUrl above -- same-region,
    // not a cycle, RasterDataStack already exists above.
    rasterDataFunctionUrl: rasterData.functionUrl,
  });

  const ops = new OpsStack(app, "OpsStack", {
    config,
    env: computeEnv,
    distribution: cdn.distribution,
  });

  const oidc = new OidcStack(app, "OidcStack", {
    config,
    env: computeEnv,
    siteBucket: data.siteBucket,
    logBucket: data.logBucket,
    distribution: cdn.distribution,
    // Task 10: CdnStack already exists above, so this is not a cycle.
    routingKeyValueStoreArn: cdn.routingKeyValueStore.keyValueStoreArn,
    // Task 11: RasterizerStack already exists above, so this is not a
    // cycle either.
    rasterizerRepositoryArn: rasterizer.repository.repositoryArn,
    // Task 11: RasterDataStack already exists above, so this is not a
    // cycle either -- same reasoning as rasterizerRepositoryArn, for
    // Task 14's gha-deploy push step against portolan-raster-data.
    rasterDataRepositoryArn: rasterData.repository.repositoryArn,
  });

  // One probe stack per gateway region, home region included (D1: Task 5).
  // No cross-region reference to OidcStack -- see region-probe-stack.ts.
  const regionProbes = config.gatewayRegions.map(
    (region) =>
      new RegionProbeStack(app, `RegionProbeStack-${region}`, {
        config,
        region,
        env: { account: config.account, region },
      }),
  );

  Tags.of(app).add("project", "portolan-tiles");

  return {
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
  };
}
