// Task 6's in-container end-to-end suite, run by `npm run e2e` against a
// real built image (`rasterizer-image` in .github/workflows/ci.yml): the
// one place this repo proves the Dockerfile's `pnpm install --prod`
// actually resolved chiitiler's native renderer for `linux/amd64`
// (controller ruling 1 -- if it didn't, every test below fails with a
// connection error, which is exactly what should happen; nothing here
// papers over that), and that the shim and chiitiler render real tiles
// of real published styles once fronted by Lambda Web Adapter.
//
// Gated on `E2E_BASE`, not on being invoked a particular way: this file
// matches node:test's own default discovery glob (`**/*.test.js`, same
// as every other file in test/) and so is loaded by plain `npm test`
// too. Every test below is `{ skip }`-guarded on `E2E_BASE` being unset,
// so `npm test` reports them skipped and makes no network call at all
// -- the same contract local.js's own stub-fixture tests rely on
// (test/fixtures/chiitiler-stub.js), just enforced with `skip` here
// instead of a filename the discovery glob doesn't match, because this
// file's own name is fixed by the brief.
//
// The six URLs below are exactly scripts/local-render.sh's four "must
// render" and two "must fail" cases (see that script's own substitution
// note for why the second "must fail" case isn't the brief's literal
// example path) -- re-run here against the container instead of a bare
// `node src/bin/local.js`.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { writeFileSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import http from 'node:http';

const E2E_BASE = process.env.E2E_BASE;
const PUBLIC_BASE = process.env.PUBLIC_BASE ?? 'https://tiles.portolan-sdi.org';
// The rasterizer-image CI job maps chiitiler's own port (3000 -- its
// CHIITILER_PORT default, matching src/config.js's CHIITILER_BASE
// default) in addition to 8080, for this suite's own use only: Review
// Focus 4 below renders directly through chiitiler, bypassing the shim,
// which is the only way to point a render at a style URL the shim would
// never fetch (refusing exactly that is the shim's whole job -- Review
// Focus 1, `test('a viewer query string never reaches chiitiler', ...)`
// in test/server.test.js). This is a disposable CI container reachable
// only from the runner that started it; it is not the production
// deployment docs/contracts.md §14's security invariant (Task 6)
// describes.
const CHIITILER_DIRECT_BASE = process.env.CHIITILER_DIRECT_BASE ?? 'http://127.0.0.1:3000';
// Resolved from inside the container by `--add-host
// host.docker.internal:host-gateway` on the CI job's `docker run` (Docker
// 20.10+, which the GitHub-hosted runner has) -- not relied on by
// anything shipped in the image itself.
const HOST_FROM_CONTAINER = process.env.HOST_FROM_CONTAINER ?? 'host.docker.internal';

const skip = E2E_BASE ? false : 'E2E_BASE is not set (run via `npm run e2e`, not `npm test`)';

function toolAvailable(cmd, args) {
  try {
    execFileSync(cmd, args, { stdio: 'ignore' });
    return true;
  } catch {
    return false;
  }
}

const pillowAvailable = () => toolAvailable('python3', ['-I', '-c', 'import PIL']);

