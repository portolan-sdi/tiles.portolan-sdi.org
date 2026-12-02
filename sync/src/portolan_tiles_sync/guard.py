"""One shape for "no single item may abort the run" (contracts.md §8).

The sync job is a batch over thousands of publisher-supplied items: a
registry row, a collection, an archive probe result, a style, a catalog's
index, a catalog's page, a tileset's TileJSON, one file written into the
output tree. Four rounds of review fixed one abort at a time -- a
``TypeError`` from ``"; ".join``, an ``AttributeError`` from a non-dict
``original``, a ``RecursionError`` from a deeply nested one -- and each
round the next reviewer found another. The real gap was never any single
call: it was that a failure in ONE item was allowed to end the whole run.

``item_guard`` is the structural answer. It wraps a per-item loop body, so
what a failure costs is one row, one collection, one catalog or one file,
and the run carries on and reports it. Deliberately narrow:

* It goes around the body of a per-item loop, never around a whole step.
  A guard around a step would hide which item failed and would skip the
  items after it, which is the behaviour it exists to prevent.
* ``KeyboardInterrupt`` and ``SystemExit`` are ``BaseException``, not
  ``Exception``, so they are never caught and an operator can always stop
  a run. ``RecursionError`` *is* an ``Exception`` and is caught, which is
  the point for a maliciously nested document.
* ``reraise`` names the exceptions a caller must not have swallowed --
  ``documents.DocumentTooLargeError`` is the one in this package: it means
  the tree would be unpublishable, which is a run-level decision, not one
  item's problem.
* The warning names the item KIND and a sanitized id, never the raw one
  and never the exception's message (which may quote publisher text). The
  exception type is the one part that is always safe to name and is what
  an operator needs to tell a parse failure from a bug.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager

from . import sanitize

logger = logging.getLogger(__name__)

#: How much of an item's id a warning may show.
MAX_ID_HINT = 100

#: contracts.md §6 / fix round 2, M2: "keep the list bounded: at most 200
#: entries per warning kind followed by one '... and N more of this kind'
#: line". A per-item loop is homogeneous in ``kind`` (every call in it
#: passes the same string), so bounding by kind means bounding each loop's
#: own ``counts`` dict, not the run's combined warnings list as a whole.
MAX_WARNINGS_PER_KIND = 200


def item_hint(item_id: object) -> str:
    """A short, safe-to-echo form of an item's id: control characters, lone
    surrogates and bidi overrides stripped, cut to 100 characters."""
    text = item_id if isinstance(item_id, str) else str(item_id)
    return sanitize.display_text(text, MAX_ID_HINT)


def failure_warning(kind: str, item_id: object, exc: BaseException) -> str:
    """The warning text a guarded failure produces."""
    return (
        f"{kind} {item_hint(item_id)!r} skipped: unexpected "
        f"{type(exc).__name__} while processing it"
    )


@contextmanager
def item_guard(
    kind: str,
    item_id: object,
    warnings: list[str],
    *,
    reraise: tuple[type[BaseException], ...] = (),
    skipped: list[str] | None = None,
    key: str | None = None,
    counts: MutableMapping[str, int] | None = None,
    limit: int = MAX_WARNINGS_PER_KIND,
) -> Iterator[None]:
    """Run one item's work; turn any ``Exception`` from it into a warning.

    ``kind`` is the item kind ("collection", "tileset", "catalog page", …),
    ``item_id`` its id (shown sanitized), ``warnings`` the run's warning
    list. Exceptions listed in ``reraise`` propagate untouched; an empty
    tuple -- the default -- never matches anything.

    ``skipped`` (contracts.md §6, fix round 2 M2): when given, a failure
    also appends the site-bucket KEY the item would have been written at
    -- ``key`` if given, else ``item_id`` -- to this list. Only a per-item
    loop that is attempting a WRITE passes this; a loop that merely builds
    a candidate (a registry row, a collection) never does, since an item
    dropped at intake never had a key to write in the first place.

    ``counts`` (same finding): when given, bounds how many of THIS kind's
    warnings land in ``warnings`` -- the loop's own local dict, since one
    per-item loop is homogeneous in ``kind``. Past ``limit`` the warning is
    suppressed (only counted); call ``finish_counts`` once after the loop
    to append the single "... and N more" line for any kind that overflowed.
    """
    try:
        yield
    except reraise:
        raise
    except Exception as exc:  # noqa: BLE001 - one item's failure is a warning.
        logger.exception("unexpected error processing %s %r", kind, item_hint(item_id))
        if skipped is not None:
            skipped.append(key if key is not None else item_hint(item_id))
        if counts is None:
            warnings.append(failure_warning(kind, item_id, exc))
            return
        counts[kind] = counts.get(kind, 0) + 1
        if counts[kind] <= limit:
            warnings.append(failure_warning(kind, item_id, exc))


def finish_counts(
    counts: Mapping[str, int], warnings: list[str], *, limit: int = MAX_WARNINGS_PER_KIND
) -> None:
    """After a per-item loop that passed ``counts`` to every ``item_guard``
    call: append one "... and N more of this kind" line for any kind whose
    count overflowed ``limit`` (contracts.md §6, fix round 2 M2) -- so a run
    with 5,000 guarded failures of one kind contributes 201 lines, not
    5,000."""
    for kind, count in counts.items():
        if count > limit:
            warnings.append(f"... and {count - limit} more {kind!r} warnings of this kind")
