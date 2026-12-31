"""Identifier rules from ``docs/contracts.md`` §1.

Pure functions only: no I/O. ``crawl.py`` supplies the ``TilesetCandidate`` and
``StyleCandidate`` values these operate on.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .models import TilesetCandidate

# RFC 3986 "unreserved" characters plus ':' (contracts.md §1).
_ALLOWED_SEGMENT_CHARS = re.compile(r"[^A-Za-z0-9._~:-]")

#: A sanitized segment made only of dots (contracts.md §1). Matched with
#: ``fullmatch``: Python's ``$`` also matches before a final newline, so an
#: anchored pattern used with ``.match`` lets ``"..\n"`` through.
_DOT_ONLY_SEGMENT = re.compile(r"\.+")

#: Two or more dots in a row, anywhere inside a segment (contracts.md §1).
_ADJACENT_DOTS = re.compile(r"\.{2,}")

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

#: contracts.md §1/§2, PR #19 review finding 2: the version-token shape from
#: the sync pipeline itself (``pmtiles.version_token``) and mirrored byte for
#: byte by the gateway's own ``route::is_version_token_shape`` (Rust):
#: exactly 12 lowercase hex characters. The gateway's versioned-route
#: disambiguation commits to the versioned interpretation whenever a
#: candidate id (a tileset ID with this shape stripped off its end) names a
#: live tileset -- so a tileset ID whose OWN final segment has this shape
#: would make that heuristic ambiguous (two different URLs resolving to the
#: same tileset, one of them wrongly immutable). No tileset ID may ever end
#: in one; matched with ``fullmatch``, never partial.
_VERSION_TOKEN_SHAPE_RE = re.compile(r"[0-9a-f]{12}")


def is_version_shaped_final_segment(tileset_id: str) -> bool:
    """Whether ``tileset_id``'s final ``/``-separated segment matches the
    version-token shape (``^[0-9a-f]{12}$``, contracts.md §1/§2)."""
    return bool(_VERSION_TOKEN_SHAPE_RE.fullmatch(tileset_id.rsplit("/", 1)[-1]))


def collapse_dot_runs(sanitized: str) -> str:
    """Replace every run of 2+ adjacent ``.`` with the same number of ``_``
    (``roads..2024`` -> ``roads__2024``), then -- if that leaves the whole
    string dot-only, which after the rule above can only happen when it
    was a single ``.`` to begin with -- replace that last dot too.

    This is the one home of the "no substring ``..``" rule (contracts.md
    §1): every sanitizer whose character class admits ``.`` (``ids.
    sanitize_segment`` and ``rasters.sanitize_asset_key``) calls this,
    rather than each re-implementing it, so the rule can never drift
    between them. The substring matters as much as the segment:
    ``edge/viewer-request.js`` answers 404 for any URI containing ``..``,
    so an identifier holding one -- even in the middle of an otherwise
    legal segment -- would be published at a URL the edge refuses to
    route.
    """
    sanitized = _ADJACENT_DOTS.sub(lambda match: "_" * len(match.group()), sanitized)
    if _DOT_ONLY_SEGMENT.fullmatch(sanitized):
        # Only a single "." can still be dot-only after the rule above.
        sanitized = sanitized.replace(".", "_")
    return sanitized


def sanitize_segment(segment: str) -> str:
    """Replace every character outside ``[A-Za-z0-9._~:-]`` with ``-``,
    then collapse any run of adjacent dots (``collapse_dot_runs``) -- so no
    identifier ever contains a ``.`` or ``..`` path segment *or the
    substring* ``..`` anywhere (contracts.md §1).

    A result longer than 200 characters is cut to its first 191 characters,
    ``-``, and the first 8 hex characters of the SHA-256 of the full
    sanitized segment (contracts.md §1).
    """
    sanitized = _ALLOWED_SEGMENT_CHARS.sub("-", segment)
    sanitized = collapse_dot_runs(sanitized)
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


#: contracts.md §1 (amended): the registry's own entry-schema shape for a
#: catalog ID. The ID becomes a URL path segment (``/catalogs/{catalog}/``)
#: and a site-bucket key, and is never sanitized on the way there, so this
#: is what keeps a ``/``, a ``..``, a control character or a lone surrogate
#: from reaching ``siteio`` -- or the filesystem -- and aborting the run.
_CATALOG_ID_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")

#: contracts.md §1 (amended).
MAX_CATALOG_ID_LENGTH = 100

#: contracts.md §1: reserved for admin sources (``sources/extra/{stem}.yaml``
#: becomes ``x-{stem}``), so a registry ID may never claim it. Note that
#: ``x-smuggled`` matches ``_CATALOG_ID_RE`` perfectly well -- this is a
#: separate rule, not a consequence of the pattern.
ADMIN_CATALOG_PREFIX = "x-"


def is_valid_catalog_id(catalog_id: object) -> bool:
    """Whether ``catalog_id`` is a registry catalog ID this job will admit
    (contracts.md §1, amended): the registry's own entry-schema shape
    ``^[a-z0-9]+(-[a-z0-9]+)*$``, at most ``MAX_CATALOG_ID_LENGTH``
    characters, and not starting with the reserved ``x-`` prefix.

    Anything else -- including a non-string -- is refused, and the caller
    leaves that catalog out entirely. An admin ``x-{stem}`` ID is
    deliberately *not* valid here: it has its own rule
    (``sources.is_valid_stem``), which happens to be the same pattern, so
    the ID it produces is always a single safe path segment too.
    """
    if not isinstance(catalog_id, str):
        return False
    if len(catalog_id) > MAX_CATALOG_ID_LENGTH:
        return False
    if catalog_id.startswith(ADMIN_CATALOG_PREFIX):
        return False
    return bool(_CATALOG_ID_RE.fullmatch(catalog_id))


def is_valid_segment(segment: object) -> bool:
    """Whether ``segment`` is already exactly what ``sanitize_segment``
    would produce for it (contracts.md §1).

    The honest definition of "a legal segment": a fixed point of the
    sanitizer. That rules out an empty segment, ``.``/``..``, a ``/``, any
    character outside the allowed class, a trailing newline, the substring
    ``..`` and anything over 200 characters, without restating any of those
    rules a second time where they could drift apart.
    """
    if not isinstance(segment, str) or not segment:
        return False
    return sanitize_segment(segment) == segment


def is_valid_published_catalog_id(catalog_id: object) -> bool:
    """Whether ``catalog_id`` is one this job may have published: a
    registry ID (``is_valid_catalog_id``) or an admin ``x-{stem}`` one
    (contracts.md §1). Used when re-checking a previous manifest, where
    both kinds legitimately appear."""
    if is_valid_catalog_id(catalog_id):
        return True
    if not isinstance(catalog_id, str) or not catalog_id.startswith(ADMIN_CATALOG_PREFIX):
        return False
    from .sources import is_valid_stem  # noqa: PLC0415 - avoids an import cycle

    return is_valid_stem(catalog_id[len(ADMIN_CATALOG_PREFIX) :])


def is_valid_id_path(value: object, *, min_segments: int = 2) -> bool:
    """Whether ``value`` is a published ID or style key this job could have
    produced (contracts.md §1): a first segment that is a valid catalog ID,
    then at least one more segment, every one of them a legal segment.

    This is what a tileset ID (``{catalog}/{collection path}`` plus an
    optional archive stem) and a style key
    (``{catalog}/{collection path}/{style ID}``) have in common.
    """
    if not isinstance(value, str):
        return False
    segments = value.split("/")
    if len(segments) < min_segments:
        return False
    if not is_valid_published_catalog_id(segments[0]):
        return False
    return all(is_valid_segment(segment) for segment in segments[1:])


def natural_key(candidate: TilesetCandidate) -> NaturalKey:
    """The ``(catalog, collection_id, archive URL)`` key used for ID stickiness."""
    return (candidate.catalog, candidate.collection_id, candidate.href)


def _avoid_numeric_triplet(tileset_id: str) -> str:
    """A tileset ID never ends in three all-digit segments, and (PR #19
    review, finding 2) never ends in a version-token-shaped segment
    either (``is_version_shaped_final_segment``) -- append ``-t`` if it
    would do either. The suffixed segment goes through the segment rule
    again, so it can never exceed 200 characters (contracts.md §1
    "Suffixes and reserved IDs").

    The version-token guard is what makes the gateway's versioned-route
    disambiguation (contracts.md §2) STRUCTURALLY safe rather than merely
    safe by convention: it can never see a live tileset whose own final
    segment, stripped off, collides with one of its sibling live tilesets'
    IDs by looking like a version token."""
    segments = tileset_id.split("/")
    is_numeric_triplet = len(segments) >= 3 and all(
        segment.isdigit() for segment in segments[-3:]
    )
    if is_numeric_triplet or is_version_shaped_final_segment(tileset_id):
        segments[-1] = sanitize_segment(f"{segments[-1]}-t")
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
    """Append ``-{n}`` to the last segment of ``tileset_id``.

    The suffixed segment is passed through ``sanitize_segment`` again
    (contracts.md §1 "Suffixes and reserved IDs"), so appending to a
    segment already at the 200-character cap yields a legal 200-character
    segment rather than a 202-character one. That re-cut keeps the hash of
    the full suffixed segment, so each ``n`` still produces a distinct,
    deterministic ID -- and the caller re-checks the result against the
    used set either way.
    """
    if "/" in tileset_id:
        prefix, last = tileset_id.rsplit("/", 1)
        bumped = f"{prefix}/{sanitize_segment(f'{last}-{n}')}"
    else:
        bumped = sanitize_segment(f"{tileset_id}-{n}")
    return _avoid_numeric_triplet(bumped)


def assign_tileset_ids(
    candidates: Sequence[TilesetCandidate],
    previous: Mapping[NaturalKey, str] | None = None,
    *,
    assignable: Collection[NaturalKey] | None = None,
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

    ``assignable`` (task-13 brief D1) restricts which candidates get an ID
    at all, without changing the shape of the IDs: contracts.md §7 says a
    tileset that has never been probed successfully "is not written
    anywhere", so a brand-new candidate whose first probe failed must not
    take part in collision resolution either -- it used to be able to claim
    an ID and push a *succeeding* candidate to a permanent ``-2``, since
    IDs are sticky for ever. Candidates outside ``assignable`` are still
    counted when deciding whether their collection has one archive or
    several, so excluding one does not silently change its sibling's ID
    shape from ``{catalog}/{collection path}/{archive stem}`` to
    ``{catalog}/{collection path}``. ``None`` (the default) assigns to
    every candidate.

    Raises ``ValueError`` if ``previous`` itself maps two distinct natural
    keys to the same tileset ID: that is a corrupt input, and guessing which
    natural key keeps it would be worse than stopping.

    Returns ``(assigned, warnings)`` where ``assigned`` maps each assignable
    candidate's natural key to its final tileset ID.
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
            if assignable is not None and key not in assignable:
                continue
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
