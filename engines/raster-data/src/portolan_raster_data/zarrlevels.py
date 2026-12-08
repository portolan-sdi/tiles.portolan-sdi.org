"""Zarr multiscale level selection (task 8 brief; ``docs/contracts.md``
§17/§18): which pyramid level/group a Zarr tile request opens, and the
kind-agnostic minzoom floor applied to it.

Ported in spirit from ``portolan-browser/src/utils/zarrSource.js``'s
``multiscalesSource``/``resolveLevelPaths``/``zarrMinZoom`` -- the same two
real ``multiscales`` shapes (the ``zarr-conventions/multiscales`` object
form with a ``layout`` list, and the earlier OME-NGFF array-of-``datasets``
form) and the same "no pyramid at all" fallback -- but the level-to-zoom
*arithmetic* is sync's, not the browser's: ``docs/contracts.md`` says it
plainly ("no real zarr.json sample has a 'zoom' key anywhere"), and Task 1's
addendum confirms the only real derivation is
``portolan_tiles_sync.probe.zoom_from_gsd`` applied to each level's own
``spatial:transform`` ground sample distance. That formula is copied here
(not imported -- raster-data never depends on the sync package at runtime;
copy, never depend, same discipline ``route.py``'s own docstring states for
mirroring the edge's grammar).

This module is pure: no I/O, no titiler, no rasterio. ``levels_from_metadata``
parses a raw ``zarr.json`` document directly (used by this module's own
tests, which validate the port against the three real, committed documents
-- never called by ``app.py`` at request time, which reads the manifest's
own already-parsed ``"l"`` field instead, exactly as ``resolve.py`` reads
only the manifest's compact shape and never re-derives it).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: Copied from ``portolan_tiles_sync.probe`` (fix round 1, C1 + I1 there):
#: WGS84-equatorial-radius Web Mercator circumference, and the
#: degrees-to-metres approximation used only to put a geographic
#: (degree-denominated) ground sample distance on the same footing as a
#: projected (metre-denominated) one before the zoom formula below.
_WEB_MERCATOR_CIRCUMFERENCE_M = 2 * math.pi * 6378137.0
_METERS_PER_DEGREE = _WEB_MERCATOR_CIRCUMFERENCE_M / 360.0
_GEOGRAPHIC_CRS_CODES = frozenset({"EPSG:4326", "EPSG:4269", "EPSG:4267"})

#: Same ceiling ``portolan_tiles_sync.probe.MAX_COMPUTED_ZOOM`` uses, and
#: the same value ``route.py``'s own ``MAX_RASTER_ZOOM`` enforces
#: independently at the grammar layer (contracts.md §17/§18: "z > 22 is
#: always a 404, independent of any one raster record's own (possibly
#: lower) minzoom/maxzoom") -- this module never itself rejects z > 22;
#: that is route.py's job, done before a manifest lookup ever happens.
MAX_COMPUTED_ZOOM = 22

#: The synthetic level identifier for "this level's data array sits at the
#: group this record's multiscales metadata is itself attached to" -- the
#: zarr-conventions/multiscales convention's own ``"."`` (the FTW
#: predictions store's root/finest level uses it literally), and this
#: module's own choice for the no-multiscales single-level case (never
#: ``"0"`` -- sync's ``probe.py`` ``ZarrLevel(path="0", ...)`` sentinel for
#: that same case is a *manifest-writing* identifier, not a group name, and
#: "0" collides with a perfectly real subgroup name on the Italy store
#: (its own finest level is a *real* group literally named "0"). Keeping
#: this module's own sentinel distinct from "0" is what lets
#: ``group_and_sel`` below tell "root" and "a real group named 0" apart
#: without ever needing to know which store produced a given level list.
ROOT_LEVEL_PATH = "."


def _is_geographic_crs(crs: str | None) -> bool:
    return crs is not None and crs.upper() in _GEOGRAPHIC_CRS_CODES


def zoom_from_gsd(gsd: float, crs: str | None) -> int:
    """The WebMercator zoom whose nominal resolution is closest to a
    ground sample distance of ``gsd`` native-CRS units, clamped to
    ``[0, MAX_COMPUTED_ZOOM]``. Copied verbatim (math only) from
    ``portolan_tiles_sync.probe.zoom_from_gsd`` -- see this module's own
    docstring for why it is copied rather than imported."""
    meters = gsd * _METERS_PER_DEGREE if _is_geographic_crs(crs) else gsd
    if meters <= 0:
        return MAX_COMPUTED_ZOOM
    zoom = round(math.log2(_WEB_MERCATOR_CIRCUMFERENCE_M / (256 * meters)))
    return max(0, min(MAX_COMPUTED_ZOOM, zoom))


@dataclass(frozen=True, slots=True)
class Level:
    """One entry of a Zarr record's ``levels`` (``docs/contracts.md``
    §18's ``"l"`` key: ``{"path": ..., "factor": ..., "zoom": ...}``),
    the same shape sync's own ``rasters._build_record`` writes -- this
    class is the runtime (raster-data-side) counterpart, never sync's."""

    path: str
    factor: int
    zoom: int


