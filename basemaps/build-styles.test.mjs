// Unit tests for build-styles.mjs's findForeignUrls (task 8 review finding:
// the "no foreign URL" backstop must check object keys as well as values).
// Uses Node's built-in test runner (node:test) -- no extra dependency, no
// network. Run with `node --test` (see package.json's "test" script).
import assert from "node:assert/strict";
import { test } from "node:test";
import { PUBLIC_BASE, findForeignUrls } from "./build-styles.mjs";

const PUBLIC_HOST = new URL(PUBLIC_BASE).host;

test("findForeignUrls ignores vector-tile field-reference strings", () => {
  const found = findForeignUrls({ get: ["get", "pgf:name"], other: "name:en" });
  assert.deepEqual(found, []);
});

test("findForeignUrls allows the service's own URL", () => {
  const found = findForeignUrls({ url: `${PUBLIC_BASE}/basemaps/protomaps.json` });
  assert.deepEqual(found, []);
});

test("findForeignUrls reports a foreign URL used as a value", () => {
  const found = findForeignUrls({ url: "https://evil.example.com/x" });
  assert.deepEqual(found, ["https://evil.example.com/x"]);
});

test("findForeignUrls reports a URL-shaped source key", () => {
  const found = findForeignUrls({
    sources: { "https://evil.example.com/x": { type: "vector" } },
  });
  assert.deepEqual(found, ["https://evil.example.com/x"]);
});

test("findForeignUrls reports a URL-shaped nested paint key", () => {
  const found = findForeignUrls({ layers: [{ paint: { "https://evil.example.com/y": "red" } }] });
  assert.deepEqual(found, ["https://evil.example.com/y"]);
});

test("findForeignUrls reports a dangerous scheme regardless of host", () => {
  const found = findForeignUrls({ url: "javascript:alert(1)" });
  assert.deepEqual(found, ["javascript:alert(1)"]);
});

// --- withStringTextFields -------------------------------------------------
// The change rests on one claim: collapsing a generated text-field to a
// single-section Formatted changes what OpenLayers sees without changing the
// text a reader sees. These evaluate the real upstream expressions both ways
// and compare, so an upstream release that starts encoding something in the
// Formatted sections themselves (rather than in their text) fails here
// instead of silently dropping it from every published style.
//
// `createPropertyExpression` is used rather than `createExpression`, and with
// the real `v8.layout_symbol["text-field"]` spec rather than a hand-written
// stand-in. Both matter. The signature is `(expression, rootKey,
// propertySpec, globalState)`, so a spec passed third-from-left lands in
// `rootKey` and leaves `propertySpec` undefined -- which skips the
// `formatted` coercion AND the zoom-curve check, the exact check that catches
// a `to-string` wrapped around a top-level `["step", ["zoom"], ...]`. An
// earlier version of this file did that, and shipped an invalid document
// green.
//
// The pin is 26.11.0 rather than the newest 27.x on purpose: it is the major
// `ol-mapbox-style` 13.11.0 resolves for itself (`^26.4.1`), so these tests
// reason about the same coercion and validation semantics the renderer this
// change is for actually runs. Both majors behave identically on everything
// checked here (same signature, same zoom-curve finding).
import { layers, namedFlavor } from "@protomaps/basemaps";
import { createPropertyExpression, v8 } from "@maplibre/maplibre-gl-style-spec";
import { validateStyleMin } from "@maplibre/maplibre-gl-style-spec";
import { withStringTextFields } from "./build-styles.mjs";

const TEXT_FIELD_SPEC = v8.layout_symbol["text-field"];

const GENERATED = layers("protomaps", namedFlavor("light"), { lang: "en" });

// Property sets that reach the branches the generator actually distinguishes:
// a plain Latin name, a feature with a second name, a non-Latin feature with
// a script-specific font arm, the two numeric fields, a region with a `ref`
// (which is the only thing `places_region` draws below zoom 6), and nothing.
const FEATURES = [
  { name: "Rue de Rivoli", "name:en": "Rue de Rivoli" },
  { name: "Rue A", name2: "Rue B", "name:en": "St A" },
  { name: "दिल्ली", script: "Devanagari", "name:en": "Delhi" },
  { shield_text: 95, addr_housenumber: 12 },
  { name: "California", "name:en": "California", ref: "CA", "ref:en": "CA" },
  {},
];

