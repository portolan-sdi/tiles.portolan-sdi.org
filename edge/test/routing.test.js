'use strict';

// Edge routing behaviour (contracts.md §5, §11): for /vector/* and
// /basemaps/tiles/* only, and only when routing is enabled, the handler
// looks the gateway-manifest key up in the KeyValueStore and selects that
// region's origin. Every fallback path (missing key, store error, unknown
// or hostile value, routing off, a non-gateway route) must leave the
// default origin selected and must never turn the request into an error
// (spike answer A2: an uncaught exception here is a 503 for every request
// on the distribution, not just this one).

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { loadHandler, makeEvent, kvsKey, SOURCE_PATH } = require('./harness');
const { CASES } = require('./cases');

function forward(handler, method, uri, qs) {
  return handler(makeEvent(method, uri, qs));
}

test('the committed source stays under 10,240 bytes', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 10240, `viewer-request.js is ${size} bytes, must stay under 10240`);
});

test('routes a tileset assigned to eu-central-1 to that origin', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/vector/carto/boundaries/5/1/2.mvt');
  assert.deepEqual(selectCalls, ['gateway-eu-central-1']);
});

test('routes a basemap build by its set/build key', async () => {
  const key = kvsKey('protomaps/abc123');
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/basemaps/tiles/protomaps/abc123/3/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/basemaps/tiles/protomaps/abc123/3/1/2.mvt');
  assert.deepEqual(selectCalls, ['gateway-eu-central-1']);
});

test('a missing key uses the default origin', async () => {
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: {}
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/vector/carto/boundaries/5/1/2.mvt');
  assert.deepEqual(selectCalls, []);
});

test('a rejecting lookup uses the default origin', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: { [key]: 'eu-central-1' },
    kvsError: true
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/vector/carto/boundaries/5/1/2.mvt');
  assert.deepEqual(selectCalls, []);
});

test('a region not in the generated set is ignored', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: { [key]: 'ap-southeast-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(selectCalls, []);
});

for (const pollutingValue of ['constructor', '__proto__', 'hasOwnProperty']) {
  test(`a prototype-polluting value ("${pollutingValue}") is ignored`, async () => {
    const key = kvsKey('carto/boundaries');
    const { handler, selectCalls } = loadHandler({
      regions: ['us-west-2', 'eu-central-1'],
      routing: 'on',
      kvs: { [key]: pollutingValue }
    });
    const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
    assert.equal(result.statusCode, undefined);
    assert.deepEqual(selectCalls, []);
  });
}

test('a non-string value is ignored', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: { [key]: 42 }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(selectCalls, []);
});

test('the home region is never selected', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: { [key]: 'us-west-2' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(selectCalls, []);
});

test('routing off does no lookup at all', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'off',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(getCalls.length, 0, 'routing off must do no store lookup');
  assert.equal(selectCalls.length, 0);
});

test('a non-gateway route does no lookup', async () => {
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: {}
  });
  const nonGatewayUris = [
    '/index.json',
    '/styles/a/b/c.json',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf',
    '/basemaps/world.json',
    '/basemaps/sprites/sprite.json'
  ];
  for (const uri of nonGatewayUris) {
    const result = await forward(handler, 'GET', uri);
    assert.equal(result.statusCode, undefined, `expected ${uri} to forward`);
  }
  assert.equal(getCalls.length, 0, 'a non-gateway route must do no store lookup');
  assert.equal(selectCalls.length, 0);
});

test('a 404 or 405 response does no lookup', async () => {
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: {}
  });
  const notFound = await forward(handler, 'GET', '/does-not-exist');
  assert.equal(notFound.statusCode, 404);
  const notAllowed = await forward(handler, 'POST', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(notAllowed.statusCode, 405);
  assert.equal(getCalls.length, 0, 'a 404/405 response must do no store lookup');
  assert.equal(selectCalls.length, 0);
});

test('every existing case in viewer-request.test.js still passes with routing on', async () => {
  const { handler } = loadHandler({
    regions: ['us-west-2', 'eu-central-1'],
    routing: 'on',
    kvs: {}
  });
  for (const [description, uri, expected] of CASES) {
    const result = await forward(handler, 'GET', uri);
    if (typeof expected === 'number') {
      assert.equal(result.statusCode, expected, `${description}: expected ${expected} for ${uri}`);
    } else {
      assert.equal(result.statusCode, undefined, `${description}: expected a forward for ${uri}`);
      assert.equal(result.uri, expected, `${description}: expected uri ${expected} for ${uri}`);
    }
  }
});
