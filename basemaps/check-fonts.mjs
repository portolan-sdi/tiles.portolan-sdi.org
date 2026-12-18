#!/usr/bin/env node
// Glyph-coverage check: every `text-font` name that appears anywhere in the
// committed styles must map, through the edge's aliasing, to a glyph
// family this service actually serves.
//
// Run with `node check-fonts.mjs [dir]`; `dir` defaults to
// `basemaps/styles/` next to this script. Exits non-zero (and lists the
// offending names) if any font name doesn't map to a known family.
//
// Why this exists: `edge/viewer-request.js`'s `fontFace()` (replicated
// below) resolves a requested stack to '<family> <cut>', where the family
// comes from its FONT_FAMILIES allowlist (anything unrecognised falls back
// to Noto Sans -- a missing glyph endpoint kills the server-side render
// worker, docs/plan.md:127). The edge can therefore name a family whose
// glyph PBFs were never fetched and served; a style referencing it would
// validate perfectly and render nothing. KNOWN_FAMILIES below is the
// inventory of what is actually served; extend it only in the same change
// that really fetches and publishes a family's glyph directories, and keep
// FONT_FAMILIES/fontFace in lockstep with edge/viewer-request.js.
//
// docs/superpowers/specs/2026-12-18-fonts-and-openlayers-handoff.md §3.2
// calls this out as the real safety net the spec validator can't provide:
// a style can reference a nonexistent fontstack and still validate
// perfectly against the MapLibre style spec.