// `places_region` switches its whole text-field at zoom 6, so a single zoom
// cannot exercise both arms. These straddle that step and the minzooms of the
// label layers either side of it.
const ZOOMS = [0, 3, 5, 6, 7, 11, 14, 18];

function compile(expression, id) {
  const compiled = createPropertyExpression(
    expression,
    `layers[${id}].layout.text-field`,
    TEXT_FIELD_SPEC,
  );
  assert.equal(
    compiled.result,
    "success",
    `could not compile ${id}: ${JSON.stringify(compiled.value)}`,
  );
  return compiled;
}

/** The evaluated text of `expression` for `properties` at `zoom`, plus how
 * many Formatted sections it came in. A field with nothing to say evaluates
 * to null, which draws no label; report it as the empty string in zero
 * sections so the two sides of the comparison can agree. */
function evaluate(expression, properties, zoom, id = "x") {
  const value = compile(expression, id).value.evaluate(
    { zoom },
    { properties },
  );
  if (value === null || value === undefined) return { text: "", sections: 0 };
  assert.ok(
    Array.isArray(value.sections),
    `${id} did not evaluate to a Formatted: ${typeof value}`,
  );
  return { text: value.toString(), sections: value.sections.length };
}

function* symbolTextFields(layerList) {
  for (const layer of layerList) {
    const field = layer.layout?.["text-field"];
    if (layer.type !== "symbol" || field === undefined) continue;
    yield [layer, field];
  }
}

test("withStringTextFields wraps every generated symbol text-field", () => {
  // `Array.isArray` first: a text-field can legitimately be a plain string,
  // and `"name"[0]` is `"n"`, not a missing operator -- indexing without the
  // guard quietly compares a character and reports nothing.
  const isWrapped = (field) =>
    typeof field === "string" ||
    (Array.isArray(field) && field[0] === "to-string");
  // `places_region`'s field is a top-level `["step", ["zoom"], ...]`, which
  // must stay at the top level (the style spec forbids `["zoom"]` anywhere
  // else), so each of its output branches is wrapped instead of the curve.
  const isWrappedCurve = (field) =>
    Array.isArray(field) &&
    field[0] === "step" &&
    Array.isArray(field[1]) &&
    field[1][0] === "zoom" &&
    field.slice(2).filter((_, i) => i % 2 === 0).every(isWrapped);
  const unwrapped = [...symbolTextFields(withStringTextFields(GENERATED))]
    .filter(([, field]) => !isWrapped(field) && !isWrappedCurve(field))
    .map(([layer]) => layer.id);
  assert.deepEqual(unwrapped, []);
});

test("withStringTextFields leaves every other layer untouched", () => {
  const before = GENERATED.filter((l) => l.type !== "symbol");
  const after = withStringTextFields(GENERATED).filter((l) => l.type !== "symbol");
  assert.deepEqual(after, before);
});

test("withStringTextFields produces a single-section Formatted", () => {
  // The actual crash: ol-mapbox-style turns a multi-section Formatted into
  // an OpenLayers rich-text array, and the text-on-path renderer that
  // `symbol-placement: line` layers use cannot take an array. A
  // single-section Formatted takes the `toString()` path instead.
  for (const [layer, field] of symbolTextFields(withStringTextFields(GENERATED))) {
    for (const zoom of ZOOMS) {
      for (const properties of FEATURES) {
        const { sections } = evaluate(field, properties, zoom, layer.id);
        assert.ok(
          sections <= 1,
          `${layer.id} evaluated to ${sections} sections at zoom ${zoom}`,
        );
      }
    }
  }
});

