import {
  EDGE_CODE_LIMIT_BYTES,
  rasterViewerRequestCode,
} from "../lib/edge-code";

// Unit tests for the generator of the SECOND, independent viewer-request
// function (docs/contracts.md §5's "second viewer-request function"
// subsection, phase 3): attached only to the /raster/* cache behaviour,
// checked against its own 10,240-byte budget, with no ROUTING marker to
// inject (no KeyValueStore lookup, no per-deploy state at all).

describe("rasterViewerRequestCode", () => {
  it("keeps the import on the first line", () => {
    const code = rasterViewerRequestCode();
    expect(code.split("\n")[0]).toBe("import cf from 'cloudfront';");
  });

  it("stays under the 10 KB CloudFront Functions limit", () => {
    const code = rasterViewerRequestCode();
    const size = Buffer.byteLength(code, "utf8");
    expect(size).toBeLessThan(EDGE_CODE_LIMIT_BYTES);
  });

  // Printed on every run, same convention as viewerRequestCode's own test,
  // so a future task touching /raster can record the measured number.
  it("prints the generated size", () => {
    const code = rasterViewerRequestCode();
    console.log(
      `generated raster edge bytes: ${Buffer.byteLength(code, "utf8")}`,
    );
  });

  describe("compact()'s whitespace pass", () => {
    const code = rasterViewerRequestCode();
    const lines = code.split("\n");

    it("strips leading indentation from every line", () => {
      for (const line of lines) {
        expect(line.startsWith(" ")).toBe(false);
      }
    });

    it("collapses internal runs of 2+ spaces outside string/regex literals", () => {
      for (const line of lines) {
        const withoutLiterals = line.replace(
          /'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|\/(?:[^/\\]|\\.)*\//g,
          "x",
        );
        expect(withoutLiterals).not.toMatch(/ {2,}/);
      }
    });

    it("strips every comment and blank line", () => {
      for (const line of lines) {
        expect(line.trimStart().startsWith("//")).toBe(false);
        expect(line.trim()).not.toBe("");
      }
    });
  });
});
