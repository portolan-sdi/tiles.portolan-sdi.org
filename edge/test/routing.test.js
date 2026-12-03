'use strict';

// Edge routing behaviour (contracts.md §5, §11): for a request already
// classified as a genuine gateway tile request by routeVector/
// routeBasemaps -- never by independently re-deriving a key from the URI
// -- and only when routing is enabled, the handler looks the gateway-
// manifest key up in the KeyValueStore and selects that region's origin.
// Every fallback path (missing key, store error, unknown or hostile
// value, routing off, a non-tile route, crypto/store unavailable) must
// leave the default origin selected and must never turn the request into
// an error (spike answer A2: an uncaught exception here is a 503 for
// every request on the distribution, not just this one).

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { loadHandler, makeEvent, kvsKey, SOURCE_PATH } = require('./harness');
const { CASES } = require('./cases');

const REGIONS = ['us-west-2', 'eu-central-1'];

function forward(handler, method, uri, qs) {
  return handler(makeEvent(method, uri, qs));
}

// Fallback cases must behave byte-for-byte like routing being off entirely
// -- not just "no select call" -- so every fallback test below also diffs
// the returned request against a fresh routing-off run of the same request.
async function assertMatchesRoutingOff(result, regions, method, uri, qs) {
  const { handler: offHandler } = loadHandler({ regions, routing: 'off', kvs: {} });
  const offResult = await offHandler(makeEvent(method, uri, qs));
  assert.deepEqual(JSON.parse(JSON.stringify(result)), JSON.parse(JSON.stringify(offResult)));
}

test('the committed source stays under 10,240 bytes', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 10240, `viewer-request.js is ${size} bytes, must stay under 10240`);
});

// --- Positive cases ---------------------------------------------------------

test('routes a tileset assigned to eu-central-1 to that origin', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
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
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/basemaps/tiles/protomaps/abc123/3/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/basemaps/tiles/protomaps/abc123/3/1/2.mvt');
  assert.deepEqual(selectCalls, ['gateway-eu-central-1']);
});

// --- C1: the key must come from the SAME classification that accepted the
// route, never an independent re-derivation from the URI -- otherwise a
// non-tile route (TileJSON above all) can collide with an unrelated tile
// route's stored key and get sent to a gateway that has no such route. ----

test('a tilejson request does not collide with a shorter stored tile-route key', async () => {
  // The old (deleted) generic "drop the last 3 segments" derivation would
  // have computed the key for tileset "a/b" here -- wrongly, since the
  // real tileset id for this request is "a/b/c/d".
  const collidingKey = kvsKey('a/b');
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [collidingKey]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/a/b/c/d/tilejson.json');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/vector/a/b/c/d/tilejson.json');
  assert.equal(getCalls.length, 0, 'tilejson must do no store lookup');
  assert.equal(selectCalls.length, 0);
});

test('a tilejson request does not collide with a single-segment stored tile-route key', async () => {
  const collidingKey = kvsKey('carto');
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [collidingKey]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/x/y/tilejson.json');
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, '/vector/carto/x/y/tilejson.json');
  assert.equal(getCalls.length, 0);
  assert.equal(selectCalls.length, 0);
});

for (const segCount of [2, 3, 4]) {
  test(`a tilejson request with a ${segCount}-segment tileset id does no lookup`, async () => {
    const idSegs = [];
    for (let i = 0; i < segCount; i++) idSegs.push('seg' + i);
    const uri = '/vector/' + idSegs.join('/') + '/tilejson.json';
    const { handler, selectCalls, getCalls } = loadHandler({ regions: REGIONS, routing: 'on', kvs: {} });
    const result = await forward(handler, 'GET', uri);
    assert.equal(result.statusCode, undefined);
    assert.equal(result.uri, uri);
    assert.equal(getCalls.length, 0);
    assert.equal(selectCalls.length, 0);
  });
}

test('every non-tile route family under /vector/ and /basemaps/ does no lookup', async () => {
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: {
      [kvsKey('carto/boundaries')]: 'eu-central-1',
      [kvsKey('world')]: 'eu-central-1',
      [kvsKey('default')]: 'eu-central-1'
    }
  });
  const uris = [
    '/vector/carto/boundaries/tilejson.json',
    '/styles/usgs/elevation/default.json',
    '/basemaps/world.json',
    '/basemaps/styles/default.json',
    '/basemaps/sprites/sprite.json',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf',
    '/index.json'
  ];
  for (const uri of uris) {
    const result = await forward(handler, 'GET', uri);
    assert.equal(result.statusCode, undefined, `expected ${uri} to forward`);
  }
  assert.equal(getCalls.length, 0, 'no non-tile route may do a store lookup');
  assert.equal(selectCalls.length, 0);
});

test('an invalid tile-shaped vector path 404s with no lookup', async () => {
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [kvsKey('carto/boundaries')]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/x/2.mvt');
  assert.equal(result.statusCode, 404);
  assert.equal(getCalls.length, 0);
  assert.equal(selectCalls.length, 0);
});

