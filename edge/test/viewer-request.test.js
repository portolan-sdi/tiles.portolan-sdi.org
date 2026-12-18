'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { loadHandler, makeEvent, SOURCE_PATH } = require('./harness');
const { CASES } = require('./cases');

// Routing left at its default (off, no regions) so this file exercises the
// route table on its own, independent of edge routing -- that behaviour is
// covered in routing.test.js, including "every case here still passes with
// routing on".
const { handler } = loadHandler();

async function expectForward(method, uri, expectedUri, qs) {
  const event = makeEvent(method, uri, qs);
  const result = await handler(event);
  assert.equal(result.statusCode, undefined, `expected a forwarded request for ${uri}, got a response`);
  assert.equal(result.uri, expectedUri);
  // Objects created inside the vm sandbox belong to a different realm, so
  // assert.deepEqual (aliased to deepStrictEqual under node:assert/strict)
  // would fail on prototype identity alone; compare own keys instead.
  assert.equal(Object.keys(result.querystring).length, 0, 'querystring must always be emptied on forward');
}

async function expectStatus(method, uri, status) {
  const event = makeEvent(method, uri);
  const result = await handler(event);
  assert.equal(result.statusCode, status, `expected ${status} for ${method} ${uri}`);
}

// --- Source size constraint (contracts.md §5) -----------------------------

// The real CloudFront Functions 10,240-byte code-size limit is enforced
// against the GENERATED (compacted, comments-stripped) code, with at least
// 700 bytes of headroom -- infra/test/edge-code-generated.test.ts (PR #19
// review, finding E2; lowered from 1,024 by Task 8's ruling, then from 896
// by the final review's C2 ruling). `compact()` strips every comment and
// blank line, so they cost nothing there; this is just a loose sanity cap
// on the raw, human-readable source so it cannot grow to something absurd
// by accident -- raised from 16 KiB to 17 KiB by the same C2 ruling (the
// raster TileJSON branch's own code, even fully uncommented, does not fit
// in 16 KiB's remaining ~127 B margin), then to 17.25 KiB for the
// one-line `/llms.txt` route addition to SIMPLE_FILES, and from there to
// 18 KiB by the 2026-12 fonts change, which adds the hosted-family
// allowlist. This cap is only a readability sanity check on the
// committed source; the binding limit remains the generated-code test in
// infra/, which enforces real headroom under CloudFront's 10,240 B.
test('source file stays under a loose 18 KiB sanity cap', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 18 * 1024, `viewer-request.js is ${size} bytes, must stay under 18 KiB`);
});

// --- Method handling --------------------------------------------------------

test('GET is allowed', () => expectForward('GET', '/index.json', '/index.json'));
test('HEAD is allowed and routes identically to GET', () => expectForward('HEAD', '/index.json', '/index.json'));
test('OPTIONS is allowed and routes identically to GET', () => expectForward('OPTIONS', '/index.json', '/index.json'));

for (const method of ['POST', 'PUT', 'DELETE', 'PATCH']) {
  test(`${method} is rejected with 405 and an allow header`, async () => {
    const result = await handler(makeEvent(method, '/index.json'));
    assert.equal(result.statusCode, 405);
    assert.equal(result.headers.allow.value, 'GET, HEAD, OPTIONS');
  });
}

test('405 response body is present', async () => {
  const result = await handler(makeEvent('POST', '/index.json'));
  assert.equal(JSON.parse(result.body).error, 'method not allowed');
});

// --- 404 shape ---------------------------------------------------------------

test('404 response has the exact required body, content-type and cache-control', async () => {
  const result = await handler(makeEvent('GET', '/manifest/gateway.json'));
  assert.equal(result.statusCode, 404);
  assert.equal(result.body, '{"error":"not found"}');
  assert.equal(result.headers['content-type'].value, 'application/json');
  assert.equal(result.headers['cache-control'].value, 'public, max-age=300');
});

// --- CORS on function-generated responses (issue #13) ------------------------
//
// edge/viewer-response.js never runs on a response the viewer-request
// function generates itself (its 404/405s), so those must carry the CORS
// header directly.

test('404 response carries access-control-allow-origin: *', async () => {
  const result = await handler(makeEvent('GET', '/manifest/gateway.json'));
  assert.equal(result.statusCode, 404);
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
});

test('405 response carries access-control-allow-origin: *', async () => {
  const result = await handler(makeEvent('POST', '/index.json'));
  assert.equal(result.statusCode, 405);
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
});

// --- Query string removal -----------------------------------------------------

test('query string is removed from an otherwise-valid request', () => {
  return expectForward('GET', '/index.json', '/index.json', { x: { value: '1' } });
});

test('query string is removed even when the URI is rewritten', () => {
  return expectForward('GET', '/', '/index.html', { y: { value: '2' } });
});

// --- Table of route acceptances and rejections --------------------------------

for (const [description, uri, expected] of CASES) {
  test(description, () => {
    if (typeof expected === 'number') {
      return expectStatus('GET', uri, expected);
    }
    return expectForward('GET', uri, expected);
  });
}

test(`table covers at least 60 cases (has ${CASES.length})`, () => {
  assert.ok(CASES.length >= 60, `expected at least 60 table cases, found ${CASES.length}`);
});

// --- /rendered: no KeyValueStore lookup, query string removal ---------------
//
// /rendered forwards straight to the rasterizer (contracts.md §5); it is
// never a gateway tile route, so it must never touch GATEWAY_KEY or the
// KeyValueStore, even with routing enabled.

test('a /rendered request does no KeyValueStore lookup', async () => {
  const { handler: onHandler, getCalls } = loadHandler({ regions: ['us-west-2', 'eu-central-1'], routing: 'on' });
  const result = await onHandler(makeEvent('GET', '/rendered/gaul-geoparquet/l1/style/4/8/5.png'));
  assert.equal(result.statusCode, undefined);
  assert.equal(getCalls.length, 0, 'expected no KeyValueStore lookups for /rendered');
});

test('the viewer query string is removed on /rendered', () => {
  return expectForward(
    'GET',
    '/rendered/gaul-geoparquet/l1/style/4/8/5.png',
    '/rendered/gaul-geoparquet/l1/style/4/8/5.png',
    { x: { value: '1' } }
  );
});

// --- /ogc: query string discarded regardless of ?f=, no KeyValueStore lookup

test('?f=html and ?f=json are both discarded and serve the JSON document', async () => {
  await expectForward(
    'GET',
    '/ogc/gaul-geoparquet/collections/l1',
    '/ogc/gaul-geoparquet/collections/l1/index.json',
    { f: { value: 'html' } }
  );
  await expectForward(
    'GET',
    '/ogc/gaul-geoparquet/collections/l1',
    '/ogc/gaul-geoparquet/collections/l1/index.json',
    { f: { value: 'json' } }
  );
});

test('an /ogc request does no KeyValueStore lookup', async () => {
  const { handler: onHandler, getCalls } = loadHandler({ regions: ['us-west-2', 'eu-central-1'], routing: 'on' });
  const result = await onHandler(makeEvent('GET', '/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad'));
  assert.equal(result.statusCode, undefined);
  assert.equal(getCalls.length, 0, 'expected no KeyValueStore lookups for /ogc');
});

// --- Request object identity ---------------------------------------------

test('a forwarded request mutates and returns the original request object', async () => {
  const event = makeEvent('GET', '/index.json', { x: { value: '1' } });
  const result = await handler(event);
  assert.equal(result, event.request, 'handler should return event.request, not a copy');
});