test("withStringTextFields leaves at least one multi-section field behind to fix", () => {
  // Guards the test above against passing vacuously: if upstream ever stops
  // emitting multi-section `format` expressions, the transform is pointless
  // and this file should be revisited rather than quietly asserting nothing.
  const multi = new Set();
  for (const [layer, field] of symbolTextFields(GENERATED)) {
    for (const zoom of ZOOMS) {
      for (const properties of FEATURES) {
        if (evaluate(field, properties, zoom, layer.id).sections > 1) {
          multi.add(layer.id);
        }
      }
    }
  }
  assert.ok(multi.has("roads_labels_major"), `expected roads_labels_major among ${[...multi]}`);
  assert.ok(multi.size > 1, "expected several layers to need the transform");
});

test("withStringTextFields preserves the text, newlines included", () => {
  const wrapped = new Map(
    [...symbolTextFields(withStringTextFields(GENERATED))].map(([l, f]) => [l.id, f]),
  );
  for (const [layer, field] of symbolTextFields(GENERATED)) {
    for (const zoom of ZOOMS) {
      for (const properties of FEATURES) {
        const before = evaluate(field, properties, zoom, layer.id);
        const after = evaluate(wrapped.get(layer.id), properties, zoom, layer.id);
        assert.equal(
          after.text,
          before.text,
          `${layer.id} changed its text at zoom ${zoom} for ${JSON.stringify(properties)}`,
        );
      }
    }
  }
});

test("withStringTextFields keeps a bilingual label on two lines", () => {
  // Guards the specific thing the collapse could plausibly have cost: the
  // newline between the English name and the local-script one.
  const roads = withStringTextFields(GENERATED).find((l) => l.id === "roads_labels_major");
  const { text, sections } = evaluate(
    roads.layout["text-field"],
    { name: "दिल्ली", script: "Devanagari", "name:en": "Delhi" },
    14,
    "roads_labels_major",
  );
  assert.equal(text, "Delhi\nदिल्ली");
  assert.equal(sections, 1);
});

test("withStringTextFields keeps places_region's zoom curve at the top level", () => {
  // `["to-string", ["step", ["zoom"], ...]]` compiles, evaluates and looks
  // fine -- and is rejected outright by the style spec, which allows
  // `["zoom"]` only as the direct input of a TOP-LEVEL step or interpolate.
  // maplibre-gl validates by default and refuses to apply the style at all,
  // so this is the difference between a working map and a permanently blank
  // one. It is checked here as well as over the committed documents because
  // this is the layer that makes the distinction.
  const field = withStringTextFields(GENERATED).find(
    (l) => l.id === "places_region",
  ).layout["text-field"];
  assert.equal(field[0], "step");
  assert.deepEqual(field[1], ["zoom"]);
  // Still zoom-dependent AND feature-dependent after the transform.
  assert.equal(compile(field, "places_region").value.kind, "composite");
  // The below-zoom-6 arm is the `ref`, the above-6 arm the name.
  const properties = { name: "California", "name:en": "California", ref: "CA", "ref:en": "CA" };
  assert.equal(evaluate(field, properties, 5, "places_region").text, "CA");
  assert.equal(evaluate(field, properties, 7, "places_region").text, "California");
});

test("withStringTextFields leaves a style the spec accepts", () => {
  const style = {
    version: 8,
    sources: { protomaps: { type: "vector", url: `${PUBLIC_BASE}/basemaps/protomaps.json` } },
    glyphs: `${PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`,
    layers: withStringTextFields(GENERATED),
  };
  assert.deepEqual(validateStyleMin(style).map((e) => e.message), []);
});

test("withStringTextFields stringifies the numeric shield and address fields", () => {
  // These two read tile properties that are numbers. The spec coerces a
  // number to text on its own, so this is not what the transform is for --
  // but it pins that the transform does not break them.
  const wrapped = new Map(
    [...symbolTextFields(withStringTextFields(GENERATED))].map(([l, f]) => [l.id, f]),
  );
  for (const [id, properties, expected] of [
    ["roads_shields", { shield_text: 95 }, "95"],
    ["address_label", { addr_housenumber: 12 }, "12"],
  ]) {
    assert.ok(wrapped.has(id), `${id} is the layer this case pins`);
    assert.equal(evaluate(wrapped.get(id), properties, 14, id).text, expected);
  }
});

test("withStringTextFields does not nest a second to-string", () => {
  const once = withStringTextFields(GENERATED);
  assert.deepEqual(withStringTextFields(once), once);
});
