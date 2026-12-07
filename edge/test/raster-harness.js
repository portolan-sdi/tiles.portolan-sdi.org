'use strict';

// Test harness for edge/raster-viewer-request.js: loads the source text
// into a node:vm sandbox the same way edge-code.ts transforms it for a
// real deploy (strip the leading `import` line CloudFront requires but a
// plain vm script can't parse), and supplies stub `cf`/`require` globals
// that record every call -- this function does no KeyValueStore lookup
// and no routing at all (contracts.md §5: "GATEWAY_KEY stays null"), so
// tests assert zero calls on these stubs, never a particular response to
// them.

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE_PATH = path.join(__dirname, '..', 'raster-viewer-request.js');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

function stripImportLine(source) {
  const newlineIndex = source.indexOf('\n');
  const firstLine = source.slice(0, newlineIndex);
  if (firstLine.indexOf('import ') !== 0) {
    throw new Error('expected the first line of raster-viewer-request.js to be an import statement, got: ' + firstLine);
  }
  return source.slice(newlineIndex);
}

/**
 * loadHandler() -> { handler, selectCalls, getCalls, requireCalls }
 *
 * - selectCalls: every id passed to cf.selectRequestOriginById, in order.
 * - getCalls: every key passed to kvsHandle.get, in order.
 * - requireCalls: every module name passed to require, in order.
 *
 * All three must stay empty for every request this function handles --
 * there is no fixture/opts surface here (unlike edge/test/harness.js),
 * because this function has nothing to configure: no ROUTING marker, no
 * regions, no KeyValueStore use.
 */
function loadHandler() {
  const code = stripImportLine(SOURCE);

  const selectCalls = [];
  const getCalls = [];
  const requireCalls = [];

  const sandbox = {
    require(name) {
      requireCalls.push(name);
      throw new Error(`unexpected require("${name}") in sandbox`);
    },
    cf: {
      kvs() {
        return Promise.resolve({
          get(key) {
            getCalls.push(key);
            return Promise.reject(new Error('KeyNotFound'));
          }
        });
      },
      selectRequestOriginById(id) {
        selectCalls.push(id);
      }
    }
  };

  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: 'raster-viewer-request.js' });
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

module.exports = { loadHandler, makeEvent, SOURCE_PATH, SOURCE };