import { readFile, readdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// The glyph families this service currently fetches and serves (see
// basemaps/fetch-assets.sh and basemaps/README.md). Every family
// `fontFace()` can return must appear here. Font work that adds a new
// typeface extends this constant (and, in the same change, actually fetches
// its glyph PBFs and updates `fontFace()` to resolve to it) -- that's the
// single place to extend, by design.
export const KNOWN_FAMILIES = [
  "Noto Sans Regular",
  "Noto Sans Medium",
  "Noto Sans Italic",
  // Built and published by basemaps/build-fonts.mjs (sync.yml's "Build
  // hosted font glyphs" step), composited over the served Noto stacks.
  "Red Hat Text Regular",
  "Red Hat Text Medium",
  "Red Hat Text Italic",
  "Nunito Regular",
  "Nunito Medium",
  "Nunito Italic",
  "Inter Regular",
  "Inter Medium",
  "Inter Italic",
  "Fira Sans Regular",
  "Fira Sans Medium",
  "Fira Sans Italic",
  "PT Sans Regular",
  "PT Sans Medium",
  "PT Sans Italic",
  "Montserrat Regular",
  "Montserrat Medium",
  "Montserrat Italic",
];

// Replica of `FONT_FAMILIES` + `fontFace()` in edge/viewer-request.js.
// Kept as a deliberate copy, not an import: that file is a CloudFront
// Function (plain script, no module system, and a hard generated-code byte
// budget -- infra/test/edge-code-generated.test.ts -- that a build-time
// import would disturb). If you change edge/viewer-request.js's
// FONT_FAMILIES or fontFace, change these too, in the same commit.
export const FONT_FAMILIES = ["Red Hat Text", "Nunito", "Inter", "Fira Sans", "PT Sans", "Montserrat"];

export function fontFace(decodedStack) {
  const first = decodedStack.split(",")[0].trim().toLowerCase();
  const cut =
    first.indexOf("italic") !== -1 || first.indexOf("oblique") !== -1
      ? " Italic"
      : first.indexOf("bold") !== -1 ||
          first.indexOf("medium") !== -1 ||
          first.indexOf("semibold") !== -1 ||
          first.indexOf("black") !== -1 ||
          first.indexOf("heavy") !== -1
        ? " Medium"
        : " Regular";
  for (const family of FONT_FAMILIES) {
    if (first.indexOf(family.toLowerCase()) === 0) return family + cut;
  }
  return "Noto Sans" + cut;
}

/** `["literal", [...strings]]` anywhere under `node`. This is the ONLY
 * shape a fontstack takes once it's nested inside a data-driven expression
 * (the `case`/`match` arms nested inside a `format` section's options
 * object use `["literal", ["Family Name"]]` -- see
 * @protomaps/basemaps/src/language.ts `get_name_block`, and the handoff's
 * §2.3/§2.6). Deliberately narrower than "array of all strings": a
 * condition like `["==", ["get", "script"], "Devanagari"]` contains
 * `["get", "script"]`, which is an array of two strings but not a
 * fontstack, so recursing with that broader test produces false positives. */
function literalFontNames(node, names) {
  if (!Array.isArray(node)) return;
  if (node[0] === "literal" && Array.isArray(node[1])) {
    for (const name of node[1]) if (typeof name === "string") names.add(name);
    return;
  }
  for (const child of node) literalFontNames(child, names);
}

/** Font names referenced by a single `text-font` value: either the plain
 * `["Family Name", ...]` shorthand -- which, as the *direct* value of a
 * `text-font` key, is always a flat array of strings with no further
 * expression nesting -- or a data-driven expression, in which case every
 * fontstack inside it is `["literal", [...]]`-wrapped (see
 * `literalFontNames`). The "flat array of strings" test is applied ONLY at
 * this top level, once, specifically because it is not safe to apply
 * recursively (see `literalFontNames`'s doc). */
function fontNamesFromTextFontValue(value, names) {
  if (!Array.isArray(value)) return;
  if (value.length > 0 && value.every((el) => typeof el === "string")) {
    for (const name of value) names.add(name);
    return;
  }
  literalFontNames(value, names);
}

/** Every font name referenced anywhere in `document` -- top-level
 * `layout["text-font"]` on symbol layers, and the per-script arms nested
 * inside `format` expressions in `text-field` (handoff §2.3: these carry
 * their own `text-font` key in the format section's options object, so a
 * generic "find every `text-font` key, at any depth" walk catches both
 * without needing to know the spec's exact nesting shape). */
export function collectFontNames(document) {
  const names = new Set();
  function walk(node) {
    if (Array.isArray(node)) {
      for (const child of node) walk(child);
    } else if (node && typeof node === "object") {
      for (const [key, value] of Object.entries(node)) {
        if (key === "text-font") fontNamesFromTextFontValue(value, names);
        else walk(value);
      }
    }
  }
  walk(document);
  return names;
}

/** Collect every font name across every `*.json` style in `dir`, map each
 * through the edge's aliasing, and report any that land outside
 * KNOWN_FAMILIES. */
export async function checkFontsDir(dir) {
  const files = (await readdir(dir)).filter((f) => f.endsWith(".json")).sort();
  const byFile = [];
  const allNames = new Set();
  for (const file of files) {
    const document = JSON.parse(await readFile(path.join(dir, file), "utf-8"));
    const names = collectFontNames(document);
    byFile.push({ file, names: [...names].sort() });
    for (const name of names) allNames.add(name);
  }
  const unmapped = [];
  for (const name of allNames) {
    const mapped = fontFace(name);
    if (!KNOWN_FAMILIES.includes(mapped)) unmapped.push({ name, mapped });
  }
  return { files, byFile, allNames: [...allNames].sort(), unmapped };
}

async function main() {
  const dir = path.resolve(process.argv[2] ?? path.join(__dirname, "styles"));
  const { files, allNames, unmapped } = await checkFontsDir(dir);
  for (const { name, mapped } of unmapped) {
    console.error(`font "${name}" maps to "${mapped}", which is not a served family`);
  }
  console.log(
    `${allNames.length} distinct font name(s) across ${files.length} style(s), ` +
      `${unmapped.length} unmapped`,
  );
  if (unmapped.length > 0) process.exitCode = 1;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  await main();
}
