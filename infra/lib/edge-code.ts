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
 * Pure text transform: fills in viewer-request.js's `var ROUTING = ` marker
 * line in `source` with the synth-time region set and routing on/off switch
 * (contracts.md §5, §11). Exported, and taking the source as a string
 * rather than a path, so the marker-missing/duplicated error path can be
 * tested with in-memory strings -- a test must never write under `edge/`
 * to exercise this, since that directory holds the live function's source.
 *
 * `opts.regions` is the full `AppConfig.gatewayRegions` list, home region
 * first; only the non-home entries (mirrors `nonHomeGatewayRegions`) are
 * injected into the generated `regions` map, each as `{<region>: 1}` --
 * membership is tested with `Object.prototype.hasOwnProperty.call`, never
 * bare property access, so the value itself is never used as anything but
 * a map key (edge/viewer-request.js's `applyRouting`).
 */
export function injectRouting(
  source: string,
  opts: { regions: readonly string[]; routing: "on" | "off" },
): string {
  const matches = source.match(new RegExp(ROUTING_LINE_RE.source, "gm"));
  if (!matches || matches.length !== 1) {
    throw new Error(
      `edge/viewer-request.js must contain exactly one line matching /^var ROUTING = /, found ${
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

  return source.replace(ROUTING_LINE_RE, replacement);
}

/**
 * Strips full-line `//` comments and blank lines from `code`, line by
 * line. A line is dropped only when its first non-whitespace characters
 * are `//` (comment) or it has no non-whitespace characters at all
 * (blank) -- nothing cleverer: no regex scanning for `//` mid-line, which
 * could misfire inside a string or regex literal (`edge/viewer-request.js`
 * has several, e.g. `RANGE_RE`). The committed source at
 * `edge/viewer-request.js` is never touched by this -- only the in-memory
 * string this generates for the deployed `FunctionCode.fromInline`.
 *
 * This exists for headroom under `EDGE_CODE_LIMIT_BYTES`: the generated
 * code at `MAX_GATEWAY_REGIONS` worst-case region names was measured at
 * 9,960 bytes (280 bytes under the 10,240-byte limit) before this
 * compaction -- too little margin for the next small change. Comments and
 * blank lines carry no runtime meaning, so removing them is "free" size.
 */
function compact(code: string): string {
  const kept: string[] = [];
  for (const line of code.split("\n")) {
    const trimmed = line.trimStart();
    if (trimmed === "" || trimmed.startsWith("//")) continue;
    kept.push(line);
  }
  return kept.join("\n");
}

/**
 * Reads edge/viewer-request.js and returns it with the ROUTING marker
 * filled in via `injectRouting` and comments/blank lines stripped via
 * `compact` (keeping `import cf from 'cloudfront';` as line 1, since it
 * is neither blank nor a comment), enforcing `EDGE_CODE_LIMIT_BYTES` on
 * the result (the real CloudFront Functions code-size limit).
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
  const code = compact(injectRouting(source, opts));

  const size = Buffer.byteLength(code, "utf8");
  if (size > EDGE_CODE_LIMIT_BYTES) {
    throw new Error(
      `generated edge/viewer-request.js is ${size} bytes, exceeds the ${EDGE_CODE_LIMIT_BYTES}-byte CloudFront Functions code limit`,
    );
  }

  return code;
}

/**
 * Reads edge/viewer-response.js and returns it with comments/blank lines
 * stripped via `compact` (same transform as `viewerRequestCode`), enforcing
 * `EDGE_CODE_LIMIT_BYTES` on the result. Unlike `viewerRequestCode`, there is
 * no ROUTING marker to inject -- this function carries no per-deploy state
 * (docs/contracts.md §4/§5, issue #13).
 */
export function viewerResponseCode(): string {
  const sourcePath = path.join(
    __dirname,
    "..",
    "..",
    "edge",
    "viewer-response.js",
  );
  const source = fs.readFileSync(sourcePath, "utf8");
  const code = compact(source);

  const size = Buffer.byteLength(code, "utf8");
  if (size > EDGE_CODE_LIMIT_BYTES) {
    throw new Error(
      `generated edge/viewer-response.js is ${size} bytes, exceeds the ${EDGE_CODE_LIMIT_BYTES}-byte CloudFront Functions code limit`,
    );
  }

  return code;
}
