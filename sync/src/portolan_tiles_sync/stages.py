"""Coarse per-stage wall-clock logging for the sync build (#50).

**Why this module exists.** Between 2026-12-13 20:04 UTC and this change,
every ``sync.yml`` run was killed by the job's own ``timeout-minutes``
mid-``build``, and the CI log showed *nothing* between uv's "Installed 43
packages" line and the cancel: no stage boundary, no count, no timing. The
build is a long sequence of networked steps (crawl, probe, mosaic scans,
styles, documents, write) and not one of them said when it started or how
long it took, so a run that died inside one of them was indistinguishable
from a run that died inside any other. Diagnosing the outage needed a
local reproduction precisely because the log carried no evidence at all.

``stage`` is the fix: one INFO line when a stage starts, one when it ends,
with elapsed seconds and whatever counts the caller knows. Deliberately
coarse -- a stage is a step an operator would name when asked "where is
the build spending its time", not a function call -- and deliberately
cheap: two ``logger.info`` calls and one ``time.monotonic`` subtraction,
which costs nothing measurable against a stage whose unit of work is an
HTTPS round trip.

Two properties the CI outage made non-negotiable:

* **A stage logs its end even when it raises.** The interesting run is the
  one that failed, and a ``finally`` is what makes the last line in the
  log the stage that was still running when the job was cancelled. (A
  SIGKILL from the runner's own timeout cannot be caught at all -- which
  is exactly why the START line matters as much as the END one: an
  unmatched "stage ... start" is the signature of a stage that never
  finished.)
* **Nothing here is buffered away.** ``logging`` writes to stderr, which
  Python line-buffers when it is a pipe (unlike stdout, which it
  block-buffers in 8 KiB chunks -- the reason every ``print`` in
  ``cli.py`` vanished from the cancelled runs' logs). ``sync.yml`` also
  sets ``PYTHONUNBUFFERED=1`` so the ``print`` side is live too; the two
  together are what make a future timeout diagnosable from the log alone.

Field values are formatted, never ``repr``-ed, and callers pass counts and
ids they already hold -- no publisher-supplied text goes through here, so
there is nothing for ``guard.item_hint`` to sanitize.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)


def _fields(fields: dict[str, object]) -> str:
    """``" k=v k2=v2"``, or ``""`` for no fields -- a leading space so a
    caller can concatenate it straight onto a message."""
    if not fields:
        return ""
    return " " + " ".join(f"{key}={value}" for key, value in fields.items())


@contextmanager
def stage(name: str, **fields: object) -> Iterator[dict[str, object]]:
    """Log ``name``'s start and end, with elapsed seconds.

    Yields a mutable dict of fields: a stage that only learns its own
    counts while it runs (how many candidates it found, how many it
    built) assigns into it, and the END line carries them. Fields passed
    as keyword arguments are logged on BOTH lines, so the START line
    already says how much work the stage is about to do when the caller
    knows it up front.

    Used around a whole step, never around one item -- that is
    ``guard.item_guard``'s job, and the two are complementary: the guard
    keeps one item's failure from ending the run, this says which step
    the run was in.
    """
    extra: dict[str, object] = dict(fields)
    logger.info("stage %s start%s", name, _fields(extra))
    started = time.monotonic()
    try:
        yield extra
    finally:
        logger.info(
            "stage %s end elapsed=%.1fs%s", name, time.monotonic() - started, _fields(extra)
        )
