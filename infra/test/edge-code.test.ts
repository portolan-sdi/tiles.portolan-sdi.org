import * as fs from "node:fs";
import * as path from "node:path";
import { EDGE_CODE_LIMIT_BYTES, viewerRequestCode } from "../lib/edge-code";

// viewerRequestCode's source path is fixed (not an injectable parameter --
// see its own doc comment), so a "feed it a temp file" test has to
// temporarily replace the real edge/viewer-request.js and restore it
// afterward, rather than redirect the read.
const EDGE_SOURCE_PATH = path.join(
  __dirname,
  "..",
  "..",
  "edge",
  "viewer-request.js",
);

describe("viewerRequestCode", () => {
  it("injects only the non-home regions", () => {
    const code = viewerRequestCode({
      regions: ["us-west-2", "eu-central-1"],
      routing: "on",
    });
    expect(code).toContain('"eu-central-1":1');
    expect(code).not.toContain('"us-west-2"');
  });

  it("sets enabled from gatewayRouting", () => {
    const on = viewerRequestCode({ regions: ["us-west-2"], routing: "on" });
    const off = viewerRequestCode({ regions: ["us-west-2"], routing: "off" });
    expect(on).toContain('"enabled":true');
    expect(off).toContain('"enabled":false');
  });

  it("keeps the import on the first line", () => {
    const code = viewerRequestCode({ regions: ["us-west-2"], routing: "off" });
    expect(code.split("\n")[0]).toBe("import cf from 'cloudfront';");
  });

  it("stays under the 10 KB limit at the maximum region count", () => {
    const regions = [
      "us-west-2",
      "eu-central-1",
      "ap-southeast-1",
      "eu-west-1",
      "sa-east-1",
      "me-central-1",
    ];
    const code = viewerRequestCode({ regions, routing: "on" });
    expect(Buffer.byteLength(code, "utf8")).toBeLessThan(EDGE_CODE_LIMIT_BYTES);
  });

  it("throws when the marker line is missing or duplicated", () => {
    const original = fs.readFileSync(EDGE_SOURCE_PATH, "utf8");
    try {
      fs.writeFileSync(
        EDGE_SOURCE_PATH,
        "import cf from 'cloudfront';\nfunction handler(e) { return e.request; }\n",
      );
      expect(() =>
        viewerRequestCode({ regions: ["us-west-2"], routing: "off" }),
      ).toThrow(/exactly one line matching/);

      fs.writeFileSync(
        EDGE_SOURCE_PATH,
        "import cf from 'cloudfront';\nvar ROUTING = {};\nvar ROUTING = {};\n",
      );
      expect(() =>
        viewerRequestCode({ regions: ["us-west-2"], routing: "off" }),
      ).toThrow(/exactly one line matching/);
    } finally {
      fs.writeFileSync(EDGE_SOURCE_PATH, original);
    }
  });
});
