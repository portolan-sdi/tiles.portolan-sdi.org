#!/usr/bin/env node
// Validates style documents against the MapLibre style specification.
// Run with `node validate-styles.mjs [dir]`; `dir` defaults to
// `basemaps/styles/` next to this script. Exits non-zero if any document
// has a finding.
//
// This matters beyond tidiness: maplibre-gl's `Style._load` validates by
// default and refuses to apply a style with an error-severity finding, so a
// document that fails here leaves a consumer's map permanently blank --
// `style.load` never fires. CI runs this over the committed output.

import { readFile, readdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { validateStyleMin } from "@maplibre/maplibre-gl-style-spec";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export async function validateStyleDir(dir) {
  const files = (await readdir(dir)).filter((f) => f.endsWith(".json")).sort();
  const failures = [];
  for (const file of files) {
    const document = JSON.parse(await readFile(path.join(dir, file), "utf-8"));
    const errors = validateStyleMin(document);
    if (errors.length > 0) failures.push({ file, errors });
  }
  return { files, failures };
}

async function main() {
  const dir = path.resolve(process.argv[2] ?? path.join(__dirname, "styles"));
  const { files, failures } = await validateStyleDir(dir);
  for (const { file, errors } of failures) {
    for (const error of errors) console.error(`${file}: ${error.message}`);
  }
  const count = failures.reduce((n, f) => n + f.errors.length, 0);
  console.log(
    `${files.length - failures.length}/${files.length} styles valid, ${count} error(s)`,
  );
  if (failures.length > 0) process.exitCode = 1;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  await main();
}
