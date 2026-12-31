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


#: contracts.md §18: every mosaic document key -- a root one, and one
#: step's own (``mosaics.step_document_key``, sync-side) -- ends in
#: exactly this final segment; a step is one segment above it.
_MOSAIC_DOCUMENT = "mosaic.json"


def resolve_step(record: RasterRecord, candidate_step: str) -> RasterRecord | None:
    """The record to render ``candidate_step`` with -- the record's own,
    with ``"u"`` swapped for that step's read URL -- or ``None`` when
    ``candidate_step`` is not one of the record's steps (contracts.md
    §18's compact ``"t"``). A record with no ``"t"`` has no step at all,
    so every candidate is ``None`` for it.

    Two shapes, exactly as §18 defines them:

    * a time **SERIES** (``kind: "cog"``) carries ``t.m``, a map of step
      label to that step's declared item href -- the URL is read out of
      it, never derived;
    * a **STEPPED** mosaic carries no ``t.m`` -- its per-step document is
      derived from the record's own ``"u"``, the only thing the engine
      has (it holds the record, never the raster ID). That ``"u"`` is
      **the default step's own document**, not a bare root:
      ``manifest.py``'s stepped-mosaic branch sets ``read_url =
      mosaics.step_document_key(raster_id, default_step)``, i.e.
      ``raster/{id}/{t.d}/mosaic.json``, because the bare
      ``raster/{id}/mosaic.json`` root is never published for a stepped
      mosaic (pinned by sync's own
      ``test_a_quarterly_collection_records_its_steps_newest_last``). So
      the derivation REPLACES that trailing ``{t.d}`` segment -- which
      makes asking for the default step the identity, as it must be. A
      ``"u"`` that does **not** end in ``/{t.d}/mosaic.json`` resolves to
      no step at all (review round 1, R11): §6 says sync "publishes no
      document at its bare root key" for a stepped record, so appending
      the step to a bare root would name a document that cannot exist --
      and would misfire outright when ``t.d`` happens to equal the
      record's own last ID segment.

    Nothing request-derived ever reaches the returned URL (§17): a
    candidate that is not a member of ``t.s`` returns ``None`` before any
    string is built, so the only label that can land in ``"u"`` is one
    the manifest itself lists. The record is never mutated -- the
    manifest document is shared by every concurrent request in the
    process -- so the swap is always a fresh mapping."""
    axis = record.get("t")
    if not isinstance(axis, Mapping):
        return None
    steps = axis.get("s")
    if not isinstance(steps, Sequence) or isinstance(steps, str):
        return None

    if not isinstance(candidate_step, str) or candidate_step not in steps:
        return None
    step = candidate_step

    step_urls = axis.get("m")
    if isinstance(step_urls, Mapping):
        url = step_urls.get(step)
        # Listed in "s" but missing from "m" is a malformed series record
        # (sync writes the two together): never fall through to the
        # mosaic derivation, which a series' own "u" cannot support.
        return {**record, "u": url} if isinstance(url, str) and url else None

    read_url = record.get("u")
    default = axis.get("d")
    if not isinstance(read_url, str) or not isinstance(default, str) or not default:
        return None
    # Whole segments, never a bare suffix match: the ONE shape a stepped
    # record's "u" ever has is the default step's own document, so that
    # whole trailing `/{t.d}/mosaic.json` must be there to be replaced.
    # Anything else -- a bare root, a ".../notmosaic.json", a "u" whose
    # last segment is some other step -- names no document this engine
    # can derive the rest of the axis from, and resolves to nothing.
    default_tail = f"/{default}/{_MOSAIC_DOCUMENT}"
    if not read_url.endswith(default_tail):
        return None
    return {**record, "u": read_url[: -len(default_tail)] + f"/{step}/{_MOSAIC_DOCUMENT}"}
