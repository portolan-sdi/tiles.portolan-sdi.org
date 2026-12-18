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
// The change rests on one claim: wrapping a generated text-field in
// `to-string` changes the type OpenLayers sees without changing the text a
// reader sees. These evaluate the real upstream expressions both ways and
// compare, so an upstream release that starts encoding something in the
// Formatted sections themselves (rather than in their text) fails here
// instead of silently dropping it from every published style.
import { layers, namedFlavor } from "@protomaps/basemaps";
import { createExpression, v8 } from "@maplibre/maplibre-gl-style-spec";
import { withStringTextFields } from "./build-styles.mjs";

const TEXT_FIELD_SPEC = {
  type: "formatted",
  "property-type": "data-driven",
  expression: { interpolated: false, parameters: ["zoom", "feature"] },
};

const GENERATED = layers("protomaps", namedFlavor("light"), { lang: "en" });

// Property sets that reach the branches the generator actually distinguishes:
// a plain Latin name, a feature with a second name, and a non-Latin feature
// with a script-specific font arm.
const FEATURES = [
  { name: "Rue de Rivoli", "name:en": "Rue de Rivoli" },
  { name: "Rue A", name2: "Rue B", "name:en": "St A" },
  { name: "दिल्ली", script: "Devanagari", "name:en": "Delhi" },
  { shield_text: 95, addr_housenumber: 12 },
  {},
];

function evaluate(expression, properties) {
  const compiled = createExpression(expression, TEXT_FIELD_SPEC);
  assert.equal(compiled.result, "success", `could not compile: ${JSON.stringify(expression)}`);
  return compiled.value.evaluate({ zoom: 14 }, { properties });
}

test("withStringTextFields wraps every generated symbol text-field", () => {
  const wrapped = withStringTextFields(GENERATED);
  const unwrapped = wrapped
    .filter((l) => l.type === "symbol" && l.layout?.["text-field"] !== undefined)
    .filter((l) => l.layout["text-field"][0] !== "to-string")
    .map((l) => l.id);
  assert.deepEqual(unwrapped, []);
});

test("withStringTextFields leaves every other layer untouched", () => {
  const before = GENERATED.filter((l) => l.type !== "symbol");
  const after = withStringTextFields(GENERATED).filter((l) => l.type !== "symbol");
  assert.deepEqual(after, before);
});

test("withStringTextFields produces text OpenLayers can split", () => {
  // The actual crash: ol-mapbox-style calls .split('\n') on the evaluated
  // value, and a Formatted object has no .split. Anything but a string here
  // takes down the whole render loop, not just this label.
  for (const layer of withStringTextFields(GENERATED)) {
    if (layer.type !== "symbol" || layer.layout?.["text-field"] === undefined) continue;
    for (const properties of FEATURES) {
      const value = evaluate(layer.layout["text-field"], properties);
      assert.equal(typeof value, "string", `${layer.id} did not evaluate to a string`);
    }
  }
});

test("withStringTextFields preserves the text, newlines included", () => {
  const wrapped = new Map(withStringTextFields(GENERATED).map((l) => [l.id, l]));
  for (const layer of GENERATED) {
    if (layer.type !== "symbol" || layer.layout?.["text-field"] === undefined) continue;
    for (const properties of FEATURES) {
      const before = evaluate(layer.layout["text-field"], properties);
      const after = evaluate(wrapped.get(layer.id).layout["text-field"], properties);
      // A field with nothing to say evaluates to null unwrapped and to the
      // empty string wrapped, because that is what `to-string` does with
      // null. Both draw no label, so the two agree on what a reader sees.
      const expected = before === null ? "" : String(before);
      assert.equal(after, expected, `${layer.id} changed its text`);
    }
  }
});

test("withStringTextFields keeps a bilingual label on two lines", () => {
  // Guards the specific thing to-string could plausibly have cost: the
  // newline between the English name and the local-script one.
  const roads = withStringTextFields(GENERATED).find((l) => l.id === "roads_labels_major");
  const text = evaluate(roads.layout["text-field"], {
    name: "दिल्ली",
    script: "Devanagari",
    "name:en": "Delhi",
  });
  assert.equal(text, "Delhi\nदिल्ली");
});

test("withStringTextFields stringifies the numeric shield and address fields", () => {
  // These two read tile properties that are numbers, so they were broken for
  // OpenLayers independently of the format expressions.
  const wrapped = new Map(withStringTextFields(GENERATED).map((l) => [l.id, l]));
  for (const [id, properties, expected] of [
    ["roads_shields", { shield_text: 95 }, "95"],
    ["address_label", { addr_housenumber: 12 }, "12"],
  ]) {
    assert.ok(wrapped.has(id), `${id} is the layer this case pins`);
    assert.equal(evaluate(wrapped.get(id).layout["text-field"], properties), expected);
  }
});

test("withStringTextFields does not nest a second to-string", () => {
  const once = withStringTextFields(GENERATED);
  assert.deepEqual(withStringTextFields(once), once);
});
