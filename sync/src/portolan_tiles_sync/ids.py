"""Identifier rules from ``docs/contracts.md`` §1.

Pure functions only: no I/O. ``crawl.py`` supplies the ``TilesetCandidate`` and
``StyleCandidate`` values these operate on.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .models import TilesetCandidate

# RFC 3986 "unreserved" characters plus ':' (contracts.md §1).
_ALLOWED_SEGMENT_CHARS = re.compile(r"[^A-Za-z0-9._~:-]")

#: A sanitized segment made only of dots (contracts.md §1 new sentence).
_DOT_ONLY_SEGMENT = re.compile(r"^\.+$")

_PMTILES_SUFFIX = ".pmtiles"
_STYLES_PREFIX = "styles/"

# A sanitized segment longer than this is cut to _TRUNCATED_PREFIX_LENGTH
# characters, then "-", then the first _HASH_SUFFIX_LENGTH hex characters of
# the SHA-256 of the full sanitized segment (contracts.md §1).
_MAX_SEGMENT_LENGTH = 200
_TRUNCATED_PREFIX_LENGTH = 191
_HASH_SUFFIX_LENGTH = 8

#: Natural key of a tileset: (catalog, original collection id, absolute archive URL).
NaturalKey = tuple[str, str, str]


def sanitize_segment(segment: str) -> str:
    """Replace every character outside ``[A-Za-z0-9._~:-]`` with ``-``.

    A segment made only of dots (``.``, ``..``, ``...``) has each dot
    replaced by ``_``, so no identifier ever contains a ``.`` or ``..`` path
    segment (contracts.md §1). A result longer than 200 characters is cut to
    its first 191 characters, ``-``, and the first 8 hex characters of the
    SHA-256 of the full sanitized segment (contracts.md §1).
    """
    sanitized = _ALLOWED_SEGMENT_CHARS.sub("-", segment)
    if _DOT_ONLY_SEGMENT.match(sanitized):
        sanitized = sanitized.replace(".", "_")
    if len(sanitized) <= _MAX_SEGMENT_LENGTH:
        return sanitized
    digest = hashlib.sha256(sanitized.encode("utf-8")).hexdigest()[:_HASH_SUFFIX_LENGTH]
    return f"{sanitized[:_TRUNCATED_PREFIX_LENGTH]}-{digest}"


def collection_path(collection_id: str) -> str:
    """STAC collection ``id`` with slashes kept, each segment sanitized, empties dropped.

    A collection id with no usable segment at all becomes the single
    segment ``_`` (contracts.md §1).
    """
    segments = [sanitize_segment(segment) for segment in collection_id.split("/") if segment]
    return "/".join(segments) if segments else "_"


def archive_stem(archive_url: str) -> str:
    """File name of a PMTiles archive without ``.pmtiles``, sanitized as one segment.

    An empty or dot-only result becomes ``_`` (contracts.md §1: the same
    "no usable segment" fallback as ``collection_path``).
    """
    path = urlsplit(archive_url).path
    name = path.rsplit("/", 1)[-1]
    if name.lower().endswith(_PMTILES_SUFFIX):
        name = name[: -len(_PMTILES_SUFFIX)]
    return sanitize_segment(name) or "_"


def style_id(asset_key: str) -> str:
    """Style asset key with a leading ``styles/`` removed, sanitized as one segment.

    An empty or dot-only result becomes ``_`` (contracts.md §1).
    """
    key = asset_key
    if key.startswith(_STYLES_PREFIX):
        key = key[len(_STYLES_PREFIX) :]
    return sanitize_segment(key) or "_"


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


def desired_tileset_id(candidate: TilesetCandidate, *, multi_archive: bool) -> str:
    """The deterministic ID a candidate would get before collision resolution.

    Exposed for ``sources.py``: a ``deny.yaml`` ``tilesets[].id`` entry must be
    matchable against a candidate that has no sticky previous ID yet, without
    running full collision resolution (which must never see a denied
    candidate at all).
    """
    return _base_tileset_id(candidate, multi_archive)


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
    - Sticky: if ``previous`` has a candidate's natural key, its ID is reused
      unconditionally. Every ID in ``previous`` is reserved for its natural
      key -- a different natural key can never be given it, even when its
      owner is absent from ``candidates`` (it may be retired and still served).
    - Collisions among natural keys that have no previous ID (two keys
      wanting one ID, or a key wanting a reserved or already-assigned ID) are
      resolved deterministically: fresh keys are processed ordered by
      ``(desired ID, absolute archive URL, catalog, original collection id)``;
      the first contender for a free ID keeps it, others get ``-2``, ``-3``, …
      appended to the last segment until the ID is free. Every case where the
      assigned ID differs from the desired ID is recorded as a warning naming
      the natural key, the desired ID and the assigned ID.

    Raises ``ValueError`` if ``previous`` itself maps two distinct natural
    keys to the same tileset ID: that is a corrupt input, and guessing which
    natural key keeps it would be worse than stopping.

    Returns ``(assigned, warnings)`` where ``assigned`` maps each candidate's
    natural key to its final tileset ID.
    """
    previous = previous or {}

    previous_keys_by_id: dict[str, list[NaturalKey]] = defaultdict(list)
    for key, tileset_id in previous.items():
        previous_keys_by_id[tileset_id].append(key)
    for tileset_id in sorted(previous_keys_by_id):
        duplicate_keys = previous_keys_by_id[tileset_id]
        if len(duplicate_keys) > 1:
            raise ValueError(
                f"previous manifest has duplicate tileset ID {tileset_id!r} "
                f"for natural keys {sorted(duplicate_keys)!r}"
            )

    by_collection: dict[tuple[str, str], list[TilesetCandidate]] = defaultdict(list)
    for candidate in candidates:
        by_collection[(candidate.catalog, candidate.collection_id)].append(candidate)

    assigned: dict[NaturalKey, str] = {}
    # Every ID ever handed out by the previous manifest is off-limits to
    # anyone but its own natural key, whether or not that key reappears here.
    used: set[str] = set(previous.values())
    warnings: list[str] = []

    fresh: list[tuple[str, TilesetCandidate]] = []
    for group in by_collection.values():
        multi_archive = len(group) > 1
        for candidate in group:
            key = natural_key(candidate)
            if key in previous:
                assigned[key] = previous[key]
            else:
                fresh.append((_base_tileset_id(candidate, multi_archive), candidate))

    fresh.sort(key=lambda item: (item[0], item[1].href, item[1].catalog, item[1].collection_id))

    for desired_id, candidate in fresh:
        key = natural_key(candidate)
        candidate_id = desired_id
        n = 1
        while candidate_id in used:
            n += 1
            candidate_id = _bump(desired_id, n)
        used.add(candidate_id)
        assigned[key] = candidate_id
        if candidate_id != desired_id:
            warnings.append(
                f"tileset ID collision: natural key {key!r} wanted {desired_id!r}, "
                f"assigned {candidate_id!r}"
            )

    return assigned, warnings


def natural_keys(candidates: Iterable[TilesetCandidate]) -> list[NaturalKey]:
    """Convenience: the natural key of every candidate, in order."""
    return [natural_key(candidate) for candidate in candidates]
