import cf from 'cloudfront';

// CloudFront Functions (JS runtime 2.0) viewer-request handler.
// Implements docs/contracts.md sections 2, 5, 11. Evaluated directly by
// CloudFront; in tests, loaded as source text under node:vm with the
// import dropped and a stub cf/require (edge/test/harness.js).

// Synth-time injection point (infra/lib/edge-code.ts): enabled mirrors
// gatewayRouting; regions has one key per non-home gatewayRegions entry.
var ROUTING = {"enabled":false,"regions":{}};

// Set only by routeVector/routeBasemaps, only for a confirmed gateway tile
// match (contracts §11); every other accepted route leaves it null. route()
// resets it before each dispatch; handler() reads it synchronously right
// after route() returns, before any await, so no other invocation's result
// can land here first even if the runtime interleaves requests.
var GATEWAY_KEY = null;
// Lazily acquired on first use inside applyRouting's try (never at module
// load): their absence must disable routing, not the whole site.
var CRYPTO;
var KVS_HANDLE;

var SEG_RE = /^[A-Za-z0-9._~:@-]+$/;
var FONT_RE = /^[A-Za-z0-9 ,._-]+$/;
var COORD_RE = /^(0|[1-9][0-9]*)$/;
var RANGE_RE = /^(\d+)-(\d+)\.pbf$/;
// Version-token shape (contracts §2/§3): used only to derive a routing key.
var VERSION_SHAPE_RE = /^[0-9a-f]{12}$/;
var SIMPLE_FILES = ['/index.json', '/lookup.json', '/robots.txt', '/favicon.ico', '/llms.txt'];

function isMalformed(uri) {
  if (typeof uri !== 'string' || uri.length === 0 || uri.length > 1024) return true;
  if (uri.indexOf('//') !== -1) return true;
  if (uri.indexOf('..') !== -1) return true;
  if (uri.indexOf('\\') !== -1) return true;
  for (var i = 0; i < uri.length; i++) {
    var c = uri.charCodeAt(i);
    if (c < 0x20 || c === 0x7f) return true;
  }
  return false;
}

function allValid(segs) {
  for (var i = 0; i < segs.length; i++) {
    if (!SEG_RE.test(segs[i])) return false;
  }
  return true;
}

function stripExt(s, exts) {
  for (var i = 0; i < exts.length; i++) {
    var ext = exts[i];
    if (s.length > ext.length && s.slice(s.length - ext.length) === ext) {
      return s.slice(0, s.length - ext.length);
    }
  }
  return null;
}

function isValidCoord(s) {
  return COORD_RE.test(s);
}

var MVT_EXTS = ['.mvt', '.pbf'];
var VECTOR_TILE_EXTS = ['.mvt', '.pbf', '.png', '.jpg', '.jpeg', '.webp', '.avif'];

// Shared by routeVector and routeBasemaps' tiles/ branch: validates the
// trailing {z}/{x}/{y}.{ext} triple parsed from the right (contracts §2).
function validTileSuffix(zs, xs, yext, exts) {
  var y = stripExt(yext, exts);
  return y !== null && validTile(zs, xs, y);
}

// maxZ defaults to 30 (contracts §2); routeRendered passes 22, its own
// tighter ceiling (contracts §2's /rendered rows).
function validTile(zs, xs, ys, maxZ) {
  if (!isValidCoord(zs) || !isValidCoord(xs) || !isValidCoord(ys)) return false;
  var z = parseInt(zs, 10);
  if (z < 0 || z > (maxZ || 30)) return false;
  var x = parseInt(xs, 10);
  var y = parseInt(ys, 10);
  var max = Math.pow(2, z);
  return x >= 0 && x < max && y >= 0 && y < max;
}

// Hosted glyph families beyond Noto Sans, each served as '<Family>
// Regular|Medium|Italic' (Medium = the emphasis cut). Prefix match on the
// stack's first face; anything else falls back to Noto, so no well-formed
// glyph request ever 404s (docs/plan.md).
var FONT_FAMILIES = ['Red Hat Text', 'Nunito', 'Inter', 'Fira Sans', 'PT Sans', 'Montserrat'];

