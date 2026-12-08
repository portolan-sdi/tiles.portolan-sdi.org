"""``bin/local.py`` (task 7 brief): the local demo entry point that wires
``load_config``/``create_app`` (task 6) around a manifest named on the
command line, with no AWS and no credentials of any kind.

Three behaviors this module owns that ``create_app`` itself does not:
eager, synchronous loading at start-up (never the ASGI lifespan, which a
bare ``TestClient(app)`` never runs -- a local dev tool should fail fast,
not sit there answering 503 forever); a hard non-zero exit when that eager
load never succeeds; and refusing any ``--manifest`` value that is not an
``https://`` URL or a local file, before any I/O is attempted.
"""

from __future__ import annotations

import pytest
from conftest import GOOD_TILE, RGB_ID
from fastapi.testclient import TestClient

from portolan_raster_data.bin import local

TILE_PATH = f"/raster/{RGB_ID}/natural/{GOOD_TILE[0]}/{GOOD_TILE[1]}/{GOOD_TILE[2]}.png"


def test_local_serves_only_after_the_manifest_is_loaded(manifest_url):
    app = local.build_app(manifest_url)
    client = TestClient(app)

    # build_app() alone never loads anything -- no ASGI lifespan has run,
    # exactly like a bare TestClient(app) in test_app.py's own
    # test_503_before_the_manifest_has_loaded.
    before = client.get(TILE_PATH)
    assert before.status_code == 503

    assert local.load_manifest_once(app) is True

    after = client.get(TILE_PATH)
    assert after.status_code == 200
    app.state.cache.close_all()


def test_local_exits_non_zero_on_an_unreadable_manifest(tmp_path):
    missing = tmp_path / "does-not-exist.json"
    exit_code = local.main(["--manifest", str(missing)])
    assert exit_code != 0


def test_local_refuses_a_manifest_url_that_is_not_https_or_a_local_file():
    for bad in ("http://example.com/manifest.json", "s3://bucket/manifest.json", "ftp://x/y"):
        with pytest.raises(local.ManifestSourceError):
            local.resolve_manifest_source(bad)

    exit_code = local.main(["--manifest", "http://example.com/manifest.json"])
    assert exit_code != 0
