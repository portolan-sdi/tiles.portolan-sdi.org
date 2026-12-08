import { App } from "aws-cdk-lib";
import { buildApp } from "../../lib/build-app";
import { loadConfig } from "../../lib/config";

export interface TestContext {
  readonly account?: string;
  readonly domainName?: string;
  readonly alertEmail?: string;
  readonly githubRepo?: string;
  readonly monthlyBudgetUsd?: number;
  readonly gatewayAssetPath?: string;
  readonly gatewayReservedConcurrency?: number;
  readonly rateLimitAction?: "count" | "block";
  readonly gatewayOriginShield?: "on" | "off";
  readonly gatewayRegions?: readonly string[];
  readonly gatewayRouting?: "on" | "off";
  readonly rasterizerImageTag?: string;
  readonly renderedRouting?: "on" | "off";
  readonly rasterizerReservedConcurrency?: number;
  readonly rasterizerMemoryMb?: number;
  readonly rasterDataImageTag?: string;
  readonly rasterRouting?: "on" | "off";
  readonly rasterDataReservedConcurrency?: number;
  readonly rasterDataMemoryMb?: number;
}

const DEFAULT_TEST_CONTEXT: TestContext = {
  account: "111111111111",
  domainName: "tiles.portolan-sdi.org",
  alertEmail: "alerts@example.com",
  githubRepo: "portolan-sdi@247465468/tiles.portolan-sdi.org@1480527127",
  monthlyBudgetUsd: 300,
};

/**
 * Builds every stack wired exactly as bin/app.ts does, for assertions in
 * tests - both call the same `buildApp()` from lib/, so they cannot drift
 * apart (see lib/build-app.ts).
 */
export function buildStacks(contextOverrides: TestContext = {}) {
  const app = new App({
    context: { ...DEFAULT_TEST_CONTEXT, ...contextOverrides },
  });
  const config = loadConfig(app);
  return { app, config, ...buildApp(app, config) };
}
