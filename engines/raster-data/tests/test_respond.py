"""respond.py: §17's exact header values, pinned verbatim (task 6 brief --
CORS, expose list, X-Content-Type-Options, Timing-Allow-Origin,
X-Portolan-Raster, Server-Timing token names, both Cache-Control strings,
the ETag of a known buffer)."""

from __future__ import annotations

import hashlib

from portolan_raster_data.respond import (
    CACHE_CONTROL_MUTABLE,
    CACHE_CONTROL_NO_STORE,
    CACHE_CONTROL_SHORT,
    EXPOSE_HEADERS,
    empty_response,
    error_response,
    etag_of,
    image_response,
    options_response,
)

TITILER_VERSION = "2.5.0"
TIMINGS = {"manifest": 0.0, "open": 0.0, "read": 0.0, "total": 0.0}


def test_etag_of_a_known_buffer():
    body = b"hello world"
    expected = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    assert etag_of(body) == expected
    assert etag_of(body).startswith('"') and etag_of(body).endswith('"')
    # Strong, quoted, first 128 bits (32 hex chars) of SHA-256.
    assert len(etag_of(body)) == 34


def test_cache_control_strings_match_the_contract_verbatim():
    assert CACHE_CONTROL_MUTABLE == (
        "public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, "
        "stale-if-error=604800"
    )
    assert CACHE_CONTROL_SHORT == "public, max-age=300"
    assert CACHE_CONTROL_NO_STORE == "no-store"


def test_expose_headers_matches_the_contract_verbatim():
    assert EXPOSE_HEADERS == "ETag, Content-Length, Content-Type, X-Portolan-Raster"


def test_image_response_200_headers():
    body = b"\x89PNG-ish-fake-bytes"
    resp = image_response(
        body=body,
        content_type="image/png",
        cache_control=CACHE_CONTROL_MUTABLE,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
    )
    assert resp.status_code == 200
    headers = resp.headers
    assert headers["access-control-allow-origin"] == "*"
    assert headers["access-control-expose-headers"] == EXPOSE_HEADERS
    assert headers["timing-allow-origin"] == "*"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-portolan-raster"] == f"titiler/{TITILER_VERSION}"
    assert headers["cache-control"] == CACHE_CONTROL_MUTABLE
    assert headers["etag"] == etag_of(body)
    assert headers["content-length"] == str(len(body))
    assert headers["content-type"] == "image/png"
    server_timing = headers["server-timing"]
    for stage in ("manifest", "open", "read", "total"):
        assert f"{stage};dur=" in server_timing
    assert resp.body == body


def test_image_response_304_when_if_none_match_matches():
    body = b"same bytes"
    etag = etag_of(body)
    resp = image_response(
        body=body,
        content_type="image/png",
        cache_control=CACHE_CONTROL_MUTABLE,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
        if_none_match=etag,
    )
    assert resp.status_code == 304
    assert resp.body == b""
    assert "content-length" not in {k.lower() for k in resp.headers.keys()}
    assert resp.headers["cache-control"] == CACHE_CONTROL_MUTABLE


def test_image_response_200_when_if_none_match_does_not_match():
    body = b"same bytes"
    resp = image_response(
        body=body,
        content_type="image/png",
        cache_control=CACHE_CONTROL_MUTABLE,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
        if_none_match='"deadbeefdeadbeefdeadbeefdeadbeef"',
    )
    assert resp.status_code == 200


def test_image_response_head_has_same_headers_and_no_body():
    body = b"some bytes"
    resp = image_response(
        body=body,
        content_type="image/png",
        cache_control=CACHE_CONTROL_MUTABLE,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
        method="HEAD",
    )
    assert resp.status_code == 200
    assert resp.body == b""
    assert resp.headers["content-length"] == str(len(body))
    assert resp.headers["etag"] == etag_of(body)


def test_empty_response_204_has_no_content_length():
    resp = empty_response(
        status_code=204,
        cache_control=CACHE_CONTROL_MUTABLE,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
    )
    assert resp.status_code == 204
    assert resp.body == b""
    assert "content-length" not in {k.lower() for k in resp.headers.keys()}
    assert resp.headers["cache-control"] == CACHE_CONTROL_MUTABLE


def test_error_response_shape_and_headers():
    resp = error_response(
        status_code=404,
        reason="not found",
        cache_control=CACHE_CONTROL_SHORT,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
    )
    assert resp.status_code == 404
    assert resp.headers["content-type"] == "application/json"
    assert resp.headers["cache-control"] == CACHE_CONTROL_SHORT
    assert resp.body == b'{"error": "not found"}'


def test_error_response_502_uses_no_store():
    resp = error_response(
        status_code=502,
        reason="upstream read failed",
        cache_control=CACHE_CONTROL_NO_STORE,
        titiler_version=TITILER_VERSION,
        timings=TIMINGS,
    )
    assert resp.headers["cache-control"] == "no-store"


def test_options_response_204_with_allow_headers():
    resp = options_response(titiler_version=TITILER_VERSION, timings=TIMINGS)
    assert resp.status_code == 204
    assert resp.headers["access-control-allow-methods"] == "GET, HEAD, OPTIONS"
    assert resp.headers["access-control-allow-headers"] == "If-None-Match"
    assert resp.headers["access-control-max-age"] == "86400"
    assert resp.body == b""
