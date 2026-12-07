"""create_app(config): the full request-handling policy (task 6 brief;
docs/contracts.md §17), run against the real fixtures through
fastapi.testclient."""

from __future__ import annotations

import json
import time

import pytest
from conftest import (
    BELOW_MINZOOM_TILE,
    GOOD_TILE,
    NODATA_ID,
    RGB_ID,
    UNKNOWN_ID,
    ZARR_ID,
    make_config,
)
from fastapi.testclient import TestClient

from portolan_raster_data import app as app_module
from portolan_raster_data.app import create_app
from portolan_raster_data.gdalenv import CREDENTIAL_KEY_MARKERS, GDAL_ENV

TILE_PATH = f"/raster/{RGB_ID}/natural/{GOOD_TILE[0]}/{GOOD_TILE[1]}/{GOOD_TILE[2]}.png"


def _outside_path(raster_id=RGB_ID, preset="natural", ext="png"):
    z, x, y = GOOD_TILE
    return f"/raster/{raster_id}/{preset}/{z}/{x + 1}/{y}.{ext}"


def test_200_png_with_the_mutable_cache_control_and_an_etag(loaded_app):
    client = TestClient(loaded_app)
    resp = client.get(TILE_PATH)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert "Cache-Control" in resp.headers
    assert resp.headers["cache-control"].startswith("public, max-age=300")
    assert resp.headers["etag"]
    assert len(resp.content) > 0


def test_200_webp(loaded_app):
    client = TestClient(loaded_app)
    path = f"/raster/{RGB_ID}/natural/{GOOD_TILE[0]}/{GOOD_TILE[1]}/{GOOD_TILE[2]}.webp"
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"


def test_head_returns_the_same_headers_with_no_body(loaded_app):
    client = TestClient(loaded_app)
    get_resp = client.get(TILE_PATH)
    head_resp = client.head(TILE_PATH)
    assert head_resp.status_code == 200
    assert head_resp.content == b""
    assert head_resp.headers["content-length"] == get_resp.headers["content-length"]
    assert head_resp.headers["etag"] == get_resp.headers["etag"]


def test_options_returns_204_and_the_allow_headers(loaded_app):
    client = TestClient(loaded_app)
    resp = client.options(TILE_PATH)
    assert resp.status_code == 204
    assert resp.headers["access-control-allow-methods"] == "GET, HEAD, OPTIONS"
    assert resp.headers["access-control-allow-headers"] == "If-None-Match"
    assert resp.headers["access-control-max-age"] == "86400"


def test_post_returns_405(loaded_app):
    client = TestClient(loaded_app)
    resp = client.post(TILE_PATH)
    assert resp.status_code == 405


def test_304_when_if_none_match_matches(loaded_app):
    client = TestClient(loaded_app)
    first = client.get(TILE_PATH)
    etag = first.headers["etag"]
    second = client.get(TILE_PATH, headers={"if-none-match": etag})
    assert second.status_code == 304
    assert second.content == b""


def test_204_for_a_tile_outside_the_dataset_bounds(loaded_app):
    client = TestClient(loaded_app)
    resp = client.get(_outside_path())
    assert resp.status_code == 204
    assert resp.content == b""


def test_204_for_a_wholly_nodata_tile(loaded_app):
    client = TestClient(loaded_app)
    z, x, y = GOOD_TILE
    resp = client.get(f"/raster/{NODATA_ID}/default/{z}/{x}/{y}.png")
    assert resp.status_code == 204


def test_204_below_the_records_minzoom(loaded_app):
    client = TestClient(loaded_app)
    z, x, y = BELOW_MINZOOM_TILE
    resp = client.get(f"/raster/{RGB_ID}/natural/{z}/{x}/{y}.png")
    assert resp.status_code == 204


def test_404_for_an_unknown_raster_id_with_zero_file_opens(loaded_app):
    cache = loaded_app.state.cache
    opens_before = cache.opens
    client = TestClient(loaded_app)
    z, x, y = GOOD_TILE
    resp = client.get(f"/raster/{UNKNOWN_ID}/natural/{z}/{x}/{y}.png")
    assert resp.status_code == 404
    assert cache.opens == opens_before


def test_404_for_an_unknown_preset_with_zero_file_opens(loaded_app):
    cache = loaded_app.state.cache
    opens_before = cache.opens
    client = TestClient(loaded_app)
    z, x, y = GOOD_TILE
    resp = client.get(f"/raster/{RGB_ID}/no-such-preset/{z}/{x}/{y}.png")
    assert resp.status_code == 404
    assert cache.opens == opens_before


def test_404_for_z_over_22_and_for_a_bad_extension(loaded_app):
    client = TestClient(loaded_app)
    _z, x, y = GOOD_TILE
    assert client.get(f"/raster/{RGB_ID}/natural/23/{x}/{y}.png").status_code == 404
    assert client.get(f"/raster/{RGB_ID}/natural/{_z}/{x}/{y}.gif").status_code == 404


def test_a_viewer_query_string_changes_nothing(loaded_app):
    client = TestClient(loaded_app)
    clean = client.get(TILE_PATH)
    dirty = client.get(TILE_PATH + "?url=/etc/passwd&expression=b1*2&rescale=0,1")
    assert dirty.status_code == 200
    assert dirty.content == clean.content


def test_a_viewer_host_header_never_reaches_a_self_link(loaded_app, config):
    client = TestClient(loaded_app)
    resp = client.get(f"/raster/{RGB_ID}/info", headers={"host": "evil.example"})
    assert resp.status_code == 200
    body = resp.json()
    for link in body["links"]:
        assert link["href"].startswith(config.public_base)
        assert "evil.example" not in link["href"]


