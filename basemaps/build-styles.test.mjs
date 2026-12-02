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