function fontFace(decodedStack) {
  var first = decodedStack.split(',')[0].trim().toLowerCase();
  var cut =
    first.indexOf('italic') !== -1 || first.indexOf('oblique') !== -1
      ? ' Italic'
      : first.indexOf('bold') !== -1 ||
          first.indexOf('medium') !== -1 ||
          first.indexOf('semibold') !== -1 ||
          first.indexOf('black') !== -1 ||
          first.indexOf('heavy') !== -1
        ? ' Medium'
        : ' Regular';
  for (var i = 0; i < FONT_FAMILIES.length; i++) {
    if (first.indexOf(FONT_FAMILIES[i].toLowerCase()) === 0) return FONT_FAMILIES[i] + cut;
  }
  return 'Noto Sans' + cut;
}

function fontsRoute(rawStack, rawRangeExt) {
  var decoded;
  try {
    decoded = decodeURIComponent(rawStack);
  } catch (e) {
    return null;
  }
  if (!FONT_RE.test(decoded)) return null;
  var m = RANGE_RE.exec(rawRangeExt);
  if (!m) return null;
  var start = parseInt(m[1], 10);
  var end = parseInt(m[2], 10);
  if (start % 256 !== 0 || end !== start + 255 || end > 65535) return null;
  var face = fontFace(decoded);
  return '/basemaps/fonts/' + encodeURIComponent(face) + '/' + m[1] + '-' + m[2] + '.pbf';
}

// The two listing prefixes that serve a directory of HTML pages map "" to
// "{prefix}index.html" and "{name}/" to "{prefix}{name}/index.html", and
// nothing else. Shared because routeBasemaps (2026-12-17) needs exactly
// what routeCatalogs already did, and the generated-code byte budget
// (infra/test/edge-code-generated.test.ts, MIN_HEADROOM_BYTES) does not
// stretch to a second copy. Note indexOf('/') === n already proves the
// last character is '/', so there is no separate suffix test.
function dirPage(prefix, rest) {
  if (rest === '') return prefix + 'index.html';
  var n = rest.length - 1;
  return rest.indexOf('/') === n && SEG_RE.test(rest.slice(0, n))
    ? prefix + rest + 'index.html'
    : null;
}

function routeCatalogs(uri) {
  var rest = uri.slice('/catalogs/'.length);
  var page = dirPage('/catalogs/', rest);
  if (page !== null) return page;
  var segs = rest.split('/');
  if (segs.length === 2 && segs[1] === 'index.json') {
    return SEG_RE.test(segs[0]) ? uri : null;
  }
  return null;
}

function routeAssets(uri) {
  var file = uri.slice('/assets/'.length);
  return file.length > 0 && file.indexOf('/') === -1 && SEG_RE.test(file) ? uri : null;
}

function routeVector(uri) {
  var rest = uri.slice('/vector/'.length);
  if (rest.length === 0) return null;
  var segs = rest.split('/');
  if (segs[segs.length - 1] === 'tilejson.json') {
    var idSegs = segs.slice(0, segs.length - 1);
    return idSegs.length > 0 && allValid(idSegs) ? uri : null;
  }
  if (segs.length < 4) return null;
  var yext = segs[segs.length - 1];
  var xs = segs[segs.length - 2];
  var zs = segs[segs.length - 3];
  var idSegs2 = segs.slice(0, segs.length - 3);
  if (idSegs2.length === 0 || !allValid(idSegs2)) return null;
  // /vector/ also serves raster PMTiles archives through the same gateway,
  // so the raster extensions are accepted here (unlike /basemaps/tiles/).
  if (!validTileSuffix(zs, xs, yext, VECTOR_TILE_EXTS)) return null;
  // Routing key excludes a trailing version segment (contracts §2); the
  // forwarded uri is untouched -- only the gateway checks it (contracts §4).
  var last = idSegs2[idSegs2.length - 1];
  if (idSegs2.length > 1 && VERSION_SHAPE_RE.test(last)) {
    GATEWAY_KEY = idSegs2.slice(0, idSegs2.length - 1).join('/');
  } else {
    GATEWAY_KEY = idSegs2.join('/');
  }
  return uri;
}

