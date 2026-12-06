// The rasterizer's shim HTTP server (docs/contracts.md §14) -- the one
// place Lambda Web Adapter talks to.
//
// Handler order is fixed: method gate -> parse the path -> build the style
// URL -> `isOurStyleUrl` re-check -> HEAD the style URL -> GET chiitiler on
// loopback -> respond. Nothing a viewer sends -- query string, headers,
// body -- ever reaches chiitiler or a response: the chiitiler request is
// assembled with `new URL()` and `URLSearchParams` from the parsed path
// only, and every log line and error body carries fixed tokens and numbers
// only (Review Focus 1).

import http from 'node:http';
import { parseRenderedPath } from './route.js';
import { styleUrlFor, isOurStyleUrl } from './styleurl.js';
import {
  imageResponse,
  errorResponse,
  optionsResponse,
  healthzResponse,
  etagOf,
  ifNoneMatchMatches,
} from './respond.js';

const ALLOWED_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);
const OVER_LIMIT = Symbol('rasterizer:over-limit');

// Task 6: `AWS_LWA_READINESS_CHECK_PATH=/healthz` -- Lambda Web Adapter
// polls this on the shim itself before routing any invocation here.
// `/crs` is chiitiler's own cheapest real route (src/server/routes.js in
// the chiitiler package): it always answers 200 with no render, no style
// fetch, no CRS catalog required. This probe only cares whether chiitiler
// answers at all, on loopback -- not what it answers.
const HEALTHZ_PATH = '/healthz';
const HEALTHZ_PROBE_PATH = '/crs';
const HEALTHZ_TIMEOUT_MS = 2000;

