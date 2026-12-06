import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHandler, createServer } from '../src/server.js';
import { etagOf } from '../src/respond.js';
import { startFixture, makeFetchImpl, fakeRequest, fakeResponse } from './helpers/fixtures.js';

// contracts.md §14 — the shim's HTTP behaviour, run against loopback fixture
// servers (a fake style host and a fake chiitiler) injected through
// fetchImpl and config.chiitilerBase. No real network.

const PUBLIC_BASE = 'https://tiles.portolan-sdi.org';
const RENDERER_VERSION = '2.0.5';
const COLLECTION_PATH = '/rendered/acme/coll/style/4/8/5.png';
const COLLECTION_STYLE_PATH = '/styles/acme/coll/style.json';

// contracts.md §14: "Every response carries ... Server-Timing" (review
// round 1, Important finding 1) — total always, style/render only when
// those phases ran.
const TOTAL_ONLY_RE = /^total;dur=\d+$/;
const STYLE_AND_TOTAL_RE = /^style;dur=\d+, total;dur=\d+$/;
const STYLE_RENDER_TOTAL_RE = /^style;dur=\d+, render;dur=\d+, total;dur=\d+$/;

function baseConfig({ stylePort, chiitilerPort, overrides = {} }) {
  return {
    publicBase: PUBLIC_BASE,
    chiitilerBase: `http://127.0.0.1:${chiitilerPort}`,
    tileSize: 256,
    renderTimeoutMs: 2000,
    styleFetchTimeoutMs: 2000,
    maxImageBytes: 4194304,
    rendererVersion: RENDERER_VERSION,
    ...overrides,
  };
}

async function invoke(handler, { method = 'GET', url, headers = {} }) {
  const req = fakeRequest({ method, url, headers });
  const res = fakeResponse();
  await handler(req, res);
  await res.done;
  return res;
}

// A style fixture that answers every HEAD/GET with a fixed status.
function styleFixtureHandler(status) {
  return (req, res) => {
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end();
  };
}

// A chiitiler fixture that answers every GET with fixed image bytes.
function chiitilerFixtureHandler({ status = 200, body = Buffer.from('fake-tile-bytes'), contentType = 'image/png' } = {}) {
  return (req, res) => {
    res.writeHead(status, { 'Content-Type': contentType });
    res.end(body);
  };
}

test('200 with the rendered bytes, mutable cache-control and an ETag', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 200);
    assert.equal(
      res.headers['Cache-Control'],
      'public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800',
    );
    assert.equal(res.headers.ETag, etagOf(body));
    assert.equal(res.headers['Content-Type'], 'image/png');
    assert.equal(res.headers['Content-Length'], String(body.length));
    assert.deepEqual(res.body, body);
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('HEAD returns the same headers with no body', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { method: 'HEAD', url: COLLECTION_PATH });

    assert.equal(res.statusCode, 200);
    assert.equal(res.headers['Content-Length'], String(body.length));
    assert.equal(res.headers.ETag, etagOf(body));
    assert.equal(res.body, '');
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('OPTIONS returns 204 and the allow headers', async () => {
  const config = baseConfig({ stylePort: 1, chiitilerPort: 1 });
  const handler = createHandler({ config, fetchImpl: () => { throw new Error('must not fetch'); } });

  const res = await invoke(handler, { method: 'OPTIONS', url: COLLECTION_PATH });

  assert.equal(res.statusCode, 204);
  assert.equal(res.headers['Access-Control-Allow-Methods'], 'GET, HEAD, OPTIONS');
  assert.equal(res.headers['Access-Control-Allow-Headers'], 'If-None-Match');
  assert.equal(res.headers['Access-Control-Max-Age'], '86400');
  assert.equal(res.headers['Content-Length'], undefined);
  assert.equal(res.body, '');
  assert.match(res.headers['Server-Timing'], TOTAL_ONLY_RE);
});

test('POST returns 405', async () => {
  const config = baseConfig({ stylePort: 1, chiitilerPort: 1 });
  const handler = createHandler({ config, fetchImpl: () => { throw new Error('must not fetch'); } });

  const res = await invoke(handler, { method: 'POST', url: COLLECTION_PATH });

  assert.equal(res.statusCode, 405);
  assert.deepEqual(JSON.parse(res.body), { error: 'method not allowed' });
  assert.match(res.headers['Server-Timing'], TOTAL_ONLY_RE);
});

test('304 when If-None-Match matches the ETag', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: COLLECTION_PATH,
      headers: { 'if-none-match': etagOf(body) },
    });

    assert.equal(res.statusCode, 304);
    assert.equal(res.headers['Content-Length'], undefined);
    assert.equal(res.body, '');
    assert.equal(
      res.headers['Cache-Control'],
      'public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800',
    );
    assert.match(res.headers['Server-Timing'], STYLE_RENDER_TOTAL_RE);
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

