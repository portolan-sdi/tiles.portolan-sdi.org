'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { loadHandler, makeResponseEvent, SOURCE_PATH } = require('./response-harness');

const EXPECTED_EXPOSE_HEADERS = 'ETag, Content-Length, Content-Type, X-Portolan-Build';

const handler = loadHandler();

function baseResponse(overrides) {
  return Object.assign(
    {
      statusCode: 200,
      statusDescription: 'OK',
      headers: {
        'content-type': { value: 'application/json' },
        'cache-control': { value: 'public, max-age=300, s-maxage=3600, stale-while-revalidate=86400' },
        etag: { value: '"abc123"' }
      }
    },
    overrides
  );
}

test('source file stays under 10,240 bytes', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 10240, `viewer-response.js is ${size} bytes, must stay under 10240`);
});

test('adds the CORS headers when absent', () => {
  const response = baseResponse();
  const result = handler(makeResponseEvent(response));
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
  assert.equal(result.headers['access-control-expose-headers'].value, EXPECTED_EXPOSE_HEADERS);
});

test('overwrites an existing access-control-allow-origin sent by the origin', () => {
  const response = baseResponse({
    headers: {
      'content-type': { value: 'application/json' },
      'access-control-allow-origin': { value: 'https://example.com' }
    }
  });
  const result = handler(makeResponseEvent(response));
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
});

test('overwrites an existing access-control-expose-headers sent by the origin', () => {
  const response = baseResponse({
    headers: {
      'content-type': { value: 'application/json' },
      'access-control-expose-headers': { value: 'X-Something-Else' }
    }
  });
  const result = handler(makeResponseEvent(response));
  assert.equal(result.headers['access-control-expose-headers'].value, EXPECTED_EXPOSE_HEADERS);
});

test('leaves every other header and the status untouched', () => {
  const response = baseResponse();
  const result = handler(makeResponseEvent(response));
  assert.equal(result.statusCode, 200);
  assert.equal(result.statusDescription, 'OK');
  assert.equal(result.headers['content-type'].value, 'application/json');
  assert.equal(
    result.headers['cache-control'].value,
    'public, max-age=300, s-maxage=3600, stale-while-revalidate=86400'
  );
  assert.equal(result.headers.etag.value, '"abc123"');
});

test('returns the same response object (mutated), not a copy', () => {
  const response = baseResponse();
  const result = handler(makeResponseEvent(response));
  assert.equal(result, response);
});

for (const [status, description] of [
  [304, 'Not Modified'],
  [404, 'Not Found'],
  [403, 'Forbidden']
]) {
  test(`a ${status} ${description} response also gets the CORS headers, status untouched`, () => {
    const response = baseResponse({ statusCode: status, statusDescription: description });
    const result = handler(makeResponseEvent(response));
    assert.equal(result.statusCode, status);
    assert.equal(result.statusDescription, description);
    assert.equal(result.headers['access-control-allow-origin'].value, '*');
    assert.equal(result.headers['access-control-expose-headers'].value, EXPECTED_EXPOSE_HEADERS);
  });
}

test('a response with no headers object at all still gets the CORS headers', () => {
  const response = { statusCode: 200, statusDescription: 'OK' };
  const result = handler(makeResponseEvent(response));
  assert.equal(result.headers['access-control-allow-origin'].value, '*');
  assert.equal(result.headers['access-control-expose-headers'].value, EXPECTED_EXPOSE_HEADERS);
});

// --- Never throws, even on a malformed event --------------------------------

test('an event with no response property does not throw', () => {
  assert.doesNotThrow(() => handler({}));
});

test('a null event does not throw', () => {
  assert.doesNotThrow(() => handler(null));
});

test('an event whose response is null does not throw', () => {
  assert.doesNotThrow(() => handler({ response: null }));
});

test('an event whose response.headers is a non-object primitive does not throw', () => {
  assert.doesNotThrow(() => handler({ response: { statusCode: 200, headers: 'not-an-object' } }));
});

test('undefined event does not throw', () => {
  assert.doesNotThrow(() => handler(undefined));
});
