// Response builders for the rasterizer shim (docs/contracts.md §14).
//
// Every exported builder returns a plain `{ status, headers, body }` object;
// `server.js` is the only place that writes one onto a real `node:http`
// response. Error bodies and log lines carry fixed tokens and numbers
// only -- never a URL, host, style ID or upstream error text (Review
// Focus 1 / this task's controller corrections).

import { createHash } from 'node:crypto';

export const EXPOSE_HEADERS = 'ETag, Content-Length, Content-Type, X-Portolan-Renderer';

const MUTABLE_CACHE_CONTROL =
  'public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, stale-if-error=604800';
const NOT_FOUND_CACHE_CONTROL = 'public, max-age=300';
const NO_STORE_CACHE_CONTROL = 'no-store';

const CACHE_CONTROL_BY_STATUS = {
  404: NOT_FOUND_CACHE_CONTROL,
  502: NO_STORE_CACHE_CONTROL,
  503: NO_STORE_CACHE_CONTROL,
};

const CONTENT_TYPE_BY_EXT = {
  png: 'image/png',
  webp: 'image/webp',
  jpg: 'image/jpeg',
};

/**
 * Strong ETag for a response body: the leading 128 bits of its SHA-256,
 * quoted.
 * @param {Buffer | string} buffer
 */
export function etagOf(buffer) {
  const digest = createHash('sha256').update(buffer).digest('hex');
  return `"${digest.slice(0, 32)}"`;
}

function commonHeaders(rendererVersion) {
  return {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Expose-Headers': EXPOSE_HEADERS,
    'Timing-Allow-Origin': '*',
    'X-Content-Type-Options': 'nosniff',
    'X-Portolan-Renderer': `chiitiler/${rendererVersion}`,
  };
}

function nonNegativeMs(value) {
  return Math.max(0, Math.round(Number(value) || 0));
}

// contracts.md §14: "Every response carries ... Server-Timing" -- true for
// every status, not just 200/304. `style`/`render` entries are included
// only when that phase actually ran; `total` is always present. Fixed
// token names and computed numbers only, never request-derived data.
function serverTimingHeader(timings) {
  const entries = [];
  if (timings?.style !== undefined) {
    entries.push(`style;dur=${nonNegativeMs(timings.style)}`);
  }
  if (timings?.render !== undefined) {
    entries.push(`render;dur=${nonNegativeMs(timings.render)}`);
  }
  entries.push(`total;dur=${nonNegativeMs(timings?.total)}`);
  return entries.join(', ');
}

// RFC 7232 §2.3.2 / §3.2: `If-None-Match` carries a comma-separated list of
// entity-tags (or `*`), compared using *weak* comparison -- a `W/` prefix
// on either side is ignored (review round 1, Important finding 2).
function bareEntityTag(tag) {
  const trimmed = tag.trim();
  return trimmed.startsWith('W/') ? trimmed.slice(2) : trimmed;
}

/**
 * @param {string | undefined} header the raw `If-None-Match` header value
 * @param {string} etag this response's own (strong, quoted) ETag
 */
export function ifNoneMatchMatches(header, etag) {
  if (typeof header !== 'string' || header === '') return false;
  const wanted = bareEntityTag(etag);
  return header.split(',').some((candidate) => {
    const bare = bareEntityTag(candidate);
    return bare === '*' || bare === wanted;
  });
}

/**
 * The 200 response carrying rendered tile bytes.
 * @param {{ body: Buffer, ext: 'png'|'webp'|'jpg', rendererVersion: string,
 *   timings: { style: number, render: number, total: number } }} params
 */
export function imageResponse({ body, ext, rendererVersion, timings }) {
  const contentType = CONTENT_TYPE_BY_EXT[ext];
  if (!contentType) {
    throw new TypeError('imageResponse requires ext to be one of png, webp, jpg');
  }
  return {
    status: 200,
    headers: {
      ...commonHeaders(rendererVersion),
      'Content-Type': contentType,
      'Content-Length': String(body.length),
      'Cache-Control': MUTABLE_CACHE_CONTROL,
      ETag: etagOf(body),
      'Server-Timing': serverTimingHeader(timings),
    },
    body,
  };
}

/**
 * A short JSON error response: `{"error": message}`. `message` must always
 * be a fixed token, never anything derived from the request or an upstream
 * error.
 * @param {404|405|502|503} status
 * @param {string} message
 * @param {{ rendererVersion: string, timings?: { style?: number,
 *   render?: number, total?: number } }} params `timings` is optional;
 *   `total` defaults to 0 when omitted. Pass whichever of `style`/`render`
 *   actually ran before this error was built.
 */
export function errorResponse(status, message, { rendererVersion, timings }) {
  const body = JSON.stringify({ error: message });
  const cacheControl = CACHE_CONTROL_BY_STATUS[status] ?? NO_STORE_CACHE_CONTROL;
  return {
    status,
    headers: {
      ...commonHeaders(rendererVersion),
      'Content-Type': 'application/json',
      'Content-Length': String(Buffer.byteLength(body)),
      'Cache-Control': cacheControl,
      'Server-Timing': serverTimingHeader(timings),
    },
    body,
  };
}

/**
 * The `/healthz` liveness response Lambda Web Adapter polls
 * (`AWS_LWA_READINESS_CHECK_PATH=/healthz`, Task 6): `ok` only once
 * chiitiler itself answers on loopback, `not ready` before. Not part of
 * contracts.md §14's `/rendered/*` table -- this is a deployment-internal
 * check, never meant for a browser, so it carries no CORS/Server-Timing
 * headers and is never cached.
 * @param {boolean} ok
 */
export function healthzResponse(ok) {
  const body = JSON.stringify({ status: ok ? 'ok' : 'not ready' });
  return {
    status: ok ? 200 : 503,
    headers: {
      'Content-Type': 'application/json',
      'Content-Length': String(Buffer.byteLength(body)),
      'Cache-Control': 'no-store',
    },
    body,
  };
}

/**
 * The 204 CORS-preflight response for `OPTIONS`.
 * @param {{ rendererVersion: string, timings?: { total?: number } }} params
 */
export function optionsResponse({ rendererVersion, timings }) {
  return {
    status: 204,
    headers: {
      ...commonHeaders(rendererVersion),
      'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
      'Access-Control-Allow-Headers': 'If-None-Match',
      'Access-Control-Max-Age': '86400',
      'Server-Timing': serverTimingHeader(timings),
    },
    body: '',
  };
}