// RFC 7232 §2.3.2/§3.2 If-None-Match semantics (review round 1, Important
// finding 2): a comma-separated list of validators, weak comparison (a
// `W/` prefix on either side is ignored), and `*` matching unconditionally.

test('304 when If-None-Match carries multiple validators and ours is second', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: COLLECTION_PATH,
      headers: { 'if-none-match': `"some-other-etag", ${etagOf(body)}` },
    });

    assert.equal(res.statusCode, 304);
    assert.equal(res.body, '');
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('304 when If-None-Match is a weak validator for our ETag', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: COLLECTION_PATH,
      headers: { 'if-none-match': `W/${etagOf(body)}` },
    });

    assert.equal(res.statusCode, 304);
    assert.equal(res.body, '');
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('304 when If-None-Match is "*"', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: COLLECTION_PATH,
      headers: { 'if-none-match': '*' },
    });

    assert.equal(res.statusCode, 304);
    assert.equal(res.body, '');
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('200 when If-None-Match is a non-matching list', async () => {
  const body = Buffer.from('rendered png bytes');
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: COLLECTION_PATH,
      headers: { 'if-none-match': '"zzz", "yyy"' },
    });

    assert.equal(res.statusCode, 200);
    assert.deepEqual(res.body, body);
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('404 when the path does not parse', async () => {
  const config = baseConfig({ stylePort: 1, chiitilerPort: 1 });
  const handler = createHandler({ config, fetchImpl: () => { throw new Error('must not fetch'); } });

  const res = await invoke(handler, { url: '/not-rendered/at/all' });

  assert.equal(res.statusCode, 404);
  assert.equal(res.headers['Cache-Control'], 'public, max-age=300');
  assert.deepEqual(JSON.parse(res.body), { error: 'not found' });
  // No style/render phase ever ran for an unparseable path.
  assert.match(res.headers['Server-Timing'], TOTAL_ONLY_RE);
});

test('404 when the style URL answers 404', async () => {
  const style = await startFixture(styleFixtureHandler(404));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: 1 });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({
      config,
      fetchImpl: (url, init) => {
        if (new URL(url).origin === new URL(PUBLIC_BASE).origin) return fetchImpl(url, init);
        throw new Error('must not reach chiitiler');
      },
    });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 404);
    assert.deepEqual(JSON.parse(res.body), { error: 'not found' });
    // The style HEAD phase ran (and told us 404); render never did.
    assert.match(res.headers['Server-Timing'], STYLE_AND_TOTAL_RE);
  } finally {
    await style.close();
  }
});

test('404 when the style URL answers 403', async () => {
  const style = await startFixture(styleFixtureHandler(403));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: 1 });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({
      config,
      fetchImpl: (url, init) => {
        if (new URL(url).origin === new URL(PUBLIC_BASE).origin) return fetchImpl(url, init);
        throw new Error('must not reach chiitiler');
      },
    });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 404);
  } finally {
    await style.close();
  }
});

test('502 when the style host answers 500', async () => {
  const style = await startFixture(styleFixtureHandler(500));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: 1 });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({
      config,
      fetchImpl: (url, init) => {
        if (new URL(url).origin === new URL(PUBLIC_BASE).origin) return fetchImpl(url, init);
        throw new Error('must not reach chiitiler');
      },
    });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 502);
    assert.equal(res.headers['Cache-Control'], 'no-store');
  } finally {
    await style.close();
  }
});

test('502 when the style fetch errors', async () => {
  const config = baseConfig({ stylePort: 1, chiitilerPort: 1 });
  const handler = createHandler({
    config,
    fetchImpl: () => Promise.reject(new Error('secret upstream failure detail')),
  });

  const res = await invoke(handler, { url: COLLECTION_PATH });

  assert.equal(res.statusCode, 502);
  assert.equal(res.headers['Cache-Control'], 'no-store');
  assert.ok(!res.body.includes('secret upstream failure detail'));
});

