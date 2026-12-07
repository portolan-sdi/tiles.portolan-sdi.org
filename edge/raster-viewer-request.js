import cf from 'cloudfront';

// CloudFront Functions (JS runtime 2.0) viewer-request handler for the
// /raster/* cache behaviour ONLY (docs/contracts.md §5's "second
// viewer-request function" subsection, phase 3). This is a second,
// independent function from edge/viewer-request.js -- nothing is shared
// by design (Task 5's parser must stand alone): it reimplements its own
// closed list of baseline checks (method, malformed URI, segment
// grammar) and nothing else. It does no KeyValueStore lookup and no
// origin routing (`cf` is imported only because CloudFront requires the
// import on every viewer-request function's first line; it is never
// called). Evaluated directly by CloudFront; in tests, loaded as source
// text under node:vm with the import dropped and a stub cf/require
// (edge/test/raster-harness.js).

var SEG_RE = /^[A-Za-z0-9._~:@-]+$/;
var COORD_RE = /^(0|[1-9][0-9]*)$/;
var RASTER_EXTS = ['.png', '.webp'];
var MAX_Z = 22;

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

function validTile(zs, xs, ys) {
  if (!isValidCoord(zs) || !isValidCoord(xs) || !isValidCoord(ys)) return false;
  var z = parseInt(zs, 10);
  if (z < 0 || z > MAX_Z) return false;
  var x = parseInt(xs, 10);
  var y = parseInt(ys, 10);
  var max = Math.pow(2, z);
  return x >= 0 && x < max && y >= 0 && y < max;
}

// contracts §2, §5: /raster/{catalog}/{collection path}[/{asset or
// variable}]/{preset}/{z}/{x}/{y}.{ext} ({ext} exactly .png or .webp,
// never jpg/jpeg/@2x -- a raster coverage has no 2x tile); the same
// prefix's .../{preset}/tilejson.json; and the dataset-level, suffixless
// .../info (fix round 1, C1: "info", not "info.json" -- a
// "/raster/.../info.json" path is caught by the earlier "*.json" cache
// behaviour and never reaches this function). The edge never decides
// whether the last prefix segment is an asset/variable or part of the
// collection path -- that's raster-data's manifest lookup (§17) -- it
// only requires the prefix to be at least two segments and pass the
// shared character class.
function routeRaster(uri) {
  var segs = uri.slice('/raster/'.length).split('/'), n = segs.length;
  var last = segs[n - 1];

  if (last === 'tilejson.json') {
    var presetPrefix = segs.slice(0, n - 2);
    return n >= 4 && presetPrefix.length >= 2 && allValid(presetPrefix) && SEG_RE.test(segs[n - 2]) ? uri : null;
  }

  if (last === 'info') {
    var datasetPrefix = segs.slice(0, n - 1);
    return n >= 3 && datasetPrefix.length >= 2 && allValid(datasetPrefix) ? uri : null;
  }

  var y = n > 0 ? stripExt(last, RASTER_EXTS) : null;
  if (n < 6 || y === null) return null;
  var idSegs = segs.slice(0, n - 4);
  return idSegs.length >= 2 && allValid(idSegs) && SEG_RE.test(segs[n - 4]) &&
    validTile(segs[n - 3], segs[n - 2], y) ? uri : null;
}

function route(uri) {
  return uri.indexOf('/raster/') === 0 ? routeRaster(uri) : null;
}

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

function handler(event) {
  var request = event.request;

  if (request.method !== 'GET' && request.method !== 'HEAD' && request.method !== 'OPTIONS') {
    return methodNotAllowedResponse();
  }

  var uri = request.uri;
  if (isMalformed(uri)) return notFoundResponse();
  if (route(uri) === null) return notFoundResponse();

  request.querystring = {};
  return request;
}