function routeStyles(uri) {
  var rest = uri.slice('/styles/'.length);
  var segs = rest.split('/');
  if (segs.length < 3) return null;
  var styleId = stripExt(segs[segs.length - 1], ['.json']);
  if (styleId === null || !SEG_RE.test(styleId)) return null;
  var catalog = segs[0];
  var collSegs = segs.slice(1, segs.length - 1);
  if (!SEG_RE.test(catalog) || collSegs.length === 0 || !allValid(collSegs)) return null;
  return uri;
}

var STATS_DOC_RE = /^(summary|datasets|map|edges)\.json$/;

function routeStats(uri) {
  var rest = uri.slice('/stats/'.length);
  if (rest === '') return '/stats/index.html';
  if (rest === 'index.html') return uri;
  return STATS_DOC_RE.test(rest) ? uri : null;
}

function routeBasemaps(uri) {
  var rest = uri.slice('/basemaps/'.length);
  if (rest.indexOf('tiles/') === 0) {
    var segs = rest.slice('tiles/'.length).split('/');
    if (segs.length !== 5) return null;
    var set = segs[0];
    var build = segs[1];
    if (!SEG_RE.test(set) || !SEG_RE.test(build)) return null;
    if (!validTileSuffix(segs[2], segs[3], segs[4], MVT_EXTS)) return null;
    GATEWAY_KEY = set + '/' + build;
    return uri;
  }
  if (rest.indexOf('styles/') === 0) {
    var nameId = stripExt(rest.slice('styles/'.length), ['.json']);
    return nameId !== null && nameId.indexOf('/') === -1 && SEG_RE.test(nameId) ? uri : null;
  }
  if (rest.indexOf('fonts/') === 0) {
    var fsegs = rest.slice('fonts/'.length).split('/');
    if (fsegs.length !== 2) return null;
    var newUri = fontsRoute(fsegs[0], fsegs[1]);
    return newUri;
  }
  if (rest.indexOf('sprites/') === 0) {
    // {path} (unlike assets' {file}) may have multiple segments, e.g. a
    // per-style sprite subdirectory; each segment still gets char-checked.
    // allValid rejects an empty segment itself, so "sprites/" needs no
    // separate length test.
    return allValid(rest.slice('sprites/'.length).split('/')) ? uri : null;
  }
  // "/basemaps/" and a style's own page directory, e.g.
  // "/basemaps/portolan-light/" -- checked after the four reserved
  // prefixes above, so those bare prefixes stay unroutable instead of
  // matching as a style name.
  var page = dirPage('/basemaps/', rest);
  if (page !== null) return page;
  var setId = stripExt(rest, ['.json']);
  return setId !== null && setId.indexOf('/') === -1 && SEG_RE.test(setId) ? uri : null;
}

// /rendered/* is forwarded unchanged to the rasterizer (contracts §2, §5):
// no rewrite, no GATEWAY_KEY, no KeyValueStore lookup.
//   - 10 === '/rendered/'.length.
//   - allValid(segs) char-checks every segment at once, catalog/collection/
//     style AND the trailing z/x/y[@2x].ext segment alike -- the latter is
//     pure digits/dot/"@", always inside SEG_RE's class when well-formed,
//     so one pass replaces a separate per-branch SEG_RE.test.
//   - y: stripExt leaves an optional trailing "@2x" on a match; the
//     ".replace" drops it. A failed stripExt (null) becomes '' via "||",
//     which isValidCoord (inside validTile) then rejects on its own --
//     no separate null check needed.
//   - n === 5 with segs[0] === 'basemaps' is exactly {basemaps}/{name}/z/x/y;
//     n > 5 otherwise is {catalog}/{collection path, >=1 seg}/{style ID}/z/x/y.
//   - validTile's 4th arg tightens its z ceiling from 30 to this route's 22.
function routeRendered(uri) {
  var segs = uri.slice(10).split('/'), n = segs.length;
  var y = (stripExt(segs[n - 1], ['.png', '.webp', '.jpg']) || '').replace(/@2x$/, '');
  return allValid(segs) && validTile(segs[n - 3], segs[n - 2], y, 22) &&
    (segs[0] === 'basemaps' ? n === 5 : n > 5) ? uri : null;
}

