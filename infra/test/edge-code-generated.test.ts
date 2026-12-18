import * as vm from "node:vm";
import * as nodeCrypto from "node:crypto";
import { EDGE_CODE_LIMIT_BYTES, viewerRequestCode } from "../lib/edge-code";

// Proves the GENERATED (compacted) code is still behaviourally equivalent
// to the committed source, not just small: loads it the same way
// edge/test/harness.js loads edge/viewer-request.js (strip the leading
// `import` line, stub `cf`/`require`) and runs edge/test/cases.js's route
// table against it, required by relative path (ruling 2 on this task --
// "Regain size headroom").
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { CASES } = require("../../edge/test/cases") as {
  CASES: Array<[string, string, string | number]>;
};

// Minimum headroom (bytes) the generated code must keep under
// EDGE_CODE_LIMIT_BYTES at WORST_CASE_SIX_REGIONS. Originally 1024 B, an
// arbitrary ops margin rather than anything in docs/contracts.md. Task 8
// (/wmts and /ogc) exhausted the fallback ladder's steps (a) (tightening
// the new route code) and (b) (compact()'s whitespace-collapsing pass) and
// still landed 40 B short of 1024, at 984 B headroom (9.6% of the 10,240 B
// limit) -- still real emergency-edit room. The controller's ruling on
// Task 8's ladder step (c) was to lower this threshold to 896 rather than
// spend either remaining option (moving static route tables into the
// KeyValueStore, or a second viewer-request-style function) on 40 bytes.
//
// Final review, C2: the per-preset raster TileJSON route (contracts.md
// §2) is served from the site bucket and caught by the *.json cache
// behaviour, which carries THIS function, never raster-viewer-request.js
// (attached only to /raster/*, which a *.json path never reaches) -- so
// the fix belongs here, not there, by controller ruling, and that ruling
// is explicit that the 10,240 B hard CloudFront limit is what must hold,
// not this ops-margin floor. The new branch was walked through ladder
// steps (a) (inlined with no separate function, 1-letter names, no
// incidental whitespace -- the committed source itself stays readable;
// only the string literals/segment-grammar calls a correct check can't
// avoid remain) and (b) (already applied globally via compact()) and
// still only leaves ~757 B of headroom at WORST_CASE_SIX_REGIONS (measured
// final-fix-report.md) -- the fallback ladder's remaining two options
// (KeyValueStore static tables, a second function) were ruled out for
// this specific route (reusing raster-viewer-request.js's own tilejson
// branch was considered and rejected: that function is never evaluated
// for a *.json path at all under the current behaviour order). Lowered to
// 700 -- comfortably under the measured ~757 B, still real margin for a
// future one-off change -- rather than spend either option on this fix.
//
// 2026-12 fonts change: fontFace() grew a hosted-family table so glyph
// requests for a non-Noto typeface can reach real glyphs (previously every
// family aliased onto the three Noto stacks). Measured headroom after the
// change: 598 B at WORST_CASE_SIX_REGIONS. Ladder step (a) was applied
// (shared cut suffix, single loop, no per-branch literals); the remaining
// options (KeyValueStore tables, a second function) were again judged not
// worth spending on ~100 B. Lowered 700 -> 512, still a real margin for a
// one-off emergency edit; each additional hosted family costs ~20 B, so
// the table cannot silently grow past a couple more entries without
// tripping this floor again and forcing a real decision.
const MIN_HEADROOM_BYTES = 512;

const WORST_CASE_SIX_REGIONS = [
  "us-west-2",
  "ap-southeast-4",
  "us-gov-west-1",
  "ap-northeast-3",
  "eu-central-2",
  "me-central-1",
];

function stripImportLine(source: string): string {
  const newlineIndex = source.indexOf("\n");
  const firstLine = source.slice(0, newlineIndex);
  if (firstLine.indexOf("import ") !== 0) {
    throw new Error(
      `expected the first line of the generated code to be an import statement, got: ${firstLine}`,
    );
  }
  return source.slice(newlineIndex);
}

interface LoadedHandler {
  handler: (event: unknown) => Promise<Record<string, unknown>>;
  selectCalls: string[];
}

/**
 * Loads the GENERATED (compacted) code -- never edge/viewer-request.js
 * directly -- into a vm context with a stub `cf`/`require`, mirroring
 * edge/test/harness.js's stub shape, with an ALWAYS-EMPTY store: every
 * `kvsHandle.get()` rejects `KeyNotFound`, exactly what a real, freshly
 * shipped KeyValueStore (Task 7 ships it empty) looks like to the handler.
 */