// Decodes `buffer` as an image via Pillow (never trusting the URL's own
// extension, same reasoning as scripts/local-render.sh's check_image):
// magic-byte format, pixel dimensions, and the exact count of distinct
// RGBA colours (not capped at 2 the way local-render.sh's blank-pixel
// check is -- Review Focus 4 needs the real number).
function decodeImage(buffer) {
  const dir = mkdtempSync(path.join(tmpdir(), 'rasterizer-e2e-'));
  const file = path.join(dir, 'tile.bin');
  try {
    writeFileSync(file, buffer);
    const out = execFileSync(
      'python3',
      [
        '-I',
        '-c',
        `
import json, sys
from PIL import Image
image = Image.open(sys.argv[1])
image.load()
colors = image.convert("RGBA").getcolors(maxcolors=300000)
print(json.dumps({
    "format": image.format,
    "width": image.size[0],
    "height": image.size[1],
    "colors": len(colors) if colors is not None else None,
}))
`,
        file,
      ],
      { encoding: 'utf8' },
    );
    return JSON.parse(out);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

async function getBytes(url) {
  const res = await fetch(url);
  return { status: res.status, body: Buffer.from(await res.arrayBuffer()) };
}

// Serves `styleJson` once, on loopback but on every interface a
// container's `--add-host host-gateway` can reach, at `/style.json` --
// nothing else this suite needs a real HTTP server for.
function serveStyleOnce(styleJson) {
  return new Promise((resolve, reject) => {
    const body = JSON.stringify(styleJson);
    const server = http.createServer((req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(body);
    });
    server.on('error', reject);
    server.listen(0, '0.0.0.0', () => {
      const { port } = server.address();
      resolve({
        port,
        close: () => new Promise((r) => server.close(r)),
      });
    });
  });
}

const MUST_RENDER = [
  { path: '/rendered/basemaps/protomaps-light/5/16/10.png', ext: 'png' },
  { path: '/rendered/basemaps/protomaps-light/5/16/10@2x.png', ext: 'png' },
  { path: '/rendered/gaul-geoparquet/l1/style/4/8/5.png', ext: 'png' },
  {
    path: '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp',
    ext: 'webp',
  },
];

const MUST_404 = [
  // Bad extension: route.js's RENDER_EXTENSIONS is png/webp/jpg, not jpeg.
  '/rendered/gaul-geoparquet/l1/style/4/8/5.jpeg',
  // SSRF attempt via query string, against a style that does not exist --
  // see scripts/local-render.sh's substitution note for why.
  '/rendered/gaul-geoparquet/l1/nonexistent-style/4/8/5.png?url=http://169.254.169.254/',
];

for (const { path: renderPath, ext } of MUST_RENDER) {
  test(`${renderPath} renders a real tile`, { skip }, async () => {
    const { status, body } = await getBytes(`${E2E_BASE}${renderPath}`);
    assert.equal(status, 200);
    assert.ok(body.length > 1000, `expected >1000 bytes, got ${body.length}`);

    if (!pillowAvailable()) return; // magic-byte/colour check needs Pillow
    const expectedFormat = { png: 'PNG', webp: 'WEBP', jpg: 'JPEG' }[ext];
    const info = decodeImage(body);
    assert.equal(info.format, expectedFormat);
    assert.ok(
      info.colors === null || info.colors > 1,
      'expected more than one distinct colour (not a blank tile)',
    );
  });
}

for (const badPath of MUST_404) {
  test(`${badPath} is 404`, { skip }, async () => {
    const { status } = await getBytes(`${E2E_BASE}${badPath}`);
    assert.equal(status, 404);
  });
}

// REVIEW FOCUS 4: render protomaps-light twice -- once through the shim
// (the real, published, labelled style) and once through chiitiler
// directly against a locally served copy of that same style with its
// `symbol` layers removed -- and assert the renders differ, with the
// labelled one carrying strictly more distinct colours (label glyphs and
// their antialiasing add colours a background/fill-only render can't
// have).
test('a labelled render has strictly more distinct colours than the same style with symbol layers removed', { skip }, async (t) => {
  if (!pillowAvailable()) {
    t.skip('python3 Pillow is not importable');
    return;
  }

  const styleResp = await fetch(`${PUBLIC_BASE}/basemaps/styles/protomaps-light.json`);
  assert.equal(styleResp.status, 200, 'expected the live protomaps-light style to be published');
  const style = await styleResp.json();
  assert.ok(Array.isArray(style.layers) && style.layers.some((l) => l.type === 'symbol'),
    'expected the real protomaps-light style to have at least one symbol layer to remove');

  const unlabelled = { ...style, layers: style.layers.filter((l) => l.type !== 'symbol') };
  const styleServer = await serveStyleOnce(unlabelled);
  try {
    const localStyleUrl = `http://${HOST_FROM_CONTAINER}:${styleServer.port}/style.json`;

    const [labelled, unlabelledTile] = await Promise.all([
      getBytes(`${E2E_BASE}/rendered/basemaps/protomaps-light/5/16/10.png`),
      getBytes(
        `${CHIITILER_DIRECT_BASE}/tiles/5/16/10.png?url=${encodeURIComponent(localStyleUrl)}&tileSize=256`,
      ),
    ]);

    assert.equal(labelled.status, 200);
    assert.equal(unlabelledTile.status, 200);
    assert.ok(!labelled.body.equals(unlabelledTile.body), 'expected the two renders to differ');

    const labelledInfo = decodeImage(labelled.body);
    const unlabelledInfo = decodeImage(unlabelledTile.body);
    assert.equal(labelledInfo.format, 'PNG');
    assert.equal(unlabelledInfo.format, 'PNG');
    assert.ok(
      labelledInfo.colors !== null && unlabelledInfo.colors !== null,
      'expected both tiles to have a countable number of distinct colours',
    );
    assert.ok(
      labelledInfo.colors > unlabelledInfo.colors,
      `expected the labelled render (${labelledInfo.colors} colours) to have strictly more ` +
        `distinct colours than the unlabelled one (${unlabelledInfo.colors})`,
    );
  } finally {
    await styleServer.close();
  }
});
