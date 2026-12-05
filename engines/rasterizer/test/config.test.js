import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadConfig } from '../src/config.js';

// contracts.md §14 (and this task's controller corrections): defaults, the
// PUBLIC_BASE trailing-slash/https rules, and numeric env-var validation.

test('defaults match the contract when no env vars are set', () => {
  const config = loadConfig({});
  assert.deepEqual(config, {
    publicBase: 'https://tiles.portolan-sdi.org',
    chiitilerBase: 'http://127.0.0.1:3000',
    tileSize: 256,
    renderTimeoutMs: 20000,
    styleFetchTimeoutMs: 4000,
    maxImageBytes: 4194304,
    rendererVersion: '2.0.5',
  });
});

test('strips a single trailing slash from PUBLIC_BASE', () => {
  const config = loadConfig({ PUBLIC_BASE: 'https://example.test/' });
  assert.equal(config.publicBase, 'https://example.test');
});

test('does not strip more than one trailing slash', () => {
  const config = loadConfig({ PUBLIC_BASE: 'https://example.test//' });
  assert.equal(config.publicBase, 'https://example.test/');
});

test('accepts http PUBLIC_BASE for 127.0.0.1', () => {
  const config = loadConfig({ PUBLIC_BASE: 'http://127.0.0.1:4000' });
  assert.equal(config.publicBase, 'http://127.0.0.1:4000');
});

test('accepts http PUBLIC_BASE for localhost', () => {
  const config = loadConfig({ PUBLIC_BASE: 'http://localhost:4000' });
  assert.equal(config.publicBase, 'http://localhost:4000');
});

test('rejects a non-loopback http PUBLIC_BASE', () => {
  assert.throws(() => loadConfig({ PUBLIC_BASE: 'http://example.test' }), /PUBLIC_BASE/);
});

test('rejects a non-absolute PUBLIC_BASE', () => {
  assert.throws(() => loadConfig({ PUBLIC_BASE: 'not-a-url' }), /PUBLIC_BASE/);
});

test('rejects a PUBLIC_BASE with no scheme', () => {
  assert.throws(() => loadConfig({ PUBLIC_BASE: '//example.test' }), /PUBLIC_BASE/);
});

for (const name of ['TILE_SIZE', 'RENDER_TIMEOUT_MS', 'STYLE_FETCH_TIMEOUT_MS', 'MAX_IMAGE_BYTES']) {
  test(`throws naming ${name} on a non-numeric value`, () => {
    assert.throws(() => loadConfig({ [name]: 'not-a-number' }), new RegExp(name));
  });

  test(`throws naming ${name} on a negative value`, () => {
    assert.throws(() => loadConfig({ [name]: '-1' }), new RegExp(name));
  });

  test(`throws naming ${name} on a zero value`, () => {
    assert.throws(() => loadConfig({ [name]: '0' }), new RegExp(name));
  });

  test(`accepts a valid numeric value for ${name}`, () => {
    const config = loadConfig({ [name]: '42' });
    const key = {
      TILE_SIZE: 'tileSize',
      RENDER_TIMEOUT_MS: 'renderTimeoutMs',
      STYLE_FETCH_TIMEOUT_MS: 'styleFetchTimeoutMs',
      MAX_IMAGE_BYTES: 'maxImageBytes',
    }[name];
    assert.equal(config[key], 42);
  });
}

test('rendererVersion is overridable', () => {
  const config = loadConfig({ RENDERER_VERSION: '9.9.9' });
  assert.equal(config.rendererVersion, '9.9.9');
});
