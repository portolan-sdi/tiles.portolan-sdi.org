import { COMPUTE_REGION } from "./config";

/** Shared across every gateway Lambda (home region and every regional stack). */
export const GATEWAY_FUNCTION_NAME = "pmtiles-gateway";
export const MANIFEST_KEY = "manifest/gateway.json";

export interface GatewayEnvironmentOptions {
  /** Name of the bucket holding the gateway manifest, always the home-region site bucket. */
  readonly manifestBucketName: string;
  /** Region reported in the `x-portolan-gateway-region` response header (contracts.md). */
  readonly region: string;
}

/**
 * Environment for the pmtiles-gateway Lambda, identical in shape for the
 * home-region `ComputeStack` and every `RegionalGatewayStack` -- only
 * `PORTOLAN_GATEWAY_REGION` (and, by extension, which bucket name is passed
 * in) varies by region. `MANIFEST_REGION` is always `COMPUTE_REGION`: the
 * manifest bucket only ever exists there, so the gateway's manifest S3
 * client must always target it explicitly rather than inherit the Lambda's
 * own `AWS_REGION` (Review Focus item 3 -- a wrong manifest-client region
 * answers 503 for everything routed to a regional gateway).
 */
export function gatewayEnvironment(
  opts: GatewayEnvironmentOptions,
): Record<string, string> {
  return {
    MANIFEST_BUCKET: opts.manifestBucketName,
    MANIFEST_KEY,
    MANIFEST_REGION: COMPUTE_REGION,
    DIRECTORY_CACHE_MB: "64",
    PORTOLAN_GATEWAY_REGION: opts.region,
  };
}
