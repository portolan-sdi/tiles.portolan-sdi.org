"""Resolving a parsed ``/raster`` path's prefix segments against the
compact runtime manifest (task 5 brief; ``docs/contracts.md`` §17's
two-lookup rule and §18's ``manifest/raster.json`` shape).

Pure: no I/O, no titiler, no rasterio, no network dependency. ``resolve``
takes a plain ``Mapping`` -- loading ``manifest/raster.json`` from S3 and
refreshing it in the background is a later task's job, not this one's.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: One compact raster record (contracts.md §18): ``{"u": read_url, "k":
#: kind, "a": asset_key, "v": variable, "c": crs, "b": bounds, "z":
#: [minzoom, maxzoom], "l": levels, "o": overview, "p": {preset id:
#: compact preset}}``.
#: Deliberately an alias for the raw compact ``Mapping`` itself, not a
#: transformation onto sync's own internal (full-key) record shape --
#: resolve() reads only the manifest's own compact shape, never sync's.
# Task 6 raised this package's target Python to 3.13 (matching its real
# Lambda runtime pin, task 1 R8) from task 5's placeholder py311 target,
# which is what makes ruff's UP040 newly applicable here: the `type`
# statement (PEP 695) needs 3.12+.
type RasterRecord = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Resolution:
    """The full result of resolving one ``/raster`` request against the
    manifest: the record, the asset/variable (``None`` when the full
    prefix was itself the raster ID), and the resolved compact preset
    (``None`` for an ``info`` request, which names no preset at all)."""

    record: RasterRecord
    asset_or_variable: str | None
    preset: Mapping[str, Any] | None


def resolve(
    manifest: Mapping[str, Any], prefix_segments: Sequence[str]
) -> tuple[RasterRecord, str | None] | None:
    """contracts.md §17's two-lookup rule, exactly: the full prefix
    joined with ``/`` is tried first as a raster ID; if that misses, the
    last segment is dropped and called the asset/variable, and the
    remainder is tried once more. Exactly two lookups, never more, never
    a prefix match, never case-folded.

    ``manifest`` is the parsed top-level ``manifest/raster.json``
    document (``{"schema": ..., "generated": ..., "rasters": {...}}``);
    only its ``"rasters"`` mapping is ever read.
    """
    rasters = manifest.get("rasters")
    if not isinstance(rasters, Mapping) or not prefix_segments:
        return None

    full_id = "/".join(prefix_segments)
    record = rasters.get(full_id)
    if isinstance(record, Mapping):
        return record, None

    if len(prefix_segments) < 2:
        return None

    asset_or_variable = prefix_segments[-1]
    remainder_id = "/".join(prefix_segments[:-1])
    record = rasters.get(remainder_id)
    if isinstance(record, Mapping):
        return record, asset_or_variable

    return None


def resolve_preset(record: RasterRecord, preset_id: str) -> Mapping[str, Any] | None:
    """The record's own compact preset for ``preset_id`` (contracts.md
    §18's ``"p"`` key), or ``None`` when ``preset_id`` is not one of its
    presets.

    Deliberately never truthy-checks the retrieved preset itself: a
    compact preset may legitimately be an empty dict (``{}`` -- "all
    defaults", a valid, natural preset, distinct from no presets at all
    -- sync-side task 4 established and predicted this exact bug), so
    only membership is ever asked, never truthiness.
    """
    presets = record.get("p")
    if not isinstance(presets, Mapping) or preset_id not in presets:
        return None
    return presets[preset_id]
