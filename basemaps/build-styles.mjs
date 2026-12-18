#!/usr/bin/env node
// Builds the MapLibre style documents served at
// `/basemaps/styles/{name}.json` (docs/contracts.md §2): five Protomaps
// flavors generated from `@protomaps/basemaps`, plus this service's own
// colour flavors over the same generator (basemaps/portolan-flavors.mjs).
// Run with `node build-styles.mjs [outDir]`; `outDir` defaults to
// `basemaps/styles/` next to this script (tests pass a scratch directory so
// a regeneration check never touches the committed output).
//
// Every published style is checked at the end: no string in the document may
// parse (via Node's URL parser) to a scheme/host other than
// `https://{PUBLIC_BASE host}` (task brief). A violation is reported and the
// script exits non-zero -- the same property sync/tests/test_basemaps_styles.py
// checks (independently, in Python) over the committed output.

import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { layers, namedFlavor } from "@protomaps/basemaps";
import { PORTOLAN_FLAVORS } from "./portolan-flavors.mjs";

export const PUBLIC_BASE = "https://tiles.portolan-sdi.org";
export const PUBLIC_HOST = new URL(PUBLIC_BASE).host;

const PROTOMAPS_FLAVORS = ["light", "dark", "white", "grayscale", "black"];
const PROTOMAPS_LANGUAGE = "en";
const PROTOMAPS_ATTRIBUTION = "© OpenStreetMap contributors, Protomaps";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function defaultOutDir() {
  return path.join(__dirname, "styles");
}

// Every label the generator emits is a `format` expression, so evaluating
// one yields a Formatted object rather than a string -- and two layers
// (`roads_shields`, `address_label`) read `shield_text` and
// `addr_housenumber`, which are numbers in the tiles. MapLibre coerces both
// to text on the way to the glyph atlas and never notices. OpenLayers, via
// ol-mapbox-style, calls `.split('\n')` on whatever it gets, throws on
// anything that is not a string, and because that happens inside the render
// loop it takes down every layer in the map, not just the label at fault.
// A consumer sees the whole basemap go blank from the zoom where the first
// such label appears (`roads_labels_major`, minzoom 11).
//
// Wrapping each text-field in `to-string` is lossless here. The text is
// unchanged, newlines included, so a bilingual label still renders as its
// two lines ("Delhi\nदिल्ली"). The one thing `to-string` flattens is the
// per-section `text-font` the generator uses to ask for a script-specific
// face -- and this service cannot honour that anyway: edge/viewer-request.js
// maps every requested fontstack onto Noto Sans Regular/Italic/Medium, so
// the script-specific arm was already being served plain Noto Sans before
// this change.
export function withStringTextFields(generated) {
  return generated.map((layer) => {
    const field = layer.layout?.["text-field"];
    if (layer.type !== "symbol" || field === undefined) return layer;
    // A literal string is already fine, and `to-string` is idempotent but
    // not worth nesting.
    if (typeof field === "string") return layer;
    if (Array.isArray(field) && field[0] === "to-string") return layer;
    return {
      ...layer,
      layout: { ...layer.layout, "text-field": ["to-string", field] },
    };
  });
}

function buildProtomapsStyle(flavor) {
  return {
    version: 8,
    name: `Protomaps ${flavor}`,
    sources: {
      protomaps: {
        type: "vector",
        url: `${PUBLIC_BASE}/basemaps/protomaps.json`,
        attribution: PROTOMAPS_ATTRIBUTION,
      },
    },
    layers: withStringTextFields(
      layers("protomaps", namedFlavor(flavor), { lang: PROTOMAPS_LANGUAGE }),
    ),
    glyphs: `${PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`,
    sprite: `${PUBLIC_BASE}/basemaps/sprites/v4/${flavor}`,
  };
}

// Same generator and same `protomaps` source as buildProtomapsStyle above,
// but with one of this service's own colour flavors
// (`basemaps/portolan-flavors.mjs`) in place of a `namedFlavor()`. Sprites
// are five prebuilt sheets fetched from protomaps/basemaps-assets with the
// ink already baked in and no per-flavor generation step to hook into, so a
// Portolan flavor picks whichever of the five suits it -- `light` for the
// pale ones, which is the default here, `dark` for `portolan-dark`.
// An overlay-only flavor keeps just the marks that carry information the
// imagery underneath cannot: lines and labels. Every area fill, and the
// background, is dropped, so the style is transparent wherever it does not
// draw something. Layer order is otherwise untouched.
// Keep lines and symbols, which is the contract the tests assert, rather
// than naming the types to drop. Stated this way a future upstream area
// type -- fill-extrusion, say -- is left out on its own instead of
// silently shipping as the only opaque thing in a transparent style.
function toOverlayLayers(generated) {
  return generated.filter(
    (layer) => layer.type === "line" || layer.type === "symbol",
  );
}

// Upstream sets country, region, neighbourhood and ocean labels in all
// caps. Google Maps sets all of them in mixed case and carries the
// hierarchy with weight, size and colour instead, which is easier to read
// at a glance and far kinder to long names and non-Latin scripts. Regions
// step up to Medium to keep some presence once the caps are gone;
// countries already use it.
function withMixedCaseLabels(generated) {
  return generated.map((layer) => {
    if (!layer.layout || layer.layout["text-transform"] !== "uppercase") {
      return layer;
    }
    const { "text-transform": _dropped, ...layout } = layer.layout;
    if (layer.id === "places_region") layout["text-font"] = ["Noto Sans Medium"];
    return { ...layer, layout };
  });
}

