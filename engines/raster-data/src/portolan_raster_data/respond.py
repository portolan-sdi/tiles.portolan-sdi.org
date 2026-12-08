"""Response construction: every header and status/Cache-Control pairing
this service ever sends (``docs/contracts.md`` §17, verbatim).

Nothing here decides *which* case applies -- that is ``app.py``'s policy,
in the brief's fixed request order. This module only ever turns an already-
decided outcome into bytes and headers, and it is the one place that may
compute an ``ETag`` or format a ``Server-Timing`` value, so that no caller
can accidentally put request-derived text into either.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from starlette.responses import Response

#: ``docs/contracts.md`` §17: "Every response carries ... and
#: Server-Timing with manifest, open, read and total entries -- fixed
#: tokens and numbers only". Always exactly these four, in this order,
#: regardless of which stages a given response actually touched (a stage
#: that never ran reports ``0`` -- this is what lets a 404 answer with zero
#: file opens while still carrying a well-formed, fully-shaped header: the
#: cache's own open counter, not the shape of this header, is what the
#: "zero file opens" tests assert on).
SERVER_TIMING_STAGES = ("manifest", "open", "read", "total")

#: ``docs/contracts.md`` §17.
EXPOSE_HEADERS = "ETag, Content-Length, Content-Type, X-Portolan-Raster"

#: ``docs/contracts.md`` §17's table: tile rendered, 304, and every 204
#: (bounds/nodata/below-minzoom) case.
CACHE_CONTROL_MUTABLE = (
    "public, max-age=300, s-maxage=86400, stale-while-revalidate=86400, "
    "stale-if-error=604800"
)
#: §17's table: any 404.
CACHE_CONTROL_SHORT = "public, max-age=300"
#: §17's table: 502 and 503.
CACHE_CONTROL_NO_STORE = "no-store"

#: §17: "OPTIONS -> 204 with Access-Control-Allow-Methods: GET, HEAD,
#: OPTIONS, Access-Control-Allow-Headers: If-None-Match,
#: Access-Control-Max-Age: 86400."
OPTIONS_ALLOW_METHODS = "GET, HEAD, OPTIONS"
OPTIONS_ALLOW_HEADERS = "If-None-Match"
OPTIONS_MAX_AGE = "86400"


def etag_of(body: bytes) -> str:
    """Strong, quoted, first 128 bits of SHA-256 of ``body``, hex
    (``docs/contracts.md`` §17, as §4/§14)."""
    digest = hashlib.sha256(body).hexdigest()
    return f'"{digest[:32]}"'


def _if_none_match_matches(if_none_match: str, etag: str) -> bool:
    if if_none_match.strip() == "*":
        return True
    candidates = (token.strip() for token in if_none_match.split(","))
    return etag in candidates


def _server_timing(timings: Mapping[str, float]) -> str:
    parts = []
    for stage in SERVER_TIMING_STAGES:
        duration_ms = round(timings.get(stage, 0.0) * 1000, 1)
        parts.append(f"{stage};dur={duration_ms}")
    return ", ".join(parts)


def _base_headers(titiler_version: str, timings: Mapping[str, float]) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": EXPOSE_HEADERS,
        "Timing-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff",
        "X-Portolan-Raster": f"titiler/{titiler_version}",
        "Server-Timing": _server_timing(timings),
    }


def image_response(
    *,
    body: bytes,
    content_type: str,
    cache_control: str,
    titiler_version: str,
    timings: Mapping[str, float],
    method: str = "GET",
    if_none_match: str | None = None,
) -> Response:
    """A 200 with image (or ``info``/``tilejson`` JSON) bytes, or a 304 in
    place of it when ``if_none_match`` already names this body's ETag
    (``docs/contracts.md`` §17's table). ``HEAD`` gets the identical
    headers with no body, per ``test_head_returns_the_same_headers_with_
    no_body`` -- never a different ``Content-Length``."""
    etag = etag_of(body)
    headers = _base_headers(titiler_version, timings)
    headers["Cache-Control"] = cache_control
    headers["ETag"] = etag
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(len(body))

    if if_none_match is not None and _if_none_match_matches(if_none_match, etag):
        # §17: "omitted on 204/304" -- a 304 carries no body, so the
        # ``Content-Length`` set above for the 200 case must not survive
        # onto this path (review round 1, I4; confirmed empirically absent
        # before this fix was a 5-byte body still reporting
        # ``content-length: 5`` on its 304).
        del headers["Content-Length"]
        return Response(status_code=304, headers=headers)

    content = b"" if method == "HEAD" else body
    return Response(content=content, status_code=200, headers=headers)


def empty_response(
    *,
    status_code: int,
    cache_control: str,
    titiler_version: str,
    timings: Mapping[str, float],
) -> Response:
    """A body-less response: 204 (outside bounds / wholly nodata / below
    minzoom) -- ``Content-Length`` is omitted entirely, per §17's table."""
    headers = _base_headers(titiler_version, timings)
    headers["Cache-Control"] = cache_control
    return Response(status_code=status_code, headers=headers)


def error_response(
    *,
    status_code: int,
    reason: str,
    cache_control: str,
    titiler_version: str,
    timings: Mapping[str, float],
    method: str = "GET",
) -> Response:
    """A short, fixed JSON error body (404/502/503, §17's table).
    ``reason`` must always be one of this module's own fixed, generic
    strings -- never request-derived text, a dataset URL, or an upstream
    error message (§17: "never a URL, host, dataset path, preset id or
    upstream error text")."""
    body = f'{{"error": "{reason}"}}'.encode()
    headers = _base_headers(titiler_version, timings)
    headers["Cache-Control"] = cache_control
    headers["Content-Type"] = "application/json"
    headers["ETag"] = etag_of(body)
    headers["Content-Length"] = str(len(body))
    content = b"" if method == "HEAD" else body
    return Response(content=content, status_code=status_code, headers=headers)


def options_response(*, titiler_version: str, timings: Mapping[str, float]) -> Response:
    """204 with the fixed CORS preflight headers (§17)."""
    headers = _base_headers(titiler_version, timings)
    headers["Access-Control-Allow-Methods"] = OPTIONS_ALLOW_METHODS
    headers["Access-Control-Allow-Headers"] = OPTIONS_ALLOW_HEADERS
    headers["Access-Control-Max-Age"] = OPTIONS_MAX_AGE
    return Response(status_code=204, headers=headers)
