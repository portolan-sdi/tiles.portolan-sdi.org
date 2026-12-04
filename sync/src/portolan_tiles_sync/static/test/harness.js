'use strict';

// Test harness for stats.js (review findings 5/6): loads the source text
// into a node:vm sandbox -- same approach as edge/test/harness.js uses for
// viewer-request.js -- with minimal `document`/`fetch`/`maplibregl` stubs,
// since stats.js is a plain browser IIFE with no module exports and no
// `window.` references (confirmed by inspection), so everything it does is
// only observable through DOM side effects and fetch() calls.

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE_PATH = path.join(__dirname, '..', 'stats.js');
const SOURCE = fs.readFileSync(SOURCE_PATH, 'utf8');

// A minimal stand-in for a DOM element: enough for el()'s className/
// textContent/appendChild, setAttribute/getAttribute (used directly and via
// SVG createElementNS calls), style.* assignment, and the few other reads
// stats.js makes (hidden, clientWidth, querySelectorAll, addEventListener).
function makeElement(id) {
  return {
    id: id || null,
    className: null,
    _text: '',
    _html: '',
    children: [],
    attrs: {},
    style: {},
    hidden: false,
    clientWidth: 1024,
    listeners: {},
    get textContent() {
      return this._text;
    },
    set textContent(v) {
      this._text = v;
      this.children = [];
    },
    get innerHTML() {
      return this._html;
    },
    set innerHTML(v) {
      this._html = v;
      this.children = [];
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    insertBefore(child) {
      this.children.unshift(child);
      return child;
    },
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
    },
    addEventListener(type, cb) {
      (this.listeners[type] = this.listeners[type] || []).push(cb);
    },
    querySelectorAll() {
      return [];
    }
  };
}

// Finds every descendant (recursively) whose className equals `cls`, in
// appendChild order -- enough for tests to dig a label/value span out of
// the totals tiles stats.js builds with el().
function findAllByClassName(root, cls) {
  const out = [];
  (function walk(node) {
    if (!node || !node.children) return;
    node.children.forEach(function (child) {
      if (child.className === cls) out.push(child);
      walk(child);
    });
  })(root);
  return out;
}

function makeDocument(elementsById) {
  const map = Object.assign({}, elementsById);
  return {
    _domContentLoadedListeners: [],
    addEventListener(type, cb) {
      if (type === 'DOMContentLoaded') this._domContentLoadedListeners.push(cb);
    },
    getElementById(id) {
      return Object.prototype.hasOwnProperty.call(map, id) ? map[id] : null;
    },
    createElement(_tag) {
      return makeElement(null);
    },
    createElementNS(_ns, _tag) {
      return makeElement(null);
    }
  };
}

// responses: { url: { status, json } }. A url not present rejects (network
// error), matching a real fetch() throwing on a connection failure rather
// than resolving with a response object.
function makeFetch(responses) {
  return function fakeFetch(url) {
    const resp = responses[url];
    if (!resp) {
      return Promise.reject(new Error('no fake response configured for ' + url));
    }
    return Promise.resolve({
      ok: resp.status >= 200 && resp.status < 300,
      status: resp.status,
      json() {
        return resp.json !== undefined
          ? Promise.resolve(resp.json)
          : Promise.reject(new Error('fake response has no json body'));
      }
    });
  };
}

// A minimal maplibregl stand-in: `Map` fires its "load" handler on the next
// microtask (so tests still await, rather than relying on something
// genuinely synchronous the real library never is), everything else is a
// no-op recorder.
function makeMapLibreStub() {
  function FakeMap(opts) {
    this.opts = opts;
    this.touchZoomRotate = { disableRotation() {} };
    this._layers = {};
    this._sources = {};
  }
  FakeMap.prototype.addControl = function () {};
  FakeMap.prototype.on = function (event, cb) {
    if (event === 'load') Promise.resolve().then(cb);
  };
  FakeMap.prototype.addLayer = function (layer) {
    this._layers[layer.id] = layer;
  };
  FakeMap.prototype.addSource = function (id, source) {
    this._sources[id] = source;
  };
  FakeMap.prototype.getLayer = function (id) {
    return this._layers[id] || null;
  };
  FakeMap.prototype.getSource = function (id) {
    return this._sources[id] || null;
  };
  FakeMap.prototype.getCanvas = function () {
    return { style: {} };
  };
  FakeMap.prototype.jumpTo = function () {};
  FakeMap.prototype.setLayoutProperty = function () {};

  function FakePopup() {}
  FakePopup.prototype.setLngLat = function () {
    return this;
  };
  FakePopup.prototype.setDOMContent = function () {
    return this;
  };
  FakePopup.prototype.addTo = function () {
    return this;
  };
  FakePopup.prototype.remove = function () {
    return this;
  };

  function FakeNavigationControl() {}

  return { Map: FakeMap, Popup: FakePopup, NavigationControl: FakeNavigationControl };
}

// Runs stats.js in a fresh sandbox and returns { document, fireDOMContentLoaded }.
// `maplibregl` omitted entirely (not just `undefined`) reproduces the real
// "CDN script tag failed to load" case: the global identifier is simply
// never declared, so `typeof maplibregl === "undefined"` inside stats.js
// without a ReferenceError, exactly like a real browser with no window
// property of that name.
function load({ elements, responses, maplibregl } = {}) {
  const document = makeDocument(elements || {});
  const sandbox = { document, fetch: makeFetch(responses || {}), console };
  if (maplibregl !== undefined) sandbox.maplibregl = maplibregl;
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'stats.js' });

  function fireDOMContentLoaded() {
    document._domContentLoadedListeners.forEach(function (cb) {
      cb();
    });
  }

  return { document, fireDOMContentLoaded };
}

// Lets a chain of already-settled promises (every fetch stub above resolves
// synchronously-ish, never a real timer) drain fully before a test reads
// DOM state -- `n` hops is comfortably more than stats.js's deepest chain.
async function flushMicrotasks(n = 20) {
  for (let i = 0; i < n; i += 1) {
    await Promise.resolve();
  }
}

module.exports = {
  SOURCE_PATH,
  SOURCE,
  makeElement,
  makeDocument,
  makeFetch,
  makeMapLibreStub,
  findAllByClassName,
  load,
  flushMicrotasks
};