// The shield sprite carries its own opaque pill, so its text colour has to
// be set independently of the road-label colour the generator derives it
// from. See `shieldTextColor` in basemaps/portolan-flavors.mjs.
function withShieldTextColor(generated, color) {
  return generated.map((layer) =>
    layer.id === "roads_shields"
      ? { ...layer, paint: { ...layer.paint, "text-color": color } }
      : layer,
  );
}

// Water label halos come from the `water` token, which the hybrid needs to
// keep as a visible blue for its river lines. See `waterLabelHaloColor` in
// basemaps/portolan-flavors.mjs.
function withWaterLabelHalo(generated, color) {
  return generated.map((layer) =>
    layer.type === "symbol" && layer.id.startsWith("water_")
      ? { ...layer, paint: { ...layer.paint, "text-halo-color": color } }
      : layer,
  );
}

function buildPortolanStyle({
  name,
  flavor,
  overlayOnly = false,
  shieldTextColor,
  waterLabelHaloColor,
  sprite = "light",
}) {
  let generated = layers("protomaps", flavor, { lang: PROTOMAPS_LANGUAGE });
  generated = withStringTextFields(generated);
  generated = withMixedCaseLabels(generated);
  if (overlayOnly) generated = toOverlayLayers(generated);
  if (shieldTextColor) generated = withShieldTextColor(generated, shieldTextColor);
  if (waterLabelHaloColor) {
    generated = withWaterLabelHalo(generated, waterLabelHaloColor);
  }
  return {
    version: 8,
    name,
    sources: {
      protomaps: {
        type: "vector",
        url: `${PUBLIC_BASE}/basemaps/protomaps.json`,
        attribution: PROTOMAPS_ATTRIBUTION,
      },
    },
    layers: generated,
    glyphs: `${PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`,
    sprite: `${PUBLIC_BASE}/basemaps/sprites/v4/${sprite}`,
  };
}

// A real URL this job cares about either has a scheme followed by "//"
// ("https://", "pmtiles://", ...) or is one of the dangerous no-"//" schemes
// contracts.md §8's backstop also names. A bare "scheme:" prefix (without
// "//") is otherwise too eager: MapLibre expressions routinely reference
// vector-tile field names containing a colon (e.g. "pgf:name", "name:en"),
// which must never be mistaken for a URL.
const SCHEME_SLASH_RE = /^[A-Za-z][A-Za-z0-9+.-]*:\/\//;
const DANGEROUS_SCHEMES = ["data:", "javascript:", "blob:"];

function looksLikeUrl(value) {
  if (SCHEME_SLASH_RE.test(value)) return true;
  const lowered = value.toLowerCase();
  return DANGEROUS_SCHEMES.some((scheme) => lowered.startsWith(scheme));
}

function checkUrlString(value, found) {
  if (!looksLikeUrl(value)) {
    return;
  }
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return; // has a scheme-like prefix but isn't a parseable URL
  }
  const allowed =
    parsed.protocol === "https:" &&
    parsed.hostname === PUBLIC_HOST &&
    parsed.username === "" &&
    parsed.password === "" &&
    parsed.port === "";
  if (!allowed) {
    found.push(value);
  }
}

/** Every string in `node` that looks like a URL and parses to a scheme/host
 * other than exactly `https://{PUBLIC_HOST}` (no userinfo, no port).
 * Checks object **keys** as well as values, at every depth (review
 * finding: a URL could be smuggled in as a source or paint key just as
 * easily as a value). Mirrors the Python check in
 * sync/tests/test_basemaps_styles.py (task brief: write the same check as
 * a test over every file in basemaps/styles/). */
export function findForeignUrls(node, found = []) {
  if (typeof node === "string") {
    checkUrlString(node, found);
  } else if (Array.isArray(node)) {
    for (const value of node) findForeignUrls(value, found);
  } else if (node && typeof node === "object") {
    for (const [key, value] of Object.entries(node)) {
      checkUrlString(key, found);
      findForeignUrls(value, found);
    }
  }
  return found;
}

async function main() {
  const outDir = path.resolve(process.argv[2] ?? defaultOutDir());
  await mkdir(outDir, { recursive: true });

  const written = [];

  for (const flavor of PROTOMAPS_FLAVORS) {
    const style = buildProtomapsStyle(flavor);
    const filePath = path.join(outDir, `protomaps-${flavor}.json`);
    await writeFile(filePath, `${JSON.stringify(style, null, 2)}\n`);
    written.push(filePath);
  }

  for (const portolanFlavor of PORTOLAN_FLAVORS) {
    const style = buildPortolanStyle(portolanFlavor);
    const filePath = path.join(outDir, `${portolanFlavor.id}.json`);
    await writeFile(filePath, `${JSON.stringify(style, null, 2)}\n`);
    written.push(filePath);
  }

  const violations = [];
  for (const filePath of written) {
    const document = JSON.parse(await readFile(filePath, "utf-8"));
    const found = findForeignUrls(document);
    if (found.length > 0) {
      violations.push({ file: path.basename(filePath), urls: found });
    }
  }
  if (violations.length > 0) {
    for (const { file, urls } of violations) {
      console.error(`${file}: foreign URL(s) survived the build: ${JSON.stringify(urls)}`);
    }
    process.exitCode = 1;
    return;
  }

  console.log(`Wrote ${written.length} style(s) to ${outDir}`);
}

// Only run the build when this file is executed directly (`node
// build-styles.mjs`), not when it's imported as a module (build-styles.test.mjs
// imports findForeignUrls/looksLikeUrl without wanting a full rebuild as a
// side effect of just importing them).
if (import.meta.url === `file://${process.argv[1]}`) {
  await main();
}
