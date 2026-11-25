import { App } from 'aws-cdk-lib';
import { CdnStack } from '../../lib/cdn-stack';
import { COMPUTE_REGION, EDGE_REGION, loadConfig } from '../../lib/config';
import { ComputeStack } from '../../lib/compute-stack';
import { DataStack } from '../../lib/data-stack';
import { DnsStack } from '../../lib/dns-stack';
import { EdgeStack } from '../../lib/edge-stack';
import { OidcStack } from '../../lib/oidc-stack';
import { OpsStack } from '../../lib/ops-stack';

export interface TestContext {
  readonly account?: string;
  readonly domainName?: string;
  readonly alertEmail?: string;
  readonly githubRepo?: string;
  readonly monthlyBudgetUsd?: number;
  readonly gatewayAssetPath?: string;
  readonly gatewayReservedConcurrency?: number;
}

const DEFAULT_TEST_CONTEXT: TestContext = {
  account: '111111111111',
  domainName: 'tiles.portolan-sdi.org',
  alertEmail: 'alerts@example.com',
  githubRepo: 'portolan-sdi/tiles.portolan-sdi.org',
  monthlyBudgetUsd: 300,
};

/** Builds every stack wired exactly as bin/app.ts does, for assertions in tests. */
export function buildStacks(contextOverrides: TestContext = {}) {
  const app = new App({ context: { ...DEFAULT_TEST_CONTEXT, ...contextOverrides } });
  const config = loadConfig(app);

  const computeEnv = { account: config.account, region: COMPUTE_REGION };
  const edgeEnv = { account: config.account, region: EDGE_REGION };

  const dns = new DnsStack(app, 'DnsStack', { config, env: computeEnv });

  const edge = new EdgeStack(app, 'EdgeStack', {
    config,
    env: edgeEnv,
    hostedZone: dns.hostedZone,
    crossRegionReferences: true,
  });

  const data = new DataStack(app, 'DataStack', { config, env: computeEnv });

  const compute = new ComputeStack(app, 'ComputeStack', {
    config,
    env: computeEnv,
    manifestBucket: data.siteBucket,
  });

  const cdn = new CdnStack(app, 'CdnStack', {
    config,
    env: computeEnv,
    crossRegionReferences: true,
    hostedZone: dns.hostedZone,
    certificate: edge.certificate,
    webAclArn: edge.webAcl.attrArn,
    siteBucket: data.siteBucket,
    logBucket: data.logBucket,
    gatewayFunctionUrl: compute.gatewayFunctionUrl,
  });

  const ops = new OpsStack(app, 'OpsStack', {
    config,
    env: computeEnv,
    distribution: cdn.distribution,
  });

  const oidc = new OidcStack(app, 'OidcStack', {
    config,
    env: computeEnv,
    siteBucket: data.siteBucket,
    distribution: cdn.distribution,
  });

  return { app, config, dns, edge, data, compute, cdn, ops, oidc };
}
