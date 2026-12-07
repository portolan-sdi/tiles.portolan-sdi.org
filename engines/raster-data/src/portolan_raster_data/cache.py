"""The bounded reader cache (task 6 brief; ``docs/contracts.md`` §17: "a
bounded LRU of ``DATASET_CACHE_SIZE`` (default 8) open readers, never
rio-tiler's or titiler's own unbounded cache; it is keyed by ``(read_url,
group, sel)`` and evicts on both count and a byte estimate").

Explicit and dependency-free (no ``cachetools``/``functools.lru_cache``):
``app.py``'s "zero file opens on a 404 path" tests assert on this cache's
own ``opens`` counter, which only this module can give them -- a stdlib
decorator cache would not expose one.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)

#: A conservative placeholder, not a measured figure: task 1 R5 measured
#: real per-store RSS up to 582 MB for a *process* holding several open
#: readers, not a per-reader byte estimate, so there is no single "right"
#: number here yet. Chosen to let ``DATASET_CACHE_SIZE`` (8) readers coexist
#: comfortably inside the smallest Lambda memory tier task 1 considered
#: (1,536 MB) with headroom for the read itself; revisit once a later task
#: measures real per-reader byte costs.
DEFAULT_MAX_BYTES = 512 * 1024 * 1024


@dataclass
class _Entry:
    reader: Any
    size_bytes: int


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

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def close_all(self) -> None:
        """Close and drop every cached reader -- app shutdown's job (and
        tests' own cleanup, so a reader never outlives the thread-pool
        worker that opened it all the way to interpreter shutdown, where
        closing it would raise for the same reason documented on
        ``_close``)."""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            self._close(entry.reader)

    def get_or_open(
        self, key: Hashable, opener: Callable[[], tuple[Any, int]]
    ) -> Any:
        """Return the cached reader for ``key``, or call ``opener()`` on a
        miss. ``opener`` must return ``(reader, size_bytes)``: the open
        reader and this implementation's own byte estimate for it (never
        inferred here -- a COG reader and a Zarr reader have nothing in
        common to estimate from)."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                self.hits += 1
                return entry.reader
            self.misses += 1

        reader, size_bytes = opener()
        with self._lock:
            self.opens += 1
            # Another thread may have raced this open and already inserted
            # the same key; keep the one already in the cache rather than
            # leak the one we just opened as an untracked duplicate.
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                self._close(reader)
                return existing.reader
            self._entries[key] = _Entry(reader=reader, size_bytes=size_bytes)
            self._entries.move_to_end(key)
            self._evict_if_needed()
        return reader

    def _evict_if_needed(self) -> None:
        total_bytes = sum(entry.size_bytes for entry in self._entries.values())
        while self._entries and (
            len(self._entries) > self.maxsize or total_bytes > self.max_bytes
        ):
            _, entry = self._entries.popitem(last=False)
            total_bytes -= entry.size_bytes
            self.evictions += 1
            self._close(entry.reader)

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
