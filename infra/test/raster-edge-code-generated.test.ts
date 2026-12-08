import * as vm from "node:vm";
import {
  EDGE_CODE_LIMIT_BYTES,
  rasterViewerRequestCode,
} from "../lib/edge-code";

// Proves the GENERATED (compacted) code for the SECOND, independent
// viewer-request function (docs/contracts.md §5's "second viewer-request
// function" subsection) is still behaviourally equivalent to the
// committed source, not just small: loads it the same way
// edge/test/raster-harness.js loads edge/raster-viewer-request.js (strip
// the leading `import` line, stub `cf`/`require`) and runs
// edge/test/raster-cases.js's route table against it.
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { CASES } = require("../../edge/test/raster-cases") as {
  CASES: Array<[string, string, string | number]>;
};

// Minimum headroom (bytes) the generated raster code must keep under
// EDGE_CODE_LIMIT_BYTES. This function is independent of, and far
// smaller than, edge/viewer-request.js (no ROUTING marker, no region
// table, no KeyValueStore code at all -- contracts §5), so its headroom
// is not compared against MIN_HEADROOM_BYTES in edge-code-generated.
// test.ts (that gate's 896 B figure is specific to the main function's
// own measured history, Task 8's fallback ladder). This threshold instead
// just guards against the raster function someday growing enough to need
// its own ladder walk.
const RASTER_MIN_HEADROOM_BYTES = 7000;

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
  handler: (event: unknown) => unknown;
  selectCalls: string[];
  getCalls: string[];
  requireCalls: string[];
}

/**
 * Loads the GENERATED (compacted) code -- never
 * edge/raster-viewer-request.js directly -- into a vm context with a
 * stub `cf`/`require` that records every call. The function must never
 * call any of them (contracts §5: "GATEWAY_KEY stays null", no
 * KeyValueStore lookup, no origin routing).
 */
function loadGenerated(): LoadedHandler {
  const generated = rasterViewerRequestCode();
  const code = stripImportLine(generated);

  const selectCalls: string[] = [];
  const getCalls: string[] = [];
  const requireCalls: string[] = [];
  const sandbox = {
    require(name: string) {
      requireCalls.push(name);
      throw new Error(`unexpected require("${name}") in sandbox`);
    },
    cf: {
      kvs() {
        return Promise.resolve({
          get(key: string) {
            getCalls.push(key);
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
    filename: "generated-raster-viewer-request.js",
  });
  const sandboxWithHandler = sandbox as unknown as {
    handler?: (event: unknown) => unknown;
  };
  if (typeof sandboxWithHandler.handler !== "function") {
    throw new Error("handler() must be defined by the generated code");
  }
  return {
    handler: sandboxWithHandler.handler,
    selectCalls,
    getCalls,
    requireCalls,
  };
}

function makeEvent(method: string, uri: string) {
  return {
    request: { method, uri, querystring: {}, headers: {} },
  };
}

describe("generated (compacted) raster-viewer-request code", () => {
  it("matches every edge/test/raster-cases.js outcome, with no KeyValueStore lookup or origin selection", async () => {
    const { handler, selectCalls, getCalls, requireCalls } = loadGenerated();
    for (const [description, uri, expected] of CASES) {
      const result = (await handler(makeEvent("GET", uri))) as Record<
        string,
        unknown
      >;
      if (typeof expected === "number") {
        expect(result.statusCode).toBe(expected);
      } else {
        expect(result.statusCode).toBeUndefined();
        expect(result.uri).toBe(expected);
      }
      void description;
    }
    expect(selectCalls).toEqual([]);
    expect(getCalls).toEqual([]);
    expect(requireCalls).toEqual([]);
  });

  it("keeps at least RASTER_MIN_HEADROOM_BYTES of headroom under EDGE_CODE_LIMIT_BYTES", () => {
    const code = rasterViewerRequestCode();
    const size = Buffer.byteLength(code, "utf8");
    expect(EDGE_CODE_LIMIT_BYTES - size).toBeGreaterThanOrEqual(
      RASTER_MIN_HEADROOM_BYTES,
    );
  });
});
