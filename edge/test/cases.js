'use strict';

// Shared route-table fixture (contracts.md §2, §5) used by both
// viewer-request.test.js (routing off, the committed default) and
// routing.test.js ("every existing case ... still passes with routing on").
//
// Each case: [description, uri, expected]
// expected is either a string (the forwarded/rewritten uri) or a number (status code).

const CASES = [
  // §2 site-bucket literal files
  ['root page rewritten to index.html', '/', '/index.html'],
  ['/index.json forwarded unchanged', '/index.json', '/index.json'],
  ['/lookup.json forwarded unchanged', '/lookup.json', '/lookup.json'],
  ['/robots.txt forwarded unchanged', '/robots.txt', '/robots.txt'],
  ['/favicon.ico forwarded unchanged', '/favicon.ico', '/favicon.ico'],
  ['/llms.txt forwarded unchanged', '/llms.txt', '/llms.txt'],

  // /assets/{file}
  ['asset file forwarded unchanged', '/assets/app.css', '/assets/app.css'],
  ['asset js file forwarded unchanged', '/assets/app.js', '/assets/app.js'],
  ['bare /assets/ has no file -> 404', '/assets/', 404],
  ['nested asset path -> 404', '/assets/sub/app.js', 404],

  // /catalogs/, /catalogs/{catalog}/, /catalogs/{catalog}/index.json
  ['catalogs index rewritten to index.html', '/catalogs/', '/catalogs/index.html'],
  ['catalog page rewritten to index.html', '/catalogs/usgs/', '/catalogs/usgs/index.html'],
  ['catalog index.json forwarded unchanged', '/catalogs/usgs/index.json', '/catalogs/usgs/index.json'],
  ['catalog without trailing slash -> 404', '/catalogs/usgs', 404],
  ['/catalogs with no slash -> 404', '/catalogs', 404],
  ['catalog with extra nesting -> 404', '/catalogs/usgs/extra/', 404],
  ['catalog id with invalid char -> 404', '/catalogs/us gs/', 404],

  // /vector/{tileset ID}/{z}/{x}/{y}.mvt|.pbf and tilejson.json
  ['vector tile .mvt forwarded unchanged', '/vector/usgs/elevation/5/10/20.mvt', '/vector/usgs/elevation/5/10/20.mvt'],
  ['vector tile .pbf forwarded unchanged', '/vector/usgs/elevation/5/10/20.pbf', '/vector/usgs/elevation/5/10/20.pbf'],
  ['vector tilejson forwarded unchanged', '/vector/usgs/elevation/tilejson.json', '/vector/usgs/elevation/tilejson.json'],
  [
    'nested tileset id four levels deep, tile route',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.mvt',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.mvt'
  ],
  [
    'nested tileset id four levels deep, tilejson route',
    '/vector/unosat/tropical-cyclones/2018/archive1/tilejson.json',
    '/vector/unosat/tropical-cyclones/2018/archive1/tilejson.json'
  ],
  [
    'tileset id with a colon-bearing segment, tile route',
    '/vector/geoconnex/epa:wqp/5/10/20.mvt',
    '/vector/geoconnex/epa:wqp/5/10/20.mvt'
  ],
  [
    'tileset id with a colon-bearing segment, tilejson route',
    '/vector/geoconnex/epa:wqp/tilejson.json',
    '/vector/geoconnex/epa:wqp/tilejson.json'
  ],
  [
    'tileset id with a purely-numeric segment',
    '/vector/unosat/tropical-cyclones/2018/5/10/20.mvt',
    '/vector/unosat/tropical-cyclones/2018/5/10/20.mvt'
  ],
  ['z=30 with x=0,y=0 accepted', '/vector/a/b/30/0/0.mvt', '/vector/a/b/30/0/0.mvt'],
  ['z=30 with x at max valid (2^30 - 1) accepted', '/vector/a/b/30/1073741823/0.mvt', '/vector/a/b/30/1073741823/0.mvt'],
  ['x = 2^z is rejected', '/vector/a/b/30/1073741824/0.mvt', 404],
  ['z > 30 is rejected', '/vector/a/b/31/0/0.mvt', 404],
  ['leading zero in z is rejected', '/vector/a/b/05/0/0.mvt', 404],
  ['leading zero in x is rejected', '/vector/a/b/5/01/0.mvt', 404],
  ['leading zero in y is rejected', '/vector/a/b/5/0/01.mvt', 404],
  ['negative coordinate is rejected', '/vector/a/b/5/-1/0.mvt', 404],
  ['non-numeric coordinate is rejected', '/vector/a/b/5/x/0.mvt', 404],
  // /vector/ also serves raster PMTiles archives through the same gateway,
  // so it must accept the raster extensions too (contracts §2).
  ['vector route accepts raster .png extension', '/vector/a/b/5/0/0.png', '/vector/a/b/5/0/0.png'],
  ['vector route accepts raster .jpg extension', '/vector/a/b/5/0/0.jpg', '/vector/a/b/5/0/0.jpg'],
  ['vector route accepts raster .jpeg extension', '/vector/a/b/5/0/0.jpeg', '/vector/a/b/5/0/0.jpeg'],
  ['vector route accepts raster .webp extension', '/vector/a/b/5/0/0.webp', '/vector/a/b/5/0/0.webp'],
  ['vector route accepts raster .avif extension', '/vector/a/b/5/0/0.avif', '/vector/a/b/5/0/0.avif'],
  [
    'vector route accepts a raster extension with a nested tileset id',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.png',
    '/vector/unosat/tropical-cyclones/2018/archive1/5/10/20.png'
  ],
  ['vector route rejects an unknown extension (.gif)', '/vector/a/b/5/0/0.gif', 404],
  ['vector route rejects .json as a tile extension', '/vector/a/b/5/0/0.json', 404],
  ['too few segments for a tileset id is rejected', '/vector/5/0/0.mvt', 404],
  ['trailing slash on a tile route is rejected', '/vector/a/b/5/0/0.mvt/', 404],
  ['percent-encoding outside the fonts route is rejected', '/vector/a%20b/5/0/0.mvt', 404],

  // Issue #18: /vector/{id}/{v}/{z}/{x}/{y}.{ext} -- the edge forwards the
  // versioned path to the gateway completely unchanged (contracts §2); the
  // gateway alone decides whether v matches.
  [
    'versioned vector tile forwarded unchanged',
    '/vector/usgs/elevation/abcdef012345/5/10/20.mvt',
    '/vector/usgs/elevation/abcdef012345/5/10/20.mvt'
  ],
  [
    'versioned vector tile .pbf forwarded unchanged',
    '/vector/usgs/elevation/abcdef012345/5/10/20.pbf',
    '/vector/usgs/elevation/abcdef012345/5/10/20.pbf'
  ],
  [
    'versioned raster vector tile forwarded unchanged',
    '/vector/usgs/elevation/abcdef012345/5/10/20.png',
    '/vector/usgs/elevation/abcdef012345/5/10/20.png'
  ],
  [
    'versioned nested tileset id forwarded unchanged',
    '/vector/unosat/tropical-cyclones/2018/archive1/abcdef012345/5/10/20.mvt',
    '/vector/unosat/tropical-cyclones/2018/archive1/abcdef012345/5/10/20.mvt'
  ],
  [
    // Wrong shape (13 chars): not a version candidate at all -- just an
    // ordinary id segment, forwarded exactly as any other tileset id would be.
    'a 13-character hex-looking segment is not version-shaped, forwarded unchanged',
    '/vector/usgs/elevation/abcdef0123450/5/10/20.mvt',
    '/vector/usgs/elevation/abcdef0123450/5/10/20.mvt'
  ],
  [
    // Wrong shape (uppercase): the sync pipeline's version token is always
    // lowercase hex, so this too is just an ordinary id segment.
    'an uppercase hex-looking segment is not version-shaped, forwarded unchanged',
    '/vector/usgs/elevation/ABCDEF012345/5/10/20.mvt',
    '/vector/usgs/elevation/ABCDEF012345/5/10/20.mvt'
  ],
  [
    // A bare version-shaped segment with nothing before it is a one-segment
    // tileset id, not a version candidate (contracts §2's disambiguation
    // rule requires a non-empty id ahead of it).
    'a single version-shaped segment is an ordinary one-segment tileset id',
    '/vector/abcdef012345/5/10/20.mvt',
    '/vector/abcdef012345/5/10/20.mvt'
  ],

  // /raster/{catalog}/{collection path}[/{asset or variable}]/{preset}/
  // tilejson.json (contracts §2, §5, final review C2): static, site-
  // bucket-served, caught by this function's own *.json behaviour --
  // never raster-viewer-request.js's (attached only to /raster/*, which a
  // *.json path never reaches). Final review Pass 5 verified the exact
  // URL below 404ing through this harness before the fix; it must now
  // forward unchanged, same as /vector/'s own tilejson route above.
  [
    'raster tilejson forwarded unchanged (final review C2 regression)',
    '/raster/wb-fwi/fwi-rp10/fwi/tilejson.json',
    '/raster/wb-fwi/fwi-rp10/fwi/tilejson.json'
  ],
  [
    'raster tilejson with a three-segment dataset id (asset/variable included)',
    '/raster/copernicus-dem/glo-30-2024-1/dem/overview/tilejson.json',
    '/raster/copernicus-dem/glo-30-2024-1/dem/overview/tilejson.json'
  ],
  ['raster tilejson with too few prefix segments is rejected', '/raster/a/tilejson.json', 404],
  ['raster tilejson with an invalid-char segment is rejected', '/raster/a/b c/p/tilejson.json', 404],
  // Final review C3/C1 ruling: mosaic.json and manifest/raster.json are
  // engine-internal documents, read by raster-data via S3 only (contracts
  // §18) -- never through the public edge. Both stay 404 here BY DESIGN;
  // this is a regression guard that the S3-read fix never accidentally
  // opens either one up at the edge. Final review Pass 5 verified both
  // 404ing through this harness; that must still hold after the fix.
  ['raster mosaic.json stays non-public at the edge (final review C3)', '/raster/a/b/mosaic.json', 404],
  // #42 (#36 G5): the quadkey-prefix shards of a sharded mosaic are the
  // same kind of engine-internal document as the root above, read by
  // raster-data via S3 only -- 404 at the edge for the same reason.
  ['raster mosaic shard stays non-public at the edge (#42)', '/raster/a/b/mosaic/0123.json', 404],
  ['manifest/raster.json stays non-public at the edge (final review C1)', '/manifest/raster.json', 404],

  // /styles/{catalog}/{collection path}/{style ID}.json
  ['style route forwarded unchanged', '/styles/usgs/elevation/default.json', '/styles/usgs/elevation/default.json'],
  [
    'style route with multi-segment collection path forwarded unchanged',
    '/styles/usgs/a/b/c/default.json',
    '/styles/usgs/a/b/c/default.json'
  ],
  ['style route missing a collection path segment -> 404', '/styles/usgs/default.json', 404],
  ['style id with an invalid character -> 404', '/styles/usgs/elevation/default name.json', 404],

  // /basemaps/tiles/{set}/{build}/{z}/{x}/{y}.mvt|.pbf
  [
    'basemaps tile route forwarded unchanged',
    '/basemaps/tiles/world/2026-11-20/5/10/20.mvt',
    '/basemaps/tiles/world/2026-11-20/5/10/20.mvt'
  ],
  [
    'basemaps tile .pbf forwarded unchanged',
    '/basemaps/tiles/world/2026-11-20/5/10/20.pbf',
    '/basemaps/tiles/world/2026-11-20/5/10/20.pbf'
  ],
  ['basemaps tile route with out-of-range x -> 404', '/basemaps/tiles/world/2026-11-20/5/9999999999/20.mvt', 404],
  ['basemaps tile route with trailing slash -> 404', '/basemaps/tiles/world/2026-11-20/5/10/20.mvt/', 404],
  // Unlike /vector/, /basemaps/tiles/ stays .mvt/.pbf-only: it is never used
  // for raster PMTiles archives.
  ['basemaps tile route rejects raster .png extension', '/basemaps/tiles/world/2026-11-20/5/10/20.png', 404],
  ['basemaps tile route rejects raster .jpg extension', '/basemaps/tiles/world/2026-11-20/5/10/20.jpg', 404],
  ['basemaps tile route rejects raster .jpeg extension', '/basemaps/tiles/world/2026-11-20/5/10/20.jpeg', 404],
  ['basemaps tile route rejects raster .webp extension', '/basemaps/tiles/world/2026-11-20/5/10/20.webp', 404],
  ['basemaps tile route rejects raster .avif extension', '/basemaps/tiles/world/2026-11-20/5/10/20.avif', 404],

  // /basemaps/ and /basemaps/{name}/ pages (2026-12-17)
  ['basemaps index rewritten to index.html', '/basemaps/', '/basemaps/index.html'],
  ['basemaps style page rewritten to index.html', '/basemaps/portolan-light/', '/basemaps/portolan-light/index.html'],
  ['basemaps style page without trailing slash -> 404', '/basemaps/portolan-light', 404],
  ['basemaps style page with extra nesting -> 404', '/basemaps/portolan-light/extra/', 404],
  ['basemaps style page id with invalid char -> 404', '/basemaps/porto lan/', 404],

  // /basemaps/{set}.json
  ['basemaps set json forwarded unchanged', '/basemaps/world.json', '/basemaps/world.json'],
  ['basemaps set json with embedded slash -> 404', '/basemaps/foo/bar.json', 404],

  // /basemaps/styles/{name}.json
  ['basemaps styles json forwarded unchanged', '/basemaps/styles/default.json', '/basemaps/styles/default.json'],

  // /basemaps/sprites/{path}
  ['basemaps sprite json forwarded unchanged', '/basemaps/sprites/sprite.json', '/basemaps/sprites/sprite.json'],
  ['basemaps sprite @2x png forwarded unchanged', '/basemaps/sprites/sprite@2x.png', '/basemaps/sprites/sprite@2x.png'],
  [
    'basemaps sprite nested path forwarded unchanged',
    '/basemaps/sprites/dark/sprite@2x.json',
    '/basemaps/sprites/dark/sprite@2x.json'
  ],
  ['basemaps sprite path with trailing slash -> 404', '/basemaps/sprites/dark/', 404],

  // /basemaps/fonts/{fontstack}/{range}.pbf
  [
    'fonts: single face, percent-encoded spaces',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf'
  ],
  [
    'fonts: comma-separated stack, first face bold aliases to Medium',
    '/basemaps/fonts/Noto%20Sans%20Bold,Noto%20Sans%20Regular/256-511.pbf',
    '/basemaps/fonts/Noto%20Sans%20Medium/256-511.pbf'
  ],
  [
    'fonts: italic face, unencoded literal space',
    '/basemaps/fonts/Noto Sans Italic/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Italic/0-255.pbf'
  ],
  [
    'fonts: unknown face defaults to Regular',
    '/basemaps/fonts/Wingdings/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf'
  ],
  [
    'fonts: heavy face aliases to Medium',
    '/basemaps/fonts/Noto%20Sans%20Heavy/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Medium/0-255.pbf'
  ],
  [
    'fonts: hosted family passes through',
    '/basemaps/fonts/Red%20Hat%20Text%20Regular/0-255.pbf',
    '/basemaps/fonts/Red%20Hat%20Text%20Regular/0-255.pbf'
  ],
  [
    'fonts: hosted family, weight keyword maps to its Medium',
    '/basemaps/fonts/Red%20Hat%20Text%20SemiBold,Noto%20Sans%20Regular/256-511.pbf',
    '/basemaps/fonts/Red%20Hat%20Text%20Medium/256-511.pbf'
  ],
  [
    'fonts: hosted family, italic maps to its Italic',
    '/basemaps/fonts/Red%20Hat%20Text%20Italic/0-255.pbf',
    '/basemaps/fonts/Red%20Hat%20Text%20Italic/0-255.pbf'
  ],
  [
    'fonts: hosted-family match is a prefix on the first face only',
    '/basemaps/fonts/Noto%20Sans%20Regular,Red%20Hat%20Text%20Regular/0-255.pbf',
    '/basemaps/fonts/Noto%20Sans%20Regular/0-255.pbf'
  ],
  [
    'fonts: second hosted family (Nunito) passes through',
    '/basemaps/fonts/Nunito%20Regular/0-255.pbf',
    '/basemaps/fonts/Nunito%20Regular/0-255.pbf'
  ],
  [
    'fonts: Nunito weight keyword maps to its Medium',
    '/basemaps/fonts/Nunito%20SemiBold/256-511.pbf',
    '/basemaps/fonts/Nunito%20Medium/256-511.pbf'
  ],
  [
    // Documented quirk of the prefix rule: a different family sharing the
    // prefix (Google's separate "Nunito Sans") lands on our Nunito, not
    // Noto. Acceptable: closest hosted relative, never a 404.
    'fonts: prefix rule folds Nunito Sans onto hosted Nunito',
    '/basemaps/fonts/Nunito%20Sans%20Regular/0-255.pbf',
    '/basemaps/fonts/Nunito%20Regular/0-255.pbf'
  ],
  ['fonts: bad range, start not a multiple of 256 -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/1-255.pbf', 404],
  ['fonts: bad range, end does not equal start + 255 -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/0-254.pbf', 404],
  ['fonts: range exceeding 65535 -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/65536-65791.pbf', 404],
  ['fonts: range at the top boundary accepted', '/basemaps/fonts/Noto%20Sans%20Regular/65280-65535.pbf', '/basemaps/fonts/Noto%20Sans%20Regular/65280-65535.pbf'],
  ['fonts: malformed percent-encoding -> 404', '/basemaps/fonts/Noto%2Sans/0-255.pbf', 404],
  ['fonts: disallowed character in decoded fontstack -> 404', '/basemaps/fonts/Noto$Sans/0-255.pbf', 404],
  ['fonts: wrong segment count -> 404', '/basemaps/fonts/Noto%20Sans%20Regular/extra/0-255.pbf', 404],

  // /lookup/{prefix}.json -- prefix = 2 lowercase hex chars (contracts §2/§8)
  ['lookup shard forwarded unchanged', '/lookup/ab.json', '/lookup/ab.json'],
  ['lookup shard at prefix 00 forwarded unchanged', '/lookup/00.json', '/lookup/00.json'],
  ['lookup shard at prefix ff forwarded unchanged', '/lookup/ff.json', '/lookup/ff.json'],
  ['lookup shard prefix must be hex -> 404', '/lookup/zz.json', 404],
  ['lookup shard prefix must be lowercase -> 404', '/lookup/AB.json', 404],
  ['lookup shard prefix must be exactly 2 chars (1) -> 404', '/lookup/a.json', 404],
  ['lookup shard prefix must be exactly 2 chars (3) -> 404', '/lookup/abc.json', 404],
  ['lookup with no prefix -> 404', '/lookup/', 404],
  ['lookup without trailing slash or .json -> 404', '/lookup', 404],

  // /stats/, /stats/index.html, /stats/{doc}.json (usage-stats spec)
  ['stats index rewritten to index.html', '/stats/', '/stats/index.html'],
  ['stats index.html forwarded unchanged', '/stats/index.html', '/stats/index.html'],
  ['stats summary.json forwarded unchanged', '/stats/summary.json', '/stats/summary.json'],
  ['stats datasets.json forwarded unchanged', '/stats/datasets.json', '/stats/datasets.json'],
  ['stats map.json forwarded unchanged', '/stats/map.json', '/stats/map.json'],
  ['stats edges.json forwarded unchanged', '/stats/edges.json', '/stats/edges.json'],
  ['stats unknown doc name -> 404', '/stats/other.json', 404],
  ['stats without trailing slash or known file -> 404', '/stats', 404],
  ['stats nested path -> 404', '/stats/sub/summary.json', 404],
  ['stats doc with uppercase name -> 404', '/stats/Summary.json', 404],

  // /rendered/{catalog}/{collection path}/{style ID}/{z}/{x}/{y}[@2x].{ext}
  // and /rendered/basemaps/{name}/{z}/{x}/{y}[@2x].{ext} (contracts §2, §5)
  [
    'rendered collection tile forwarded unchanged',
    '/rendered/gaul-geoparquet/l1/style/4/8/5.png',
    '/rendered/gaul-geoparquet/l1/style/4/8/5.png'
  ],
  [
    'rendered deep collection path @2x webp forwarded unchanged',
    '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5@2x.webp',
    '/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5@2x.webp'
  ],
  [
    'rendered basemaps tile forwarded unchanged',
    '/rendered/basemaps/protomaps-light/5/16/10.jpg',
    '/rendered/basemaps/protomaps-light/5/16/10.jpg'
  ],
  ['rendered route rejects .jpeg (not in the ext allow-list) -> 404', '/rendered/gaul-geoparquet/l1/style/4/8/5.jpeg', 404],
  ['rendered route rejects z > 22 -> 404', '/rendered/gaul-geoparquet/l1/style/23/8/5.png', 404],
  ['rendered route missing a collection path segment -> 404', '/rendered/gaul-geoparquet/style/4/8/5.png', 404],
  ['rendered basemaps route rejects an extra segment -> 404', '/rendered/basemaps/protomaps-light/extra/5/16/10.png', 404],
  ['rendered route rejects a stray % in a segment -> 404', '/rendered/a/b/c/4/8/5.png%00', 404],
  ['bare /rendered/ has no path -> 404', '/rendered/', 404],

  // /wmts/{catalog}/1.0.0/WMTSCapabilities.xml,
  // /wmts/{catalog}/{first collection segment}/1.0.0/WMTSCapabilities.xml,
  // /wmts/basemaps/1.0.0/WMTSCapabilities.xml (contracts §2)
  [
    'wmts catalog-level capabilities forwarded unchanged',
    '/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml',
    '/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.xml'
  ],
  [
    'wmts catalog + one extra segment forwarded unchanged',
    '/wmts/berlin-geoportal/wfs/1.0.0/WMTSCapabilities.xml',
    '/wmts/berlin-geoportal/wfs/1.0.0/WMTSCapabilities.xml'
  ],
  [
    'wmts basemaps capabilities forwarded unchanged',
    '/wmts/basemaps/1.0.0/WMTSCapabilities.xml',
    '/wmts/basemaps/1.0.0/WMTSCapabilities.xml'
  ],
  ['wmts rejects uppercase .XML extension -> 404', '/wmts/gaul-geoparquet/1.0.0/WMTSCapabilities.XML', 404],
  ['wmts missing the version segment -> 404', '/wmts/gaul-geoparquet/WMTSCapabilities.xml', 404],
  ['wmts wrong filename -> 404', '/wmts/gaul-geoparquet/1.0.0/GetCapabilities.xml', 404],
  ['wmts rejects more than one extra segment -> 404', '/wmts/gaul-geoparquet/a/b/1.0.0/WMTSCapabilities.xml', 404],

  // /ogc/ (contracts §2, §5, §16): every accepted shape maps to the
  // site-bucket key "{path}/index.json"; %2F/%2f is the only percent
  // sequence ever decoded, and only inside the collections/{collectionId}
  // segment run.
  ['ogc bare path -> landing document', '/ogc', '/ogc/index.json'],
  ['ogc bare path with trailing slash -> landing document', '/ogc/', '/ogc/index.json'],
  ['ogc tileMatrixSets list', '/ogc/tileMatrixSets', '/ogc/tileMatrixSets/index.json'],
  [
    'ogc tileMatrixSets WebMercatorQuad document',
    '/ogc/tileMatrixSets/WebMercatorQuad',
    '/ogc/tileMatrixSets/WebMercatorQuad/index.json'
  ],
  ['ogc catalog landing page with trailing slash', '/ogc/gaul-geoparquet/', '/ogc/gaul-geoparquet/index.json'],
  ['ogc catalog conformance document', '/ogc/gaul-geoparquet/conformance', '/ogc/gaul-geoparquet/conformance/index.json'],
  ['ogc catalog OpenAPI document', '/ogc/gaul-geoparquet/api', '/ogc/gaul-geoparquet/api/index.json'],
  ['ogc catalog collections list', '/ogc/gaul-geoparquet/collections', '/ogc/gaul-geoparquet/collections/index.json'],
  [
    'ogc single collection document',
    '/ogc/gaul-geoparquet/collections/l1',
    '/ogc/gaul-geoparquet/collections/l1/index.json'
  ],
  [
    'ogc collection tiles list',
    '/ogc/gaul-geoparquet/collections/l1/tiles',
    '/ogc/gaul-geoparquet/collections/l1/tiles/index.json'
  ],
  [
    'ogc collection tileset metadata (WebMercatorQuad)',
    '/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad',
    '/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad/index.json'
  ],
  [
    'ogc collectionId with %2F-decoded nested segments, tiles/WebMercatorQuad',
    '/ogc/fieldmaps-international/collections/cc0%2Fhumanitarian%2Fadm0-polygons/tiles/WebMercatorQuad',
    '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/tiles/WebMercatorQuad/index.json'
  ],
  [
    'ogc collectionId with %2f (lowercase) decoded nested segments',
    '/ogc/fieldmaps-international/collections/cc0%2fhumanitarian%2fadm0-polygons/tiles',
    '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/tiles/index.json'
  ],
  [
    'ogc collectionId with literal nested slashes also works',
    '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/tiles',
    '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/tiles/index.json'
  ],
  [
    'ogc tiles route rejects a non-WebMercatorQuad tile matrix set -> 404',
    '/ogc/gaul-geoparquet/collections/l1/tiles/GoogleMapsCompatible',
    404
  ],
  [
    // Was a 404 case before task-14's C2 fix: collectionId is the tileset
    // ID (contracts §16), which is routinely multi-segment and has no
    // "sub-resource" concept of its own in this profile -- "items" here is
    // simply the second segment of a legitimate 2-segment collectionId
    // "l1/items", not an attempt at an unsupported OGC endpoint.
    'ogc accepts a bare multi-segment collectionId with no /tiles suffix',
    '/ogc/gaul-geoparquet/collections/l1/items',
    '/ogc/gaul-geoparquet/collections/l1/items/index.json'
  ],
  [
    'ogc rejects a tile coordinate suffix after tiles/WebMercatorQuad -> 404',
    '/ogc/gaul-geoparquet/collections/l1/tiles/WebMercatorQuad/1/2/3.mvt',
    404
  ],
  ['ogc rejects any percent sequence other than %2F/%2f -> 404', '/ogc/gaul-geoparquet/collections/a%20b/tiles', 404],
  ['ogc %2F decoding to an empty segment is rejected -> 404', '/ogc/gaul-geoparquet/collections/%2F/tiles', 404],
  ['ogc /ogc/index.json is the generated key, not a route -> 404', '/ogc/index.json', 404],

  // Review round 1 (C1): routeOgc's prefix-strip must require a boundary
  // after "/ogc" (either "/" or end of string), not just treat it as an
  // optional trailing slash -- otherwise any uri whose literal first 4
  // characters happen to be "/ogc" wrongly enters the grammar.
  ['ogc rejects a non-/ogc path that merely starts with the letters ogc -> 404', '/ogcfoo', 404],
  ['ogc rejects a non-/ogc path starting with ogc and a hyphen -> 404', '/ogc-foo', 404],
  ['ogc rejects another non-/ogc path starting with the letters ogc -> 404', '/ogclub', 404],
  [
    'ogc rejects a non-/ogc path starting with ogc immediately followed by a real-looking segment -> 404',
    '/ogcsomething/collections',
    404
  ],

  // Review round 1 (I1): %2F/%2f decoding is scoped to the collectionId
  // segment only (contracts §5) -- it must not be accepted at the
  // tileMatrixSets or catalog/sub-resource boundary.
  [
    'ogc rejects %2F used at the tileMatrixSets/WebMercatorQuad boundary -> 404',
    '/ogc/tileMatrixSets%2FWebMercatorQuad',
    404
  ],
  [
    'ogc rejects %2F used at the catalog/conformance boundary -> 404',
    '/ogc/basemaps%2Fconformance',
    404
  ],

  // Task 14 review C2: a bare /ogc/{catalog}/collections/{collectionId}
  // document request (no /tiles suffix) must not 404 just because the
  // decoded collectionId contains "/" -- that's every real tileset, since
  // collectionId is the tileset ID and starts with "{catalog}/" (contracts
  // §2, §16). Only an id whose text contains an unresolved "/tiles"
  // (one that doesn't cleanly close the match at the true end) is
  // rejected -- that's still covered by the GoogleMapsCompatible and tile-
  // coordinate-suffix cases above, unchanged.
  [
    'ogc accepts a bare collectionId that is %2F-decoded to multiple segments',
    '/ogc/trimet/collections/trimet%2Froads',
    '/ogc/trimet/collections/trimet/roads/index.json'
  ],
  [
    'ogc accepts a bare collectionId with literal multiple segments',
    '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons',
    '/ogc/fieldmaps-international/collections/cc0/humanitarian/adm0-polygons/index.json'
  ],
  [
    // Trailing slash on the bare collections list is already accepted and
    // equivalent (contracts §2/§16, same rule as the catalog-landing-page
    // case above) -- confirming task-14's fix doesn't disturb this: a
    // lone trailing "/" still can't start a collectionId segment (1+
    // chars required), so the optional id-group simply doesn't fire.
    'ogc collections list with trailing slash is still just the collections list',
    '/ogc/cat/collections/',
    '/ogc/cat/collections/index.json'
  ],
  [
    'ogc rejects %2F decoding to an empty collectionId segment -> 404',
    '/ogc/cat/collections/%2F',
    404
  ],

  // Catch-all
  ['/manifest/* is always 404', '/manifest/gateway.json', 404],
  ['unrelated top-level path -> 404', '/does-not-exist', 404],

  // Malformed URI rules (§5)
  ['double slash -> 404', '/vector//a/5/0/0.mvt', 404],
  ['dot-dot -> 404', '/vector/../etc/5/0/0.mvt', 404],
  ['backslash -> 404', '/vector\\a/5/0/0.mvt', 404],
  ['control character -> 404', '/vector/\u0007a/5/0/0.mvt', 404],
  ['URI over 1024 characters -> 404', '/vector/' + 'a'.repeat(1050) + '/5/0/0.mvt', 404]
];

module.exports = { CASES };
