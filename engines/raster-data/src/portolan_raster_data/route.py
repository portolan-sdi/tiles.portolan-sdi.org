"""Parsing ``/raster`` request paths (task 5 brief; ``docs/contracts.md``
§2's ``/raster`` rows and §17's "parse the path from the right").

Pure, dependency-free grammar: this module never touches the runtime
manifest (``resolve.py``'s job) and performs no I/O. It mirrors --
independently, not by import -- the grammar
``edge/viewer-request.js``'s own second, independent ``/raster/*``
CloudFront Function enforces (contracts.md §5, "A second viewer-request
function for /raster/* (phase 3)"), so this app stands alone even if the
edge's own source ever changes underneath it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: contracts.md §17/§18: ``z > 22`` is always a 404, independent of any one
#: raster record's own (possibly lower) ``minzoom``/``maxzoom``.
MAX_RASTER_ZOOM = 22

#: contracts.md §2's ``/raster`` tile row: exactly these two, never
#: ``.jpg``/``.jpeg`` (one cache key per image) and never ``@2x`` (no
#: label-legibility reason for raster coverage).
RASTER_EXTENSIONS = ("png", "webp")

#: contracts.md §1 "Preset and asset-key grammar (phase 3)" / the edge's
#: own ``SEG_RE`` (``edge/viewer-request.js``): the same character class,
#: checked independently here (not imported) so this app stands alone even
#: if the edge's grammar ever changes underneath it.
SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~:@-]+$")

#: contracts.md §2's ``/raster/.../info`` row: titiler's other standard
#: sibling endpoints to ``info`` ("statistics, crop, preview, part, point,
#: feature and bbox are 404 at the edge and not registered on the
#: factory"). route.py has no manifest to consult, so these are rejected
#: here, at the grammar layer, in the {preset} position -- the only layer
#: that can categorically rule them out before a request ever reaches a
#: manifest lookup (task-5-report.md records this as a resolved
#: ambiguity: the brief's own negative-path list includes
#: ``/raster/a/b/c/statistics/4/8/5.png``, which is otherwise
#: indistinguishable in shape from a legal asset-tile request).
RESERVED_PRESET_SEGMENTS = frozenset(
    {"statistics", "crop", "preview", "part", "point", "feature", "bbox"}
)

_MAX_PATH_LENGTH = 1024
_COORD_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_TILEJSON_SEGMENT = "tilejson.json"
_INFO_SEGMENT = "info"
_RASTER_PREFIX = "/raster/"


@dataclass(frozen=True, slots=True)
class RasterPath:
    """One parsed ``/raster`` request path (contracts.md §2).

    ``prefix_segments`` is everything between ``/raster/`` and the preset
    (or, for ``kind == "info"``, everything before the literal ``info``
    segment) -- still ambiguous between ``{collection path}`` and
    ``{collection path}/{asset or variable}`` at this layer. Resolving
    that ambiguity is ``resolve.py``'s two-lookup rule (contracts.md
    §17), never done by counting segments here.
    """

    kind: str  # "tile" | "tilejson" | "info"
    prefix_segments: tuple[str, ...]
    preset: str | None
    z: int | None
    x: int | None
    y: int | None
    ext: str | None


def _is_malformed(path: str) -> bool:
    """contracts.md §5's second viewer-request function: a URI longer
    than 1,024 characters, or containing ``//``, ``..``, a backslash or a
    control character, is a 404 with no further parsing. ``%`` is added
    here explicitly (the brief's own list) though it is redundant with
    ``SEGMENT_RE`` below -- no character class in this grammar contains
    it, so it would fail there regardless; rejecting it up front mirrors
    the brief's wording exactly and short-circuits before any segment
    splitting."""
    if not isinstance(path, str) or len(path) == 0 or len(path) > _MAX_PATH_LENGTH:
        return True
    if "//" in path or ".." in path or "\\" in path or "%" in path:
        return True
    for ch in path:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            return True
    return False


def _all_valid_segments(segments: tuple[str, ...]) -> bool:
    return all(SEGMENT_RE.fullmatch(segment) is not None for segment in segments)


def _strip_raster_extension(segment: str) -> tuple[str, str] | None:
    """``(value, ext)`` for whichever of ``RASTER_EXTENSIONS`` ``segment``
    ends with, or ``None`` when it ends with none of them (including when
    stripping the extension would leave nothing -- a bare ``.png``, say)."""
    for ext in RASTER_EXTENSIONS:
        suffix = "." + ext
        if segment.endswith(suffix) and len(segment) > len(suffix):
            return segment[: -len(suffix)], ext
    return None


def _valid_tile_coords(zs: str, xs: str, ys: str) -> tuple[int, int, int] | None:
    """``{z}/{x}/{y}`` (contracts.md §2): no leading zeros, ``z`` at most
    ``MAX_RASTER_ZOOM``, and ``0 <= x, y < 2**z``."""
    if not (_COORD_RE.match(zs) and _COORD_RE.match(xs) and _COORD_RE.match(ys)):
        return None
    z, x, y = int(zs), int(xs), int(ys)
    if z > MAX_RASTER_ZOOM:
        return None
    span = 2**z
    if not (0 <= x < span and 0 <= y < span):
        return None
    return z, x, y


def parse_raster_path(path: str) -> RasterPath | None:
    """Parse a ``/raster`` request path (contracts.md §2), from the
    right, exactly as the edge's own second viewer-request function does
    (contracts.md §5) -- never a manifest lookup, never I/O. Returns
    ``None`` for anything outside the grammar."""
    if _is_malformed(path):
        return None
    if not path.startswith(_RASTER_PREFIX):
        return None

    rest = path[len(_RASTER_PREFIX) :]
    if rest == "":
        return None

    segments = tuple(rest.split("/"))
    if not _all_valid_segments(segments):
        return None

    if segments[-1] == _INFO_SEGMENT:
        prefix = segments[:-1]
        if len(prefix) < 2:
            return None
        return RasterPath(
            kind="info",
            prefix_segments=prefix,
            preset=None,
            z=None,
            x=None,
            y=None,
            ext=None,
        )

    if segments[-1] == _TILEJSON_SEGMENT:
        if len(segments) < 2:
            return None
        prefix, preset = segments[:-2], segments[-2]
        if len(prefix) < 2 or preset in RESERVED_PRESET_SEGMENTS:
            return None
        return RasterPath(
            kind="tilejson",
            prefix_segments=prefix,
            preset=preset,
            z=None,
            x=None,
            y=None,
            ext=None,
        )

    # Otherwise, the last three segments must be {z}/{x}/{y}.{ext}
    # (contracts.md §2); the one before that is the preset, and
    # everything else is the prefix -- at least two segments.
    if len(segments) < 6:
        return None
    prefix = segments[:-4]
    preset, zs, xs, yext = segments[-4], segments[-3], segments[-2], segments[-1]
    if len(prefix) < 2 or preset in RESERVED_PRESET_SEGMENTS:
        return None

    stripped = _strip_raster_extension(yext)
    if stripped is None:
        return None
    ys, ext = stripped

    coords = _valid_tile_coords(zs, xs, ys)
    if coords is None:
        return None
    z, x, y = coords

    return RasterPath(kind="tile", prefix_segments=prefix, preset=preset, z=z, x=x, y=y, ext=ext)
