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
          get(_key: string) {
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

  it("keeps at least 1024 bytes of headroom under EDGE_CODE_LIMIT_BYTES at six worst-case regions", () => {
    const code = viewerRequestCode({
      regions: WORST_CASE_SIX_REGIONS,
      routing: "on",
    });
    const size = Buffer.byteLength(code, "utf8");
    expect(EDGE_CODE_LIMIT_BYTES - size).toBeGreaterThanOrEqual(1024);
  });
});
