'use strict';

// Route-table fixture for edge/raster-viewer-request.js, the second,
// independent viewer-request function attached only to the /raster/*
// cache behaviour (contracts.md §5's "second viewer-request function"
// subsection, §2's /raster rows). Mirrors edge/test/cases.js's shape:
// each case is [description, uri, expected], expected either the
// forwarded/unchanged uri (string) or a status code (number).
//
// contracts §5 (raster): the edge accepts only `.png`, `.webp` and the
// literal final segments `tilejson.json` and `info` -- fix round 1 C1:
// `info`, NOT `info.json` (a `/raster/…/info.json` path is caught by the
// earlier `*.json` cache behaviour and never reaches this function at
// all, same as §2's note on the main dispatcher). No percent-encoding
// exception exists here, unlike the main function's fonts/ogc routes.

const CASES = [
  // --- accepted tile routes: /raster/{catalog}/{collection path}
  // [/{asset or variable}]/{preset}/{z}/{x}/{y}.{ext} -----------------------
  [
    'two-segment dataset id, tile route (png)',
    '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png',
    '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png'
  ],
  [
    'four-segment dataset id (asset/variable included), tile route (webp)',
    '/raster/global-mangrove-watch/annual-extent/extent-raster/classes/4/8/5.webp',
    '/raster/global-mangrove-watch/annual-extent/extent-raster/classes/4/8/5.webp'
  ],
  [
    'three-segment dataset id, tile route (png)',
    '/raster/copernicus-dem/glo-30-2024-1/dem/overview/4/8/5.png',
    '/raster/copernicus-dem/glo-30-2024-1/dem/overview/4/8/5.png'
  ],

  // --- accepted tilejson.json and info routes -------------------------------
  [
    'tilejson.json forwarded unchanged',
    '/raster/wb-fwi/fwi-rp10/fwi/tilejson.json',
    '/raster/wb-fwi/fwi-rp10/fwi/tilejson.json'
  ],
  [
    // fix round 1 C1: suffixless "info", not "info.json" (contracts §2, §5, §17).
    'dataset-level info (suffixless, no preset segment) forwarded unchanged',
    '/raster/wb-fwi/fwi-rp10/fwi/info',
    '/raster/wb-fwi/fwi-rp10/fwi/info'
  ],

  // --- z/x/y boundary and shape checks --------------------------------------
  ['z=0 with x=0,y=0 accepted', '/raster/a/b/p/0/0/0.png', '/raster/a/b/p/0/0/0.png'],
  [
    'z=22 (raster ceiling) with x,y at max valid accepted',
    '/raster/a/b/p/22/4194303/4194303.png',
    '/raster/a/b/p/22/4194303/4194303.png'
  ],
  ['z=23 (over the raster ceiling of 22) rejected', '/raster/wb-fwi/fwi-rp10/fwi/23/8/5.png', 404],
  ['x = 2^z is rejected', '/raster/a/b/p/4/16/5.png', 404],
  ['leading zero in z is rejected', '/raster/a/b/p/04/8/5.png', 404],
  ['leading zero in x is rejected', '/raster/a/b/p/4/08/5.png', 404],
  ['leading zero in y is rejected', '/raster/a/b/p/4/8/05.png', 404],
  ['negative coordinate is rejected', '/raster/a/b/p/4/-1/5.png', 404],
  ['non-numeric coordinate is rejected', '/raster/a/b/p/4/x/5.png', 404],

  // --- extension rules: .png/.webp only, never jpg/jpeg/@2x -----------------
  ['jpg extension is rejected (not in the raster allow-list)', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.jpg', 404],
  ['jpeg extension is rejected', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.jpeg', 404],
  ['@2x is rejected (a raster coverage has no 2x tile)', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5@2x.png', 404],
  ['uppercase .PNG is rejected (case-sensitive extension match)', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.PNG', 404],
  ['trailing slash on a tile route is rejected', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png/', 404],

  // --- segment-count and grammar rules --------------------------------------
  ['too few segments for a dataset id (only one) is rejected', '/raster/wb-fwi/fwi/4/8/5.png', 404],
  ['tilejson.json with no preset segment is rejected', '/raster/a/tilejson.json', 404],
  ['info with too few segments (only one before it) is rejected', '/raster/a/info', 404],
  [
    'an unregistered dynamic sub-resource (statistics) is 404 at the edge',
    '/raster/wb-fwi/fwi-rp10/fwi/statistics',
    404
  ],

  // --- percent-encoding: no exception on /raster, with no exception --------
  ['percent-encoded %00 trailing a tile extension is rejected', '/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png%00', 404],
  ['percent-encoded %2F inside a dataset-id segment is rejected', '/raster/a/b%2Fc/fwi/4/8/5.png', 404],

  // --- bare prefix -----------------------------------------------------------
  ['bare /raster/ has no path is rejected', '/raster/', 404],
  ['bare /raster (no trailing slash) is rejected', '/raster', 404],

  // --- malformed-URI rules (contracts §5, reimplemented independently) -----
  ['double slash is rejected', '/raster//a/b/p/4/8/5.png', 404],
  ['dot-dot is rejected', '/raster/../etc/b/p/4/8/5.png', 404],
  ['backslash is rejected', '/raster\\a/b/p/4/8/5.png', 404],
  ['control character is rejected', '/raster/\u0007a/b/p/4/8/5.png', 404],
  ['URI over 1024 characters is rejected', '/raster/' + 'a'.repeat(1050) + '/b/p/4/8/5.png', 404]
];

module.exports = { CASES };
