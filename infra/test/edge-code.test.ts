import {
  EDGE_CODE_LIMIT_BYTES,
  injectRouting,
  viewerRequestCode,
} from "../lib/edge-code";

// Six regions, each passing config.ts's GATEWAY_REGION_RE and longer than a
// typical region name, to measure the worst case rather than an arbitrary
// one -- the maximum MAX_GATEWAY_REGIONS count (infra config) with the
// longest plausible names.
const sixWorstCaseRegions = [
  "us-west-2",
  "ap-southeast-4",
  "us-gov-west-1",
  "ap-northeast-3",
  "eu-central-2",
  "me-central-1",
];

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
    const size = Buffer.byteLength(code, "utf8");
    expect(size).toBeLessThan(EDGE_CODE_LIMIT_BYTES);
  });

  it("stays under the 10 KB limit at the maximum region count with the longest plausible region names", () => {
    const code = viewerRequestCode({ regions: sixWorstCaseRegions, routing: "on" });
    const size = Buffer.byteLength(code, "utf8");
    expect(size).toBeLessThan(EDGE_CODE_LIMIT_BYTES);
  });

  // Printed on every run so a task that adds a route can record the
  // measured number in its commit message -- the delta is what the next
  // task's size budget (and the hard-gate task after it) is checked against.
  it("prints and bounds the generated size at the maximum region count", () => {
    const code = viewerRequestCode({ regions: sixWorstCaseRegions, routing: "on" });
    console.log(`generated edge bytes: ${Buffer.byteLength(code, "utf8")}`);
    expect(Buffer.byteLength(code, "utf8")).toBeLessThan(EDGE_CODE_LIMIT_BYTES);
  });
});

describe("injectRouting", () => {
  // Marker-missing/duplicated behaviour is tested here with in-memory
  // strings, never by writing under edge/ -- that directory holds the
  // live function's source, and a test must not mutate it (a killed run
  // could leave the real function's deployed source replaced by a stub).
  it("throws when the marker line is missing", () => {
    expect(() =>
      injectRouting(
        "import cf from 'cloudfront';\nfunction handler(e) { return e.request; }\n",
        { regions: ["us-west-2"], routing: "off" },
      ),
    ).toThrow(/exactly one line matching/);
  });

  it("throws when the marker line is duplicated", () => {
    expect(() =>
      injectRouting(
        "import cf from 'cloudfront';\nvar ROUTING = {};\nvar ROUTING = {};\n",
        { regions: ["us-west-2"], routing: "off" },
      ),
    ).toThrow(/exactly one line matching/);
  });
});
