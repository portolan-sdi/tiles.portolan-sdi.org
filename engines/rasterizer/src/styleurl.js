// Builds and re-checks the style URL the rasterizer fetches, per
// docs/contracts.md §14. Built from the request path only (the parsed
// object `parseRenderedPath` returned) — never from the query string, and
// never by string concatenation trusted without a re-check. REVIEW FOCUS 1:
// a crafted path must never make the renderer fetch a foreign URL.

// eslint-disable-next-line no-control-regex
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;

/**
 * @param {ReturnType<import('./route.js').parseRenderedPath>} parsed
 * @param {string} publicBase e.g. "https://tiles.portolan-sdi.org"
 * @returns {string}
 */
export function styleUrlFor(parsed, publicBase) {
  if (parsed && parsed.kind === 'basemap') {
    return `${publicBase}/basemaps/styles/${parsed.name}.json`;
  }
  if (parsed && parsed.kind === 'collection') {
    return `${publicBase}/styles/${parsed.catalog}/${parsed.collectionPath}/${parsed.styleId}.json`;
  }
  throw new TypeError('styleUrlFor requires a parsed object parseRenderedPath returned');
}

/**
 * Re-checks a constructed style URL by parsing with `new URL()` — never by
 * string prefix. True only for a URL that is exactly one of the two forms
 * `styleUrlFor` produces off of `publicBase`: scheme https, host exactly
 * the host of `publicBase`, no userinfo, no port, no query string, no
 * fragment, path starting `/styles/` or `/basemaps/styles/`.
 *
 * @param {string} url
 * @param {string} publicBase
 * @returns {boolean}
 */
export function isOurStyleUrl(url, publicBase) {
  if (typeof url !== 'string' || typeof publicBase !== 'string') return false;

  // Defense in depth ahead of the URL parse: reject encoded characters,
  // dot-segment traversal attempts and control characters outright, even
  // though a correct parse of most of these would also fail the checks
  // below.
  if (url.includes('%') || url.includes('..') || CONTROL_CHAR_RE.test(url)) {
    return false;
  }

  let parsedUrl;
  let base;
  try {
    parsedUrl = new URL(url);
    base = new URL(publicBase);
  } catch {
    return false;
  }

  if (parsedUrl.protocol !== 'https:') return false;
  if (parsedUrl.username !== '' || parsedUrl.password !== '') return false;
  if (parsedUrl.port !== '') return false;
  if (parsedUrl.hostname !== base.hostname) return false;
  if (parsedUrl.search !== '' || parsedUrl.hash !== '') return false;
  if (
    !parsedUrl.pathname.startsWith('/styles/') &&
    !parsedUrl.pathname.startsWith('/basemaps/styles/')
  ) {
    return false;
  }

  return true;
}
