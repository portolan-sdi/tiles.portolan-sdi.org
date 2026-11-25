'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE_PATH = path.join(__dirname, '..', 'viewer-request.js');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

function loadHandler() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'viewer-request.js' });
  assert.equal(typeof sandbox.handler, 'function', 'handler() must be defined by the source file');
  return sandbox.handler;
}

const handler = loadHandler();

function makeEvent(method, uri, querystring) {
  return {
    request: {
      method: method,
      uri: uri,
      querystring: querystring || {},
      headers: {}
    }
  };
}

function expectForward(method, uri, expectedUri, qs) {
  const event = makeEvent(method, uri, qs);
  const result = handler(event);
  assert.equal(result.statusCode, undefined, `expected a forwarded request for ${uri}, got a response`);
  assert.equal(result.uri, expectedUri);
  // Objects created inside the vm sandbox belong to a different realm, so
  // assert.deepEqual (aliased to deepStrictEqual under node:assert/strict)
  // would fail on prototype identity alone; compare own keys instead.
  assert.equal(Object.keys(result.querystring).length, 0, 'querystring must always be emptied on forward');
}

function expectStatus(method, uri, status) {
  const event = makeEvent(method, uri);
  const result = handler(event);
  assert.equal(result.statusCode, status, `expected ${status} for ${method} ${uri}`);
}

// --- Source size constraint (contracts.md §5) -----------------------------

test('source file stays under 10,240 bytes', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 10240, `viewer-request.js is ${size} bytes, must stay under 10240`);
});

// --- Method handling --------------------------------------------------------

test('GET is allowed', () => expectForward('GET', '/index.json', '/index.json'));
test('HEAD is allowed and routes identically to GET', () => expectForward('HEAD', '/index.json', '/index.json'));
test('OPTIONS is allowed and routes identically to GET', () => expectForward('OPTIONS', '/index.json', '/index.json'));

for (const method of ['POST', 'PUT', 'DELETE', 'PATCH']) {
  test(`${method} is rejected with 405 and an allow header`, () => {
    const result = handler(makeEvent(method, '/index.json'));
    assert.equal(result.statusCode, 405);
    assert.equal(result.headers.allow.value, 'GET, HEAD, OPTIONS');
  });
}

test('405 response body is present', () => {
  const result = handler(makeEvent('POST', '/index.json'));
  assert.equal(JSON.parse(result.body).error, 'method not allowed');
});

// --- 404 shape ---------------------------------------------------------------

test('404 response has the exact required body, content-type and cache-control', () => {
  const result = handler(makeEvent('GET', '/manifest/gateway.json'));
  assert.equal(result.statusCode, 404);
  assert.equal(result.body, '{"error":"not found"}');
  assert.equal(result.headers['content-type'].value, 'application/json');
  assert.equal(result.headers['cache-control'].value, 'public, max-age=300');
});

// --- Query string removal -----------------------------------------------------

test('query string is removed from an otherwise-valid request', () => {
  expectForward('GET', '/index.json', '/index.json', { x: { value: '1' } });
});

test('query string is removed even when the URI is rewritten', () => {
  expectForward('GET', '/', '/index.html', { y: { value: '2' } });
});

// --- Table of route acceptances and rejections --------------------------------
//
// Each case: [description, method, uri, expected]
// expected is either a string (the forwarded/rewritten uri) or a number (status code).

