'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { loadHandler, makeEvent, SOURCE_PATH } = require('./raster-harness');
const { CASES } = require('./raster-cases');

// contracts.md §5's "second viewer-request function" subsection: this is a
// second, independent CloudFront Function attached only to the /raster/*
// cache behaviour. Nothing is shared with edge/viewer-request.js on
// purpose -- it reimplements its own closed list of baseline checks.
const { handler, getCalls, selectCalls, requireCalls } = loadHandler();

async function expectForward(method, uri, expectedUri, qs) {
  const event = makeEvent(method, uri, qs);
  const result = await handler(event);
  assert.equal(result.statusCode, undefined, `expected a forwarded request for ${uri}, got a response`);
  assert.equal(result.uri, expectedUri);
  assert.equal(Object.keys(result.querystring).length, 0, 'querystring must always be emptied on forward');
}

async function expectStatus(method, uri, status) {
  const event = makeEvent(method, uri);
  const result = await handler(event);
  assert.equal(result.statusCode, status, `expected ${status} for ${method} ${uri}`);
}

// --- Source size constraint (contracts.md §5) -----------------------------

// This function's own 10,240-byte CloudFront Functions budget is enforced
// against the generated (compacted) code in
// infra/test/raster-edge-code-generated.test.ts; this is just a loose
// sanity cap on the raw, human-readable source.
test('source file stays under a loose 16 KiB sanity cap', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 16 * 1024, `raster-viewer-request.js is ${size} bytes, must stay under 16 KiB`);
});

// --- Method handling --------------------------------------------------------

test('GET is allowed', () => expectForward('GET', '/raster/a/b/p/4/8/5.png', '/raster/a/b/p/4/8/5.png'));
test('HEAD is allowed and routes identically to GET', () =>
  expectForward('HEAD', '/raster/a/b/p/4/8/5.png', '/raster/a/b/p/4/8/5.png'));
test('OPTIONS is allowed and routes identically to GET', () =>
  expectForward('OPTIONS', '/raster/a/b/p/4/8/5.png', '/raster/a/b/p/4/8/5.png'));

for (const method of ['POST', 'PUT', 'DELETE', 'PATCH']) {
  test(`${method} is rejected with 405 and an allow header`, async () => {
    const result = await handler(makeEvent(method, '/raster/a/b/p/4/8/5.png'));
    assert.equal(result.statusCode, 405);
    assert.equal(result.headers.allow.value, 'GET, HEAD, OPTIONS');
  });
}

test('405 response body is present', async () => {
  const result = await handler(makeEvent('POST', '/raster/a/b/p/4/8/5.png'));
  assert.equal(JSON.parse(result.body).error, 'method not allowed');
});

// --- 404 shape ---------------------------------------------------------------

test('404 response has the exact required body, content-type and cache-control', async () => {
  const result = await handler(makeEvent('GET', '/raster/wb-fwi/fwi-rp10/fwi/statistics'));
  assert.equal(result.statusCode, 404);
  assert.equal(result.body, '{"error":"not found"}');
  assert.equal(result.headers['content-type'].value, 'application/json');
  assert.equal(result.headers['cache-control'].value, 'public, max-age=300');
});

// --- CORS on function-generated responses (issue #13; no viewer-response
// function exists for /raster/* at all, contracts §5, so these must carry
// the header directly, exactly as the main function's 404/405 do) --------

test('404 response carries access-control-allow-origin: *', async () => {
  const result = await handler(makeEvent('GET', '/raster/wb-fwi/fwi-rp10/fwi/statistics'));
  assert.equal(result.statusCode, 404);
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
});

test('405 response carries access-control-allow-origin: *', async () => {
  const result = await handler(makeEvent('POST', '/raster/a/b/p/4/8/5.png'));
  assert.equal(result.statusCode, 405);
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
});

// --- Query string removal (REVIEW FOCUS 1) -----------------------------------

test('the viewer query string is removed on /raster', () => {
  return expectForward('GET', '/raster/a/b/p/4/8/5.png', '/raster/a/b/p/4/8/5.png', { x: { value: '1' } });
});

// --- Step-bearing temporal tile paths (task 6) -------------------------------
// No code change in raster-viewer-request.js backs this: idSegs =
// segs.slice(0, n - 4) already accepts any prefix of >= 2 valid segments, so
// a step segment immediately before {z}/{x}/{y} forwards unchanged today.
// This pins that behaviour so a later grammar tightening cannot silently
// break temporal tiles.

test('a step-segment raster tile path is forwarded unchanged', () => {
  return expectForward('GET', '/raster/cat/col/natural/2025-Q4/8/1/2.png',
                             '/raster/cat/col/natural/2025-Q4/8/1/2.png', {});
});

test('a step-segment raster tile path still has its query string discarded', () => {
  return expectForward('GET', '/raster/cat/col/natural/2025-Q4/8/1/2.png',
                             '/raster/cat/col/natural/2025-Q4/8/1/2.png', { v: { value: '3' } });
});

// --- The real multi-asset RGB mosaic id (task 12, SDD 2026-12-30) ----------
// This id has one more path segment than a plain single-asset record (the
// band-group segment, "B04-B03-B02") in addition to the catalog/collection
// path -- confirming the Global Constraint for real, rather than trusting
// that idSegs = segs.slice(0, n - 4) generalizes, since this is the exact
// production id the IAM glob test (infra/test/raster-data-stack.test.ts)
// also pins.

test('the real sentinel-2 band-group mosaic id forwards unchanged', () => {
  const uri = '/raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/natural/10/512/340.png';
  return expectForward('GET', uri, uri);
});

test('the real sentinel-2 band-group mosaic id with an explicit step forwards unchanged', () => {
  const uri = '/raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/natural/2025.Q4/10/512/340.png';
  return expectForward('GET', uri, uri);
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

test(`table covers at least 25 cases (has ${CASES.length})`, () => {
  assert.ok(CASES.length >= 25, `expected at least 25 table cases, found ${CASES.length}`);
});

// --- No KeyValueStore lookup, ever (contracts §5: GATEWAY_KEY stays null) ---

test('a /raster request does no KeyValueStore lookup', async () => {
  const result = await handler(makeEvent('GET', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png'));
  assert.equal(result.statusCode, undefined);
  assert.equal(getCalls.length, 0, 'expected no KeyValueStore lookups for /raster');
  assert.equal(selectCalls.length, 0, 'expected no origin selection for /raster');
  assert.equal(requireCalls.length, 0, 'expected no require() calls for /raster (no crypto needed)');
});

// --- Request object identity ---------------------------------------------

test('a forwarded request mutates and returns the original request object', async () => {
  const event = makeEvent('GET', '/raster/a/b/p/4/8/5.png', { x: { value: '1' } });
  const result = await handler(event);
  assert.equal(result, event.request, 'handler should return event.request, not a copy');
});
