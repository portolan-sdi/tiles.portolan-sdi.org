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

// The real CloudFront Functions 10,240-byte code-size limit is enforced
// against the GENERATED (compacted, comments-stripped) code, with at least
// 700 bytes of headroom -- infra/test/edge-code-generated.test.ts (PR #19
// review, finding E2; lowered from 896 by the final review's C2 ruling).
// This is just a loose sanity cap on the raw, human-readable source, same
// as viewer-request.test.js's own (raised to 17.25 KiB by the
// basemaps-docs `/llms.txt` addition, then to 18 KiB by the 2026-12
// fonts change -- see viewer-request.test.js).
test('the committed source stays under a loose 18 KiB sanity cap', () => {
  const size = fs.statSync(SOURCE_PATH).size;
  assert.ok(size < 18 * 1024, `viewer-request.js is ${size} bytes, must stay under 18 KiB`);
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

// --- Issue #18: versioned tile paths must route like their unversioned
// sibling. The routing-key hash is derived from the gateway-manifest key
// (the tileset id) -- the version segment, when present, must never be
// folded into that key, so a request's region assignment does not flap
// between a tileset's versioned and unversioned URL forms. ------------------

test('a versioned vector path computes the same routing key as its unversioned form', async () => {
  const key = kvsKey('carto/boundaries');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const unversioned = await forward(handler, 'GET', '/vector/carto/boundaries/5/1/2.mvt');
  const versioned = await forward(handler, 'GET', '/vector/carto/boundaries/abcdef012345/5/1/2.mvt');
  assert.equal(unversioned.statusCode, undefined);
  assert.equal(versioned.statusCode, undefined);
  assert.equal(versioned.uri, '/vector/carto/boundaries/abcdef012345/5/1/2.mvt', 'forwarded unchanged');
  assert.deepEqual(selectCalls, ['gateway-eu-central-1', 'gateway-eu-central-1']);
});

test('a versioned nested tileset id computes the same routing key as its unversioned form', async () => {
  const key = kvsKey('unosat/tropical-cyclones/2018/archive1');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const unversioned = await forward(handler, 'GET', '/vector/unosat/tropical-cyclones/2018/archive1/5/1/2.mvt');
  const versioned = await forward(
    handler,
    'GET',
    '/vector/unosat/tropical-cyclones/2018/archive1/abcdef012345/5/1/2.mvt'
  );
  assert.equal(unversioned.statusCode, undefined);
  assert.equal(versioned.statusCode, undefined);
  assert.deepEqual(selectCalls, ['gateway-eu-central-1', 'gateway-eu-central-1']);
});

test('a wrong-shape segment before z/x/y is never stripped from the routing key', async () => {
  // 13 chars: not version-shaped, so it stays part of the id -- a request
  // for THIS id must get a routing key distinct from the real,
  // version-stripped "carto/boundaries" key.
  const realKey = kvsKey('carto/boundaries');
  const wrongShapeId = kvsKey('carto/boundaries/abcdef0123450');
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [realKey]: 'eu-central-1', [wrongShapeId]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/carto/boundaries/abcdef0123450/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(getCalls, [wrongShapeId], 'looked up by the full id, not the version-stripped one');
  assert.deepEqual(selectCalls, ['gateway-eu-central-1']);
});

test('a single version-shaped segment with nothing before it is its own routing key', async () => {
  // No id precedes it, so contracts §2's disambiguation rule never strips
  // it: this is an ordinary one-segment tileset id.
  const key = kvsKey('abcdef012345');
  const { handler, selectCalls, getCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/vector/abcdef012345/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
  assert.deepEqual(getCalls, [key]);
  assert.deepEqual(selectCalls, ['gateway-eu-central-1']);
});

test('a versioned basemaps path is unaffected (basemap routes are out of scope for issue #18)', async () => {
  const key = kvsKey('protomaps/abcdef012345');
  const { handler, selectCalls } = loadHandler({
    regions: REGIONS,
    routing: 'on',
    kvs: { [key]: 'eu-central-1' }
  });
  const result = await forward(handler, 'GET', '/basemaps/tiles/protomaps/abcdef012345/5/1/2.mvt');
  assert.equal(result.statusCode, undefined);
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
