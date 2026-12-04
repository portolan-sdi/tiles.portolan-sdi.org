'use strict';

// Tests for static/stats.js (review findings 5 and 6): distinguishing a
// fetch 404 (feature merged but not enabled yet, or the first nightly run
// hasn't happened) from a genuine failure, rendering a friendly empty state
// for the former instead of raw error text, plus three smaller dashboard
// fixes (CDN-missing message, throw-safety around renderUpdated/renderDaily,
// and the bytes tile's window label).
//
// Run with `node --test` from this directory (or point it at this file) --
// no npm dependencies, Node's built-in test runner and node:vm only, same
// convention as edge/test/*.test.js uses for viewer-request.js.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { makeElement, makeMapLibreStub, findAllByClassName, load, flushMicrotasks } = require('./harness');

const EMPTY_STATE_TEXT = 'Usage statistics will appear after the first nightly aggregation.';

const SUMMARY_DOC = {
  schema: 1,
  generated: '2026-12-04T03:00:00Z',
  totals: { requests: 100, tile_requests: 80, bytes: 123456, cache_hit_rate: 0.9, error_rate: 0.01 },
  windows: {
    '7d': { requests: 10, tile_requests: 8, bytes: 1000, cache_hit_rate: 0.9, error_rate: 0 },
    '30d': { requests: 50, tile_requests: 40, bytes: 50000, cache_hit_rate: 0.9, error_rate: 0 },
    '90d': { requests: 100, tile_requests: 80, bytes: 123456, cache_hit_rate: 0.9, error_rate: 0.01 }
  },
  daily: [{ date: '2026-12-01', requests: 10, tile_requests: 8, bytes: 1000, cache_hit_rate: 0.9, error_rate: 0 }]
};

const DATASETS_DOC = { schema: 1, generated: '2026-12-04T03:00:00Z', tilesets: [], catalogs: [] };
const EDGES_DOC = { schema: 1, generated: '2026-12-04T03:00:00Z', edges: {} };

function baseElements() {
  return {
    'stats-totals': makeElement('stats-totals'),
    'stats-updated': makeElement('stats-updated'),
    'stats-sparkline': makeElement('stats-sparkline'),
    'stats-daily-axis': makeElement('stats-daily-axis'),
    'stats-datasets-body': makeElement('stats-datasets-body'),
    'stats-datasets-more': makeElement('stats-datasets-more'),
    'stats-edges-list': makeElement('stats-edges-list')
  };
}

// --- finding 5: 404 vs other failures ---------------------------------

test('summary+datasets both 404: totals tile shows the friendly empty state, not error text', async () => {
  const elements = baseElements();
  const { document, fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 404 },
      '/stats/datasets.json': { status: 404 },
      '/stats/edges.json': { status: 404 }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  assert.equal(elements['stats-totals'].textContent, EMPTY_STATE_TEXT);
});

test('summary+datasets both fail with a real error (500): totals tile keeps the existing error text', async () => {
  const elements = baseElements();
  const { fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 500 },
      '/stats/datasets.json': { status: 500 },
      '/stats/edges.json': { status: 500 }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  assert.equal(elements['stats-totals'].textContent, 'Could not load stats/summary.json.');
});

test('datasets.json 404: the datasets table shows the friendly empty state', async () => {
  const elements = baseElements();
  const { fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 404 },
      '/stats/edges.json': { status: 200, json: EDGES_DOC }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  const body = elements['stats-datasets-body'];
  assert.equal(body.children.length, 1);
  const cell = body.children[0].children[0];
  assert.equal(cell.textContent, EMPTY_STATE_TEXT);
});

test('datasets.json 500: the datasets table keeps the existing error text', async () => {
  const elements = baseElements();
  const { fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 500 },
      '/stats/edges.json': { status: 200, json: EDGES_DOC }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  const body = elements['stats-datasets-body'];
  const cell = body.children[0].children[0];
  assert.equal(cell.textContent, 'Could not load stats/datasets.json.');
});

test('edges.json 404: the edges list shows the friendly empty state', async () => {
  const elements = baseElements();
  const { fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
      '/stats/edges.json': { status: 404 }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  const list = elements['stats-edges-list'];
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].textContent, EMPTY_STATE_TEXT);
});

