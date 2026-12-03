'use strict';

// Shared test harness for viewer-request.js: loads the source text into a
// node:vm sandbox the same way edge-code.ts transforms it for a real
// deploy (strip the leading `import` line CloudFront requires but a plain
// vm script can't parse; fill in the `var ROUTING = ` marker line), and
// supplies stub `cf`/`require` globals matching the real CloudFront
// Functions runtime behaviour measured in the spike (A2): `cf.kvs()`
// returns a promise, `.get()` rejects with message `KeyNotFound` on a
// missing key.

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const nodeCrypto = require('node:crypto');

const SOURCE_PATH = path.join(__dirname, '..', 'viewer-request.js');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

const ROUTING_LINE_RE = /^var ROUTING = .*$/m;

// Mirrors edge/viewer-request.js's own key derivation (contracts.md §11),
// for tests to build kvs fixtures keyed the same way the handler looks them up.
function kvsKey(manifestKey) {
  return nodeCrypto.createHash('sha256').update(manifestKey).digest('hex').slice(0, 32);
}

function stripImportLine(source) {
  const newlineIndex = source.indexOf('\n');
  const firstLine = source.slice(0, newlineIndex);
  if (firstLine.indexOf('import ') !== 0) {
    throw new Error('expected the first line of viewer-request.js to be an import statement, got: ' + firstLine);
  }
  // Drop the import line but keep its newline, so later line numbers (and
  // the ROUTING-line regex, which is line-anchored) are unaffected.
  return source.slice(newlineIndex);
}

function injectRouting(source, regions, routing) {
  const matches = source.match(new RegExp(ROUTING_LINE_RE.source, 'gm'));
  if (!matches || matches.length !== 1) {
    throw new Error(
      `expected exactly one line matching /^var ROUTING = /, found ${matches ? matches.length : 0}`
    );
  }
  const regionsObj = {};
  for (const region of regions.slice(1)) {
    regionsObj[region] = 1;
  }
  const replacement = `var ROUTING = ${JSON.stringify({ enabled: routing === 'on', regions: regionsObj })};`;
  return source.replace(ROUTING_LINE_RE, replacement);
}

/**
 * loadHandler({ regions, routing, kvs, kvsError, requireThrows }) ->
 *   { handler, selectCalls, getCalls, requireCalls }
 *
 * - regions: full gateway region list, home region first (default ['us-west-2']).
 * - routing: "on" | "off" (default "off").
 * - kvs: map of kvs-key -> stored value, served by the stub store's get().
 * - kvsError: when true, every get() rejects (a generic store error, not KeyNotFound).
 * - requireThrows: when true, the sandbox's require() always throws (simulates
 *   crypto being unavailable), to prove that disables routing, not the site.
 * - selectCalls: every id passed to cf.selectRequestOriginById, in order.
 * - getCalls: every key passed to kvsHandle.get, in order (so a test can
 *   assert zero store lookups happened at all).
 * - requireCalls: every module name passed to require, in order (so a test
 *   can assert crypto was never even requested, e.g. with routing off).
 */
function loadHandler(opts) {
  opts = opts || {};
  const regions = opts.regions || ['us-west-2'];
  const routing = opts.routing || 'off';
  const kvsMap = opts.kvs || {};
  const kvsError = Boolean(opts.kvsError);
  const requireThrows = Boolean(opts.requireThrows);

  const code = injectRouting(stripImportLine(SOURCE), regions, routing);

  const selectCalls = [];
  const getCalls = [];
  const requireCalls = [];

  const sandbox = {
    require(name) {
      requireCalls.push(name);
      if (requireThrows) {
        throw new Error('require is unavailable (simulated)');
      }
      if (name === 'crypto') return nodeCrypto;
      throw new Error(`unexpected require("${name}") in sandbox`);
    },
    cf: {
      kvs() {
        return Promise.resolve({
          get(key) {
            getCalls.push(key);
            if (kvsError) {
              return Promise.reject(new Error('KVSInternalError'));
            }
            if (!Object.prototype.hasOwnProperty.call(kvsMap, key)) {
              return Promise.reject(new Error('KeyNotFound'));
            }
            return Promise.resolve(kvsMap[key]);
          }
        });
      },
      selectRequestOriginById(id) {
        selectCalls.push(id);
      }
    }
  };

  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: 'viewer-request.js' });
  if (typeof sandbox.handler !== 'function') {
    throw new Error('handler() must be defined by the source file');
  }
  return { handler: sandbox.handler, selectCalls, getCalls, requireCalls };
}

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

module.exports = { loadHandler, makeEvent, kvsKey, SOURCE_PATH, SOURCE };