async function chiitilerIsUp(fetchImpl, chiitilerBase, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    await fetchImpl(new URL(HEALTHZ_PROBE_PATH, chiitilerBase), {
      method: 'GET',
      signal: controller.signal,
    });
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function parsePathname(rawUrl) {
  try {
    return new URL(rawUrl, 'http://rasterizer.invalid').pathname;
  } catch {
    return null;
  }
}

function isConnectionRefused(err) {
  return err?.code === 'ECONNREFUSED' || err?.cause?.code === 'ECONNREFUSED';
}

async function headStyleUrl(fetchImpl, styleUrl, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetchImpl(styleUrl, { method: 'HEAD', signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

function buildChiitilerUrl({ chiitilerBase, z, x, y, ext, tileSize, styleUrl }) {
  const target = new URL(`/tiles/${z}/${x}/${y}.${ext}`, chiitilerBase);
  const params = new URLSearchParams();
  params.set('url', styleUrl);
  params.set('tileSize', String(tileSize));
  target.search = params.toString();
  return target;
}

// Reads a Web ReadableStream body up to `maxBytes`, cancelling the stream
// and aborting `controller` the moment the running total would exceed the
// limit -- the read stops AT the limit rather than draining the rest of an
// oversized upstream response.
async function readCapped(webStream, maxBytes, controller) {
  if (!webStream) return Buffer.alloc(0);

  const reader = webStream.getReader();
  const chunks = [];
  let total = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    total += value.byteLength;
    if (total > maxBytes) {
      try {
        await reader.cancel();
      } catch {
        // Already closing; nothing more to do.
      }
      controller.abort();
      return OVER_LIMIT;
    }

    chunks.push(Buffer.from(value));
  }

  return Buffer.concat(chunks);
}

function writeResponse(res, result, method) {
  res.statusCode = result.status;
  for (const [name, value] of Object.entries(result.headers)) {
    res.setHeader(name, value);
  }
  if (method === 'HEAD' || result.body === '' || result.body === undefined) {
    res.end();
    return;
  }
  res.end(result.body);
}

/**
 * @param {{ config: ReturnType<import('./config.js').loadConfig>,
 *   fetchImpl?: typeof fetch }} params
 * @returns {(req: import('node:http').IncomingMessage,
 *   res: import('node:http').ServerResponse) => Promise<void>}
 */
export function createHandler({ config, fetchImpl = fetch }) {
  return async function handler(req, res) {
    const rendererVersion = config.rendererVersion;
    const requestStart = Date.now();
    const totalMs = () => Date.now() - requestStart;

    if (req.method === 'OPTIONS') {
      writeResponse(
        res,
        optionsResponse({ rendererVersion, timings: { total: totalMs() } }),
        req.method,
      );
      return;
    }

    if (!ALLOWED_METHODS.has(req.method)) {
      const result = errorResponse(405, 'method not allowed', {
        rendererVersion,
        timings: { total: totalMs() },
      });
      result.headers.Allow = 'GET, HEAD, OPTIONS';
      writeResponse(res, result, req.method);
      return;
    }

    const pathname = parsePathname(req.url);

    if (pathname === HEALTHZ_PATH) {
      const up = await chiitilerIsUp(fetchImpl, config.chiitilerBase, HEALTHZ_TIMEOUT_MS);
      writeResponse(res, healthzResponse(up), req.method);
      return;
    }

    const parsed = pathname === null ? null : parseRenderedPath(pathname);
    if (!parsed) {
      console.log('rasterizer: 404 path_parse_failed');
      writeResponse(
        res,
        errorResponse(404, 'not found', { rendererVersion, timings: { total: totalMs() } }),
        req.method,
      );
      return;
    }

    const styleUrl = styleUrlFor(parsed, config.publicBase);
    if (!isOurStyleUrl(styleUrl, config.publicBase)) {
      console.log('rasterizer: 404 style_url_check_failed');
      writeResponse(
        res,
        errorResponse(404, 'not found', { rendererVersion, timings: { total: totalMs() } }),
        req.method,
      );
      return;
    }

    const styleStart = Date.now();
    let styleResp;
    try {
      styleResp = await headStyleUrl(fetchImpl, styleUrl, config.styleFetchTimeoutMs);
    } catch {
      const styleMs = Date.now() - styleStart;
      console.log('rasterizer: 502 style_fetch_failed');
      writeResponse(
        res,
        errorResponse(502, 'style unavailable', {
          rendererVersion,
          timings: { style: styleMs, total: totalMs() },
        }),
        req.method,
      );
      return;
    }
    const styleMs = Date.now() - styleStart;

    if (styleResp.status === 404 || styleResp.status === 403) {
      console.log('rasterizer: 404 style_not_found');
      writeResponse(
        res,
        errorResponse(404, 'not found', {
          rendererVersion,
          timings: { style: styleMs, total: totalMs() },
        }),
        req.method,
      );
      return;
    }
    if (!styleResp.ok) {
      console.log('rasterizer: 502 style_fetch_status');
      writeResponse(
        res,
        errorResponse(502, 'style unavailable', {
          rendererVersion,
          timings: { style: styleMs, total: totalMs() },
        }),
        req.method,
      );
      return;
    }

    const tileSize = config.tileSize * parsed.scale;
    const chiitilerUrl = buildChiitilerUrl({
      chiitilerBase: config.chiitilerBase,
      z: parsed.z,
      x: parsed.x,
      y: parsed.y,
      ext: parsed.ext,
      tileSize,
      styleUrl,
    });

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), config.renderTimeoutMs);
    const renderStart = Date.now();
    let body;
    try {
      const renderResp = await fetchImpl(chiitilerUrl, {
        method: 'GET',
        signal: controller.signal,
      });
      if (!renderResp.ok) {
        clearTimeout(timer);
        const renderMs = Date.now() - renderStart;
        console.log('rasterizer: 502 render_status');
        writeResponse(
          res,
          errorResponse(502, 'render failed', {
            rendererVersion,
            timings: { style: styleMs, render: renderMs, total: totalMs() },
          }),
          req.method,
        );
        return;
      }
      body = await readCapped(renderResp.body, config.maxImageBytes, controller);
    } catch (err) {
      clearTimeout(timer);
      const renderMs = Date.now() - renderStart;
      const timings = { style: styleMs, render: renderMs, total: totalMs() };
      if (controller.signal.aborted) {
        console.log('rasterizer: 502 render_timeout');
        writeResponse(
          res,
          errorResponse(502, 'render timed out', { rendererVersion, timings }),
          req.method,
        );
      } else if (isConnectionRefused(err)) {
        console.log('rasterizer: 503 chiitiler_unreachable');
        writeResponse(
          res,
          errorResponse(503, 'renderer unavailable', { rendererVersion, timings }),
          req.method,
        );
      } else {
        console.log('rasterizer: 502 render_fetch_failed');
        writeResponse(
          res,
          errorResponse(502, 'render failed', { rendererVersion, timings }),
          req.method,
        );
      }
      return;
    }
    clearTimeout(timer);
    const renderMs = Date.now() - renderStart;

    if (body === OVER_LIMIT) {
      console.log('rasterizer: 502 image_too_large');
      writeResponse(
        res,
        errorResponse(502, 'image too large', {
          rendererVersion,
          timings: { style: styleMs, render: renderMs, total: totalMs() },
        }),
        req.method,
      );
      return;
    }

    const etag = etagOf(body);
    const imgResult = imageResponse({
      body,
      ext: parsed.ext,
      rendererVersion,
      timings: { style: styleMs, render: renderMs, total: totalMs() },
    });

    const ifNoneMatch = req.headers['if-none-match'];
    if (ifNoneMatchMatches(ifNoneMatch, etag)) {
      const headers = { ...imgResult.headers };
      delete headers['Content-Length'];
      writeResponse(res, { status: 304, headers, body: '' }, req.method);
      return;
    }

    writeResponse(res, imgResult, req.method);
  };
}

/**
 * @param {{ config: ReturnType<import('./config.js').loadConfig>,
 *   fetchImpl?: typeof fetch }} opts
 * @returns {import('node:http').Server}
 */
export function createServer(opts) {
  return http.createServer(createHandler(opts));
}
