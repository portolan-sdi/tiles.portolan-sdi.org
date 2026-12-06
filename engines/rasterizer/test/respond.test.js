import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  imageResponse,
  errorResponse,
  optionsResponse,
  etagOf,
  ifNoneMatchMatches,
  EXPOSE_HEADERS,
} from '../src/respond.js';

// contracts.md §14 — the exact header values, both Cache-Control strings,
// and the ETag rule.

const MUTABLE_CACHE_CONTROL =
  'public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800';
const NOT_FOUND_CACHE_CONTROL = 'public, max-age=300';
const NO_STORE_CACHE_CONTROL = 'no-store';

test('EXPOSE_HEADERS is the exact contract list', () => {
  assert.equal(EXPOSE_HEADERS, 'ETag, Content-Length, Content-Type, X-Portolan-Renderer');
});

test('etagOf is the first 128 bits of SHA-256, hex, quoted', () => {
  // Independently precomputed (the same value pmtiles-gateway's Rust
  // `tile_etag` test pins for the same input and algorithm):
  // python3 -c "import hashlib; print(hashlib.sha256(b'tile bytes').digest()[:16].hex())"
  const expected = '"64317aee63519f55efc882b8fa765735"';
  assert.equal(etagOf(Buffer.from('tile bytes')), expected);
});

test('etagOf is deterministic and content-derived', () => {
  const a = etagOf(Buffer.from('a'));
  const b = etagOf(Buffer.from('a'));
  const c = etagOf(Buffer.from('b'));
  assert.equal(a, b);
  assert.notEqual(a, c);
  assert.equal(a.length, 34);
  assert.ok(a.startsWith('"') && a.endsWith('"'));
});

function assertCommonHeaders(headers, rendererVersion) {
  assert.equal(headers['Access-Control-Allow-Origin'], '*');
  assert.equal(headers['Access-Control-Expose-Headers'], EXPOSE_HEADERS);
  assert.equal(headers['Timing-Allow-Origin'], '*');
  assert.equal(headers['X-Content-Type-Options'], 'nosniff');
  assert.equal(headers['X-Portolan-Renderer'], `chiitiler/${rendererVersion}`);
}

test('imageResponse: 200 with mutable cache-control, ETag and Server-Timing', () => {
  const body = Buffer.from('fake png bytes');
  const result = imageResponse({
    body,
    ext: 'png',
    rendererVersion: '2.0.5',
    timings: { style: 12, render: 340, total: 352 },
  });
  assert.equal(result.status, 200);
  assertCommonHeaders(result.headers, '2.0.5');
  assert.equal(result.headers['Content-Type'], 'image/png');
  assert.equal(result.headers['Content-Length'], String(body.length));
  assert.equal(result.headers['Cache-Control'], MUTABLE_CACHE_CONTROL);
  assert.equal(result.headers.ETag, etagOf(body));
  assert.equal(result.headers['Server-Timing'], 'style;dur=12, render;dur=340, total;dur=352');
  assert.equal(result.body, body);
});

test('imageResponse: Content-Type by extension', () => {
  const body = Buffer.from('x');
  const timings = { style: 0, render: 0, total: 0 };
  assert.equal(
    imageResponse({ body, ext: 'png', rendererVersion: '1', timings }).headers['Content-Type'],
    'image/png',
  );
  assert.equal(
    imageResponse({ body, ext: 'webp', rendererVersion: '1', timings }).headers['Content-Type'],
    'image/webp',
  );
  assert.equal(
    imageResponse({ body, ext: 'jpg', rendererVersion: '1', timings }).headers['Content-Type'],
    'image/jpeg',
  );
});

test('errorResponse: 404 carries the short-cache Cache-Control', () => {
  const result = errorResponse(404, 'not found', { rendererVersion: '2.0.5' });
  assert.equal(result.status, 404);
  assertCommonHeaders(result.headers, '2.0.5');
  assert.equal(result.headers['Content-Type'], 'application/json');
  assert.equal(result.headers['Cache-Control'], NOT_FOUND_CACHE_CONTROL);
  assert.equal(result.headers['Content-Length'], String(Buffer.byteLength(result.body)));
  assert.deepEqual(JSON.parse(result.body), { error: 'not found' });
  assert.equal(result.headers.ETag, undefined);
});

// contracts.md §14: "Every response carries ... Server-Timing" — including
// error and OPTIONS responses, not just the 200/304 image case (review
// round 1, Important finding 1). At least `total` always; `style`/`render`
// only when those phases actually ran.

