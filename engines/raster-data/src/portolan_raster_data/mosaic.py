"""Serving a ``kind: "cog-mosaic"`` record (task-17 brief; ``docs/
contracts.md`` §17/§18): fetching and caching the record's own
``mosaic.json`` document (the same public document ``sync`` wrote,
fetched the same way ``manifest.py`` fetches ``manifest/raster.json``
itself -- "fetched and cached like the manifest"), then looking a
requested tile's own ancestor quadkey up in it.

A mosaic's item index is never consulted below its own floor, which
``sync``'s ``mosaics.mosaic_minzoom`` guarantees is at least the
document's ``quadkey_zoom``: ``app.py`` either answered 204 there
(contracts.md §18's kind-agnostic minzoom gate) or, since #40, handed
the request to the record's own overview COG instead (§17's "Overview
fallback", whose switch zoom IS that floor). So the only lookup this
module ever needs is the ANCESTOR one: shift the requested tile's
``x``/``y`` right by ``z - quadkey_zoom`` bits. A descendant-quadkey
union (for a request coarser than the index itself) is never implemented
-- and ``quadkey_for_tile`` returning ``None`` for ``z < quadkey_zoom``
keeps that unreachable case a 204 (an empty href list) rather than a
wrong answer, whatever a future record's zoom fields say.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from threading import Lock
from typing import Any

from .manifest import fetch_url

#: task-17 brief (the engine's own constant, parenthetically named in
#: §17/§18's own text): at most this many of a quadkey's own item hrefs
#: are ever read for one tile, first-wins by the document's own order.
MAX_MOSAIC_ASSETS_PER_TILE = 8

#: How many distinct mosaic documents this process keeps cached at once.
#: There are at most a handful of ``cog-mosaic`` records in this phase
#: (three catalogs), so this is generous headroom, not a tight budget --
#: unlike ``cache.ReaderCache``, which bounds a much larger, per-dataset
#: population.
DEFAULT_MOSAIC_CACHE_SIZE = 32

#: How long a cached mosaic document is trusted before the next request
#: against it re-fetches. A mosaic document is written at most once a
#: sync run (nightly); this only bounds how stale a long-lived container
#: can get, never a per-request cost in the common case.
DEFAULT_MOSAIC_TTL_S = 300.0


def quadkey_for_tile(x: int, y: int, z: int, quadkey_zoom: int) -> str | None:
    """The quadkey at ``quadkey_zoom`` that CONTAINS WebMercator tile
    ``(x, y, z)`` -- ``None`` when ``z < quadkey_zoom`` (a request coarser
    than the index itself; see module docstring)."""
    if z < quadkey_zoom:
        return None
    shift = z - quadkey_zoom
    ancestor_x, ancestor_y = x >> shift, y >> shift
    digits: list[str] = []
    for i in range(quadkey_zoom, 0, -1):
        mask = 1 << (i - 1)
        digit = (1 if ancestor_x & mask else 0) + (2 if ancestor_y & mask else 0)
        digits.append(str(digit))
    return "".join(digits)


def hrefs_for_tile(mosaic_doc: Mapping[str, Any], x: int, y: int, z: int) -> list[str]:
    """The (possibly empty) ordered list of item hrefs covering tile
    ``(x, y, z)``, truncated to ``MAX_MOSAIC_ASSETS_PER_TILE`` -- first-
    wins order preserved exactly as the document wrote it.

    ``tiles``'s own lists hold small integer indices into the document's
    own ``items`` array, not hrefs directly (``sync``'s own
    ``mosaics.py`` module docstring has the full reasoning: writing every
    item's href out once per quadkey it overlaps, rather than once total,
    measured 4-10x over ``documents.MAX_DOCUMENT_BYTES`` for every one of
    this phase's three real target collections)."""
    quadkey_zoom = mosaic_doc.get("quadkey_zoom")
    if not isinstance(quadkey_zoom, int):
        return []
    key = quadkey_for_tile(x, y, z, quadkey_zoom)
    if key is None:
        return []
    tiles = mosaic_doc.get("tiles")
    items = mosaic_doc.get("items")
    if not isinstance(tiles, Mapping) or not isinstance(items, list):
        return []
    indices = tiles.get(key)
    if not isinstance(indices, list):
        return []
    hrefs: list[str] = []
    for index in indices[:MAX_MOSAIC_ASSETS_PER_TILE]:
        if isinstance(index, int) and 0 <= index < len(items) and isinstance(items[index], str):
            hrefs.append(items[index])
    return hrefs


class MosaicCache:
    """A small, bounded, per-URL cache of parsed mosaic documents.

    "Last good copy wins" (the same rule ``manifest.ManifestStore``
    applies to ``manifest/raster.json``): a refresh failure for a URL
    that has already loaded successfully once leaves that stale copy in
    place rather than failing the request; only a URL that has NEVER
    loaded successfully returns ``None`` (the caller's 502 case)."""

    def __init__(
        self,
        *,
        maxsize: int = DEFAULT_MOSAIC_CACHE_SIZE,
        ttl_s: float = DEFAULT_MOSAIC_TTL_S,
        fetch: Any = fetch_url,
    ) -> None:
        self._maxsize = maxsize
        self._ttl_s = ttl_s
        self._fetch = fetch
        self._lock = Lock()
        self._docs: dict[str, Mapping[str, Any]] = {}
        self._fetched_at: dict[str, float] = {}

    def get_or_fetch(self, url: str) -> Mapping[str, Any] | None:
        with self._lock:
            cached = self._docs.get(url)
            fetched_at = self._fetched_at.get(url, 0.0)
        now = time.monotonic()
        if cached is not None and (now - fetched_at) < self._ttl_s:
            return cached

        try:
            raw = self._fetch(url)
            parsed = json.loads(raw)
            if not isinstance(parsed, Mapping):
                raise ValueError("mosaic document is not a JSON object")
        except Exception:
            # Keep serving the stale copy (if any) rather than fail a
            # request over a transient refresh error -- same rule as
            # ``ManifestStore.refresh``. Still re-tries every call while
            # stale, deliberately: there is no background refresh loop
            # for a mosaic document, only this on-demand one.
            return cached

        with self._lock:
            self._docs[url] = parsed
            self._fetched_at[url] = now
            if len(self._docs) > self._maxsize:
                oldest_url = min(self._fetched_at, key=self._fetched_at.get)
                self._docs.pop(oldest_url, None)
                self._fetched_at.pop(oldest_url, None)
        return parsed