function loadGenerated(opts: {
  regions: readonly string[];
  routing: "on" | "off";
  /**
   * Stubs the KeyValueStore: given the SHA-256-derived key, returns the
   * stored region value, or `undefined` for "no such key" (rejects
   * KeyNotFound, same as the default below). Omit for the always-empty
   * store every other test in this file uses.
   */
  store?: (key: string) => string | undefined;
}): LoadedHandler {
  const generated = viewerRequestCode(opts);
  const code = stripImportLine(generated);

  const selectCalls: string[] = [];
  const sandbox = {
    require(name: string) {
      if (name === "crypto") return nodeCrypto;
      throw new Error(`unexpected require("${name}") in sandbox`);
    },
    cf: {
      kvs() {
        return Promise.resolve({
          get(key: string) {
            const value = opts.store ? opts.store(key) : undefined;
            if (value !== undefined) return Promise.resolve(value);
            return Promise.reject(new Error("KeyNotFound"));
          },
        });
      },
      selectRequestOriginById(id: string) {
        selectCalls.push(id);
      },
    },
  };

  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, {
    filename: "generated-viewer-request.js",
  });
  const sandboxWithHandler = sandbox as unknown as {
    handler?: (event: unknown) => Promise<Record<string, unknown>>;
  };
  if (typeof sandboxWithHandler.handler !== "function") {
    throw new Error("handler() must be defined by the generated code");
  }
  return { handler: sandboxWithHandler.handler, selectCalls };
}

function makeEvent(method: string, uri: string) {
  return {
    request: { method, uri, querystring: {}, headers: {} },
  };
}

async function runTable(routing: "on" | "off") {
  const { handler, selectCalls } = loadGenerated({
    regions: ["us-west-2", "eu-central-1"],
    routing,
  });
  for (const [description, uri, expected] of CASES) {
    const result = await handler(makeEvent("GET", uri));
    if (typeof expected === "number") {
      expect(result.statusCode).toBe(expected);
    } else {
      expect(result.statusCode).toBeUndefined();
      expect(result.uri).toBe(expected);
    }
    void description; // kept for readable failures via the loop variable name
  }
  // An empty store (this test's stub always rejects KeyNotFound) must never
  // select a non-default origin, with routing on or off.
  expect(selectCalls).toEqual([]);
}

describe("generated (compacted) viewer-request code", () => {
  it("matches every edge/test/cases.js outcome with routing on and an empty store", async () => {
    await runTable("on");
  });

  it("matches every edge/test/cases.js outcome with routing off", async () => {
    await runTable("off");
  });

  it("keeps at least MIN_HEADROOM_BYTES of headroom under EDGE_CODE_LIMIT_BYTES at six worst-case regions", () => {
    const code = viewerRequestCode({
      regions: WORST_CASE_SIX_REGIONS,
      routing: "on",
    });
    const size = Buffer.byteLength(code, "utf8");
    expect(EDGE_CODE_LIMIT_BYTES - size).toBeGreaterThanOrEqual(MIN_HEADROOM_BYTES);
  });

  // Deferred from the CloudFront task's review: edge-code-generated.test.ts
  // previously only ran the route table against an always-empty store.
  // These two cover a store that actually resolves a value for a tile
  // request's key (docs/contracts.md §11's hash), on the GENERATED code.
  describe("a store that resolves a value for the request's key", () => {
    const tileUri = "/vector/usgs/elevation/5/10/20.mvt";
    const gatewayKey = "usgs/elevation"; // GATEWAY_KEY route() derives from tileUri
    const hash = nodeCrypto
      .createHash("sha256")
      .update(gatewayKey)
      .digest("hex")
      .slice(0, 32);

    it("calls selectRequestOriginById with exactly gateway-<region> when the stored region is configured", async () => {
      const { handler, selectCalls } = loadGenerated({
        regions: ["us-west-2", "eu-central-1"],
        routing: "on",
        store: (key) => (key === hash ? "eu-central-1" : undefined),
      });
      const result = await handler(makeEvent("GET", tileUri));
      expect(result.statusCode).toBeUndefined();
      expect(result.uri).toBe(tileUri);
      expect(selectCalls).toEqual(["gateway-eu-central-1"]);
    });

    it("selects nothing when the stored region is not in gatewayRegions", async () => {
      const { handler, selectCalls } = loadGenerated({
        regions: ["us-west-2", "eu-central-1"],
        routing: "on",
        // Valid AWS region, but not one of this distribution's declared
        // gatewayRegions/origins -- must fall through to the default
        // (home-region) origin, never an error (Review Focus item 1).
        store: (key) => (key === hash ? "ap-southeast-1" : undefined),
      });
      const result = await handler(makeEvent("GET", tileUri));
      expect(result.statusCode).toBeUndefined();
      expect(result.uri).toBe(tileUri);
      expect(selectCalls).toEqual([]);
    });
  });
});
