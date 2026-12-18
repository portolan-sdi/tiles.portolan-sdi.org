#!/usr/bin/env node
// Builds the glyph PBF directories for the hosted font families beyond the
// Noto Sans set (task: fonts, 2026-12; see docs/contracts.md §5's
// family+cut rule and basemaps/README.md's ingredient ledger).
//
// For each family cut this downloads the pinned upstream TTF (checksum
// verified, like fetch-assets.sh), renders its 256 SDF glyph ranges with
// fontnik — the renderer the original Mapbox fontstacks were built with —
// and composites each range OVER the corresponding served Noto Sans range
// from `<out>/fonts/Noto Sans <cut>/` (first buffer wins per glyph). The
// result is a stack whose Latin/Greek/Cyrillic glyphs are the family's own
// and whose Arabic, Devanagari, Thai and every other script the Noto set
// covers fall back to exactly the glyphs this service already serves, so
// switching a style's typeface can never regress script coverage
// (handoff §2.7).
//
// Run AFTER fetch-assets.sh (it needs the Noto PBFs on disk):
//   basemaps/build-fonts.mjs [output-dir] [licenses-dir]
// with the same defaults as fetch-assets.sh: build/site/basemaps and
// build/basemaps-licenses, relative to the repo root. Licence text goes
// OUTSIDE the site tree, next to fetch-assets.sh's LICENSES.txt, because
// no route can reach it.
//
// Every stack is written as '<Family> Regular|Medium|Italic' — the three
// names the edge's fontFace() can produce for a hosted family. 'Medium'
// always holds the family's emphasis cut, whatever its true weight.
//
// Determinism: fontnik output is a pure function of the input font bytes,
// which are checksum-pinned, and of the Noto PBFs, which are
// checksum-pinned by fetch-assets.sh — so CI can rebuild and diff.

import fontnik from 'fontnik';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptDir = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(scriptDir, '..');
const outputDir = resolve(process.argv[2] ?? join(repoRoot, 'build', 'site', 'basemaps'));
const licensesDir = resolve(process.argv[3] ?? join(repoRoot, 'build', 'basemaps-licenses'));

// Pinned commit of https://github.com/RedHatOfficial/RedHatFont (master,
// 2026-12-18). Red Hat Text is SIL OFL 1.1 (Reserved Font Name "Red Hat");
// the repository's LICENSE file is the OFL text and is written to
// licensesDir below. Serving SDF glyph PBFs derived from the font is the
// same posture as the bundled Noto set (OFL, RFN "Noto").
const RED_HAT_COMMIT = '6bb1048a6402b0076ea04f42951ec66263cd1437';
const RED_HAT_BASE = `https://raw.githubusercontent.com/RedHatOfficial/RedHatFont/${RED_HAT_COMMIT}`;

// Each entry: one served glyph directory. `noto` names the served Noto
// stack composited underneath (must exist under `<outputDir>/fonts/`).
const STACKS = [
  {
    dir: 'Red Hat Text Regular',
    noto: 'Noto Sans Regular',
    url: `${RED_HAT_BASE}/fonts/Proportional/RedHatText/ttf/RedHatText-Regular.ttf`,
    sha256: 'c0989952929fb6427d7b16999678418d52977aea764e66e51b76f9ca221b71b7',
  },
  {
    dir: 'Red Hat Text Medium',
    noto: 'Noto Sans Medium',
    url: `${RED_HAT_BASE}/fonts/Proportional/RedHatText/ttf/RedHatText-Medium.ttf`,
    sha256: '0b97f69684f1d3677f9e7933268e2c5765229ed35bbc18eb90a0f4f75aef83d2',
  },
  {
    dir: 'Red Hat Text Italic',
    noto: 'Noto Sans Italic',
    url: `${RED_HAT_BASE}/fonts/Proportional/RedHatText/ttf/RedHatText-Italic.ttf`,
    sha256: '29c31b40239242174cfecea38bf9e0a6c032fb786fc238186334393d68a9c637',
  },
];

// Pinned commit of https://github.com/google/fonts (main, 2026-12-18).
// Nunito is SIL OFL 1.1 with NO Reserved Font Name (its OFL.txt copyright
// line declares none), so instancing static weights from the variable font
// and serving glyphs under the Nunito name is permitted. Upstream
// (googlefonts/nunito) ships variable fonts only; the exact static cuts are
// produced below by varLib.instancer, version-pinned for reproducibility.
const GOOGLE_FONTS_COMMIT = 'f8656d9819bfc7754f09a597410c58825a5efcfc';
const NUNITO_BASE = `https://raw.githubusercontent.com/google/fonts/${GOOGLE_FONTS_COMMIT}/ofl/nunito`;
const NUNITO_VF = {
  url: `${NUNITO_BASE}/Nunito%5Bwght%5D.ttf`,
  sha256: 'bb55a5ca5c2042335b3991af27c4d0705d0ef41cac6164ac737fd8f2a1e85207',
};
const NUNITO_ITALIC_VF = {
  url: `${NUNITO_BASE}/Nunito-Italic%5Bwght%5D.ttf`,
  sha256: 'b520cc871868b0acfca1beda875df7f4a44ebce914f8a89f83977fc9c09529c8',
};