test('502 when chiitiler answers 500', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture(chiitilerFixtureHandler({ status: 500, body: Buffer.from('boom') }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 502);
    assert.equal(res.headers['Cache-Control'], 'no-store');
    // The style phase succeeded; the render phase ran and then failed.
    assert.match(res.headers['Server-Timing'], STYLE_RENDER_TOTAL_RE);
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('502 when the render exceeds RENDER_TIMEOUT_MS', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  const chiitiler = await startFixture((req, res) => {
    // Never responds within the test's short render timeout.
    setTimeout(() => {
      if (!res.writableEnded) res.end();
    }, 5000);
  });
  try {
    const config = baseConfig({
      stylePort: style.port,
      chiitilerPort: chiitiler.port,
      overrides: { renderTimeoutMs: 50 },
    });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 502);
    assert.equal(res.headers['Cache-Control'], 'no-store');
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('502 when the image exceeds MAX_IMAGE_BYTES, and the read stops at the limit', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  let aborted = false;
  let totalWritten = 0;
  const chunk = Buffer.alloc(4, 1);
  const MAX_TICKS = 5000; // far more than enough to overflow a 10-byte cap
  const chiitiler = await startFixture((req, res) => {
    res.writeHead(200, { 'Content-Type': 'image/png' });
    res.on('close', () => {
      aborted = true;
    });
    let i = 0;
    const tick = () => {
      if (aborted || i >= MAX_TICKS) {
        if (!res.writableEnded) res.end();
        return;
      }
      i += 1;
      res.write(chunk);
      totalWritten += chunk.length;
      setImmediate(tick);
    };
    tick();
  });
  try {
    const config = baseConfig({
      stylePort: style.port,
      chiitilerPort: chiitiler.port,
      overrides: { maxImageBytes: 10 },
    });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 502);
    assert.equal(res.headers['Cache-Control'], 'no-store');
    // Give the fixture a moment to observe the abort/close.
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.ok(aborted, 'fixture should have observed the client stop reading');
    assert.ok(
      totalWritten < MAX_TICKS * chunk.length,
      `expected the read to stop well before the full stream (${totalWritten} written)`,
    );
    // A tight bound: the shim must stop at (or just past) the limit, not
    // after draining a meaningfully larger portion of an oversized stream.
    assert.ok(
      totalWritten < 1000,
      `expected the read to stop close to MAX_IMAGE_BYTES=10, not drain ${totalWritten} bytes`,
    );
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('503 when chiitiler is unreachable', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  // Bind and immediately close to get a free loopback port nothing listens on.
  const closedPortHolder = await startFixture(() => {});
  const deadPort = closedPortHolder.port;
  await closedPortHolder.close();
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: deadPort });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 503);
    assert.equal(res.headers['Cache-Control'], 'no-store');
    // The style phase succeeded; chiitiler's connection was attempted
    // (and failed immediately), so render ran too.
    assert.match(res.headers['Server-Timing'], STYLE_RENDER_TOTAL_RE);
  } finally {
    await style.close();
  }
});

test('the chiitiler request is built only from the parsed path (png, webp, jpg)', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  try {
    for (const ext of ['png', 'webp', 'jpg']) {
      let seen;
      const chiitiler = await startFixture((req, res) => {
        const parsedUrl = new URL(req.url, 'http://127.0.0.1');
        seen = {
          method: req.method,
          pathname: parsedUrl.pathname,
          query: Object.fromEntries(parsedUrl.searchParams),
          headers: req.headers,
        };
        res.writeHead(200, { 'Content-Type': `image/${ext === 'jpg' ? 'jpeg' : ext}` });
        res.end(Buffer.from('bytes'));
      });
      try {
        const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
        const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
        const handler = createHandler({ config, fetchImpl });

        const res = await invoke(handler, { url: `/rendered/acme/coll/style/4/8/5.${ext}` });

        assert.equal(res.statusCode, 200);
        assert.equal(seen.method, 'GET');
        assert.equal(seen.pathname, `/tiles/4/8/5.${ext}`);
        assert.deepEqual(Object.keys(seen.query).sort(), ['tileSize', 'url']);
        assert.equal(seen.query.url, `${PUBLIC_BASE}${COLLECTION_STYLE_PATH}`);
        assert.equal(seen.query.tileSize, '256');
      } finally {
        await chiitiler.close();
      }
    }
  } finally {
    await style.close();
  }
});

test('a viewer query string never reaches chiitiler', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  let seenQuery;
  const chiitiler = await startFixture((req, res) => {
    const parsedUrl = new URL(req.url, 'http://127.0.0.1');
    seenQuery = Object.fromEntries(parsedUrl.searchParams);
    res.writeHead(200, { 'Content-Type': 'image/png' });
    res.end(Buffer.from('bytes'));
  });
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: `${COLLECTION_PATH}?url=http://169.254.169.254/&f=html`,
    });

    assert.equal(res.statusCode, 200);
    assert.equal(seenQuery.url, `${PUBLIC_BASE}${COLLECTION_STYLE_PATH}`);
    assert.deepEqual(Object.keys(seenQuery).sort(), ['tileSize', 'url']);
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('a viewer Host/X-Forwarded-Host header never reaches chiitiler', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  let seenHeaders;
  const chiitiler = await startFixture((req, res) => {
    seenHeaders = req.headers;
    res.writeHead(200, { 'Content-Type': 'image/png' });
    res.end(Buffer.from('bytes'));
  });
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, {
      url: COLLECTION_PATH,
      headers: { host: 'evil.test', 'x-forwarded-host': 'evil.test' },
    });

    assert.equal(res.statusCode, 200);
    assert.equal(seenHeaders['x-forwarded-host'], undefined);
    assert.ok(!seenHeaders.host.includes('evil.test'));
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

