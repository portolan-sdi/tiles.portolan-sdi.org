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

// Four more hosted families (user request 2026-12-18: "a variety of nice
// styles for cartography"), all from the same pinned google/fonts commit:
//   Inter       - neutral grotesque, exceptional small-size legibility
//                 (VF with an optical-size axis; pinned at opsz=14, the
//                 text-size design. Emphasis: its Medium 500, which Inter's
//                 higher stroke contrast keeps clearly distinct).
//   Fira Sans   - humanist, warm, strong at small sizes (true statics
//                 upstream, served unmodified).
//   PT Sans     - designed by ParaType for public signage and wayfinding,
//                 a classic cartographic voice (statics; no Medium cut
//                 exists, so 'PT Sans Medium' holds Bold 700. OFL with
//                 Reserved Font Names "PT Sans"/"ParaType": the TTFs are
//                 served unmodified into PBFs - the same posture as the
//                 bundled Noto (RFN "Noto") and Red Hat Text (RFN "Red
//                 Hat") stacks).
//   Montserrat  - geometric display face for maps that want personality
//                 (VF, no RFN; emphasis SemiBold 600 - like Nunito, its
//                 500 sits too close to Regular at label sizes).
const GF = (family, file) =>
  `https://raw.githubusercontent.com/google/fonts/${GOOGLE_FONTS_COMMIT}/ofl/${family}/${file}`;

STACKS.push(
  {
    dir: 'Inter Regular',
    noto: 'Noto Sans Regular',
    url: GF('inter', 'Inter%5Bopsz,wght%5D.ttf'),
    sha256: '29160a80ff49ddcab2c97711247e08b1fab27a484a329ce8b813d820dc559031',
    instance: 'opsz=14 wght=400',
  },
  {
    dir: 'Inter Medium',
    noto: 'Noto Sans Medium',
    url: GF('inter', 'Inter%5Bopsz,wght%5D.ttf'),
    sha256: '29160a80ff49ddcab2c97711247e08b1fab27a484a329ce8b813d820dc559031',
    instance: 'opsz=14 wght=500',
  },
  {
    dir: 'Inter Italic',
    noto: 'Noto Sans Italic',
    url: GF('inter', 'Inter-Italic%5Bopsz,wght%5D.ttf'),
    sha256: 'acd98e64795781b2058f07b18475e0ecee2a0fe2b42a49e2f9e37d0d6bf66ce6',
    instance: 'opsz=14 wght=400',
  },
  {
    dir: 'Fira Sans Regular',
    noto: 'Noto Sans Regular',
    url: GF('firasans', 'FiraSans-Regular.ttf'),
    sha256: 'c29556a2719bf613ef3d5e070e40d903a8965d9c081beca1375dc1e6e0f93c23',
  },
  {
    dir: 'Fira Sans Medium',
    noto: 'Noto Sans Medium',
    url: GF('firasans', 'FiraSans-Medium.ttf'),
    sha256: 'cbc1842cbed8c1d1146ba7c9db97d8f28c9bedfd25f41c5b0e1259ca48622328',
  },
  {
    dir: 'Fira Sans Italic',
    noto: 'Noto Sans Italic',
    url: GF('firasans', 'FiraSans-Italic.ttf'),
    sha256: 'a4204f9a8029c1c55daa5385ac95936f74abea3e232770f1fb2862a19d1dfa13',
  },
  {
    dir: 'PT Sans Regular',
    noto: 'Noto Sans Regular',
    url: GF('ptsans', 'PT_Sans-Web-Regular.ttf'),
    sha256: '9cc831490532009bae2b3ce0d39c62adfc889060beb421593bfd9d2396d0f10a',
  },
  {
    dir: 'PT Sans Medium',
    noto: 'Noto Sans Medium',
    url: GF('ptsans', 'PT_Sans-Web-Bold.ttf'),
    sha256: '3128bd5ecf01816e59a23d54c57a7a6b14615b07db53ff277c77376010265b05',
  },
  {
    dir: 'PT Sans Italic',
    noto: 'Noto Sans Italic',
    url: GF('ptsans', 'PT_Sans-Web-Italic.ttf'),
    sha256: '5a90fe2d0cd798700935240580bdcc12c0ffc9102c0c7163b3418e13bc21debd',
  },
  {
    dir: 'Montserrat Regular',
    noto: 'Noto Sans Regular',
    url: GF('montserrat', 'Montserrat%5Bwght%5D.ttf'),
    sha256: '0f7b311b2f3279e4eef9b2f968bcdbab6e28f4daeb1f049f4f278a902bcd82f7',
    instance: 'wght=400',
  },
  {
    dir: 'Montserrat Medium',
    noto: 'Noto Sans Medium',
    url: GF('montserrat', 'Montserrat%5Bwght%5D.ttf'),
    sha256: '0f7b311b2f3279e4eef9b2f968bcdbab6e28f4daeb1f049f4f278a902bcd82f7',
    instance: 'wght=600',
  },
  {
    dir: 'Montserrat Italic',
    noto: 'Noto Sans Italic',
    url: GF('montserrat', 'Montserrat-Italic%5Bwght%5D.ttf'),
    sha256: '51607f316bc020e59f03cbf51543eecffbea501c0b31d73e5b82927c5cca442c',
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
  {
    file: 'Inter-OFL.txt',
    url: GF('inter', 'OFL.txt'),
    sha256: '5b9321a4298cfeb6b34354164a1c3afc3db114569984c502b9b35d988fd58c57',
  },
  {
    file: 'FiraSans-OFL.txt',
    url: GF('firasans', 'OFL.txt'),
    sha256: '8f24842e9174beda18a556c2ae7d54f5dc444340c19a3a9ef77e23bca366adbd',
  },
  {
    file: 'PTSans-OFL.txt',
    url: GF('ptsans', 'OFL.txt'),
    sha256: '2758cf7a872827f39661cf8cc24188113c030447aefb5ca7145993650076ca8c',
  },
  {
    file: 'Montserrat-OFL.txt',
    url: GF('montserrat', 'OFL.txt'),
    sha256: '8b7141c03fa4f8d44e6345d5d4931709290f0f67875e452e95ac1fd3a027802e',
  },
];

// Instance a variable font at one axis location (space-separated
// `axis=value` pairs) with the pinned fonttools, via temp files
// (varLib.instancer is file-in/file-out). Requires `uvx` on PATH - true
// locally (uv is this repo's Python runner) and in sync.yml's job, which
// sets up uv before this script runs.
function instanceStatic(vfBytes, axis) {
  const work = mkdtempSync(join(tmpdir(), 'portolan-instancer-'));
  try {
    const vfPath = join(work, 'vf.ttf');
    const outPath = join(work, 'static.ttf');
    writeFileSync(vfPath, vfBytes);
    const run = spawnSync(
      'uvx',
      ['--from', `fonttools==${FONTTOOLS_VERSION}`, 'fonttools', 'varLib.instancer', vfPath, ...axis.split(' '), '-o', outPath],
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
