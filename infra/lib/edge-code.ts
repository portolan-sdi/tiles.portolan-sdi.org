import * as fs from "node:fs";
import * as path from "node:path";

/**
 * Hard CloudFront Functions code-size limit for the deployed function.
 * This covers the *generated* code (edge/viewer-request.js with its
 * ROUTING marker filled in for up to MAX_GATEWAY_REGIONS regions), not just
 * the committed source -- edge/test/viewer-request.test.js separately
 * guards the committed source itself.
 */
export const EDGE_CODE_LIMIT_BYTES = 10240;

const ROUTING_LINE_RE = /^var ROUTING = .*$/m;

/**
 * Fills in edge/viewer-request.js's `var ROUTING = ` marker line with the
 * synth-time region set and routing on/off switch (contracts.md §5, §11).
 *
 * `opts.regions` is the full `AppConfig.gatewayRegions` list, home region
 * first; only the non-home entries (mirrors `nonHomeGatewayRegions`) are
 * injected into the generated `regions` map, each as `{<region>: 1}` --
 * membership is tested with `Object.prototype.hasOwnProperty.call`, never
 * bare property access, so the value itself is never used as anything but
 * a map key (edge/viewer-request.js's `applyRouting`).
 */
export function viewerRequestCode(opts: {
  regions: readonly string[];
  routing: "on" | "off";
}): string {
  const sourcePath = path.join(
    __dirname,
    "..",
    "..",
    "edge",
    "viewer-request.js",
  );
  const source = fs.readFileSync(sourcePath, "utf8");

  const matches = source.match(new RegExp(ROUTING_LINE_RE.source, "gm"));
  if (!matches || matches.length !== 1) {
    throw new Error(
      `${sourcePath} must contain exactly one line matching /^var ROUTING = /, found ${
        matches ? matches.length : 0
      }`,
    );
  }

  const regions: Record<string, number> = {};
  for (const region of opts.regions.slice(1)) {
    regions[region] = 1;
  }

  const replacement = `var ROUTING = ${JSON.stringify({
    enabled: opts.routing === "on",
    regions,
  })};`;

  const code = source.replace(ROUTING_LINE_RE, replacement);

  const size = Buffer.byteLength(code, "utf8");
  if (size > EDGE_CODE_LIMIT_BYTES) {
    throw new Error(
      `generated edge/viewer-request.js is ${size} bytes, exceeds the ${EDGE_CODE_LIMIT_BYTES}-byte CloudFront Functions code limit`,
    );
  }

  return code;
}
