'use strict';

// Test harness for viewer-response.js: loads the source text into a
// node:vm sandbox, the same style as harness.js for viewer-request.js.
// Unlike viewer-request.js, this file has no `import` line to strip and no
// ROUTING marker to inject -- it is loaded as-is.

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE_PATH = path.join(__dirname, '..', 'viewer-response.js');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

function loadHandler() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'viewer-response.js' });
  if (typeof sandbox.handler !== 'function') {
    throw new Error('handler() must be defined by the source file');
  }
  return sandbox.handler;
}

function makeResponseEvent(response) {
  return { response: response };
}

module.exports = { loadHandler, makeResponseEvent, SOURCE_PATH, SOURCE };
