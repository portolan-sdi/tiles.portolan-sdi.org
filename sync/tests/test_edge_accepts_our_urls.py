"""Every URL this job publishes is one the edge will route (I14).

``edge/viewer-request.js`` answers 404 for any URI *containing* ``..``
(``if (uri.indexOf('..') !== -1) return true;``) and for any segment
outside ``[A-Za-z0-9._~:@-]+``. An identifier that is legal under §1 but
holds ``..`` inside a segment was therefore published at a URL the edge
refuses to route -- the reviewer's
``/vector/cat/roads..2024/0/0/0.mvt -> status 404``.

This runs the real edge source (read-only, under ``node:vm``, the way
``edge/test/viewer-request.test.js`` does) over every URL a deliberately
hostile build produces.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from _hostile_fixtures import LONE_SURROGATE, build_hostile_site

from portolan_tiles_sync import documents, ids

EDGE_SOURCE = Path(__file__).parents[2] / "edge" / "viewer-request.js"
#: The driver loads the real function through the same harness
#: edge/test/*.test.js use (one loader, not three), resolved from this test
#: file's own location -- CI runs pytest with sync/ as the working
#: directory, so a path relative to cwd would not reach the repo root.
EDGE_HARNESS = Path(__file__).parents[2] / "edge" / "test" / "harness.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

#: Loads the real handler via edge/test/harness.js (the function's own line 1
#: is `import cf from 'cloudfront';` and its handler is async -- the harness
#: strips the import, injects a stub cf/require, and sets ROUTING -- see
#: edge/test/harness.js). For every URI, runs BOTH routing off and routing
#: on with an empty store (every KVS lookup rejects KeyNotFound, exactly
#: like a real empty store) and requires identical accept/refuse outcomes:
#: the point of this test is that every published URL stays routable with
#: the feature turned on, not just off. Any mismatch, or any failure to
#: load/run the function at all, throws and exits non-zero -- this must
#: never silently report a passing result.
_DRIVER = """
'use strict';
const fs = require('node:fs');
const { loadHandler, makeEvent } = require(process.argv[2]);

const REGIONS = ['us-west-2', 'eu-central-1'];
const uris = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

function classify(handler, uri) {
  return Promise.resolve()
    .then(function () {
      return handler(makeEvent('GET', uri));
    })
    .then(function (result) {
      const isResponse = result && typeof result.statusCode !== 'undefined';
      return {
        routed: !isResponse,
        why: isResponse ? 'status ' + result.statusCode : 'rewritten to ' + result.uri
      };
    })
    .catch(function (err) {
      return { routed: false, why: 'threw: ' + err.message };
    });
}

async function main() {
  const off = loadHandler({ regions: REGIONS, routing: 'off', kvs: {} }).handler;
  const on = loadHandler({ regions: REGIONS, routing: 'on', kvs: {} }).handler;

  const out = [];
  for (const uri of uris) {
    const offResult = await classify(off, uri);
    const onResult = await classify(on, uri);
    if (offResult.routed !== onResult.routed) {
      throw new Error(
        'routing on/off disagree for ' + uri +
        ': off=' + JSON.stringify(offResult) + ' on=' + JSON.stringify(onResult)
      );
    }
    out.push({ uri: uri, routed: offResult.routed, why: offResult.why });
  }
  console.log(JSON.stringify(out));
}