test('errorResponse: no timings given still carries Server-Timing with a total entry', () => {
  const result = errorResponse(404, 'not found', { rendererVersion: '2.0.5' });
  assert.equal(result.headers['Server-Timing'], 'total;dur=0');
});

test('errorResponse: timings with only total', () => {
  const result = errorResponse(404, 'not found', {
    rendererVersion: '2.0.5',
    timings: { total: 7 },
  });
  assert.equal(result.headers['Server-Timing'], 'total;dur=7');
});

test('errorResponse: timings with style and total (style phase ran, render did not)', () => {
  const result = errorResponse(404, 'not found', {
    rendererVersion: '2.0.5',
    timings: { style: 3, total: 9 },
  });
  assert.equal(result.headers['Server-Timing'], 'style;dur=3, total;dur=9');
});

test('errorResponse: timings with style, render and total', () => {
  const result = errorResponse(502, 'render failed', {
    rendererVersion: '2.0.5',
    timings: { style: 3, render: 40, total: 44 },
  });
  assert.equal(result.headers['Server-Timing'], 'style;dur=3, render;dur=40, total;dur=44');
});

test('errorResponse: 502 and 503 carry no-store', () => {
  for (const status of [502, 503]) {
    const result = errorResponse(status, 'bad gateway', { rendererVersion: '2.0.5' });
    assert.equal(result.status, status);
    assert.equal(result.headers['Cache-Control'], NO_STORE_CACHE_CONTROL);
  }
});

test('errorResponse body never echoes anything beyond the fixed message', () => {
  const result = errorResponse(404, 'not found', { rendererVersion: '2.0.5' });
  assert.equal(result.body, JSON.stringify({ error: 'not found' }));
});

test('optionsResponse: 204 with the allow headers and no Content-Length', () => {
  const result = optionsResponse({ rendererVersion: '2.0.5' });
  assert.equal(result.status, 204);
  assertCommonHeaders(result.headers, '2.0.5');
  assert.equal(result.headers['Access-Control-Allow-Methods'], 'GET, HEAD, OPTIONS');
  assert.equal(result.headers['Access-Control-Allow-Headers'], 'If-None-Match');
  assert.equal(result.headers['Access-Control-Max-Age'], '86400');
  assert.equal(result.headers['Content-Length'], undefined);
  assert.equal(result.body, '');
});

test('optionsResponse: carries Server-Timing with a total entry', () => {
  const result = optionsResponse({ rendererVersion: '2.0.5' });
  assert.equal(result.headers['Server-Timing'], 'total;dur=0');

  const withTiming = optionsResponse({ rendererVersion: '2.0.5', timings: { total: 2 } });
  assert.equal(withTiming.headers['Server-Timing'], 'total;dur=2');
});

// RFC 7232 §2.3.2/§3.2 If-None-Match semantics (review round 1, Important
// finding 2): comma-separated list, weak comparison (a `W/` prefix on
// either side is ignored), and `*` matches unconditionally.

test('ifNoneMatchMatches: exact single value matches', () => {
  assert.equal(ifNoneMatchMatches('"abc"', '"abc"'), true);
});

test('ifNoneMatchMatches: a non-matching single value does not match', () => {
  assert.equal(ifNoneMatchMatches('"xyz"', '"abc"'), false);
});

test('ifNoneMatchMatches: multiple validators, ours second', () => {
  assert.equal(ifNoneMatchMatches('"zzz", "abc"', '"abc"'), true);
});

test('ifNoneMatchMatches: a non-matching list does not match', () => {
  assert.equal(ifNoneMatchMatches('"zzz", "yyy"', '"abc"'), false);
});

test('ifNoneMatchMatches: weak prefix on the header side uses weak comparison', () => {
  assert.equal(ifNoneMatchMatches('W/"abc"', '"abc"'), true);
});

test('ifNoneMatchMatches: weak prefix on the etag side uses weak comparison', () => {
  assert.equal(ifNoneMatchMatches('"abc"', 'W/"abc"'), true);
});

test('ifNoneMatchMatches: "*" matches unconditionally', () => {
  assert.equal(ifNoneMatchMatches('*', '"anything"'), true);
});

test('ifNoneMatchMatches: tolerates surrounding whitespace in the list', () => {
  assert.equal(ifNoneMatchMatches('  "zzz" ,  "abc"  ', '"abc"'), true);
});

test('ifNoneMatchMatches: a missing or empty header does not match', () => {
  assert.equal(ifNoneMatchMatches(undefined, '"abc"'), false);
  assert.equal(ifNoneMatchMatches('', '"abc"'), false);
});
