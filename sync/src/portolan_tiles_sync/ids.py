"""Identifier rules from ``docs/contracts.md`` §1.

Pure functions only: no I/O. ``crawl.py`` supplies the ``TilesetCandidate`` and
``StyleCandidate`` values these operate on.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .models import TilesetCandidate

# RFC 3986 "unreserved" characters plus ':' (contracts.md §1).
_ALLOWED_SEGMENT_CHARS = re.compile(r"[^A-Za-z0-9._~:-]")

_PMTILES_SUFFIX = ".pmtiles"
_STYLES_PREFIX = "styles/"

#: Natural key of a tileset: (catalog, original collection id, absolute archive URL).
NaturalKey = tuple[str, str, str]


def sanitize_segment(segment: str) -> str:
    """Replace every character outside ``[A-Za-z0-9._~:-]`` with ``-``."""
    return _ALLOWED_SEGMENT_CHARS.sub("-", segment)


def collection_path(collection_id: str) -> str:
    """STAC collection ``id`` with slashes kept, each segment sanitized, empties dropped."""
    segments = [sanitize_segment(segment) for segment in collection_id.split("/") if segment]
    return "/".join(segments)


def archive_stem(archive_url: str) -> str:
    """File name of a PMTiles archive without ``.pmtiles``, sanitized as one segment."""
    path = urlsplit(archive_url).path
    name = path.rsplit("/", 1)[-1]
    if name.lower().endswith(_PMTILES_SUFFIX):
        name = name[: -len(_PMTILES_SUFFIX)]
    return sanitize_segment(name)


def style_id(asset_key: str) -> str:
    """Style asset key with a leading ``styles/`` removed, sanitized as one segment."""
    key = asset_key
    if key.startswith(_STYLES_PREFIX):
        key = key[len(_STYLES_PREFIX) :]
    return sanitize_segment(key)


def is_valid_catalog_id(catalog_id: str) -> bool:
    """A registry catalog ID must not start with the admin-source prefix ``x-``."""
    return not catalog_id.startswith("x-")


def natural_key(candidate: TilesetCandidate) -> NaturalKey:
    """The ``(catalog, collection_id, archive URL)`` key used for ID stickiness."""
    return (candidate.catalog, candidate.collection_id, candidate.href)


def _avoid_numeric_triplet(tileset_id: str) -> str:
    """A tileset ID never ends in three all-digit segments; append ``-t`` if it would."""
    segments = tileset_id.split("/")
    if len(segments) >= 3 and all(segment.isdigit() for segment in segments[-3:]):
        segments[-1] = f"{segments[-1]}-t"
        return "/".join(segments)
    return tileset_id


def _base_tileset_id(candidate: TilesetCandidate, multi_archive: bool) -> str:
    path = collection_path(candidate.collection_id)
    if multi_archive:
        tileset_id = f"{candidate.catalog}/{path}/{archive_stem(candidate.href)}"
    else:
        tileset_id = f"{candidate.catalog}/{path}"
    return _avoid_numeric_triplet(tileset_id)


def _bump(tileset_id: str, n: int) -> str:
    """Append ``-{n}`` to the last segment of ``tileset_id``."""
    if "/" in tileset_id:
        prefix, last = tileset_id.rsplit("/", 1)
        bumped = f"{prefix}/{last}-{n}"
    else:
        bumped = f"{tileset_id}-{n}"
    return _avoid_numeric_triplet(bumped)


def assign_tileset_ids(
    candidates: Sequence[TilesetCandidate],
    previous: Mapping[NaturalKey, str] | None = None,
) -> tuple[dict[NaturalKey, str], list[str]]:
    """Assign a tileset ID to every candidate for one run (contracts.md §1).

    - ``{catalog}/{collection path}`` when a collection has exactly one archive,
      ``.../{archive stem}`` when it has more than one.
    - Sticky: if ``previous`` has the candidate's natural key, its ID is reused.
    - Collisions (two natural keys landing on one ID) are resolved by ordering
      the contenders by absolute archive URL; the first keeps the ID, later ones
      get ``-2``, ``-3``, … appended to the last segment. Each resolution is
      recorded as a warning.

    Returns ``(assigned, warnings)`` where ``assigned`` maps each candidate's
    natural key to its final tileset ID.
    """
    previous = previous or {}

    by_collection: dict[tuple[str, str], list[TilesetCandidate]] = defaultdict(list)
    for candidate in candidates:
        by_collection[(candidate.catalog, candidate.collection_id)].append(candidate)

    desired: dict[NaturalKey, str] = {}
    for group in by_collection.values():
        multi_archive = len(group) > 1
        for candidate in group:
            key = natural_key(candidate)
            if key in previous:
                desired[key] = previous[key]
            else:
                desired[key] = _base_tileset_id(candidate, multi_archive)

    groups: dict[str, list[NaturalKey]] = defaultdict(list)
    for key, tileset_id in desired.items():
        groups[tileset_id].append(key)

    assigned: dict[NaturalKey, str] = {}
    used: set[str] = set()
    warnings: list[str] = []

    for tileset_id in sorted(groups):
        contenders = sorted(groups[tileset_id], key=lambda k: k[2])
        for rank, key in enumerate(contenders):
            n = rank + 1
            candidate_id = tileset_id if rank == 0 else _bump(tileset_id, n)
            while candidate_id in used:
                n += 1
                candidate_id = _bump(tileset_id, n)
            used.add(candidate_id)
            assigned[key] = candidate_id
            if rank > 0:
                warnings.append(
                    f"tileset ID collision on {tileset_id!r}: "
                    f"{key!r} resolved to {candidate_id!r}"
                )

    return assigned, warnings


def natural_keys(candidates: Iterable[TilesetCandidate]) -> list[NaturalKey]:
    """Convenience: the natural key of every candidate, in order."""
    return [natural_key(candidate) for candidate in candidates]