// Fixed left-to-right OGC grammar (contracts §16), as one regex plus a
// second, JS-side pass over its group 5: group 1 is tileMatrixSets'
// optional /WebMercatorQuad; 2 is the catalog, narrower than the
// collection-path/collectionId classes below (registry catalog IDs are
// exactly [a-z0-9-], contracts §1) -- so "/ogc/index.json", the generated
// key itself, never matches; 3 is conformance|api; 4 marks "collections"
// was matched at all; 5 is the ENTIRE remainder after "collections/" (one
// greedy capture, not split into id/suffix here) -- a collectionId is the
// tileset ID (contracts §16) and is routinely multi-segment itself (task
// 14 review C2), so any SEG-valid, non-empty run of segments is a
// structurally legitimate bare collectionId on its own, with no
// "sub-resource" concept to reject. What distinguishes a genuine /tiles
// request from more collectionId text is done below with plain string
// ops, not in this regex: find w's LAST "/tiles[/WebMercatorQuad]" ending
// (the /^(.*).../ exec anchors at $, which can only land on the true last
// occurrence, matching contracts' "recognised at its last occurrence");
// if found, that's the suffix and everything before it is the id; if w
// has no such ending AT ALL, treat it as a bare id (GoogleMapsCompatible,
// a tile-coordinate suffix after WebMercatorQuad, etc. all contain
// "/tiles" SOMEWHERE but don't end validly with it, so they still 404).
// contracts §5/§16: a trailing slash is accepted and equivalent to the
// same path without one, via the pattern's own trailing "/?" (a lone
// trailing "/" can't start group 5 -- it needs 1+ segment chars -- so it's
// absorbed there instead, same as the bare-collections-list case). The
// prefix strip below requires "/ogc" to be followed by "/" or the end of
// the uri -- never just optional -- so "/ogcfoo" etc. never enters this
// grammar at all (review round 1, C1). %2F/%2f is the only percent
// sequence ever decoded, and only on the id portion of group 5 -- found
// by searching w itself (RAW, undecoded) for "/tiles", so an escaped
// "%2Ftiles" inside a real collectionId is never mistaken for the marker
// -- never at the tileMatrixSets/WebMercatorQuad or catalog/sub-resource
// boundary (review round 1, I1). No character class here contains "%",
// so a request with any other percent sequence simply fails to match
// anywhere and 404s.
function routeOgc(uri) {
  var rest = uri.replace(/^\/ogc(\/|$)/, ''),
    m = /^(?:tileMatrixSets(\/WebMercatorQuad)?|([\w-]+)(?:\/(conformance|api)|\/(collections)(?:\/([\w.~:-]+(?:(?:\/|%2[Ff])[\w.~:-]+)*))?)?)\/?$/.exec(rest);
  if (!m) return rest ? null : '/ogc/index.json';
  var w = m[5],
    s = w && /^(.*)(\/tiles(?:\/WebMercatorQuad)?)$/.exec(w),
    c = m[4] ? m[2] + '/collections' : m[2],
    key = !m[2] ? 'tileMatrixSets' + (m[1] || '') :
      m[3] ? m[2] + '/' + m[3] :
      !w ? c :
      !s && ~w.indexOf('/tiles') ? null :
      c + '/' + (s ? s[1] : w).replace(/%2[Ff]/g, '/') + (s ? s[2] : '');
  return key && '/ogc/' + key + '/index.json';
}