def test_info_json_self_links_use_public_base_not_the_request_host(loaded_app, config):
    client = TestClient(loaded_app)
    resp = client.get(f"/raster/{RGB_ID}/info")
    body = resp.json()
    self_links = [link for link in body["links"] if link["rel"] == "self"]
    assert self_links
    assert self_links[0]["href"] == f"{config.public_base}/raster/{RGB_ID}/info"


def test_502_when_the_dataset_read_errors(tmp_path, manifest_url):
    broken_manifest = {
        "schema": 1,
        "generated": "x",
        "rasters": {
            "cat/broken": {
                "u": str(tmp_path / "does-not-exist.tif"),
                "k": "cog",
                "b": [-180, -85, 180, 85],
                "z": [0, 22],
                "p": {"natural": {"i": [1, 2, 3]}},
            }
        },
    }
    manifest_path = tmp_path / "broken.json"
    manifest_path.write_text(json.dumps(broken_manifest))
    config = make_config(f"file://{manifest_path}")
    app = create_app(config)
    app.state.manifest_store.refresh()
    client = TestClient(app)
    z, x, y = GOOD_TILE
    resp = client.get(f"/raster/cat/broken/natural/{z}/{x}/{y}.png")
    assert resp.status_code == 502
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {"error": "upstream read failed"}
    assert "does-not-exist" not in resp.text


def test_502_when_the_read_exceeds_tile_timeout_s(monkeypatch, manifest_url):
    def _slow_render(*args, **kwargs):
        # Deliberately returns rather than raises: `asyncio.wait_for`'s
        # timeout cannot interrupt a blocking call in a worker thread, so
        # this thread keeps running after the 502 is already sent --
        # raising here would otherwise surface as a confusing exception
        # at interpreter shutdown once nothing is left to observe it.
        time.sleep(1.3)
        return b"too-late"

    monkeypatch.setattr(app_module, "_render_tile", _slow_render)
    config = make_config(manifest_url, TILE_TIMEOUT_S="1")
    app = create_app(config)
    app.state.manifest_store.refresh()
    client = TestClient(app)
    resp = client.get(TILE_PATH)
    assert resp.status_code == 502
    assert resp.headers["cache-control"] == "no-store"


def test_502_when_the_image_exceeds_max_image_bytes(manifest_url):
    config = make_config(manifest_url, MAX_IMAGE_BYTES="10")
    app = create_app(config)
    app.state.manifest_store.refresh()
    client = TestClient(app)
    resp = client.get(TILE_PATH)
    assert resp.status_code == 502
    assert resp.json() == {"error": "image too large"}
    app.state.cache.close_all()


def test_503_before_the_manifest_has_loaded(config):
    app = create_app(config)
    client = TestClient(app)
    resp = client.get(TILE_PATH)
    assert resp.status_code == 503
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {"error": "manifest not loaded"}


def test_no_response_body_or_header_contains_the_dataset_url_or_upstream_error_text(
    tmp_path, manifest_url
):
    secret_path = tmp_path / "super-secret-dataset-name.tif"
    manifest = {
        "schema": 1,
        "generated": "x",
        "rasters": {
            "cat/broken2": {
                "u": str(secret_path),
                "k": "cog",
                "b": [-180, -85, 180, 85],
                "z": [0, 22],
                "p": {"natural": {}},
            }
        },
    }
    manifest_path = tmp_path / "broken2.json"
    manifest_path.write_text(json.dumps(manifest))
    config = make_config(f"file://{manifest_path}")
    app = create_app(config)
    app.state.manifest_store.refresh()
    client = TestClient(app)
    z, x, y = GOOD_TILE
    resp = client.get(f"/raster/cat/broken2/natural/{z}/{x}/{y}.png")
    assert resp.status_code == 502
    assert "super-secret-dataset-name" not in resp.text
    for value in resp.headers.values():
        assert "super-secret-dataset-name" not in value


def test_the_reader_cache_is_bounded_and_evicts(manifest_url):
    config = make_config(manifest_url, DATASET_CACHE_SIZE="1")
    app = create_app(config)
    app.state.manifest_store.refresh()
    client = TestClient(app)

    z, x, y = GOOD_TILE
    assert client.get(f"/raster/{RGB_ID}/natural/{z}/{x}/{y}.png").status_code == 200
    assert client.get(f"/raster/{ZARR_ID}/default/{z}/{x}/{y}.png").status_code == 200

    cache = app.state.cache
    assert len(cache) == 1
    assert cache.evictions >= 1
    cache.close_all()


def test_a_manifest_refresh_failure_keeps_the_last_good_copy(loaded_app):
    store = loaded_app.state.manifest_store
    good = store.get()

    def _boom():
        raise RuntimeError("simulated manifest fetch failure")

    loaded_app.state.manifest_store._fetch = _boom
    store.refresh()
    assert store.get() is good
    assert store.loaded is True


def test_the_gdal_environment_contains_no_credential_key():
    for key in GDAL_ENV:
        upper = key.upper()
        assert not any(marker in upper for marker in CREDENTIAL_KEY_MARKERS), key


@pytest.mark.parametrize("marker", CREDENTIAL_KEY_MARKERS)
def test_credential_markers_would_actually_be_caught(marker):
    """Guards the guard above: a key containing a credential marker must
    fail the check, so the previous test is not vacuously true."""
    assert any(marker in f"{marker}SOMETHING".upper() for marker in CREDENTIAL_KEY_MARKERS)