test('edges.json 500: the edges list keeps a distinct error message, not the "no edges yet" text', async () => {
  const elements = baseElements();
  const { fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
      '/stats/edges.json': { status: 500 }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  const list = elements['stats-edges-list'];
  assert.equal(list.children[0].textContent, 'Could not load stats/edges.json.');
});

test('map.json 404: the map message is the friendly empty state', async () => {
  const elements = baseElements();
  elements['stats-map'] = makeElement('stats-map');
  elements['stats-map-message'] = makeElement('stats-map-message');
  elements['stats-legend-max'] = makeElement('stats-legend-max');
  const { fireDOMContentLoaded } = load({
    elements,
    maplibregl: makeMapLibreStub(),
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
      '/stats/edges.json': { status: 200, json: EDGES_DOC },
      '/stats/map.json': { status: 404 }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  assert.equal(elements['stats-map-message'].hidden, false);
  assert.equal(elements['stats-map-message'].textContent, EMPTY_STATE_TEXT);
});

test('map.json 500: the map message keeps the existing error text', async () => {
  const elements = baseElements();
  elements['stats-map'] = makeElement('stats-map');
  elements['stats-map-message'] = makeElement('stats-map-message');
  elements['stats-legend-max'] = makeElement('stats-legend-max');
  const { fireDOMContentLoaded } = load({
    elements,
    maplibregl: makeMapLibreStub(),
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
      '/stats/edges.json': { status: 200, json: EDGES_DOC },
      '/stats/map.json': { status: 500 }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  assert.equal(elements['stats-map-message'].textContent, 'Could not load the usage map (stats/map.json).');
});

// --- finding 6(a): MapLibre CDN script failed to load ------------------

test('maplibregl CDN script missing: the map message explains, instead of silently doing nothing', async () => {
  const elements = baseElements();
  elements['stats-map'] = makeElement('stats-map');
  elements['stats-map-message'] = makeElement('stats-map-message');
  const { fireDOMContentLoaded } = load({
    elements,
    // maplibregl intentionally omitted: a real CDN <script> failure leaves
    // the global simply undeclared.
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
      '/stats/edges.json': { status: 200, json: EDGES_DOC }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  assert.equal(elements['stats-map-message'].hidden, false);
  assert.notEqual(elements['stats-map-message'].textContent, '');
});

// --- finding 6(b): a throw inside renderUpdated/renderDaily must not become
//     an unhandled rejection, and renderDaily's failure path must still run.

test('a throwing summary document does not produce an unhandled rejection, and the daily chart shows a fallback', async () => {
  const elements = baseElements();
  const hostileSummary = {
    generated: '2026-12-04T03:00:00Z',
    get daily() {
      throw new Error('boom: hostile summary document');
    }
  };
  const unhandled = [];
  const onUnhandled = (reason) => unhandled.push(reason);
  process.on('unhandledRejection', onUnhandled);
  try {
    const { fireDOMContentLoaded } = load({
      elements,
      responses: {
        '/stats/summary.json': { status: 200, json: hostileSummary },
        '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
        '/stats/edges.json': { status: 200, json: EDGES_DOC }
      }
    });
    fireDOMContentLoaded();
    await flushMicrotasks();
    // Give any stray unhandledRejection (fired on a later microtask turn
    // than our own flush loop) a chance to surface before we assert.
    await flushMicrotasks();
  } finally {
    process.off('unhandledRejection', onUnhandled);
  }
  assert.deepEqual(unhandled, []);
  assert.notEqual(elements['stats-sparkline'].textContent, '');
});

// --- finding 6(c): the bytes tile names its window ----------------------

test('the data-served tile is labelled with its window (90d), not bare "Data served"', async () => {
  const elements = baseElements();
  const { fireDOMContentLoaded } = load({
    elements,
    responses: {
      '/stats/summary.json': { status: 200, json: SUMMARY_DOC },
      '/stats/datasets.json': { status: 200, json: DATASETS_DOC },
      '/stats/edges.json': { status: 200, json: EDGES_DOC }
    }
  });
  fireDOMContentLoaded();
  await flushMicrotasks();
  const labels = findAllByClassName(elements['stats-totals'], 'stats-tile-label').map((n) => n.textContent);
  assert.ok(labels.includes('Data served (90d)'), 'expected a "Data served (90d)" tile label, got: ' + labels.join(', '));
  assert.ok(!labels.includes('Data served'), 'the un-windowed "Data served" label must be gone');
});