const CASES = [
  // §2 site-bucket literal files
  ['root page rewritten to index.html', '/', '/index.html'],
  ['/index.json forwarded unchanged', '/index.json', '/index.json'],
  ['/lookup.json forwarded unchanged', '/lookup.json', '/lookup.json'],
  ['/robots.txt forwarded unchanged', '/robots.txt', '/robots.txt'],
  ['/favicon.ico forwarded unchanged', '/favicon.ico', '/favicon.ico'],

  // /assets/{file}
  ['asset file forwarded unchanged', '/assets/app.css', '/assets/app.css'],
  ['asset js file forwarded unchanged', '/assets/app.js', '/assets/app.js'],
  ['bare /assets/ has no file -> 404', '/assets/', 404],
  ['nested asset path -> 404', '/assets/sub/app.js', 404],

  // /catalogs/, /catalogs/{catalog}/, /catalogs/{catalog}/index.json
  ['catalogs index rewritten to index.html', '/catalogs/', '/catalogs/index.html'],
  ['catalog page rewritten to index.html', '/catalogs/usgs/', '/catalogs/usgs/index.html'],
  ['catalog index.json forwarded unchanged', '/catalogs/usgs/index.json', '/catalogs/usgs/index.json'],
  ['catalog without trailing slash -> 404', '/catalogs/usgs', 404],
  ['/catalogs with no slash -> 404', '/catalogs', 404],
  ['catalog with extra nesting -> 404', '/catalogs/usgs/extra/', 404],
  ['catalog id with invalid char -> 404', '/catalogs/us gs/', 404],

  // /vector/{tileset ID}/{z}/{x}/{y}.mvt|.pbf and tilejson.json
  ['vector tile .mvt forwarded unchanged', '/vector/usgs/elevation/5/10/20.mvt', '/vector/usgs/elevation/5/10/20.mvt'],
  ['vector tile .pbf forwarded unchanged', '/vector/usgs/elevation/5/10/20.pbf', '/vector/usgs/elevation/5/10/20.pbf'],
  ['vector tilejson forwarded unchanged', '/vector/usgs/elevation/tilejson.json', '/vector/usgs/elevation/tilejson.json'],
  [
    'nested tileset id four levels deep, tile route',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.mvt',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.mvt'
  ],
  [
    'nested tileset id four levels deep, tilejson route',
    '/vector/unosat/tropical-cyclones/2018/archive1/tilejson.json',
    '/vector/unosat/tropical-cyclones/2018/archive1/tilejson.json'
  ],
  [
    'tileset id with a colon-bearing segment, tile route',
    '/vector/geoconnex/epa:wqp/5/10/20.mvt',
    '/vector/geoconnex/epa:wqp/5/10/20.mvt'
  ],
  [
    'tileset id with a colon-bearing segment, tilejson route',
    '/vector/geoconnex/epa:wqp/tilejson.json',
    '/vector/geoconnex/epa:wqp/tilejson.json'
  ],
  [
    'tileset id with a purely-numeric segment',
    '/vector/unosat/tropical-cyclones/2018/5/10/20.mvt',
    '/vector/unosat/tropical-cyclones/2018/5/10/20.mvt'
  ],
  ['z=30 with x=0,y=0 accepted', '/vector/a/b/30/0/0.mvt', '/vector/a/b/30/0/0.mvt'],
  ['z=30 with x at max valid (2^30 - 1) accepted', '/vector/a/b/30/1073741823/0.mvt', '/vector/a/b/30/1073741823/0.mvt'],
  ['x = 2^z is rejected', '/vector/a/b/30/1073741824/0.mvt', 404],
  ['z > 30 is rejected', '/vector/a/b/31/0/0.mvt', 404],
  ['leading zero in z is rejected', '/vector/a/b/05/0/0.mvt', 404],
  ['leading zero in x is rejected', '/vector/a/b/5/01/0.mvt', 404],
  ['leading zero in y is rejected', '/vector/a/b/5/0/01.mvt', 404],
  ['negative coordinate is rejected', '/vector/a/b/5/-1/0.mvt', 404],
  ['non-numeric coordinate is rejected', '/vector/a/b/5/x/0.mvt', 404],
  // /vector/ also serves raster PMTiles archives through the same gateway,
  // so it must accept the raster extensions too (contracts §2).
  ['vector route accepts raster .png extension', '/vector/a/b/5/0/0.png', '/vector/a/b/5/0/0.png'],
  ['vector route accepts raster .jpg extension', '/vector/a/b/5/0/0.jpg', '/vector/a/b/5/0/0.jpg'],
  ['vector route accepts raster .jpeg extension', '/vector/a/b/5/0/0.jpeg', '/vector/a/b/5/0/0.jpeg'],
  ['vector route accepts raster .webp extension', '/vector/a/b/5/0/0.webp', '/vector/a/b/5/0/0.webp'],
  ['vector route accepts raster .avif extension', '/vector/a/b/5/0/0.avif', '/vector/a/b/5/0/0.avif'],
  [
    'vector route accepts a raster extension with a nested tileset id',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.png',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.png'
  ],
  ['vector route rejects an unknown extension (.gif)', '/vector/a/b/5/0/0.gif', 404],
  ['vector route rejects .json as a tile extension', '/vector/a/b/5/0/0.json', 404],
  ['too few segments for a tileset id is rejected', '/vector/5/0/0.mvt', 404],
  ['trailing slash on a tile route is rejected', '/vector/a/b/5/0/0.mvt/', 404],
  ['percent-encoding outside the fonts route is rejected', '/vector/a%20b/5/0/0.mvt', 404],

  // /styles/{catalog}/{collection path}/{style ID}.json
  ['style route forwarded unchanged', '/styles/usgs/elevation/default.json', '/styles/usgs/elevation/default.json'],
  [
    'style route with multi-segment collection path forwarded unchanged',
    '/styles/usgs/a/b/c/default.json',
    '/styles/usgs/a/b/c/default.json'
  ],
  ['style route missing a collection path segment -> 404', '/styles/usgs/default.json', 404],
  ['style id with an invalid character -> 404', '/styles/usgs/elevation/default name.json', 404],

  // /basemaps/tiles/{set}/{build}/{z}/{x}/{y}.mvt|.pbf
  [
    'basemaps tile route forwarded unchanged',
    '/basemaps/tiles/world/2026-11-20/5/10/20.mvt',
    '/basemaps/tiles/world/2026-11-20/5/10/20.mvt'
  ],
  [
    'basemaps tile .pbf forwarded unchanged',
    '/basemaps/tiles/world/2026-11-20/5/10/20.pbf',
    '/basemaps/tiles/world/2026-11-20/5/10/20.pbf'
  ],
  ['basemaps tile route with out-of-range x -> 404', '/basemaps/tiles/world/2026-11-20/5/9999999999/20.mvt', 404],
  ['basemaps tile route with trailing slash -> 404', '/basemaps/tiles/world/2026-11-20/5/10/20.mvt/', 404],
  // Unlike /vector/, /basemaps/tiles/ stays .mvt/.pbf-only: it is never used
  // for raster PMTiles archives.
  ['basemaps tile route rejects raster .png extension', '/basemaps/tiles/world/2026-11-20/5/10/20.png', 404],
  ['basemaps tile route rejects raster .jpg extension', '/basemaps/tiles/world/2026-11-20/5/10/20.jpg', 404],
  ['basemaps tile route rejects raster .jpeg extension', '/basemaps/tiles/world/2026-11-20/5/10/20.jpeg', 404],
  ['basemaps tile route rejects raster .webp extension', '/basemaps/tiles/world/2026-11-20/5/10/20.webp', 404],
  ['basemaps tile route rejects raster .avif extension', '/basemaps/tiles/world/2026-11-20/5/10/20.avif', 404],

  // /basemaps/{set}.json
  ['basemaps set json forwarded unchanged', '/basemaps/world.json', '/basemaps/world.json'],
  ['basemaps set json with embedded slash -> 404', '/basemaps/foo/bar.json', 404],

  // /basemaps/styles/{name}.json
  ['basemaps styles json forwarded unchanged', '/basemaps/styles/default.json', '/basemaps/styles/default.json'],

  // /basemaps/sprites/{path}
  ['basemaps sprite json forwarded unchanged', '/basemaps/sprites/sprite.json', '/basemaps/sprites/sprite.json'],
  ['basemaps sprite @2x png forwarded unchanged', '/basemaps/sprites/sprite@2x.png', '/basemaps/sprites/sprite@2x.png'],
  [
    'basemaps sprite nested path forwarded unchanged',
    '/basemaps/sprites/dark/sprite@2x.json',
    '/basemaps/sprites/dark/sprite@2x.json'
  ],
  ['basemaps sprite path with trailing slash -> 404', '/basemaps/sprites/dark/', 404],

  // /basemaps/fonts/{fontstack}/{range}.pbf
  [
    'fonts: single face, percent-encoded spaces',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf'
  ],
  [
    'fonts: comma-separated stack, first face bold aliases to Medium',
    '/basemaps/fonts/Noto%20Sans%20Bold,Noto%20Sans%20Regular/256-511.pbf',
    '/basemaps/fonts/Noto%20Sans%20Medium/256-511.pbf'
  ],
  [
    'fonts: italic face, unencoded literal space',
    '/basemaps/fonts/Noto Sans Italic/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Italic/0-255.pbf'
  ],
  [
    'fonts: unknown face defaults to Regular',
    '/basemaps/fonts/Wingdings/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf'
  ],
  [
    'fonts: heavy face aliases to Medium',
    '/basemaps/fonts/Noto%20Sans%20Heavy/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Medium/0-255.pbf'
  ],
  ['fonts: bad range, start not a multiple of 256 -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/1-255.pbf', 404],
  ['fonts: bad range, end does not equal start + 255 -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/0-254.pbf', 404],
  ['fonts: range exceeding 65535 -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/65536-65791.pbf', 404],
  ['fonts: range at the top boundary accepted', '/basemaps/fonts/Noto%20Sans%20Regular/65280-65535.pbf', '/basemaps/fonts/Noto%20Sans%20Regular/65280-65535.pbf'],
  ['fonts: malformed percent-encoding -> 404', '/basemaps/fonts/Noto%2Sans/0-255.pbf', 404],
  ['fonts: disallowed character in decoded fontstack -> 404', '/basemaps/fonts/Noto$Sans/0-255.pbf', 404],
  ['fonts: wrong segment count -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/extra/0-255.pbf', 404],

  // Catch-all
  ['/manifest/* is always 404', '/manifest/gateway.json', 404],
  ['unrelated top-level path -> 404', '/does-not-exist', 404],

  // Malformed URI rules (§5)
  ['double slash -> 404', '/vector//a/5/0/0.mvt', 404],
  ['dot-dot -> 404', '/vector/../etc/5/0/0.mvt', 404],
  ['backslash -> 404', '/vector\\a/5/0/0.mvt', 404],
  ['control character -> 404', '/vector/\u0007a/5/0/0.mvt', 404],
  ['URI over 1024 characters -> 404', '/vector/' + 'a'.repeat(1050) + '/5/0/0.mvt', 404]
];

for (const [description, uri, expected] of CASES) {
  test(description, () => {
    if (typeof expected === 'number') {
      expectStatus('GET', uri, expected);
    } else {
      expectForward('GET', uri, expected);
    }
  });
}

test(`table covers at least 60 cases (has ${CASES.length})`, () => {
  assert.ok(CASES.length >= 60, `expected at least 60 table cases, found ${CASES.length}`);
});

// --- Request object identity ---------------------------------------------

test('a forwarded request mutates and returns the original request object', () => {
  const event = makeEvent('GET', '/index.json', { x: { value: '1' } });
  const result = handler(event);
  assert.equal(result, event.request, 'handler should return event.request, not a copy');
});