def _gsd_from_transform(entry: Mapping[str, Any]) -> float | None:
    """The ground sample distance from a ``"spatial:transform"`` affine
    array's first element -- the real field every sampled level entry (and
    every store's own top-level ``attributes``) carries; there is no
    "zoom" field anywhere in a real document (Task 1's addendum)."""
    transform = entry.get("spatial:transform")
    if not isinstance(transform, Sequence) or isinstance(transform, (str, bytes)) or not transform:
        return None
    try:
        return abs(float(transform[0]))
    except (TypeError, ValueError, IndexError):
        return None


def _level_from_entry(
    entry: Mapping[str, Any], *, default_crs: str | None
) -> tuple[str, float, str | None] | None:
    """One level's ``(identifier, ground sample distance, crs)``: Italy's
    object-shaped ``multiscales.layout`` keys each level ``"asset"``; the
    OME-NGFF list shape keys each one ``"path"``."""
    identifier = entry.get("path", entry.get("asset"))
    if identifier is None:
        return None
    gsd = _gsd_from_transform(entry)
    if gsd is None:
        return None
    crs_raw = entry.get("crs", default_crs)
    crs = str(crs_raw) if crs_raw is not None else None
    return str(identifier), gsd, crs


def _raw_level_entries(multiscales: Any) -> list[Mapping[str, Any]] | None:
    """Both real shapes: Italy's ``multiscales`` is an object whose
    ``"layout"`` key is itself the level list; the FTW predictions store's
    is a list whose first element carries a ``"datasets"`` array (the
    OME-NGFF shape). ``None`` when ``multiscales`` is absent or neither
    shape is recognised (including the FTW features store, which has no
    ``multiscales`` key at all)."""
    if isinstance(multiscales, Mapping) and isinstance(multiscales.get("layout"), list):
        return [entry for entry in multiscales["layout"] if isinstance(entry, Mapping)]
    if isinstance(multiscales, list) and multiscales and isinstance(multiscales[0], Mapping):
        datasets = multiscales[0].get("datasets")
        if isinstance(datasets, list):
            return [entry for entry in datasets if isinstance(entry, Mapping)]
    return None


def levels_from_metadata(zarr_json: Mapping[str, Any]) -> list[Level]:
    """The ordered level list for a raw ``zarr.json`` document (either
    real ``multiscales`` shape, or the single-level no-multiscales case),
    each level's ``zoom`` derived from its own ground sample distance
    (``zoom_from_gsd``), never read from any "zoom"-named field.

    Returns ``[]`` when the document carries no attributes at all, or (the
    multiscales-present case) no entry yields a usable ground sample
    distance -- "a store whose metadata lists no usable level" -- rather
    than ever guessing a level into existence.
    """
    attributes = zarr_json.get("attributes") if isinstance(zarr_json, Mapping) else None
    attributes = attributes if isinstance(attributes, Mapping) else {}
    default_crs = attributes.get("proj:code")

    raw = _raw_level_entries(attributes.get("multiscales"))
    if raw is not None:
        parsed = [
            level
            for entry in raw
            if (level := _level_from_entry(entry, default_crs=default_crs)) is not None
        ]
        if not parsed:
            return []
        finest_gsd = min(gsd for _, gsd, _ in parsed)
        if finest_gsd <= 0:
            return []
        return [
            Level(
                path=path,
                factor=max(1, round(gsd / finest_gsd)),
                zoom=zoom_from_gsd(gsd, crs),
            )
            for path, gsd, crs in parsed
        ]

    # No multiscales at all (the FTW features shape): one level, at this
    # group's own root -- the real document's own top-level
    # "spatial:transform" GSD is the only resolution it has.
    gsd = _gsd_from_transform(attributes)
    if gsd is None:
        return []
    return [Level(path=ROOT_LEVEL_PATH, factor=1, zoom=zoom_from_gsd(gsd, default_crs))]