test('a disallowed extension on a tile-shaped vector path 404s with no lookup', async () => {
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [kvsKey('carto/boundaries')]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.json');
  assert.equal(result.statusCode, 404);
  assert.equal(getCalls.length, 0);
  assert.equal(selectCalls.length, 0);
});

// --- Fallback cases: every one must be indistinguishable from routing off --

test('a missing key uses the default origin', async () => {
  const { handler, selectCalls } = loadHandler({ regions: REGIONS, routing: 'on', kvs: {} });
  const uri = '/vector/carto/boundaries/5/1/2.mvt';
  const result = await forward(handler, 'GET', uri);
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, uri);
  assert.deepEqual(selectCalls, []);
  await assertMatchesRoutingOff(result, REGIONS, 'GET', uri);
});

test('a rejecting lookup uses the default origin', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' },
    kvsError: true
  });
  const uri = '/vector/carto/boundaries/5/1/2.mvt';
  const result = await forward(handler, 'GET', uri);
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, uri);
  assert.deepEqual(selectCalls, []);
  await assertMatchesRoutingOff(result, REGIONS, 'GET', uri);
});

test('a region not in the generated set is ignored', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'ap-southeast-1' }
  });
  const uri = '/vector/carto/boundaries/5/1/2.mvt';
  const result = await forward(handler, 'GET', uri);
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(selectCalls, []);
  await assertMatchesRoutingOff(result, REGIONS, 'GET', uri);
});

for (const pollutingValue of ['constructor', '__proto__', 'hasOwnProperty']) {
  test(`a prototype-polluting value ("${pollutingValue}") is ignored`, async () => {
    const key = kvsKey('carto/boundaries');
    const { handler, selectCalls } = loadHandler({
      regions: REGIONS,
      routing: 'on',
      kvs: { [key]: pollutingValue }
    });
    const uri = '/vector/carto/boundaries/5/1/2.mvt';
    const result = await forward(handler, 'GET', uri);
    assert.equal(result.statusCode, undefined);
    assert.deepEqual(selectCalls, []);
    await assertMatchesRoutingOff(result, REGIONS, 'GET', uri);
  });
}

test('a non-string value is ignored', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 42 }
  });
  const uri = '/vector/carto/boundaries/5/1/2.mvt';
  const result = await forward(handler, 'GET', uri);
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(selectCalls, []);
  await assertMatchesRoutingOff(result, REGIONS, 'GET', uri);
});

test('the home region is never selected', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'us-west-2' }
  });
  const uri = '/vector/carto/boundaries/5/1/2.mvt';
  const result = await forward(handler, 'GET', uri);
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(selectCalls, []);
  await assertMatchesRoutingOff(result, REGIONS, 'GET', uri);
});

// --- I1: crypto/the store must be acquired lazily, never at module load --

test('a require failure (crypto unavailable) falls back to the default origin without throwing', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' },
    requireThrows: true
  });
  const uri = '/vector/carto/boundaries/5/1/2.mvt';
  const result = await forward(handler, 'GET', uri);
  assert.equal(result.statusCode, undefined);
  assert.equal(result.uri, uri);
  assert.deepEqual(selectCalls, []);
});

test('routing off does no lookup at all, and never touches crypto or the store', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls, getCalls, requireCalls } = loadHandler({
    regions: REGIONS,
    routing: 'off',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.equal(getCalls.length, 0, 'routing off must do no store lookup');
  assert.equal(selectCalls.length, 0);
  assert.equal(requireCalls.length, 0, 'routing off must never request crypto');
});

test('a non-gateway route does no lookup', async () => {
  const { handler, selectCalls, getCalls } = loadHandler({ regions: REGIONS, routing: 'on', kvs: {} });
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
  const { handler, selectCalls, getCalls } = loadHandler({ regions: REGIONS, routing: 'on', kvs: {} });
  const notFound = await forward(handler, 'GET', '/does-not-exist');
  assert.equal(notFound.statusCode, 404);
  const notAllowed = await forward(handler, 'POST', '/vector/carto/boundaries/5/1/2.mvt');
  assert.equal(notAllowed.statusCode, 405);
  assert.equal(getCalls.length, 0, 'a 404/405 response must do no store lookup');
  assert.equal(selectCalls.length, 0);
});

test('every existing case in viewer-request.test.js still passes with routing on', async () => {
  const { handler, selectCalls } = loadHandler({ regions: REGIONS, routing: 'on', kvs: {} });
  for (const [description, uri, expected] of CASES) {
    const result = await forward(handler, 'GET', uri);
    if (typeof expected === 'number') {
      assert.equal(result.statusCode, expected, `${description}: expected ${expected} for ${uri}`);
    } else {
      assert.equal(result.statusCode, undefined, `${description}: expected a forward for ${uri}`);
      assert.equal(result.uri, expected, `${description}: expected uri ${expected} for ${uri}`);
    }
  }
  assert.equal(selectCalls.length, 0, 'an empty store must never select a non-default origin');
});