function route(uri) {
  GATEWAY_KEY = null;
  if (uri === '/') return '/index.html';
  if (SIMPLE_FILES.indexOf(uri) !== -1) return uri;
  if (uri.indexOf('/assets/') === 0) return routeAssets(uri);
  if (uri.indexOf('/catalogs/') === 0) return routeCatalogs(uri);
  if (uri.indexOf('/vector/') === 0) return routeVector(uri);
  // Raster TileJSON (§2, final review C2): static/site-bucket, this
  // behaviour's job, not raster-viewer-request.js's. Packed for size.
  if(uri.indexOf('/raster/')===0){var s=uri.slice(8).split('/'),n=s.length;return s[n-1]==='tilejson.json'&&n>=4&&allValid(s.slice(0,n-2))&&SEG_RE.test(s[n-2])?uri:null;}
  if (uri.indexOf('/styles/') === 0) return routeStyles(uri);
  if (uri.indexOf('/basemaps/') === 0) return routeBasemaps(uri);
  if (uri.indexOf('/stats/') === 0) return routeStats(uri);
  if (uri.indexOf('/lookup/') === 0) return /^\/lookup\/[0-9a-f]{2}\.json$/.test(uri) ? uri : null;
  if (uri.indexOf('/rendered/') === 0) return routeRendered(uri);
  // /wmts/{catalog}/1.0.0/WMTSCapabilities.xml, /wmts/{catalog}/{one extra
  // segment}/1.0.0/WMTSCapabilities.xml, and the reserved
  // /wmts/basemaps/... form -- all forwarded unchanged (contracts §2); a
  // non-matching /wmts/* path falls through to routeOgc, same as every
  // other route here falls through to the final 404. routeOgc's own
  // prefix-strip is a no-op on any uri not starting with "/ogc", which
  // leaves its leading "/" in place -- and "/" is never a valid first
  // character in its grammar, so a non-/ogc, non-/wmts uri still ends up
  // null, same as an explicit catch-all would give it.
  return /^\/wmts\/[\w-]+(\/[\w.~:-]+)?\/1\.0\.0\/WMTSCapabilities\.xml$/.test(uri) ? uri : routeOgc(uri);
}

// CORS header set directly: viewer-response never runs on a response this
// function generates itself (issue #13, contracts.md §5).
function notFoundResponse() {
  return {
    statusCode: 404,
    statusDescription: 'Not Found',
    headers: {
      'content-type': { value: 'application/json' },
      'cache-control': { value: 'public, max-age=300' },
      'access-control-allow-origin': { value: '*' }
    },
    body: '{"error":"not found"}'
  };
}

function methodNotAllowedResponse() {
  return {
    statusCode: 405,
    statusDescription: 'Method Not Allowed',
    headers: {
      allow: { value: 'GET, HEAD, OPTIONS' },
      'content-type': { value: 'application/json' },
      'access-control-allow-origin': { value: '*' }
    },
    body: '{"error":"method not allowed"}'
  };
}

// contracts.md §11: key = first 32 hex chars of SHA-256 of the gateway
// manifest key (set by routeVector/routeBasemaps as GATEWAY_KEY -- the
// SAME validated classification that accepted the request as a tile
// route, never recomputed from the URI independently).
// Must never throw or let a rejection escape: uncaught, that is a 503 for
// every request on the distribution (spike A2). Any failure falls through
// to the default origin. e.message is the only thing ever logged -- never
// the URI or key.
async function applyRouting(key) {
  try {
    if (CRYPTO === undefined) CRYPTO = require('crypto');
    var hash = CRYPTO.createHash('sha256').update(key).digest('hex').slice(0, 32);
    if (KVS_HANDLE === undefined) {
      try {
        KVS_HANDLE = await cf.kvs();
      } catch (e) {
        KVS_HANDLE = undefined;
        throw e;
      }
    }
    var value = await KVS_HANDLE.get(hash);
    if (typeof value === 'string' && Object.prototype.hasOwnProperty.call(ROUTING.regions, value)) {
      cf.selectRequestOriginById('gateway-' + value);
    }
  } catch (e) {
    if (e && e.message !== 'KeyNotFound') console.log('gw-route-err ' + e.message);
  }
}

async function handler(event) {
  var request = event.request;

  if (request.method !== 'GET' && request.method !== 'HEAD' && request.method !== 'OPTIONS') {
    return methodNotAllowedResponse();
  }

  var uri = request.uri;
  if (isMalformed(uri)) return notFoundResponse();

  var newUri = route(uri);
  if (newUri === null) return notFoundResponse();

  var gatewayKey = GATEWAY_KEY;
  request.uri = newUri;
  request.querystring = {};

  if (ROUTING.enabled && gatewayKey !== null) {
    await applyRouting(gatewayKey);
  }

  return request;
}
