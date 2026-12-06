// Parses the /rendered/* request path per docs/contracts.md §2 (the
// /rendered rows) and §14 (Rasterizer HTTP behaviour). Pure, no I/O.
//
// This parser stands on its own: it re-derives and re-checks every rule the
// edge is supposed to enforce (extension set, zoom ceiling, coordinate
// bounds, no `%`/`..`/`//`/backslash/control characters, length cap,
// segment shape) rather than trusting that the request in front of it was
// already validated. A crafted path must never slip a foreign fetch past
// this shim (Review Focus 1).

export const MAX_RENDER_ZOOM = 22;
export const RENDER_EXTENSIONS = ['png', 'webp', 'jpg'];
export const BASEMAP_SEGMENT = 'basemaps';

const PREFIX = '/rendered/';
const MAX_PATH_LENGTH = 1024;

// Same segment character class the edge uses.
const SEGMENT_RE = /^[A-Za-z0-9._~:@-]+$/;

// Decimal, no leading zeros except "0" itself.
const NUMBER_RE = /^(0|[1-9][0-9]*)$/;

// Last path segment: "{y}[@2x].{ext}" — digits, optional literal "@2x",
// then a literal dot and the extension (checked separately against the
// exact allow-list so "jpeg"/"PNG"/anything else is rejected here, not by
// this regex).
const Y_SEGMENT_RE = /^([0-9]+)(@2x)?\.(.+)$/;

// eslint-disable-next-line no-control-regex
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;

function hasForbiddenSubstring(pathname) {
  return (
    pathname.includes('%') ||
    pathname.includes('..') ||
    pathname.includes('//') ||
    pathname.includes('\\') ||
    CONTROL_CHAR_RE.test(pathname)
  );
}

function parseTileCoords(zStr, xStr, ySegment) {
  if (!NUMBER_RE.test(zStr) || !NUMBER_RE.test(xStr)) return null;

  const match = Y_SEGMENT_RE.exec(ySegment);
  if (!match) return null;
  const [, yStr, scaleSuffix, ext] = match;
  if (!NUMBER_RE.test(yStr)) return null;
  if (!RENDER_EXTENSIONS.includes(ext)) return null;

  const z = Number(zStr);
  if (z < 0 || z > MAX_RENDER_ZOOM) return null;

  const x = Number(xStr);
  const y = Number(yStr);
  const limit = 2 ** z;
  if (x < 0 || x >= limit) return null;
  if (y < 0 || y >= limit) return null;

  return { z, x, y, scale: scaleSuffix ? 2 : 1, ext };
}

/**
 * @param {string} pathname
 * @returns {{kind: 'collection', catalog: string, collectionPath: string,
 *   styleId: string, z: number, x: number, y: number, scale: 1|2,
 *   ext: 'png'|'webp'|'jpg'} |
 *   {kind: 'basemap', name: string, z: number, x: number, y: number,
 *   scale: 1|2, ext: 'png'|'webp'|'jpg'} | null}
 */
export function parseRenderedPath(pathname) {
  if (typeof pathname !== 'string') return null;
  if (pathname.length > MAX_PATH_LENGTH) return null;
  if (hasForbiddenSubstring(pathname)) return null;
  if (!pathname.startsWith(PREFIX)) return null;

  const rest = pathname.slice(PREFIX.length);
  if (rest.length === 0) return null;

  const segments = rest.split('/');
  if (segments.some((segment) => segment.length === 0)) return null;
  if (!segments.every((segment) => SEGMENT_RE.test(segment))) return null;

  if (segments[0] === BASEMAP_SEGMENT) {
    // {basemaps}/{name}/{z}/{x}/{y}[@2x].{ext} — exactly five segments; the
    // basemap name is exactly one segment, never more.
    if (segments.length !== 5) return null;
    const [, name, zStr, xStr, ySegment] = segments;
    const coords = parseTileCoords(zStr, xStr, ySegment);
    if (!coords) return null;
    return { kind: 'basemap', name, ...coords };
  }

  // {catalog}/{collection path}/{style ID}/{z}/{x}/{y}[@2x].{ext} — parsed
  // from the right. catalog + collection path together need at least two
  // segments, plus the style ID and the three coordinate segments: six
  // segments minimum.
  if (segments.length < 6) return null;

  const catalog = segments[0];
  const styleId = segments[segments.length - 4];
  const collectionPath = segments.slice(1, segments.length - 4).join('/');
  const zStr = segments[segments.length - 3];
  const xStr = segments[segments.length - 2];
  const ySegment = segments[segments.length - 1];

  const coords = parseTileCoords(zStr, xStr, ySegment);
  if (!coords) return null;

  return { kind: 'collection', catalog, collectionPath, styleId, ...coords };
}
