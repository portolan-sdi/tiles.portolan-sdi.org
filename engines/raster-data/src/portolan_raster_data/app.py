"""The raster-data FastAPI app (task 6 brief; ``docs/contracts.md`` §17).

``create_app(config)`` wires ``config.py``, ``manifest.py``, ``cache.py``,
``respond.py`` and ``gdalenv.py`` around ``rio_tiler.io.Reader`` (COG) and
``titiler.xarray.io.Reader`` (Zarr) directly -- never titiler's own
``TilerFactory``/``titiler.xarray.factory.TilerFactory``, and never mounted
as FastAPI routers (review round 1, M2): every stock dependency either
factory would otherwise wire onto a route exposes at least one query
parameter this app's OpenAPI schema may never carry (§17 -- the forbidden
set ``test_openapi.py`` checks), and the factories' only other use --
donating ``.reader`` -- is just as well served by importing the reader
class directly, with no construction-time dependency wiring that could
ever look load-bearing but isn't. So this module hand-writes its own three
routes (tile, tilejson, info) -- the only operations this app's schema
has, with ``z``/``x``/``y``/``prefix``/``preset``/``ext`` the only
parameter names on them.

Request order, fixed, never any other (brief): method gate (FastAPI's own
405 for anything but GET/HEAD/OPTIONS on a matched route) -> parse the path
(``route.parse_raster_path``) -> resolve the raster ID and preset from the
manifest (``resolve.resolve``/``resolve_preset``) -> check the zoom against
the record's ``minzoom``/``maxzoom`` (204 below the floor and, for a
``cog-mosaic`` record, above its GSD-derived ceiling; ``z > 22`` is
already a parse failure) -> for a mosaic below its own item-index floor
that carries an overview COG, swap in that dataset and its preset
(``_overview_target``, #36 G3) -> open through ``ReaderCache`` inside
``GDAL_ENV`` -> read (holding that entry's own lock) with a timeout ->
respond. This module is only ever policy -- every pixel-producing call
lives in ``_render_tile``.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

import attr
import numpy
import rasterio
import rioxarray  # noqa: F401 -- registers the `.rio` accessor on xarray.Dataset
from fastapi import FastAPI, Request
from rio_tiler.colormap import cmap as DEFAULT_COLORMAPS
from rio_tiler.errors import EmptyMosaicError, TileOutsideBounds
from rio_tiler.io import Reader as CogReader
from rio_tiler.models import ImageData
from rio_tiler.mosaic import mosaic_reader
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from titiler.core.resources.enums import ImageType
from titiler.core.utils import render_image
from titiler.xarray.io import Reader as XarrayReader
from titiler.xarray.io import open_zarr as _open_zarr_cached

from .cache import ReaderCache
from .config import Config
from .gdalenv import GDAL_ENV
from .manifest import ManifestStore, fetch_s3, fetch_url
from .mosaic import MosaicCache, resolve_hrefs
from .resolve import resolve, resolve_preset, resolve_step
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
from .zarrlevels import Level, group_and_sel, level_for_zoom

logger = logging.getLogger(__name__)

ERROR_NOT_FOUND = "not found"
ERROR_MANIFEST_NOT_LOADED = "manifest not loaded"
ERROR_UPSTREAM_READ_FAILED = "upstream read failed"
ERROR_IMAGE_TOO_LARGE = "image too large"

_CONTENT_TYPES = {"png": "image/png", "webp": "image/webp"}

#: ``titiler.xarray==2.5.0`` wraps its default Zarr opener at module level
#: in a bare ``@functools.cache`` -- unbounded, process-lifetime, keyed on
#: ``(src_path, group, decode_times, ...)``, entirely independent of
#: ``ReaderCache``'s own ``maxsize``/``max_bytes`` eviction (review round
#: 1, C2; reproduced: evicting a ``titiler.xarray.io.Reader`` through
#: ``ReaderCache`` and reopening the same store returns the exact same
#: ``xarray.Dataset`` object straight out of ``open_zarr``'s own cache, no
#: matter what ``ReaderCache`` thinks it evicted). ``functools.cache`` (an
#: ``lru_cache(maxsize=None)``) always exposes the wrapped, uncached
#: function as ``__wrapped__``; passing *that* as this reader's own
#: ``opener=`` makes ``ReaderCache`` the only cache in the picture, exactly
#: as §17 requires ("never rio-tiler's or titiler's own unbounded cache").
_UNCACHED_OPEN_ZARR = _open_zarr_cached.__wrapped__

# Placeholders, not measurements: task 1's own byte numbers (R5) are
# whole-process RSS with several readers open at once, not a per-reader
# estimate. Zarr's rated higher since R5 measured it holding far more
# (coordinate arrays, decoded in memory) than a COG reader's header + block
# cache ever does.
_ESTIMATED_COG_READER_BYTES = 16 * 1024 * 1024
_ESTIMATED_ZARR_READER_BYTES = 128 * 1024 * 1024

# Task 1 R4(b)/R5 (task 8 brief, step 3): confirmed with real byte counts
# that sharded Zarr reads do NOT give partial-shard reads through this
# stack -- a read pays for (close to) the whole outer shard every time,
# regardless of how little of it one 256x256 tile needs. Measured worst
# cases: the FTW features store pulls 57-59 MB per tile (one 64 MiB/band
# inner shard, nearly whole); the Italy store's own LEVEL 0 (finest, only
# reached at z18) has shards up to roughly 1 GiB, per the brief's own
# figure -- `_ESTIMATED_ZARR_READER_BYTES` above is a placeholder sized for
# `ReaderCache`'s *byte-estimate* eviction, not a claim that a single read
# never exceeds it. The real memory floor this process needs is therefore
# "one single-reader worst case shard pull", not this cache's own
# count/byte budget: Task 11's `rasterDataMemoryMb` default must cover a
# ~1 GiB transient read against the Italy store's level 0 (the worst of
# the three), comfortably above `cache.py`'s own `DEFAULT_MAX_BYTES`
# placeholder (512 MiB) and the 1,536 MB tier task 6 assumed -- revisit
# that tier once Task 11 sizes it against this number specifically, not
# against `DEFAULT_MAX_BYTES`.

_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="raster-data-read")
# A timed-out read's worker thread keeps running after `asyncio.wait_for`
# gives up on it (there is no way to interrupt a blocking GDAL/rasterio
# call from the outside); joining the pool at interpreter exit, rather
# than abandoning those threads mid-flight, is what keeps a slow read from
# ever surfacing as a confusing shutdown-time traceback.
atexit.register(_EXECUTOR.shutdown)
# Residual risk, accepted rather than engineered around (review round 1,
# I5): a fixed 8-worker pool with no way to recycle a permanently stuck
# worker means a run of slow/hanging reads can occupy every worker at
# once, and every request behind them then queues for the full
# `TILE_TIMEOUT_S` regardless of its own dataset's health -- a real
# worker-pool-exhaustion surface. Not solved here because this is a
# single Lambda invocation per container (one request's blast radius is
# bounded by the container it runs in, not shared with any other
# container's requests) behind a WAF that already bounds request-rate
# abuse upstream of this process; `ReaderCache.poison` (below) at least
# keeps a timed-out dataset from being handed to the *next* request on
# this container too.


class _WhollyNodata(Exception):
    """A tile read cleanly but is entirely masked (§17: a 204, same as
    outside-bounds -- never a 502)."""


class _MosaicUnavailable(Exception):
    """Task-17 brief: a ``cog-mosaic`` record's own ``mosaic.json`` has
    never fetched successfully at all (``MosaicCache.get_or_fetch``
    returned ``None`` -- there is no stale copy to fall back on either).
    Reported as a 502 ("dataset read error", §17's table) like any other
    upstream read failure -- never a 404, which would wrongly imply the
    raster ID/preset themselves were the problem."""


class _UnrenderableVariable(Exception):
    """titiler.xarray's own ``assert len(da.dims) in [2, 3]``
    (``get_variable``, confirmed empirically, task 8) was raised while
    constructing the reader for this Zarr variable -- a fault in the
    (record, preset) combination itself (most commonly a time/band-
    indexed variable paired with a preset that pins no ``"e"``), reported
    as a 404 like any other unrenderable combination, never the 502 a
    transient read/render failure gets.

    Review round 1, Important 2: raised ONLY where ``_open_zarr_reader``
    is actually called (inside the Zarr branch's own ``opener()``, below)
    by converting a caught ``AssertionError`` right there -- never a
    blanket ``except AssertionError`` around the rest of
    ``_render_tile``'s own logic (``group_and_sel``/``_level_for``/
    ``reader.tile()``), where a bug in this project's own code must still
    surface as the 502 a real fault deserves, not a silently wrong 404."""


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
    if "f" in preset:
        # task-10 brief: rio-tiler's own `render_image` applies `rescale`
        # (above) before `color_formula` internally (verified against the
        # installed titiler.core -- see its own `render_image` source),
        # so passing it through here rather than calling
        # `image.apply_color_formula` by hand keeps that order correct
        # without this app re-implementing it. A formula rio-tiler
        # rejects at render time raises there, not here, and surfaces
        # through `_render_tile`'s caller's existing blanket `except
        # Exception` -> 502 (never a crash, never a guess at the
        # formula's own grammar).
        kwargs["color_formula"] = preset["f"]
    return kwargs


#: PNG/WEBP band counts rio-tiler's own render step can write once its
#: own mask band is appended (review round 1, Critical -- see
#: ``_drop_zarr_rgba_alpha_band``'s own docstring).
_PNG_WEBP_EXTS = frozenset({"png", "webp"})


def _drop_zarr_rgba_alpha_band(image: Any) -> Any:
    """A 4-band (RGBA) Zarr read, folded down to 3 bands plus a combined
    mask, for a PNG/WEBP response (review round 1, Critical; task 1 R4).

    Both ``titiler.core.utils.render_image`` and ``ImageData.render``
    (read directly, not assumed) call rio-tiler's own ``render(data,
    mask, ...)`` unconditionally when ``add_mask=True`` -- their default,
    and this app never overrides it -- which always appends ``mask`` as
    one more band on top of whatever ``data`` already carries. Italy's
    own ``rgba`` variable is already 4 bands, so that becomes a 5-band
    write, and GDAL's PNG/WEBP drivers refuse 5 bands outright.

    Sync's own Zarr ``rgb`` preset rung emits no ``bidx`` at all (Task 4's
    C2 ruling), so this cannot be worked around at the preset layer --
    §17's own text names this app's render step as the place to close it
    ("closing both is Task 8/10's job, not a change to this table").

    The fix folds the data's own 4th (alpha) band into the mask instead
    of writing it as a band of its own: a pixel ends up masked
    (transparent) when EITHER this read's own existing mask already says
    so (outside this tile's data, this read's own nodata) OR the source's
    own alpha band says so (``alpha == 0``) -- so the rendered image is an
    ordinary 3-band-plus-mask PNG/WEBP, never 5 bands, and a fully
    transparent source pixel stays transparent rather than silently
    becoming opaque. A partial (non-zero, non-max) source alpha value
    collapses to "not transparent," same as rio-tiler's own mask is
    always boolean -- there is no continuous-alpha channel anywhere else
    in this app's render path either.

    Only ever called for a variable actually shaped this way (confirmed 4
    bands); never a general-purpose RGBA handler."""
    array = image.array
    rgb = array.data[:3]
    alpha = array.data[3]
    source_transparent = alpha == 0
    combined_mask = numpy.logical_or(array.mask[:3], source_transparent[numpy.newaxis, :, :])
    return attr.evolve(image, array=numpy.ma.MaskedArray(rgb, mask=combined_mask))


def _levels_for(record: Mapping[str, Any]) -> list[Level]:
    """The record's own ``"l"`` field (``docs/contracts.md`` §18), as
    :class:`zarrlevels.Level` objects -- read straight from the manifest
    sync already wrote, never re-derived from a live ``zarr.json`` fetch
    (that is what ``zarrlevels.levels_from_metadata`` is for, and this app
    never calls it at request time). ``[]`` for a COG record, or a Zarr
    record whose manifest entry carries no (or an empty) ``"l"``."""
    if record.get("k") != "zarr":
        return []
    return [
        Level(path=entry["path"], factor=entry.get("factor", 1), zoom=entry["zoom"])
        for entry in record.get("l") or []
    ]


def _level_for(record: Mapping[str, Any], z: int) -> Level | None:
    """``zarrlevels.level_for_zoom`` over this record's own levels --
    ``None`` for a COG record (which has none) or whenever no level is
    sufficiently coarse-or-finer for ``z`` (§18's hard minzoom floor)."""
    return level_for_zoom(_levels_for(record), z)


def _cache_key_for(
    record: Mapping[str, Any], preset: Mapping[str, Any], z: int
) -> tuple[Any, ...]:
    """``(read_url, group, sel)`` (``cache.py``'s own key shape, §17) --
    shared by ``_render_tile`` and by the timeout handler in ``tile()``,
    which needs the exact same key to poison on a ``TILE_TIMEOUT_S``
    expiry (review round 1, I5) without duplicating this logic. ``z``
    matters now (task 8): the Zarr ``group`` half of this key is a
    function of which level ``z`` resolves to, via ``zarrlevels.
    group_and_sel`` -- never anything else request-derived (``x``/``y``
    never enter it)."""
    if record.get("k") != "zarr":
        return record["u"], None, None
    group, sel_kwargs = group_and_sel(record, preset, _level_for(record, z))
    return record["u"], group, tuple(sel_kwargs.get("sel") or ())


def _poison_timed_out_entries(
    cache: ReaderCache,
    mosaic_cache: MosaicCache,
    record: Mapping[str, Any],
    preset: Mapping[str, Any],
    z: int,
    x: int,
    y: int,
) -> None:
    """Evict whichever cache entry (or entries) a timed-out tile read was
    actually using, on a ``TILE_TIMEOUT_S`` expiry (review round 1, I5),
    so the *next* request opens a fresh reader rather than reusing one
    that may be stuck or left in a bad state -- never closing it here
    (see ``ReaderCache.poison``'s own docstring for why).

    A ``cog-mosaic`` record is never itself a ``ReaderCache`` key (task
    17 review round 1, Important 2): only each CONSTITUENT item href is,
    under its own ``(href, None, None)`` key, inside
    ``_render_mosaic_tile``'s own ``_read_band`` (``_read_one`` is the
    per-ITEM wrapper above it, which calls ``_read_band`` once per band of
    a group -- this docstring named the wrapper before task 8 split the
    two, and `docs/runbook/operations.md` names ``_read_band``). Poisoning
    ``_cache_key_for(record, ...)`` (``record["u"]``, the mosaic.json
    URL) for a mosaic record would be a true no-op -- that key is never
    inserted into ``cache`` at all -- leaving the real stuck constituent
    entry, and the lock a worker thread may still be holding inside it,
    to survive indefinitely: every later request whose quadkey includes
    that same href would deterministically reuse, and block on, the very
    same lock, for the same ``TILE_TIMEOUT_S`` budget, with no recovery
    short of container recycle. So for a mosaic record, this re-derives
    the SAME ``resolve_hrefs`` lookup ``_render_mosaic_tile`` itself
    used (whose fetches are cheap, already-warm cache hits in every
    realistic case -- the very request that just timed out already
    populated them, well inside their own TTL) and poisons every
    constituent href's own key -- exactly the ones that could be the
    stuck one, since which one actually blocked is not observable from
    here."""
    if record.get("k") != "cog-mosaic":
        cache.poison(_cache_key_for(record, preset, z))
        return
    # #42: the same ``resolve_hrefs`` call ``_render_mosaic_tile`` made
    # (root document plus the one shard this tile's quadkey prefix falls
    # in, both already warm in ``mosaic_cache`` from the very request
    # that just timed out).
    #
    # Task 8: one entry of that list is one ITEM -- the ordered tuple of
    # every band's href for a band group, a 1-tuple for a single-asset
    # mosaic -- and EVERY href in EVERY group is poisoned. Each band is
    # its own ``ReaderCache`` entry under its own ``(href, None, None)``
    # key, and which one actually blocked is no more observable here
    # than which ITEM was, which is the same reason this function has
    # always poisoned every constituent rather than guessing one.
    for group in resolve_hrefs(mosaic_cache, record["u"], x, y, z) or ():
        for href in group:
            cache.poison((href, None, None))


def _zarr_opener(record_crs: str | None):
    """``titiler.xarray``'s ``open_zarr``, wrapped to force-write the
    record's own declared CRS onto whatever group is opened (task 1 R4,
    task 8 brief item 6): titiler.xarray's own CRS fallback
    (``da.rio.crs or "epsg:4326"``) only catches a CRS that is entirely
    absent, not one a non-root pyramid group's auto-detection gets
    *wrong* -- confirmed on a real store (the Italy store's own groups
    past the finest) and reproduced offline (``tests/fixtures/make_
    fixtures.write_zarr_crs_bug_store``). Writing the record's own ``"c"``
    (contracts.md §18, sync's own authoritative parse of the store's
    ``proj:code``) onto the dataset before titiler.xarray ever runs its
    own detection/fallback is strictly a correction, never a request-
    derived value -- every group of one record shares one CRS, the one
    that record's probe already found."""

    def opener(src_path: str, **kwargs: Any) -> Any:
        ds = _UNCACHED_OPEN_ZARR(src_path, **kwargs)
        if record_crs:
            ds = ds.rio.write_crs(record_crs)
        return ds

    return opener


def _open_zarr_reader(
    read_url: str,
    variable: str | None,
    group: str | None,
    sel_kwargs: Mapping[str, Any],
    record_crs: str | None,
) -> Any:
    return XarrayReader(
        read_url,
        variable=variable,
        group=group,
        opener=_zarr_opener(record_crs),
        **sel_kwargs,
    )


def _overview_for_zoom(record: Mapping[str, Any], z: int) -> Mapping[str, Any] | None:
    """The record's own ``"o"`` when it carries an overview fallback that
    covers zoom ``z``, else ``None`` -- the precondition shared by the
    substitution itself and by R10(b)'s 204 for a step that has no
    overview of its own (issue #108). One definition, so the two can
    never disagree about when an overview is in play."""
    overview = record.get("o")
    if record.get("k") != "cog-mosaic" or not isinstance(overview, Mapping):
        return None
    switch_zoom = overview.get("z")
    if not isinstance(switch_zoom, int) or z >= switch_zoom:
        return None
    return overview


def _overview_target(
    record: Mapping[str, Any],
    preset: Mapping[str, Any],
    z: int,
    step: str | None = None,
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """The ``(record, preset)`` pair to render tile zoom ``z`` with when
    it falls below a ``cog-mosaic`` record's own item-index floor (#36
    G3; §17's "Overview fallback") -- or ``None`` when §17's hard-floor
    204 stands instead, which is every record that carries no ``"o"``.

    The substitute record is an ordinary single-COG one (``"k": "cog"``,
    ``"u"`` the overview's own URL), so it goes down exactly the
    ``_render_single_reader_tile`` path a ``kind: "cog"`` record does --
    including its own ``ReaderCache`` entry, keyed by the overview's URL
    rather than by the mosaic document's, and including
    ``_poison_timed_out_entries``' plain (non-mosaic) branch, which that
    key is correct for.

    ``step`` names the resolved step when it is NOT the record's default
    (issue #108). The substitute is then that step's own overview, from
    ``o.s``'s per-step map, and ``None`` -- R10(b)'s 204 -- when the
    build published none for it. A ``None`` ``step`` is every step-less
    request and the default step alike, both of which the record's own
    ``o.u`` already answers.

    The preset is the request's own unless the record carries ``o.p`` --
    sync's verdict that this overview's bands cannot carry the mosaic's
    preset parameters (§18's "overview preset rule"), in which case that
    neutral preset is used for every preset id the record advertises.
    Nothing here is request-derived: both the URL and the preset come
    from the manifest."""
    overview = _overview_for_zoom(record, z)
    if overview is None:
        return None
    url = overview.get("u")
    if step is not None:
        # Issue #108: a non-default step is served its OWN quarter's
        # overview or nothing -- never the default's, which is the
        # stale-pixels-under-a-200 failure R10(b) exists to prevent. The
        # caller turns this ``None`` into that 204.
        per_step = overview.get("s")
        url = per_step.get(step) if isinstance(per_step, Mapping) else None
    if not isinstance(url, str) or not url:
        return None
    overview_preset = overview.get("p")
    # Exactly the two fields the COG render path reads (``"k"`` to pick
    # the branch, ``"u"`` to open and to key the cache) -- deliberately
    # not the mosaic's own ``"z"``/``"b"``, which describe the mosaic,
    # not this dataset, and which nothing below ever reads for a COG.
    return (
        {"k": "cog", "u": url},
        overview_preset if isinstance(overview_preset, Mapping) else preset,
    )


def _step_target(
    record: Mapping[str, Any],
    candidate_preset: str | None,
    candidate_step: str,
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """The ``(record, preset)`` pair to render a step-bearing tile path
    with -- the step's own record (``resolve_step``, §18's ``"t"``) and
    the preset named by the last PREFIX segment -- or ``None`` when the
    path has no step reading at all, which is every record with no
    ``"t"``, every unknown step label, and every candidate preset the
    record does not advertise. §17's table has no 400 for any of them:
    the caller answers all three with the same fixed-body 404.

    ``candidate_preset`` is ``resolve``'s own asset/variable return -- the
    prefix segment it dropped on lookup 2. ``None`` means the full prefix
    was itself the raster ID, so no prefix segment is left over to be a
    preset and no step reading of this path exists.

    Swaps exactly like ``_overview_target``: the whole decision is made
    before the render path sees anything, so the renderer never learns
    that steps exist."""
    if candidate_preset is None:
        return None
    preset = resolve_preset(record, candidate_preset)
    if preset is None:
        return None
    step_record = resolve_step(record, candidate_step)
    if step_record is None:
        return None
    return step_record, preset


def _render_single_reader_tile(cache, record, preset, z, x, y, timings):
    """The COG/Zarr branch: one dataset, one cached reader, one read --
    everything ``_render_tile`` did before task 17 added the mosaic
    branch below, unchanged."""
    kind = record.get("k")
    key = _cache_key_for(record, preset, z)

    if kind == "zarr":
        group, sel_kwargs = group_and_sel(record, preset, _level_for(record, z))

        def opener():
            try:
                reader = _open_zarr_reader(
                    record["u"], record.get("v"), group, sel_kwargs, record.get("c")
                )
            except AssertionError as exc:
                # Narrowly scoped (review round 1, Important 2): only
                # this specific call is known to raise titiler.xarray's
                # own dimensionality assertion; converted here, not by a
                # wider catch around the rest of this function.
                raise _UnrenderableVariable(str(exc)) from exc
            return reader, _ESTIMATED_ZARR_READER_BYTES
    else:

        def opener():
            return CogReader(record["u"]), _ESTIMATED_COG_READER_BYTES

    # Brief's fixed order, and titiler's own stock `tile()`
    # (`titiler/core/factory.py`): the OPEN and the READ both happen
    # inside `rasterio.Env(**GDAL_ENV)`. Wrapping only the read (as this
    # module did before review round 1, I2) meant every cache-miss open
    # issued its directory-listing round trip without
    # `GDAL_DISABLE_READDIR_ON_OPEN`/`CPL_VSIL_CURL_ALLOWED_EXTENSIONS` in
    # effect yet -- an avoidable extra request against the origin on
    # every cold open.
    with rasterio.Env(**GDAL_ENV):
        t0 = time.perf_counter()
        reader, lock = cache.get_or_open(key, opener)
        timings["open"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        # This cache's whole premise is sharing one reader across
        # concurrent requests for the same dataset; rasterio readers
        # default `thread_safe=False`, so every use of `reader` -- not
        # only opening/closing it -- must hold this entry's own lock
        # (review round 1, C1).
        with lock:
            image = reader.tile(x, y, z, tilesize=256, **_part_args(preset))
            dst_colormap = getattr(reader, "colormap", None)
        timings["read"] = time.perf_counter() - t0
    return image, dst_colormap


#: task-17 brief: every per-asset read failure inside one mosaic's own
#: merge degrades to the remaining assets (never aborts the tile) -- a
#: bare ``Exception`` covers everything a broken item href can raise,
#: including rio-tiler's own expected ``TileOutsideBounds`` ("this asset
#: doesn't cover this tile") -- dropped from this tuple explicitly (final
#: review, C4) since ``Exception`` already subsumes it; naming it
#: separately read as if it narrowed something, when it did not. This is
#: scoped to ONE mosaic_reader call, never a blanket catch around the
#: rest of ``_render_tile`` -- a bug in this project's own code elsewhere
#: still surfaces as the 502 it should.
_MOSAIC_ALLOWED_EXCEPTIONS = (Exception,)


class _ShortBandGroup(Exception):
    """A band group's constituent did not answer with exactly one band, so
    the group cannot be stacked into the image its document declared
    (task-9 brief). Raised from inside one ``mosaic_reader`` call only, and
    therefore caught by ``_MOSAIC_ALLOWED_EXCEPTIONS`` like any other
    per-item read failure: the ITEM is dropped and the tile degrades to
    the items after it (§17's per-asset failure rule, at group
    granularity).

    A two-band stack rendered as RGB would silently recolour the world,
    and a four-band one is not the group the document declared either --
    so neither is served, whatever the cause (a constituent that is not
    single-band, or a preset whose ``"i"`` selects several bands out of
    one)."""


def _stack_band_group(images: list[Any], group: tuple[str, ...]) -> Any:
    """One item's per-band reads, stacked into one N-band ``ImageData``
    whose mask is the UNION of the bands' invalidity (task-9 brief;
    contracts.md §17).

    A pixel is valid only where EVERY band is valid: two-thirds of a
    colour is not a colour, and leaving the per-band masks independent
    would let ``FirstMethod`` treat such a pixel as covered and paint it
    from whichever bands happened to read. Unioning instead makes the
    stacked item honestly "not covering" there, so first-wins hands the
    pixel to the next item exactly as it does for a single-band one.

    ``ImageData.create_from_list`` is rio-tiler's own concatenation (it
    carries the georeferencing, band names and scales forward); only the
    mask rule above is ours."""
    # Only the per-read band count can be wrong here: the caller builds
    # ``images`` by comprehension over ``group``, so a failed band raises
    # out instead of arriving as a short list (review round 2, minor 5 --
    # a ``len(images) != len(group)`` arm here was dead code that read
    # like a second, independent guard).
    if any(image.count != 1 for image in images):
        # Logged where it is RAISED, because it is caught inside
        # `mosaic_reader`'s own per-candidate loop (`_MOSAIC_ALLOWED_EXCEPTIONS`)
        # and never reaches a handler of ours -- so without this line an
        # operator cannot tell a genuinely sparse quadkey from a publisher's
        # broken band COG silently degrading every tile that touches it
        # (review of #111).
        logger.warning(
            "band group not stackable, item dropped from this tile: "
            "%d single-band reads declared, %s bands read (%s)",
            len(group),
            [image.count for image in images],
            ", ".join(group),
        )
        raise _ShortBandGroup(
            f"{len(group)} single-band reads declared, "
            f"{[image.count for image in images]} bands read"
        )
    stacked = ImageData.create_from_list(images)
    array = stacked.array
    invalid = numpy.logical_or.reduce(numpy.ma.getmaskarray(array), axis=0)
    stacked.array = numpy.ma.MaskedArray(
        array.data, mask=numpy.broadcast_to(invalid, array.shape).copy()
    )
    return stacked


def _render_mosaic_tile(cache, mosaic_cache, record, preset, z, x, y, timings):
    """The ``cog-mosaic`` branch (task-17 brief): resolve the tile's own
    ancestor quadkey through the record's own mosaic documents
    (``resolve_hrefs``: the cached root, then the one quadkey-prefix
    shard -- #42), and merge at most ``MAX_MOSAIC_ITEMS_PER_TILE`` items,
    first-wins (``rio_tiler.mosaic.mosaic_reader``'s own default
    ``FirstMethod``) -- never a second, inner thread pool (``threads=1``):
    this project's own executor already parallelizes across requests.

    One item is one entry to ``mosaic_reader`` whatever its BAND WIDTH: a
    single-asset document's 1-tuple is one read, and a band group's
    N-tuple is N single-band reads stacked into one N-band image
    (``_stack_band_group``). ``preset`` reaches those reads through
    ``_part_args``, the same read-time arguments
    ``_render_single_reader_tile`` gives a single dataset (task-9 brief:
    the mosaic branch took no preset at all before, so a declared fill
    could only render as black)."""
    t0 = time.perf_counter()
    # #42 (#36 G5): one call, at most two cached fetches (the small root
    # document, then the one quadkey-prefix shard this tile falls in);
    # ``None`` means a document that has never loaded at all, ``[]``
    # means it loaded and this tile has no coverage.
    groups = resolve_hrefs(mosaic_cache, record["u"], x, y, z)
    timings["open"] = time.perf_counter() - t0
    if groups is None:
        raise _MosaicUnavailable(record["u"])

    if not groups:
        raise TileOutsideBounds

    # Task 8 resolves one ITEM to the ordered tuple of its own bands'
    # hrefs -- a 1-tuple for every single-asset document (all 101 this
    # service publishes today), an N-tuple for a band group (§8's
    # object-shaped ``items``). ``mosaic_reader`` sees ONE item per entry
    # either way, so first-wins, the per-item failure rule and timeout
    # poisoning are all unchanged by the width; only what one entry reads
    # differs, below.
    def _read_band(href: str, *args, **kwargs):
        entry_key = (href, None, None)

        def opener():
            return CogReader(href), _ESTIMATED_COG_READER_BYTES

        reader, lock = cache.get_or_open(entry_key, opener)
        with lock:
            # This cache's own entry lock, held for the read as well as
            # the open -- rasterio readers are not thread-safe (see
            # ``_render_single_reader_tile``). One band at a time, in the
            # group's declared order: no inner concurrency is added here,
            # for the same reason ``threads=1`` below adds none.
            return reader.tile(*args, **kwargs)

    def _read_one(group: tuple[str, ...], *args, **kwargs):
        # A 1-TUPLE takes exactly the path this branch took before groups
        # existed: one open, one read, the reader's own ``ImageData``
        # returned untouched (never through the stacking helper, whose
        # concatenate-and-rebuild would be a no-op at best).
        if len(group) == 1:
            return _read_band(group[0], *args, **kwargs)
        # A band group: N single-band reads of ONE item, stacked. Worst
        # case per tile is N x MAX_MOSAIC_ITEMS_PER_TILE reads (§17: "up
        # to 24 for a three-band group"), and a failure on ANY band --
        # a 404, a timeout, a band that is not single-band -- propagates
        # out of this call, so ``_MOSAIC_ALLOWED_EXCEPTIONS`` drops the
        # whole ITEM rather than serving a partial colour.
        try:
            images = [_read_band(href, *args, **kwargs) for href in group]
        except _ShortBandGroup:
            raise
        except Exception as error:
            # Same invisibility as above: `mosaic_reader` swallows this to
            # drop the ITEM, which is the right behaviour (17's per-asset
            # failure rule at group granularity) but left no trace at all of
            # WHICH band of which item failed (review of #111). Re-raised
            # unchanged -- this only narrates.
            logger.warning(
                "band group read failed, item dropped from this tile: %s (%s)",
                error,
                ", ".join(group),
            )
            raise
        return _stack_band_group(images, group)

    t0 = time.perf_counter()
    with rasterio.Env(**GDAL_ENV):
        image, _assets_used = mosaic_reader(
            groups,
            _read_one,
            x,
            y,
            z,
            tilesize=256,
            threads=1,
            allowed_exceptions=_MOSAIC_ALLOWED_EXCEPTIONS,
            # The preset's READ-time arguments (``nodata``, ``indexes``,
            # ``resampling_method``), forwarded to every constituent read
            # exactly as ``_render_single_reader_tile`` forwards them to a
            # single dataset's. Before task 9 the mosaic branch took no
            # preset at all, so a declared fill (Sentinel-2's -32768)
            # rendered as black pixels instead of transparency.
            **_part_args(preset),
        )
    timings["read"] = time.perf_counter() - t0
    return image, None


def _render_tile(cache, mosaic_cache, record, preset, z, x, y, ext, timings):
    """The one function in this app that opens a dataset and reads pixels
    (``app.py``'s whole non-policy carve-out). Build the preset into
    rio-tiler's call arguments here, in our own code -- never anything
    request-derived into ``expression``, ``sel``, or a URL."""
    kind = record.get("k")
    if kind == "cog-mosaic":
        image, dst_colormap = _render_mosaic_tile(
            cache, mosaic_cache, record, preset, z, x, y, timings
        )
    else:
        image, dst_colormap = _render_single_reader_tile(cache, record, preset, z, x, y, timings)

    # The RGBA fold comes FIRST, and the wholly-nodata gate reads the
    # mask it produced (issue #113). A Zarr store that encodes "no data
    # here" as alpha == 0 -- which is every ArcGIS-derived RGBA store,
    # the Italy AGEA one included -- declares no nodata value at all, so
    # the mask rio-tiler hands back is all-false even where the source is
    # entirely transparent. Gating on that raw mask let a tile that is
    # 100% transparent escape §17's "wholly nodata" row and be encoded
    # instead: a 334-byte all-(0,0,0,0) PNG answered 200, which every
    # client then paints as an empty layer rather than skipping. Folding
    # before the gate makes the two agree on what "nodata" means for this
    # kind of store.
    if kind == "zarr" and image.array.shape[0] == 4 and ext in _PNG_WEBP_EXTS:
        image = _drop_zarr_rgba_alpha_band(image)

    if bool(image.array.mask.all()):
        raise _WhollyNodata

    render_args = _render_args(preset)
    # Fall back to the dataset's own embedded colormap exactly as
    # titiler's stock `tile()` does (`colormap=colormap or dst_colormap`)
    # when the preset names none of its own (review round 1, I3). §18's
    # preset ladder is expected to always carry an explicit "m"/"n" when
    # one matters, so this is likely dormant in practice, but dropping an
    # embedded palette silently is still a real deviation from titiler's
    # own rendering semantics.
    render_args["colormap"] = render_args.get("colormap") or dst_colormap
    body, _ = render_image(image, output_format=ImageType(ext), **render_args)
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
    # Final review, C1/C3: exactly one access mode is ever configured
    # (config.load_config enforces it) -- S3 in production (both the
    # manifest and every cog-mosaic record's own mosaic.json live in the
    # same site bucket), file://`/https:// in dev/test (bin/local.py, this
    # package's own test suite), never a mix of the two.
    if config.raster_documents_bucket is not None:
        bucket = config.raster_documents_bucket
        manifest_fetch = lambda: fetch_s3(bucket, config.raster_manifest_key)  # noqa: E731
        mosaic_fetch: Any = lambda key: fetch_s3(bucket, key)  # noqa: E731
    else:
        manifest_fetch = lambda: fetch_url(config.raster_manifest_url)  # noqa: E731
        mosaic_fetch = fetch_url
    manifest_store = ManifestStore(fetch=manifest_fetch)
    cache = ReaderCache(maxsize=config.dataset_cache_size)
    mosaic_cache = MosaicCache(fetch=mosaic_fetch)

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
    app.state.mosaic_cache = mosaic_cache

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
        record, asset_or_step_preset = resolved

        compact_preset = resolve_preset(record, parsed.preset)
        # Review round 1, R10: whether a step OTHER than the record's own
        # default resolved -- the one case §17's overview fallback must
        # not apply to (see the overview gate below).
        non_default_step = False
        if compact_preset is None:
            # Task 7: the no-step reading above is always tried first and
            # always costs the same two manifest lookups it did before,
            # so every existing URL is exactly as cheap as it was. Only
            # when that reading finds no preset is the path re-read as a
            # step-bearing one -- the step in the preset slot, the real
            # preset the last prefix segment (task 6's pinned parse) --
            # and that re-reading needs no third lookup: `resolve`'s own
            # asset/variable fallback already handed back the segment
            # that is the candidate preset, together with the record it
            # belongs to.
            step_target = _step_target(record, asset_or_step_preset, parsed.preset)
            if step_target is None:
                return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)
            # Swapped here, not at the `_render_tile` dispatch below, for
            # one ordering reason: `_overview_target` substitutes a plain
            # `{"k": "cog", "u": overview}` record that carries no `"t"`
            # at all, so a step swap applied after it could never resolve.
            # The step record keeps every other key (`"z"`, `"b"`, `"o"`,
            # `"p"`), so every gate below -- and the renderer -- behaves
            # exactly as it does for a step-less request.
            record, compact_preset = step_target
            axis = record.get("t")
            default_step = axis.get("d") if isinstance(axis, Mapping) else None
            non_default_step = parsed.preset != default_step

        zmin, zmax = record.get("z") or [0, 22]
        if parsed.z < zmin:
            return _empty_204(start)

        # §17's "Zoom ceiling" (#36 G3): above a mosaic's own GSD-derived
        # maxzoom there is no information left to read -- every tile up
        # there is a pure upsample costing up to
        # MAX_MOSAIC_ITEMS_PER_TILE ITEMS' worth of ranged reads into
        # third-party COGs -- up to 24 of them for a three-band group,
        # since one item is one read per band (contracts.md 17).
        # Mosaic records only: a single-dataset COG record's maxzoom is
        # advertised but not enforced (§17's table says so explicitly),
        # and a Zarr record's own level ladder already refuses below and
        # above its levels.
        if record.get("k") == "cog-mosaic" and parsed.z > zmax:
            return _empty_204(start)

        # §17's "Overview fallback" (#36 G3): below a mosaic's own item
        # floor, render the collection's overview COG instead of 204 --
        # for every record that has one. Swapping both the record and
        # the preset here, before any of the render path runs, is what
        # keeps the rest of this route (the timeout handler, the
        # poisoning, the error table) identical for both datasets.
        overview_target = _overview_target(
            record, compact_preset, parsed.z, parsed.preset if non_default_step else None
        )
        if overview_target is not None:
            record, compact_preset = overview_target
        elif non_default_step and _overview_for_zoom(record, parsed.z) is not None:
            # Review round 1, R10(b), as amended by issue #108. The
            # overview COG is ONE date's pixels, so it may stand in for
            # the DEFAULT step -- which is exactly what the step-less URL
            # already serves -- and for no other. Where the publisher's
            # own Items declare a per-step overview the build now
            # publishes it (``o.s``) and the substitution above serves
            # that quarter's own pixels; where it does not, §17's
            # standard no-data answer stands rather than another date's
            # pixels under a confident 200.
            return _empty_204(start)

        # §18's minzoom floor, enforced a second time at the level-ladder
        # layer itself (defense in depth, not redundant policy): a Zarr
        # record whose own levels can offer nothing sufficiently coarse
        # for `z` (an empty/malformed "l", or a genuine floor narrower
        # than the record's own "z" minzoom) is a 204 here too, never an
        # over-zoom-out fallback onto whatever coarsest level exists.
        if record.get("k") == "zarr" and _level_for(record, parsed.z) is None:
            return _empty_204(start)

        timings: dict[str, float] = {}
        try:
            body = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(
                    _EXECUTOR,
                    _render_tile,
                    cache,
                    mosaic_cache,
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
        except TimeoutError:
            # Review round 1, I5 (extended for cog-mosaic records, task
            # 17 review round 1, I2 -- see `_poison_timed_out_entries`'s
            # own docstring): `asyncio.wait_for` only gave up on the
            # *await* -- the blocking read keeps running on its own
            # worker regardless. Evict (never close -- see
            # `ReaderCache.poison`'s own docstring) the entry/entries
            # that read was actually using so the *next* request opens
            # fresh rather than reusing a reader that may be stuck or
            # left in a bad state, and log once per occurrence rather
            # than per retry.
            _poison_timed_out_entries(
                cache, mosaic_cache, record, compact_preset, parsed.z, parsed.x, parsed.y
            )
            logger.warning(
                "tile read exceeded TILE_TIMEOUT_S=%s; cache entry evicted",
                config.tile_timeout_s,
            )
            return _err(request, 502, ERROR_UPSTREAM_READ_FAILED, CACHE_CONTROL_NO_STORE)
        except (TileOutsideBounds, _WhollyNodata, EmptyMosaicError):
            # EmptyMosaicError (final review, C4): rio-tiler's own
            # mosaic_reader raises this when NO constituent asset's read
            # succeeds -- not an error condition, the mosaic equivalent
            # of "this tile is outside the dataset's bounds" (§17's
            # table). Routine above z8 (MOSAIC_QUADKEY_ZOOM): a quadkey's
            # item list is built at z8 but a finer request tile is
            # frequently NOT covered by every item that merely overlaps
            # its ancestor quadkey (mosaic.py's own module docstring) --
            # every one of those degrades through
            # `_MOSAIC_ALLOWED_EXCEPTIONS` to zero successful reads here.
            return _empty_204(start)
        except _UnrenderableVariable:
            # Raised only inside the Zarr branch's own `opener()` (review
            # round 1, Important 2) -- never a blanket `except
            # AssertionError` here, which would also swallow a bug in
            # this project's own `group_and_sel`/`_level_for`/`zarrlevels`
            # code as a silently wrong 404 instead of the 502 it should
            # be. See `_UnrenderableVariable`'s own docstring.
            return _err(request, 404, ERROR_NOT_FOUND, CACHE_CONTROL_SHORT)
        except Exception:
            # Log the real exception: this 502's body is a fixed string
            # (§17), and the first live rollout spent a diagnosis round
            # blind because nothing recorded WHY a read failed
            # (GroupNotFoundError from a wrong manifest level path).
            logger.exception(
                "tile read failed: %s/%s z%d",
                "/".join(parsed.prefix_segments),
                parsed.preset,
                parsed.z,
            )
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

    # Task 9: the container's own readiness probe
    # (`AWS_LWA_READINESS_CHECK_PATH=/healthz`, the Dockerfile's own ENV --
    # same convention `engines/rasterizer`'s `/healthz` already uses). 503
    # exactly while `manifest_store.loaded` is still `False` (the ASGI
    # lifespan's first refresh has not finished yet; see `_lifespan`
    # above), 200 the moment a refresh has actually succeeded -- never
    # anything in between, and never influenced by any later refresh
    # failure once a manifest has loaded once ("last good copy wins",
    # `manifest.py`'s own docstring). `include_in_schema=False`: this is a
    # deployment-internal check, never one of the three operations §17's
    # OpenAPI contract names (`test_only_tile_tilejson_and_info_paths_are_
    # registered` would otherwise fail the moment this route existed).
    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    async def healthz(request: Request) -> Response:
        ok = manifest_store.loaded
        body = b'{"status":"ok"}' if ok else b'{"status":"not ready"}'
        content = b"" if request.method == "HEAD" else body
        return Response(
            content=content,
            status_code=200 if ok else 503,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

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
