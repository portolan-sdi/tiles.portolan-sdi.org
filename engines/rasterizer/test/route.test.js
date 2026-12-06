import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  parseRenderedPath,
  MAX_RENDER_ZOOM,
  RENDER_EXTENSIONS,
  BASEMAP_SEGMENT,
} from '../src/route.js';

// contracts.md §2 (/rendered rows) and §14 — binding grammar.

test('exports the constants the contract fixes', () => {
  assert.equal(MAX_RENDER_ZOOM, 22);
  assert.deepEqual(RENDER_EXTENSIONS, ['png', 'webp', 'jpg']);
  assert.equal(BASEMAP_SEGMENT, 'basemaps');
});

test('parses a collection tile', () => {
  assert.deepEqual(
    parseRenderedPath('/rendered/gaul-geoparquet/l1/style/4/8/5.png'),
    {
      kind: 'collection',
      catalog: 'gaul-geoparquet',
      collectionPath: 'l1',
      styleId: 'style',
      z: 4,
      x: 8,
      y: 5,
      scale: 1,
      ext: 'png',
    },
  );
});

test('parses a deep collection path', () => {
  assert.deepEqual(
    parseRenderedPath(
      '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp',
    ),
    {
      kind: 'collection',
      catalog: 'fieldmaps-international',
      collectionPath: 'cc0/humanitarian/adm0-polygons',
      styleId: 'default',
      z: 4,
      x: 8,
      y: 5,
      scale: 1,
      ext: 'webp',
    },
  );
});

test('parses @2x', () => {
  assert.deepEqual(
    parseRenderedPath('/rendered/gaul-geoparquet/l1/style/4/8/5@2x.png'),
    {
      kind: 'collection',
      catalog: 'gaul-geoparquet',
      collectionPath: 'l1',
      styleId: 'style',
      z: 4,
      x: 8,
      y: 5,
      scale: 2,
      ext: 'png',
    },
  );
});

test('parses a basemap tile', () => {
  assert.deepEqual(
    parseRenderedPath('/rendered/basemaps/protomaps-light/5/16/10.png'),
    {
      kind: 'basemap',
      name: 'protomaps-light',
      z: 5,
      x: 16,
      y: 10,
      scale: 1,
      ext: 'png',
    },
  );
});

test('accepts the z=22 boundary and the top x/y coordinate', () => {
  const max = 2 ** 22 - 1;
  assert.deepEqual(
    parseRenderedPath(`/rendered/gaul-geoparquet/l1/style/22/${max}/${max}.png`),
    {
      kind: 'collection',
      catalog: 'gaul-geoparquet',
      collectionPath: 'l1',
      styleId: 'style',
      z: 22,
      x: max,
      y: max,
      scale: 1,
      ext: 'png',
    },
  );
});

const rejects = [
  '/rendered/gaul-geoparquet/l1/style/4/8/5.jpeg',
  '/rendered/gaul-geoparquet/l1/style/4/8/5.svg',
  '/rendered/gaul-geoparquet/style/4/8/5.png',
  '/rendered/gaul-geoparquet/l1/style/23/8/5.png',
  '/rendered/gaul-geoparquet/l1/style/4/16/5.png',
  '/rendered/gaul-geoparquet/l1/style/04/8/5.png',
  '/rendered/gaul-geoparquet/l1/style/4/8/5@3x.png',
  '/rendered/gaul-geoparquet/l1/st%2Fyle/4/8/5.png',
  '/rendered/gaul-geoparquet/l1/../style/4/8/5.png',
  '/rendered/gaul-geoparquet/l1//style/4/8/5.png',
  '/rendered/gaul-geoparquet/l1/sty\\le/4/8/5.png',
  '/rendered/basemaps/protomaps-light/extra/5/16/10.png',
  '/rendered/',
  '/rendered',
  '',
  '/vector/a/b/4/8/5.png',
  '/rendered/' + 'a'.repeat(1100) + '/b/style/4/8/5.png',
  '/rendered/gaul-geoparquet/l1/style/4/8/5\x00.png',
  // adversarial additions beyond the brief's minimum table (Review Focus 1)
  '/rendered/gaul-geoparquet/l1/style/4/8/5.PNG',
  '/rendered/gaul-geoparquet/l1/style/4/8/5.Png',
  '/rendered/gaul-geoparquet/l1/style/-1/8/5.png',
  '/rendered/gaul-geoparquet/l1/style/4/-1/5.png',
  '/rendered/gaul-geoparquet/l1/style/4/8/-1.png',
  '/rendered/gaul-geoparquet/l1/style/30/8/5.png',
  '/rendered/basemaps/5/16/10.png',
  '/rendered/basemaps//5/16/10.png',
];

test('rejects every malformed or out-of-grammar path', () => {
  for (const path of rejects) {
    assert.equal(
      parseRenderedPath(path),
      null,
      `expected null for ${JSON.stringify(path)}`,
    );
  }
});

test('a path of exactly 1024 characters is not rejected for length alone', () => {
  // '/rendered/' (10) + catalog(1) + '/' + collectionPath(1) + '/' + styleId(1)
  // + '/4/8/5.png' built out to exactly 1024 chars, all valid segment chars.
  const prefix = '/rendered/a/';
  const suffix = '/style/4/8/5.png';
  const padLen = 1024 - prefix.length - suffix.length;
  const path = prefix + 'b'.repeat(padLen) + suffix;
  assert.equal(path.length, 1024);
  const parsed = parseRenderedPath(path);
  assert.notEqual(parsed, null);
});

test('a path of 1025 characters is rejected for length alone', () => {
  const prefix = '/rendered/a/';
  const suffix = '/style/4/8/5.png';
  const padLen = 1025 - prefix.length - suffix.length;
  const path = prefix + 'b'.repeat(padLen) + suffix;
  assert.equal(path.length, 1025);
  assert.equal(parseRenderedPath(path), null);
});
