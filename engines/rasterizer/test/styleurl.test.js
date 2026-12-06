import { test } from 'node:test';
import assert from 'node:assert/strict';
import { styleUrlFor, isOurStyleUrl } from '../src/styleurl.js';
import { parseRenderedPath } from '../src/route.js';

// contracts.md §14 — the style URL is built from the request path only, and
// re-checked by parsing. REVIEW FOCUS 1: a crafted path/URL must never make
// the renderer treat a foreign URL as ours.

const PUBLIC_BASE = 'https://tiles.portolan-sdi.org';

test('builds a collection style URL', () => {
  const parsed = parseRenderedPath(
    '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp',
  );
  assert.equal(
    styleUrlFor(parsed, PUBLIC_BASE),
    'https://tiles.portolan-sdi.org/styles/fieldmaps-international/cc0/humanitarian/adm0-polygons/default.json',
  );
});

test('builds a basemap style URL', () => {
  const parsed = parseRenderedPath('/rendered/basemaps/protomaps-light/5/16/10.png');
  assert.equal(
    styleUrlFor(parsed, PUBLIC_BASE),
    'https://tiles.portolan-sdi.org/basemaps/styles/protomaps-light.json',
  );
});

const rejectedUrls = [
  'http://tiles.portolan-sdi.org/styles/a/b.json', // scheme
  'https://tiles.portolan-sdi.org:8443/styles/a/b.json', // port
  'https://user@tiles.portolan-sdi.org/styles/a/b.json', // userinfo
  'https://tiles.portolan-sdi.org.evil.test/styles/a/b.json', // host
  'https://evil.test/?x=https://tiles.portolan-sdi.org/styles/a/b.json', // host
  'https://tiles.portolan-sdi.org/manifest/full.json', // path
  'https://tiles.portolan-sdi.org/styles/../manifest/full.json', // ..
  'https://tiles.portolan-sdi.org/styles/a/b.json?url=http://169.254.169.254/', // not one of the two forms
  'file:///etc/passwd',
  'http://169.254.169.254/latest/meta-data/',
  'not a url',
  // adversarial additions beyond the brief's minimum table (Review Focus 1)
  'https://tiles.portolan-sdi.org./styles/a/b.json', // trailing-dot host trick
  'https://tiles.portolan-sdi.org/styles/a/b.json#@evil.test', // fragment smuggling
  'https://tiles.portolan-sdi.org/styles/a\u0000/b.json', // NUL byte
  'https://TILES.PORTOLAN-SDI.ORG/manifest/full.json', // wrong path even if host-case tolerant
  'https://tiles.portolan-sdi.org:443/manifest/full.json', // explicit default port, still wrong path
  'https://tiles.portolan-sdi.org/styles%2Fa/b.json', // encoded slash in path
];

test('isOurStyleUrl rejects every non-matching or adversarial URL', () => {
  for (const url of rejectedUrls) {
    assert.equal(
      isOurStyleUrl(url, PUBLIC_BASE),
      false,
      `expected false for ${JSON.stringify(url)}`,
    );
  }
});

test('accepts exactly the two forms styleUrlFor produces', () => {
  const collection = parseRenderedPath(
    '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp',
  );
  const basemap = parseRenderedPath('/rendered/basemaps/protomaps-light/5/16/10.png');

  assert.equal(isOurStyleUrl(styleUrlFor(collection, PUBLIC_BASE), PUBLIC_BASE), true);
  assert.equal(isOurStyleUrl(styleUrlFor(basemap, PUBLIC_BASE), PUBLIC_BASE), true);
});