main().catch(function (err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _route(uris: list[str], tmp_path: Path) -> list[dict]:
    assert EDGE_SOURCE.is_file(), f"edge function not found at {EDGE_SOURCE}"
    assert EDGE_HARNESS.is_file(), f"edge test harness not found at {EDGE_HARNESS}"
    driver = tmp_path / "driver.js"
    driver.write_text(_DRIVER)
    payload = tmp_path / "uris.json"
    payload.write_text(json.dumps(uris))
    completed = subprocess.run(
        ["node", str(driver), str(EDGE_HARNESS), str(payload)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _published_uris(full: dict, tree: Path) -> list[str]:
    """Every URL a client is told about: one per written site-bucket key,
    plus the tile route of every tileset and the TileJSON/style endpoints
    the documents advertise."""
    uris: list[str] = []
    for path in sorted(tree.rglob("*")):
        if not path.is_file():
            continue
        key = path.relative_to(tree).as_posix()
        # Private, and never routed to (contracts §2 "includes /manifest/*").
        if key.startswith("manifest/"):
            continue
        # CloudFront's own error page, not a route a client requests.
        if key == "errors/404.json":
            continue
        if key == "index.html":
            uris.append("/")
        elif key.endswith("/index.html"):
            # §2 routes the directory URL; the edge rewrites it to index.html.
            uris.append("/" + key[: -len("index.html")])
        elif key.startswith("thumbnails/"):
            # Served by its own CloudFront behaviour with NO viewer-request
            # function (contracts.md §2/§5), so the route table deliberately
            # does not know these keys -- routing one through the function
            # here would assert the wrong thing.
            continue
        elif key.startswith("ogc/") and key.endswith("/index.json"):
            # contracts.md §16 / edge routeOgc: a client never requests this
            # storage key directly -- it requests the resource path (with or
            # without a trailing slash, both equivalent per §16), and the
            # edge maps that onto "ogc/<path>/index.json" itself. Mirrors
            # the "/index.html" directory-URL handling just above.
            uris.append("/" + key[: -len("index.json")])
        else:
            uris.append("/" + key)
    for tileset_id, record in full["tilesets"].items():
        ext = "mvt" if record["kind"] == "vector" else "png"
        uris.append(f"/vector/{tileset_id}/0/0/0.{ext}")
        uris.append(f"/vector/{tileset_id}/12/2048/1024.{ext}")
        uris.append(f"/vector/{tileset_id}/tilejson.json")
    for style_key in full["styles"]:
        uris.append(f"/styles/{style_key}.json")
    return uris


def test_the_edge_routes_every_url_a_hostile_build_publishes(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    full, _gateway, _written, _rendered = build_hostile_site(site)
    uris = _published_uris(full, site)
    assert len(uris) > 20, "the hostile build published almost nothing; check the fixture"
    results = _route(uris, tmp_path)
    refused = [row for row in results if not row["routed"]]
    assert refused == [], refused


def test_the_edge_routes_the_reviewers_own_identifier(tmp_path):
    """``roads..2024`` is the reviewer's case. The dots rule turns it into
    ``roads__2024`` at intake, which the edge routes."""
    sanitized = ids.collection_path("roads..2024")
    assert sanitized == "roads__2024"
    results = _route(
        [
            f"/vector/cat/{sanitized}/0/0/0.mvt",
            f"/vector/cat/{sanitized}/tilejson.json",
            f"/styles/cat/{sanitized}/default.json",
            "/catalogs/cat/index.json",
        ],
        tmp_path,
    )
    assert all(row["routed"] for row in results), results


def test_the_driver_would_notice_a_url_the_edge_refuses(tmp_path):
    """The test above is only meaningful if the driver can see a refusal:
    the pre-fix identifier, and a few other shapes the edge must reject."""
    results = _route(
        [
            "/vector/cat/roads..2024/0/0/0.mvt",  # what §1 used to allow
            "/vector/cat/../escape/0/0/0.mvt",
            "/vector/cat//roads/0/0/0.mvt",
            "/nonsense/x",
        ],
        tmp_path,
    )
    assert [row["routed"] for row in results] == [False, False, False, False], results


def test_every_endpoint_template_in_index_json_is_routable(tmp_path):
    """``index.json`` advertises URL templates a client fills in itself
    (contracts.md §8). Filled with hostile-but-legal identifiers, each must
    still be a URL the edge routes."""
    collection_path = ids.collection_path(f"roads..2024/{LONE_SURROGATE}x")
    filled = [
        documents.ENDPOINTS["tilejson"].format(tileset_id=f"cat/{collection_path}"),
        documents.ENDPOINTS["tiles"].format(
            tileset_id=f"cat/{collection_path}", z=0, x=0, y=0, ext="mvt"
        ),
        documents.ENDPOINTS["style"].format(
            catalog="cat", collection_path=collection_path, style_id="default"
        ),
        documents.ENDPOINTS["catalog_index"].format(catalog="cat"),
        documents.ENDPOINTS["catalog_page"].format(catalog="cat"),
        documents.ENDPOINTS["basemap_tilejson"].format(set="protomaps"),
        documents.ENDPOINTS["basemap_style"].format(name="light"),
        documents.ENDPOINTS["basemap_page"].format(name="light"),
        documents.ENDPOINTS["catalogs_index"],
        documents.ENDPOINTS["basemaps_index"],
        documents.ENDPOINTS["agents_guide"],
        documents.ENDPOINTS["href_lookup_shard"].format(prefix="ab"),
    ]
    base = "https://tiles.portolan-sdi.org"
    uris = [url[len(base) :] for url in filled]
    assert all(uri.startswith("/") for uri in uris), uris
    results = _route(uris, tmp_path)
    assert all(row["routed"] for row in results), results