test('no response body ever contains the style URL or the upstream error text', async () => {
  const style = await startFixture((req, res) => {
    res.writeHead(500, { 'Content-Type': 'text/plain' });
    res.end('super secret upstream error text');
  });
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: 1 });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({
      config,
      fetchImpl: (url, init) => {
        if (new URL(url).origin === new URL(PUBLIC_BASE).origin) return fetchImpl(url, init);
        throw new Error('must not reach chiitiler');
      },
    });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 502);
    // The body is byte-for-byte the fixed error token — proving it carries
    // nothing from the request (style URL, style path) or the upstream
    // response (its error text), without substring-matching a URL.
    assert.deepEqual(JSON.parse(res.body), { error: 'style unavailable' });
  } finally {
    await style.close();
  }
});

test('a fully transparent render is still a 200', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  // All-zero bytes: fully transparent if interpreted as raw RGBA, but the
  // shim never inspects pixel content — blankness is a check concern
  // (Task 16), not a status here.
  const body = Buffer.alloc(64, 0);
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const handler = createHandler({ config, fetchImpl });

    const res = await invoke(handler, { url: COLLECTION_PATH });

    assert.equal(res.statusCode, 200);
    assert.deepEqual(res.body, body);
  } finally {
    await style.close();
    await chiitiler.close();
  }
});

// Task 6: AWS_LWA_READINESS_CHECK_PATH=/healthz -- Lambda Web Adapter polls
// this before routing any invocation to the shim. 503 until chiitiler
// itself answers on loopback (whatever it answers with -- this is a
// reachability probe, not a style/render check), 200 once it does.
test('GET /healthz is 503 before chiitiler answers and 200 after', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  // A port nothing listens on, for the "before" half: bind and immediately
  // close to get a free loopback port, same trick as the 503 test above.
  const closedPortHolder = await startFixture(() => {});
  const deadPort = closedPortHolder.port;
  await closedPortHolder.close();
  try {
    const notReadyConfig = baseConfig({ stylePort: style.port, chiitilerPort: deadPort });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const notReadyHandler = createHandler({ config: notReadyConfig, fetchImpl });

    const before = await invoke(notReadyHandler, { url: '/healthz' });
    assert.equal(before.statusCode, 503);
    assert.deepEqual(JSON.parse(before.body), { status: 'not ready' });
    assert.equal(before.headers['Cache-Control'], 'no-store');

    // Now chiitiler is up: a fixture that answers anything (the probe
    // never inspects the body or status, only whether chiitiler is there).
    const chiitiler = await startFixture((req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end('[]');
    });
    try {
      const readyConfig = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
      const readyHandler = createHandler({ config: readyConfig, fetchImpl });

      const after = await invoke(readyHandler, { url: '/healthz' });
      assert.equal(after.statusCode, 200);
      assert.deepEqual(JSON.parse(after.body), { status: 'ok' });
      assert.equal(after.headers['Cache-Control'], 'no-store');
    } finally {
      await chiitiler.close();
    }
  } finally {
    await style.close();
  }
});

test('HEAD /healthz carries no body', async () => {
  const chiitiler = await startFixture((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end('[]');
  });
  try {
    const config = baseConfig({ stylePort: 1, chiitilerPort: chiitiler.port });
    const handler = createHandler({ config, fetchImpl: makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: 1 }) });

    const res = await invoke(handler, { method: 'HEAD', url: '/healthz' });

    assert.equal(res.statusCode, 200);
    assert.equal(res.body, '');
  } finally {
    await chiitiler.close();
  }
});

test('createServer wires the handler onto a real node:http server', async () => {
  const style = await startFixture(styleFixtureHandler(200));
  const body = Buffer.from('real server bytes');
  const chiitiler = await startFixture(chiitilerFixtureHandler({ body }));
  try {
    const config = baseConfig({ stylePort: style.port, chiitilerPort: chiitiler.port });
    const fetchImpl = makeFetchImpl({ publicBase: PUBLIC_BASE, stylePort: style.port });
    const server = createServer({ config, fetchImpl });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address();
    try {
      const response = await fetch(`http://127.0.0.1:${port}${COLLECTION_PATH}`);
      assert.equal(response.status, 200);
      const buf = Buffer.from(await response.arrayBuffer());
      assert.deepEqual(buf, body);
    } finally {
      await new Promise((resolve) => server.close(resolve));
    }
  } finally {
    await style.close();
    await chiitiler.close();
  }
});
