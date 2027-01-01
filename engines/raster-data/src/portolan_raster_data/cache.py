"""The bounded reader cache (task 6 brief; ``docs/contracts.md`` §17: "a
bounded LRU of ``DATASET_CACHE_SIZE`` (default 32) open readers, never
rio-tiler's or titiler's own unbounded cache; it is keyed by ``(read_url,
group, sel)`` and evicts on both count and a byte estimate").

Explicit and dependency-free (no ``cachetools``/``functools.lru_cache``):
``app.py``'s "zero file opens on a 404 path" tests assert on this cache's
own ``opens`` counter, which only this module can give them -- a stdlib
decorator cache would not expose one.

Every cached reader also gets its own per-entry ``threading.Lock``
(review round 1, C1): ``rasterio``'s reader objects default
``thread_safe=False`` and this cache's whole premise -- share one reader
across concurrent requests for the same dataset -- is exactly what makes
calling ``.tile()`` (or any other reader method) from two worker threads
at once a real hazard, not a theoretical one. ``get_or_open`` hands back
``(reader, lock)``; a caller must hold that lock for every use of the
reader, not only around opening/closing it.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)

#: A conservative placeholder, not a measured figure: task 1 R5 measured
#: real per-store RSS up to 582 MB for a *process* holding several open
#: readers, not a per-reader byte estimate, so there is no single "right"
#: number here yet. Chosen to let ``DATASET_CACHE_SIZE`` (32 since #111's
#: review; 8 before it) COG readers coexist
#: comfortably inside the smallest Lambda memory tier task 1 considered
#: (1,536 MB) with headroom for the read itself; revisit once a later task
#: measures real per-reader byte costs.
#:
#: Task 8 brief, step 3: this number bounds the *cache*'s own eviction, not
#: a single read. Task 1 R4(b) confirmed partial shard reads do NOT work --
#: a tile read against a sharded Zarr store pays for close to the whole
#: outer shard every time (FTW features: 57-59 MB/tile, nearly one whole
#: 64 MiB/band shard; the Italy store's level 0, reached only at z18, has
#: shards up to roughly 1 GiB per the brief's own figure). That single-read
#: worst case is the real memory floor for the *process* (Task 11's
#: ``rasterDataMemoryMb`` default must cover it), independent of this
#: cache's own ``maxsize``/``max_bytes`` bookkeeping, which this placeholder
#: still governs unchanged.
DEFAULT_MAX_BYTES = 512 * 1024 * 1024


@dataclass
class _Entry:
    reader: Any
    size_bytes: int
    #: One lock per cache entry, created once when the entry is first
    #: inserted and handed back, as the *same object*, on every later hit
    #: for that key -- never a fresh lock per call (that would protect
    #: nothing).
    lock: Lock = field(default_factory=Lock)


class ReaderCache:
    """A bounded LRU of open dataset readers, evicting on count
    (``maxsize``) and on a byte estimate (``max_bytes``), whichever is hit
    first. Never opened implicitly: a cache miss only ever opens a reader
    through the ``opener`` a caller passes to ``get_or_open`` -- the
    "zero file opens" tests rely on this by never calling ``get_or_open``
    at all on a path that 404s before reaching it."""

    def __init__(self, maxsize: int, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        if maxsize <= 0:
            raise ValueError(f"maxsize must be positive, got {maxsize}")
        if max_bytes <= 0:
            raise ValueError(f"max_bytes must be positive, got {max_bytes}")
        self.maxsize = maxsize
        self.max_bytes = max_bytes
        self._entries: OrderedDict[Hashable, _Entry] = OrderedDict()
        self._lock = Lock()
        self.hits = 0
        self.misses = 0
        self.opens = 0
        self.evictions = 0
        #: Incremented by ``poison`` only -- a distinct counter from
        #: ``evictions`` because a timeout-triggered drop is a different
        #: event than an ordinary LRU/byte eviction, even though both
        #: remove an entry (review round 1, I5).
        self.timeouts = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def close_all(self) -> None:
        """Close and drop every cached reader -- app shutdown's job (and
        tests' own cleanup, so a reader never outlives the thread-pool
        worker that opened it all the way to interpreter shutdown, where
        closing it would raise for the same reason documented on
        ``_close``). Same ordering as eviction (review round 2, C1
        continued): drop every entry under ``self._lock``, release it,
        then close each one under its own entry lock -- never close while
        still holding ``self._lock``."""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            with entry.lock:
                self._close(entry.reader)

    def get_or_open(
        self, key: Hashable, opener: Callable[[], tuple[Any, int]]
    ) -> tuple[Any, Lock]:
        """Return ``(reader, lock)`` for ``key``, opening it via
        ``opener()`` on a miss. ``opener`` must return ``(reader,
        size_bytes)``: the open reader and this implementation's own byte
        estimate for it (never inferred here -- a COG reader and a Zarr
        reader have nothing in common to estimate from). ``lock`` is the
        same object on every call for the same key, live or evicted-and-
        reopened (a reopen always gets a fresh lock for the fresh entry);
        a caller must hold it for every use of ``reader``, not just around
        opening it."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                self.hits += 1
                return entry.reader, entry.lock
            self.misses += 1

        reader, size_bytes = opener()
        with self._lock:
            self.opens += 1
            # Another thread may have raced this open and already inserted
            # the same key; keep the one already in the cache rather than
            # leak the one we just opened as an untracked duplicate. Safe
            # to close `reader` directly, with no entry lock: it was never
            # inserted into the cache, so nothing else can hold a
            # reference to it yet.
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                self._close(reader)
                return existing.reader, existing.lock
            entry = _Entry(reader=reader, size_bytes=size_bytes)
            self._entries[key] = entry
            self._entries.move_to_end(key)
            to_close = self._pop_evictable()
        # Closing happens *after* releasing `self._lock`, one entry's own
        # lock at a time (review round 2, C1 continued -- see
        # `_pop_evictable`'s own docstring for why).
        for evicted in to_close:
            with evicted.lock:
                self._close(evicted.reader)
        return reader, entry.lock

    def poison(self, key: Hashable) -> bool:
        """Drop ``key`` from the cache without closing its reader -- the
        timeout path (review round 1, I5): when a read against this entry
        exceeds ``TILE_TIMEOUT_S``, the only thing that gave up is
        ``asyncio.wait_for``'s *await*; the underlying blocking read keeps
        running on its thread-pool worker regardless, quite possibly still
        holding this entry's own lock. Forcibly closing the reader here
        would mean closing it out from under that still-running read --
        exactly the cross-thread-concurrent-use hazard this cache's own
        per-entry locking (C1) exists to prevent, not something to
        reintroduce from the eviction side. So this only ever stops a
        *future* request from reusing a reader that may be stuck or left
        in a bad state; the one accepted residual is that reader's handle
        leaking until its stuck worker thread eventually returns (or the
        process exits) -- a bounded cost, not one safely removable without
        the hazard back. Returns whether an entry was actually present."""
        with self._lock:
            removed = self._entries.pop(key, None) is not None
            if removed:
                self.timeouts += 1
            return removed

    def _pop_evictable(self) -> list[_Entry]:
        """Must be called while already holding ``self._lock``. Pops and
        returns the entries (oldest first) that ``maxsize``/``max_bytes``
        say must go -- but never closes them here: a reader can be shared
        with (and mid-``.tile()`` inside) another thread holding its own
        entry lock, and closing it while still under ``self._lock`` (the
        original review round 1 fix for C1) meant eviction and poisoning
        were safe from each other but ordinary LRU/byte eviction could
        still close a reader out from under a concurrent reader -- the
        reviewer reproduced this directly (review round 2). The caller
        must release ``self._lock`` first, then close each returned entry
        under *its own* lock -- never both locks held at once (that
        ordering, cache lock then nothing while holding an entry lock, is
        what a request handler also follows in ``app.py``, so there is no
        way for the two to deadlock on each other)."""
        popped: list[_Entry] = []
        total_bytes = sum(entry.size_bytes for entry in self._entries.values())
        while self._entries and (
            len(self._entries) > self.maxsize or total_bytes > self.max_bytes
        ):
            _, entry = self._entries.popitem(last=False)
            total_bytes -= entry.size_bytes
            self.evictions += 1
            popped.append(entry)
        return popped

    @staticmethod
    def _close(reader: Any) -> None:
        closer = getattr(reader, "close", None)
        if not callable(closer):
            return
        try:
            closer()
        except Exception:
            # Best-effort: a rasterio reader whose read built a WarpedVRT
            # ties its close-time GDAL env teardown to the specific OS
            # thread that opened it (confirmed locally -- open+read on a
            # thread-pool worker, close from a different thread, raises
            # ``rasterio.errors.EnvError: No GDAL environment exists``
            # even with no env scoping of our own in the way). Eviction
            # can legitimately run on a different pool thread than the one
            # that opened a given reader, so this is expected, not a bug
            # to chase here (deep reader-lifecycle/threading fixes belong
            # to a later task); never let it crash a request or leak into
            # a response -- same "never crash the worker" discipline as
            # the read path itself.
            logger.warning("closing an evicted reader failed", exc_info=True)
