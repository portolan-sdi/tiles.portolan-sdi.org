// Tests for check-fonts.mjs's glyph-coverage check (see that file's header
// for why it exists and why it passes trivially today).
import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { KNOWN_FAMILIES, checkFontsDir, collectFontNames, fontFace } from "./check-fonts.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

test("fontFace replica matches the edge's weight/style aliasing", () => {
  assert.equal(fontFace("Noto Sans Regular"), "Noto Sans Regular");
  assert.equal(fontFace("Noto Sans Medium"), "Noto Sans Medium");
  assert.equal(fontFace("Noto Sans Italic"), "Noto Sans Italic");
  // The aliasing is total and name-blind: a made-up family resolves too.
  assert.equal(fontFace("Totally Fake Font"), "Noto Sans Regular");
  assert.equal(fontFace("Red Hat Display Medium"), "Noto Sans Medium");
  assert.equal(fontFace("Nonsense Italic"), "Noto Sans Italic");
  assert.equal(fontFace("Noto Sans Devanagari Regular v1"), "Noto Sans Regular");
});

test("collectFontNames finds both the top-level and format-nested text-font arms", () => {
  const document = {
    layers: [
      { id: "a", layout: { "text-font": ["Noto Sans Italic"] } },
      {
        id: "b",
        layout: {
          "text-field": [
            "format",
            ["get", "name"],
            {
              "text-font": [
                "case",
                ["==", ["get", "script"], "Devanagari"],
                ["literal", ["Noto Sans Devanagari Regular v1"]],
                ["literal", ["Noto Sans Regular"]],
              ],
            },
          ],
        },
      },
    ],
  };
  const names = collectFontNames(document);
  assert.deepEqual(
    [...names].sort(),
    ["Noto Sans Devanagari Regular v1", "Noto Sans Italic", "Noto Sans Regular"].sort(),
  );
});

test("collectFontNames does not mistake a get/case condition for a fontstack", () => {
  // Regression guard: ["get", "script"] is an array of two strings, same
  // shape as a two-member fontstack fallback list, but it is a condition,
  // not a font name. literalFontNames's narrower ["literal", [...]] test
  // must be used once we're inside a nested expression.
  const document = {
    layers: [
      {
        id: "a",
        layout: {
          "text-font": [
            "case",
            ["==", ["get", "script"], "Devanagari"],
            ["literal", ["Noto Sans Devanagari Regular v1"]],
            ["literal", ["Noto Sans Regular"]],
          ],
        },
      },
    ],
  };
  const names = collectFontNames(document);
  assert.deepEqual([...names].sort(), ["Noto Sans Devanagari Regular v1", "Noto Sans Regular"]);
});

test("every font name across the committed styles maps to a served family", async () => {
  const { files, allNames, unmapped } = await checkFontsDir(path.join(__dirname, "styles"));
  assert.ok(files.length > 0);
  assert.ok(allNames.length > 0, "expected at least one text-font reference");
  for (const name of allNames) {
    assert.ok(
      KNOWN_FAMILIES.includes(fontFace(name)),
      `"${name}" maps to "${fontFace(name)}", which is not in KNOWN_FAMILIES`,
    );
  }
  assert.deepEqual(unmapped, []);
});