// varLib.instancer version used for the Nunito static cuts. The TTF bytes
// it writes are an intermediate (never shipped); the shipped PBFs depend
// only on the glyph OUTLINES at the pinned axis location, so a fonttools
// patch bump cannot silently change served glyphs - but pin anyway so a CI
// rebuild-and-diff stays byte-stable.
const FONTTOOLS_VERSION = '4.69.1';

STACKS.push(
  {
    dir: 'Nunito Regular',
    noto: 'Noto Sans Regular',
    ...NUNITO_VF,
    instance: 'wght=400',
  },
  {
    // The emphasis cut. Nunito's rounded, low-contrast strokes make its
    // true Medium (500) nearly indistinguishable from Regular at SDF label
    // sizes, so the hosted 'Medium' holds SemiBold (600) - contracts.md §5:
    // 'Medium' is the family's emphasis cut, whatever its real weight.
    dir: 'Nunito Medium',
    noto: 'Noto Sans Medium',
    ...NUNITO_VF,
    instance: 'wght=600',
  },
  {
    dir: 'Nunito Italic',
    noto: 'Noto Sans Italic',
    ...NUNITO_ITALIC_VF,
    instance: 'wght=400',
  },
);

const LICENSES = [
  {
    file: 'RedHatFont-LICENSE.txt',
    url: `${RED_HAT_BASE}/LICENSE`,
    sha256: '67414d7bd2dee0381d21f9dea43c2653972967a64402e7579f9a0f6c3a47c938',
  },
  {
    file: 'Nunito-OFL.txt',
    url: `${NUNITO_BASE}/OFL.txt`,
    sha256: '580df76c95a1ec5ab878ceb25bb3d85c6a076804e9c970c8c6972aea775fdf65',
  },
];

// Instance a variable font at one axis location with the pinned fonttools,
// via temp files (varLib.instancer is file-in/file-out). Requires `uvx` on
// PATH - true locally (uv is this repo's Python runner) and in sync.yml's
// job, which sets up uv before this script runs.
function instanceStatic(vfBytes, axis) {
  const work = mkdtempSync(join(tmpdir(), 'portolan-instancer-'));
  try {
    const vfPath = join(work, 'vf.ttf');
    const outPath = join(work, 'static.ttf');
    writeFileSync(vfPath, vfBytes);
    const run = spawnSync(
      'uvx',
      ['--from', `fonttools==${FONTTOOLS_VERSION}`, 'fonttools', 'varLib.instancer', vfPath, axis, '-o', outPath],
      { stdio: ['ignore', 'ignore', 'pipe'] },
    );
    if (run.status !== 0) {
      throw new Error(`varLib.instancer ${axis} failed:\n${run.stderr}`);
    }
    return readFileSync(outPath);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
}

function sha256(buf) {
  return createHash('sha256').update(buf).digest('hex');
}

async function fetchPinned(url, expected) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`fetch ${url}: ${res.status}`);
  const buf = Buffer.from(await res.arrayBuffer());
  const got = sha256(buf);
  if (got !== expected) {
    throw new Error(`checksum mismatch for ${url}\n  expected ${expected}\n  got      ${got}`);
  }
  return buf;
}

const range = (font, start, end) =>
  new Promise((res, rej) => fontnik.range({ font, start, end }, (e, d) => (e ? rej(e) : res(d))));
const composite = (bufs) =>
  new Promise((res, rej) => fontnik.composite(bufs, (e, d) => (e ? rej(e) : res(d))));

async function main() {
  for (const stack of STACKS) {
    const notoDir = join(outputDir, 'fonts', stack.noto);
    if (!existsSync(join(notoDir, '0-255.pbf'))) {
      console.error(
        `build-fonts: ${notoDir} is missing - run basemaps/fetch-assets.sh first`,
      );
      process.exit(1);
    }
  }
  mkdirSync(licensesDir, { recursive: true });
  for (const lic of LICENSES) {
    writeFileSync(join(licensesDir, lic.file), await fetchPinned(lic.url, lic.sha256));
  }
  for (const stack of STACKS) {
    let ttf = await fetchPinned(stack.url, stack.sha256);
    if (stack.instance) ttf = instanceStatic(ttf, stack.instance);
    const dir = join(outputDir, 'fonts', stack.dir);
    mkdirSync(dir, { recursive: true });
    let bytes = 0;
    for (let start = 0; start < 65536; start += 256) {
      const end = start + 255;
      const own = await range(ttf, start, end);
      const noto = readFileSync(join(outputDir, 'fonts', stack.noto, `${start}-${end}.pbf`));
      const merged = await composite([own, noto]);
      writeFileSync(join(dir, `${start}-${end}.pbf`), merged);
      bytes += merged.length;
    }
    console.error(`${stack.dir}: 256 ranges, ${(bytes / 1024 / 1024).toFixed(1)} MiB`);
  }
  console.error(`Wrote ${STACKS.length} glyph stack(s) to ${join(outputDir, 'fonts')}`);
  console.error(`Wrote licence text to ${licensesDir}`);
}

await main();