def min_zoom(levels: Sequence[Level]) -> int:
    """The coarsest level's zoom -- the record's own Zarr ``minzoom``
    floor (``docs/contracts.md`` §18: "the coarsest ... level sets it").
    Undefined (raises) for an empty ``levels`` -- callers that may see one
    check ``levels`` first, exactly as ``level_for_zoom`` does."""
    return min(level.zoom for level in levels)


def level_for_zoom(levels: Sequence[Level], z: int) -> Level | None:
    """The coarsest level with resolution at least as fine as ``z``
    needs: among the levels whose own ``zoom`` is ``>= z``, the one with
    the smallest such ``zoom`` -- the cheapest sufficient level, never the
    finest available. Clamped at the high end (``z`` finer than every
    level's own zoom returns the finest level, ordinary upsampling, never
    a reason to fail). ``None`` at the low end (``z`` below every level's
    own zoom) and whenever ``levels`` is empty: ``docs/contracts.md`` §18's
    "minzoom is a hard floor ... never an over-zoom-out fallback" rule
    applies here, not only at the record-level gate ``app.py`` also checks
    -- the coarsest level is not treated as "good enough for anything
    coarser than it too", which is exactly the over-zoom-out fallback the
    contract forbids.
    """
    if not levels:
        return None
    coarsest = min(levels, key=lambda level: level.zoom)
    if z < coarsest.zoom:
        return None
    finest = max(levels, key=lambda level: level.zoom)
    if z >= finest.zoom:
        return finest
    candidates = [level for level in levels if level.zoom >= z]
    return min(candidates, key=lambda level: level.zoom)


def group_and_sel(
    record: Mapping[str, Any], preset: Mapping[str, Any], level: Level | None
) -> tuple[str | None, dict[str, Any]]:
    """The ``group=`` to open and the ``sel``-bearing kwargs to read, for
    one Zarr tile request -- built only from ``record``/``preset``/
    ``level``, never from anything the request itself carries (so this
    function, not a request object, is what a cache key can safely be
    built from).

    ``group`` is ``None`` (the store's own root) whenever ``level`` is
    ``None``, whenever its own ``path`` is :data:`ROOT_LEVEL_PATH`
    (the FTW predictions store's finest level literally uses it), or
    whenever the record carries at most one level at all -- the
    no-multiscales case, where sync's own ``probe.py`` writes a single
    synthetic ``"0"``-path level that names no real subgroup (see this
    module's own ``ROOT_LEVEL_PATH`` docstring for why "0" cannot be
    trusted as a sentinel the way :data:`ROOT_LEVEL_PATH` can). Any other
    level's ``path`` is a real subgroup name, opened literally.

    The second element is ``{}`` when the preset pins no ``time``/``band``
    (a COG-shaped or dimension-free Zarr preset), else ``{"sel": [...]}``
    -- ready to splay straight into ``XarrayReader(**kwargs)`` alongside
    ``group=``. A caller that needs a hashable cache key derives one from
    this dict's own ``"sel"`` list (``tuple(...)``) rather than this
    function returning two different shapes for the same thing.

    task 15c, Bug 2: ``docs/contracts.md`` §18 defines the compact
    preset's ``"e"`` key as the Zarr time/band pin DICT (e.g.
    ``{"time": "2024-01-01", "band": "field"}``) -- that is exactly what
    ``portolan_tiles_sync.documents.compact_preset`` writes, unchanged,
    for every real build. ``titiler.xarray``'s own ``sel`` parameter
    wants a list of ``"dim=value"`` strings instead (its
    ``_parse_dsl``), so THIS function is where that one-shape-to-the-
    other conversion belongs -- never the wire format itself, which
    stays the §18 dict. (A bare ``list(a_dict)`` would silently yield
    only the dict's *keys*, discarding every pinned value -- the
    original bug here, caught only by a real sync-built record actually
    reaching a real tile request.)
    """
    levels_on_record = record.get("l") or []
    single_level = len(levels_on_record) <= 1
    group = None
    if level is not None and level.path != ROOT_LEVEL_PATH and not single_level:
        group = level.path

    sel = preset.get("e") if isinstance(preset, Mapping) else None
    if not isinstance(sel, Mapping) or not sel:
        return group, {}
    return group, {"sel": [f"{dim}={value}" for dim, value in sel.items()]}
