// Invariant checks over every committed style's `layout["text-field"]`
// expressions, independent of `node validate-styles.mjs`'s spec-conformance
// pass. These exist because PR #67 shipped green against a test that got
// three things wrong (docs/superpowers/specs/2026-12-18-fonts-and-openlayers-
// handoff.md §1.6), all of which would otherwise let a broken text-field
// through silently:
//
//   1. Wrong argument slot. createPropertyExpression's real signature is
//      (expression, rootKey, propertySpec, globalState) in both v26.11.0 and
//      v27.x. Passing the property spec as the second argument (instead of
//      the third) lands it in `rootKey` and leaves `propertySpec`
//      `undefined`, which silently skips the `formatted` coercion AND the
//      zoom-curve check -- exactly the checks meant to catch a bad
//      transform. Call it with all three positional arguments in the right
//      order.
//   2. Array.isArray trap. `field[0] !== "to-string"` on a plain string
//      text-field indexes the string's first *character* ("name"[0] is
//      "n"), not an expression operator. Every helper below guards
//      Array.isArray(field) before indexing into it.
//   3. Assert invariants, not spelling. Don't assert how an expression is
//      written (e.g. that it starts with "to-string") -- assert what must
//      be true of any correct expression: it compiles, and ["zoom"] is used
//      only where the spec allows it.
//
// Two invariants, over every layer in every committed style:
//   (a) every layout["text-field"] expression compiles via the real style
//       spec (createPropertyExpression against v8.layout_symbol["text-field"])
//       without error, and evaluates without throwing;
//   (b) ["zoom"] appears nowhere except as the direct input of a
//       **top-level** step/interpolate/interpolate-hcl/interpolate-lab --
//       the spec permits ["zoom"] only there. A `to-string` (or any other)
//       wrapper around a whole zoom-curve text-field buries the curve and
//       invalidates the document (this is the places_region regression
//       #67 shipped and then had to fix -- see the handoff, Part 1).
import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { createPropertyExpression, v8 } from "@maplibre/maplibre-gl-style-spec";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const STYLES_DIR = path.join(__dirname, "styles");
const TEXT_FIELD_SPEC = v8.layout_symbol["text-field"];

const ZOOM_CURVE_OPS = new Set(["step", "interpolate", "interpolate-hcl", "interpolate-lab"]);

function isZoomRef(node) {
  return Array.isArray(node) && node.length === 1 && node[0] === "zoom";
}

function isZoomCurve(node) {
  return Array.isArray(node) && ZOOM_CURVE_OPS.has(node[0]) && isZoomRef(node[1]);
}

/** Every place `["zoom"]` appears in `root` that is NOT the direct input of
 * a step/interpolate expression sitting at the top of `root` itself. Walks
 * by shape, never by layer id or op name alone, per the handoff's
 * detect-by-shape guidance (§1.5): a zoom curve is only safe to recurse into
 * at its own top level; the same curve one level deeper is the bug. */
function findBadZoomUsage(root) {
  const violations = [];
  function walk(node, isTopLevel) {
    if (!Array.isArray(node)) return;
    if (isZoomCurve(node)) {
      if (!isTopLevel) violations.push(node);
      // node[1] is just ["zoom"] itself -- already accounted for. Walk the
      // stop/output positions (index 2+), which are no longer top-level.
      for (let i = 2; i < node.length; i += 1) walk(node[i], false);
      return;
    }
    if (isZoomRef(node)) {
      violations.push(node);
      return;
    }
    for (const child of node) walk(child, false);
  }
  walk(root, true);
  return violations;
}

async function loadStyles() {
  const files = (await readdir(STYLES_DIR)).filter((f) => f.endsWith(".json")).sort();
  const styles = [];
  for (const file of files) {
    const document = JSON.parse(await readFile(path.join(STYLES_DIR, file), "utf-8"));
    styles.push({ file, document });
  }
  return styles;
}

/** Every `{style file, layer id, text-field}` triple across the committed
 * styles whose layout carries a `text-field`. Trap #2 guard: a plain-string
 * text-field is a perfectly legal expression (the spec's `string` shorthand)
 * and must not be treated as an array. */
function* textFieldLayers(styles) {
  for (const { file, document } of styles) {
    for (const [index, layer] of (document.layers ?? []).entries()) {
      const field = layer.layout?.["text-field"];
      if (field === undefined) continue;
      yield { file, layerId: layer.id, index, field };
    }
  }
}

test("every committed style's text-field expressions compile against the real style spec", async () => {
  const styles = await loadStyles();
  assert.ok(styles.length > 0, "expected at least one style under basemaps/styles/");
  const failures = [];
  for (const { file, layerId, index, field } of textFieldLayers(styles)) {
    const rootKey = `layers[${index}].layout.text-field`;
    // Correct argument order (trap #1): expression, rootKey, propertySpec.
    const compiled = createPropertyExpression(field, rootKey, TEXT_FIELD_SPEC);
    if (compiled.result !== "success") {
      failures.push(`${file} ${layerId}: ${compiled.value.map((e) => e.message).join("; ")}`);
      continue;
    }
    // Compiling isn't enough on its own -- evaluate it too, across a spread
    // of zooms, with a minimal feature so ["get", ...] arms resolve.
    const feature = { type: 1, properties: { name: "Delhi", "pgf:name": "दिल्ली", script: "Devanagari" } };
    for (const zoom of [0, 4, 6, 8, 10, 12, 14, 16]) {
      try {
        compiled.value.evaluate({ zoom }, feature);
      } catch (error) {
        failures.push(`${file} ${layerId} @z${zoom}: ${error.message}`);
      }
    }
  }
  assert.deepEqual(failures, []);
});

test('["zoom"] appears only as the input of a top-level step/interpolate in every text-field', async () => {
  const styles = await loadStyles();
  const violations = [];
  for (const { file, layerId, field } of textFieldLayers(styles)) {
    if (!Array.isArray(field)) continue; // trap #2: a plain string has no zoom refs to find
    for (const bad of findBadZoomUsage(field)) {
      violations.push(`${file} ${layerId}: ${JSON.stringify(bad)}`);
    }
  }
  assert.deepEqual(violations, []);
});

test("findBadZoomUsage sanity: a top-level step curve is fine, the same curve nested is not", () => {
  const topLevel = ["step", ["zoom"], ["to-string", ["get", "name"]], 6, ["get", "name"]];
  assert.deepEqual(findBadZoomUsage(topLevel), []);

  const nested = ["to-string", ["step", ["zoom"], ["get", "name"], 6, ["get", "name"]]];
  assert.equal(findBadZoomUsage(nested).length, 1);

  const bareZoomRef = ["case", ["==", ["zoom"], 5], "a", "b"];
  assert.equal(findBadZoomUsage(bareZoomRef).length, 1);
});
