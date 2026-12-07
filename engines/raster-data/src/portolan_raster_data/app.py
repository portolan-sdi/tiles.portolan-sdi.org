"""The raster-data FastAPI app (task 6 brief; ``docs/contracts.md`` §17).

``create_app(config)`` wires ``config.py``, ``manifest.py``, ``cache.py``,
``respond.py`` and ``gdalenv.py`` around ``titiler.core.factory.TilerFactory``
(COG) and ``titiler.xarray.factory.TilerFactory`` (Zarr), both constructed
with ``layer_dependency=BidxParams`` and our own fixed render dependency per
the brief -- but **never mounted** as FastAPI routers: every stock
dependency either factory would otherwise wire onto a route exposes at
least one query parameter this app's OpenAPI schema may never carry (§17 --
the forbidden set ``test_openapi.py`` checks). So this module only reuses
each factory's pinned ``reader`` class directly, inside its own three
hand-written routes (tile, tilejson, info) -- the only operations this
app's schema has, with ``z``/``x``/``y``/``prefix``/``preset``/``ext`` the
only parameter names on them.

Request order, fixed, never any other (brief): method gate (FastAPI's own
405 for anything but GET/HEAD/OPTIONS on a matched route) -> parse the path
(``route.parse_raster_path``) -> resolve the raster ID and preset from the
manifest (``resolve.resolve``/``resolve_preset``) -> check the zoom against
the record's ``minzoom`` (204 below; ``z > 22`` is already a parse failure)
-> open through ``ReaderCache`` inside ``GDAL_ENV`` -> read with a timeout
-> respond. The factories render; this module is only ever policy -- every
pixel-producing call lives in ``_render_tile``.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

import rasterio
from fastapi import FastAPI, Request
from rio_tiler.colormap import cmap as DEFAULT_COLORMAPS
from rio_tiler.errors import TileOutsideBounds
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from titiler.core.dependencies import BidxParams, ImageRenderingParams
from titiler.core.factory import TilerFactory
from titiler.core.resources.enums import ImageType
from titiler.core.utils import render_image
from titiler.xarray.factory import TilerFactory as XarrayTilerFactory

from .cache import ReaderCache
from .config import Config
from .gdalenv import GDAL_ENV
from .manifest import ManifestStore, fetch_url
from .resolve import resolve, resolve_preset
from .respond import (
    CACHE_CONTROL_MUTABLE,
    CACHE_CONTROL_NO_STORE,
    CACHE_CONTROL_SHORT,
    empty_response,
    error_response,
    image_response,
    options_response,
)
from .route import parse_raster_path

ERROR_NOT_FOUND = "not found"
ERROR_MANIFEST_NOT_LOADED = "manifest not loaded"
ERROR_UPSTREAM_READ_FAILED = "upstream read failed"
ERROR_IMAGE_TOO_LARGE = "image too large"

_CONTENT_TYPES = {"png": "image/png", "webp": "image/webp"}

# Placeholders, not measurements: task 1's own byte numbers (R5) are
# whole-process RSS with several readers open at once, not a per-reader
# estimate. Zarr's rated higher since R5 measured it holding far more
# (coordinate arrays, decoded in memory) than a COG reader's header + block
# cache ever does.
_ESTIMATED_COG_READER_BYTES = 16 * 1024 * 1024
_ESTIMATED_ZARR_READER_BYTES = 128 * 1024 * 1024

_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="raster-data-read")
# A timed-out read's worker thread keeps running after `asyncio.wait_for`
# gives up on it (there is no way to interrupt a blocking GDAL/rasterio
# call from the outside); joining the pool at interpreter exit, rather
# than abandoning those threads mid-flight, is what keeps a slow read from
# ever surfacing as a confusing shutdown-time traceback.
atexit.register(_EXECUTOR.shutdown)


class _WhollyNodata(Exception):
    """A tile read cleanly but is entirely masked (§17: a 204, same as
    outside-bounds -- never a 502)."""


def _part_args(preset: Mapping[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if "i" in preset:
        kwargs["indexes"] = list(preset["i"])
    if "d" in preset:
        kwargs["nodata"] = preset["d"]
    if "s" in preset:
        kwargs["resampling_method"] = preset["s"]
    return kwargs


def _render_args(preset: Mapping[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if "r" in preset:
        kwargs["rescale"] = [tuple(pair) for pair in preset["r"]]
    if "m" in preset:
        kwargs["colormap"] = {int(k): tuple(v) for k, v in preset["m"].items()}
    elif "n" in preset:
        kwargs["colormap"] = DEFAULT_COLORMAPS.get(preset["n"])
    return kwargs


def _render_tile(kind, reader_cls, cache, record, preset, z, x, y, ext, timings):
    """The one function in this app that opens a dataset and reads pixels
    (``app.py``'s whole non-policy carve-out). Build the preset into
    rio-tiler's call arguments here, in our own code -- never anything
    request-derived into ``expression``, ``sel``, or a URL."""
    sel = tuple(preset.get("e") or ()) if kind == "zarr" else None
    key = (record["u"], None, sel)
    if kind == "zarr":

        def opener():
            reader = reader_cls(
                record["u"], variable=record.get("v"), sel=list(sel) if sel else None
            )
            return reader, _ESTIMATED_ZARR_READER_BYTES
    else:

        def opener():
            return reader_cls(record["u"]), _ESTIMATED_COG_READER_BYTES

    t0 = time.perf_counter()
    reader = cache.get_or_open(key, opener)
    timings["open"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    with rasterio.Env(**GDAL_ENV):
        image = reader.tile(x, y, z, tilesize=256, **_part_args(preset))
    if bool(image.array.mask.all()):
        raise _WhollyNodata
    body, _ = render_image(image, output_format=ImageType(ext), **_render_args(preset))
    timings["read"] = time.perf_counter() - t0
    return body


async def _refresh_loop(manifest_store: ManifestStore, period_s: float) -> None:
    loop = asyncio.get_event_loop()
    while True:
        await asyncio.sleep(period_s)
        await loop.run_in_executor(_EXECUTOR, manifest_store.refresh)


def _timings(**overrides: float) -> dict[str, float]:
    return {"manifest": 0.0, "open": 0.0, "read": 0.0, "total": 0.0, **overrides}


def _json_body(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


def create_app(config: Config) -> FastAPI:  # noqa: C901
    manifest_store = ManifestStore(fetch=lambda: fetch_url(config.raster_manifest_url))
    cache = ReaderCache(maxsize=config.dataset_cache_size)
    cog_factory = TilerFactory(layer_dependency=BidxParams, render_dependency=ImageRenderingParams)
    xarray_factory = XarrayTilerFactory(
        layer_dependency=BidxParams, render_dependency=ImageRenderingParams
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        await asyncio.get_event_loop().run_in_executor(_EXECUTOR, manifest_store.refresh)
        task = asyncio.create_task(_refresh_loop(manifest_store, config.manifest_refresh_s))
        try:
            yield
        finally:
            task.cancel()
            cache.close_all()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url="/api", lifespan=_lifespan)
    app.state.manifest_store = manifest_store
    app.state.cache = cache

    def _err(request: Request, status_code: int, reason: str, cache_control: str) -> Response:
        return error_response(
            status_code=status_code,
            reason=reason,
            cache_control=cache_control,
            titiler_version=config.titiler_version,
            timings=_timings(),
            method=request.method,
        )

    def _empty_204(start: float) -> Response:
        return empty_response(
            status_code=204,
            cache_control=CACHE_CONTROL_MUTABLE,
            titiler_version=config.titiler_version,
            timings=_timings(total=time.perf_counter() - start),
        )

    def _doc_response(request: Request, body: bytes) -> Response:
        return image_response(
            body=body,
            content_type="application/json",
            cache_control=CACHE_CONTROL_MUTABLE,
            titiler_version=config.titiler_version,
            timings=_timings(),
            method=request.method,
            if_none_match=request.headers.get("if-none-match"),
        )

    def _resolve_record(request: Request, prefix_segments):
        """§17's manifest-loaded gate, then the two-lookup resolve.
        Returns ``(resolved, None)`` or ``(None, early_response)``."""
        if not manifest_store.loaded:
            return None, _err(request, 503, ERROR_MANIFEST_NOT_LOADED, CACHE_CONTROL_NO_STORE)
        resolved = resolve(manifest_store.get(), prefix_segments)
        if resolved is None:
            return None, _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)
        return resolved, None

    @app.api_route("/raster/{prefix:path}/{preset}/{z}/{x}/{y}.{ext}", methods=["GET", "HEAD"])
    async def tile(request: Request, prefix: str, preset: str, z: str, x: str, y: str, ext: str):
        start = time.perf_counter()
        parsed = parse_raster_path(request.url.path)
        if parsed is None or parsed.kind != "tile":
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)

        resolved, early = _resolve_record(request, parsed.prefix_segments)
        if early is not None:
            return early
        record, _asset = resolved

        compact_preset = resolve_preset(record, parsed.preset)
        if compact_preset is None:
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)

        if parsed.z < (record.get("z") or [0, 22])[0]:
            return _empty_204(start)

        kind = record.get("k")
        reader_cls = xarray_factory.reader if kind == "zarr" else cog_factory.reader
        timings: dict[str, float] = {}
        try:
            body = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(
                    _EXECUTOR,
                    _render_tile,
                    kind,
                    reader_cls,
                    cache,
                    record,
                    compact_preset,
                    parsed.z,
                    parsed.x,
                    parsed.y,
                    parsed.ext,
                    timings,
                ),
                timeout=config.tile_timeout_s,
            )
        except (TileOutsideBounds, _WhollyNodata):
            return _empty_204(start)
        except Exception:
            return _err(request, 502, ERROR_UPSTREAM_READ_FAILED, CACHE_CONTROL_NO_STORE)

        if len(body) > config.max_image_bytes:
            return _err(request, 502, ERROR_IMAGE_TOO_LARGE, CACHE_CONTROL_NO_STORE)

        timings["total"] = time.perf_counter() - start
        return image_response(
            body=body,
            content_type=_CONTENT_TYPES[parsed.ext],
            cache_control=CACHE_CONTROL_MUTABLE,
            titiler_version=config.titiler_version,
            timings=timings,
            method=request.method,
            if_none_match=request.headers.get("if-none-match"),
        )

    @app.api_route("/raster/{prefix:path}/{preset}/tilejson.json", methods=["GET", "HEAD"])
    async def tilejson(request: Request, prefix: str, preset: str):
        parsed = parse_raster_path(request.url.path)
        if parsed is None or parsed.kind != "tilejson":
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)

        resolved, early = _resolve_record(request, parsed.prefix_segments)
        if early is not None:
            return early
        record, _asset = resolved

        if resolve_preset(record, parsed.preset) is None:
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)

        raster_id = "/".join(parsed.prefix_segments)
        zmin, zmax = record.get("z") or [0, 22]
        body = _json_body(
            {
                "tilejson": "3.0.0",
                "tiles": [
                    f"{config.public_base}/raster/{raster_id}/{parsed.preset}"
                    "/{z}/{x}/{y}.png"
                ],
                "minzoom": zmin,
                "maxzoom": zmax,
                "bounds": record.get("b"),
            }
        )
        return _doc_response(request, body)

    @app.api_route("/raster/{prefix:path}/info", methods=["GET", "HEAD"])
    async def info(request: Request, prefix: str):
        parsed = parse_raster_path(request.url.path)
        if parsed is None or parsed.kind != "info":
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)

        resolved, early = _resolve_record(request, parsed.prefix_segments)
        if early is not None:
            return early
        record, _asset = resolved

        raster_id = "/".join(parsed.prefix_segments)
        presets = sorted((record.get("p") or {}).keys())
        zmin, zmax = record.get("z") or [0, 22]
        links = [
            {
                "rel": "self",
                "href": f"{config.public_base}/raster/{raster_id}/info",
                "type": "application/json",
            },
            *(
                {
                    "rel": "tiles",
                    "preset": preset_id,
                    "type": "image/png",
                    "href": f"{config.public_base}/raster/{raster_id}/{preset_id}"
                    "/{z}/{x}/{y}.png",
                }
                for preset_id in presets
            ),
        ]
        body = _json_body(
            {
                "id": raster_id,
                "kind": record.get("k"),
                "bounds": record.get("b"),
                "minzoom": zmin,
                "maxzoom": zmax,
                "presets": presets,
                "links": links,
            }
        )
        return _doc_response(request, body)

    def _options() -> Response:
        return options_response(titiler_version=config.titiler_version, timings=_timings())

    @app.options("/raster/{prefix:path}/{preset}/{z}/{x}/{y}.{ext}")
    async def tile_options(prefix: str, preset: str, z: str, x: str, y: str, ext: str) -> Response:
        return _options()

    @app.options("/raster/{prefix:path}/{preset}/tilejson.json")
    async def tilejson_options(prefix: str, preset: str) -> Response:
        return _options()

    @app.options("/raster/{prefix:path}/info")
    async def info_options(prefix: str) -> Response:
        return _options()

    @app.exception_handler(StarletteHTTPException)
    async def _not_found(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 404:
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)
        return Response(status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, _exc: Exception) -> Response:
        return _err(request, 502, ERROR_UPSTREAM_READ_FAILED, CACHE_CONTROL_NO_STORE)

    return app
