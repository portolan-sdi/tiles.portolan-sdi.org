"""Serving a ``kind: "cog-mosaic"`` record (task-17 brief; ``docs/
contracts.md`` §17/§18): fetching and caching the record's own
``mosaic.json`` document (the same document ``sync`` wrote, fetched the
same way ``manifest.py`` fetches ``manifest/raster.json`` itself --
"fetched and cached like the manifest"), then looking a requested tile's
own ancestor quadkey up in it.

A mosaic's item index is never consulted below its own floor, which
``sync``'s ``mosaics.mosaic_minzoom`` guarantees is at least the
document's ``quadkey_zoom``: ``app.py`` either answered 204 there
(contracts.md §18's kind-agnostic minzoom gate) or, since #40, handed
the request to the record's own overview COG instead (§17's "Overview
fallback", whose switch zoom IS that floor -- that swap replaces the
record with a plain ``kind: "cog"`` one before any render path runs, so
the overview is served without fetching the root or any shard of this
module's own documents). Nor is it consulted above the record's own
``maxzoom`` (#40's GSD-derived ceiling: a 204 in ``tile()`` before any
fetch). So the only lookup this module ever needs is the ANCESTOR one:
shift the requested tile's ``x``/``y`` right by ``z - quadkey_zoom``
bits. A descendant-quadkey union (for a request coarser than the index
itself) is never implemented -- and ``quadkey_for_tile`` returning
``None`` for ``z < quadkey_zoom`` keeps that unreachable case a 204 (an
empty href list) rather than a wrong answer, whatever a future record's
zoom fields say.

**Sharded documents (#42, #36 G5).** ``sync`` now publishes a mosaic as
a small ROOT document at the record's own ``read_url`` plus one SHARD per
quadkey prefix at ``{root without .json}/{prefix}.json``, so the
national case fits the 8 MiB per-document cap and one tile request pulls
one shard rather than a whole multi-megabyte index. ``resolve_hrefs``
is the single entry point for that: root first (cached, tiny), then the
one shard the tile's own ancestor quadkey falls in (cached per shard,
"last good copy wins" per URL exactly as before). The root's own
``shards`` list means a tile outside the mosaic's coverage costs NO
fetch at all -- the common case for any continental mosaic, where most
of the world's tiles name a prefix that was never written.

**Backward compatibility, deliberately kept (#42).** A root document
whose ``prefix_len`` is absent, or is anything other than a positive
integer, is read as a pre-#42 MONOLITHIC document: its own
``items``/``tiles`` are used directly, exactly as before. Rollout
order here is image-then-sync (an engine image ships ahead of the sync
run that rewrites documents), and the published documents of three live
mosaics would otherwise 404 their way to a blank map for a day. The
field's VALUE is the discriminator rather than a schema version because
it is the one value the sharded reader actually needs: no usable
``prefix_len``, no shard to find. The compatibility path is expected to
go cold after the first full sync and can be dropped once no monolithic
document remains in the bucket.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from threading import Lock
from typing import Any

from .manifest import fetch_url

logger = logging.getLogger(__name__)

#: task-17 brief (the engine's own constant, parenthetically named in
#: §17/§18's own text): at most this many of a quadkey's own ITEMS are
#: ever read for one tile, first-wins by the document's own order.
#:
#: It counts ITEMS, not hrefs (task-8 brief, multi-asset RGB mosaics).
#: For a single-asset mosaic -- every mosaic this service published
#: before band groups existed -- the two are the same number. For a
#: band group they are not: an 8-HREF cap over a three-band group would
#: admit 2.67 items and thin a tile's coverage silently, which is the
#: design's named anti-goal. One item therefore costs N ranged reads
#: (one per band) rather than one, and this bound is on the FAN-OUT of
#: distinct datasets, not on the read count (contracts.md §17).
MAX_MOSAIC_ITEMS_PER_TILE = 8

#: How many mosaic documents this process keeps cached at once -- root
#: documents AND shards share one cache, keyed by URL.
#:
#: Raised from 32 to this with #42's sharding: a mosaic is no longer one
#: document but a root plus one shard per quadkey prefix a container
#: actually serves, so a single continental mosaic can legitimately hold
#: a few dozen entries. Still a generous bound rather than a tight budget
#: (a shard is at most ``mosaics.MOSAIC_SHARD_TARGET_BYTES``, 4 MiB, and
#: a container only ever touches the prefixes its own requests land in),
#: and still far smaller than ``cache.ReaderCache``'s per-dataset
#: population. Eviction is true LRU (least-recently-USED, not
#: least-recently-fetched -- see ``MosaicCache``), so a hot entry (e.g.
#: a temporal record's default-step root, hit on every request) survives
#: a cold one that merely happened to be fetched more recently.
#:
#: Deliberately kept BELOW ``sync``'s own
#: ``documents.MAX_STEPS_PER_RASTER`` (400, a single raster record's own
#: cap on distinct step documents): a wide stepped record can expose up
#: to 400 root documents alone, before counting a single shard, so this
#: bound is sized to still exercise eviction rather than to fit every
#: step of the widest record at once. Raising it needs real memory
#: measurements this change does not make; guessing a larger number is
#: worse than leaving it.
DEFAULT_MOSAIC_CACHE_SIZE = 256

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


def hrefs_for_tile(
    mosaic_doc: Mapping[str, Any],
    x: int,
    y: int,
    z: int,
    *,
    quadkey_zoom: int | None = None,
    assets: list[str] | None = None,
) -> list[tuple[str, ...]]:
    """The (possibly empty) ordered list of item GROUPS covering tile
    ``(x, y, z)``, truncated to ``MAX_MOSAIC_ITEMS_PER_TILE`` -- first-
    wins order preserved exactly as the document wrote it.

    One group is one ITEM: the ordered tuple of every band's href for
    that item. A single-asset document (``items`` a flat href list --
    every mosaic this service published before band groups existed)
    yields 1-TUPLES, so the shape every caller sees is uniform and no
    caller has to branch on the document's own shape. What a multi-band
    tuple then renders as is the stacking caller's business, not this
    module's.

    ``mosaic_doc`` is either a whole pre-#42 monolithic document or one
    #42 SHARD (both carry the same ``quadkey_zoom``/``items``/``tiles``
    triple; a shard's ``tiles`` just holds the quadkeys of one prefix and
    its ``items`` only their hrefs, indexed shard-locally).
    ``quadkey_zoom`` overrides the document's own field, for a shard that
    carries none -- the root's value is authoritative there, and
    ``assets`` plays exactly that role for the band order.

    ``tiles``'s own lists hold small integer indices into the document's
    own ``items`` array, not hrefs directly (``sync``'s own
    ``mosaics.py`` module docstring has the full reasoning: writing every
    item's href out once per quadkey it overlaps, rather than once total,
    measured 4-10x over ``documents.MAX_DOCUMENT_BYTES`` for every one of
    this phase's three real target collections).

    **Band groups (task-8 brief, contracts.md §8).** ``items`` is
    polymorphic, exactly as ``sync`` writes it: a flat ``list[str]``, or
    a dict of EQUAL-LENGTH per-band href arrays keyed by asset key, with
    a sibling ``assets`` naming the band order (carried on the root AND
    on every shard, so a shard is readable alone). ONE index addresses
    the same position of every band array at once, so ``items[assets[n]]
    [i]`` is band ``n`` of item ``i`` -- which is why the lookup below
    is by band NAME at one shared index, never by position in the
    ``items`` dict and never re-sorted.

    Every shape ``sync`` does not write is rejected the way this
    function has always rejected a malformed document: an EMPTY list
    (the caller's 204), never an exception out of a request, and never a
    half-built group whose bands belong to different items. A document
    whose per-band arrays are ragged, whose ``assets`` is missing/empty/
    not a list of strings, whose ``assets`` names a band the arrays do
    not carry, or which crosses the two shapes (an ``assets`` beside a
    flat ``items``) is refused WHOLE, because in each the shared index
    cannot be trusted at all. A single item whose own band is not a
    string is skipped whole, exactly as the flat path has always skipped
    a non-string entry -- serving the bands that ARE present would
    change which band is which for the rest of the tuple."""
    if quadkey_zoom is None:
        quadkey_zoom = mosaic_doc.get("quadkey_zoom")
    if not isinstance(quadkey_zoom, int):
        return []
    key = quadkey_for_tile(x, y, z, quadkey_zoom)
    if key is None:
        return []
    tiles = mosaic_doc.get("tiles")
    items = mosaic_doc.get("items")
    if not isinstance(tiles, Mapping):
        return []
    if assets is None:
        assets = mosaic_doc.get("assets")
    band_keys: tuple[str, ...] | None = None
    if isinstance(items, Mapping) or assets is not None:
        # A band group, or something claiming to be one. ``_band_keys``
        # refusing it means no shared index here can be trusted -- that
        # includes the two shapes crossed (an ``assets`` beside a flat
        # ``items``), which this build never wrote either.
        band_keys = _band_keys(items, assets)
        if band_keys is None:
            return []
    elif not isinstance(items, list):
        return []
    indices = tiles.get(key)
    if not isinstance(indices, list):
        return []
    groups: list[tuple[str, ...]] = []
    if len(indices) > MAX_MOSAIC_ITEMS_PER_TILE:
        # Review of #111: the cap silently thinned a tile's coverage, with
        # no way for an operator to tell "this quadkey is genuinely sparse"
        # from "this quadkey has 40 items and we read 8 of them". 17 names
        # the thinning as a real risk for dense collections, so it is at
        # least countable in the logs rather than invisible.
        logger.info(
            "mosaic tile %d/%d/%d: %d items cover this quadkey, reading the "
            "first %d (MAX_MOSAIC_ITEMS_PER_TILE)",
            z,
            x,
            y,
            len(indices),
            MAX_MOSAIC_ITEMS_PER_TILE,
        )
    # Truncate BEFORE materialising the tuples, so the cap counts items
    # whatever a group's band count is (``MAX_MOSAIC_ITEMS_PER_TILE``).
    for index in indices[:MAX_MOSAIC_ITEMS_PER_TILE]:
        if not isinstance(index, int) or index < 0:
            continue
        if band_keys is None:
            if index < len(items) and isinstance(items[index], str):
                groups.append((items[index],))
            continue
        group = tuple(
            items[band_key][index]
            for band_key in band_keys
            if index < len(items[band_key]) and isinstance(items[band_key][index], str)
        )
        if len(group) == len(band_keys):
            groups.append(group)
    return groups


def _band_keys(items: Any, assets: list[str] | None) -> tuple[str, ...] | None:
    """``assets`` as a validated band order for an object-shaped
    ``items``, or ``None`` for anything that is not a usable band group
    (a flat ``items``, or a shape this build never wrote).

    Structural, and deliberately cheap: it is the whole per-request
    verification of a band-group document, run once per lookup over the
    handful of band keys a group holds -- never once per item, and never
    a re-parse of the arrays themselves (the parsed document is what
    ``MosaicCache`` caches, exactly as for a flat one)."""
    if not isinstance(items, Mapping):
        return None
    if not isinstance(assets, list) or not assets:
        return None
    if not all(isinstance(key, str) for key in assets):
        return None
    # A repeated band key leaves what a tuple position MEANS ambiguous,
    # and nothing ``sync`` writes repeats one (``mosaic_for``'s group is
    # a de-duplicated key order) -- refused rather than resolved twice.
    if len(set(assets)) != len(assets):
        return None
    arrays = [items.get(key) for key in assets]
    if not all(isinstance(array, list) for array in arrays):
        return None
    # Equal-length arrays are what makes ONE shared ``tiles`` index
    # legitimate; ragged ones would serve one item's red with another's
    # green, so they are refused rather than truncated to the shortest.
    if len({len(array) for array in arrays}) != 1:
        return None
    return tuple(assets)


class MosaicCache:
    """A small, bounded, per-URL cache of parsed mosaic documents.

    "Last good copy wins" (the same rule ``manifest.ManifestStore``
    applies to ``manifest/raster.json``): a refresh failure for a URL
    that has already loaded successfully once leaves that stale copy in
    place rather than failing the request; only a URL that has NEVER
    loaded successfully returns ``None`` (the caller's 502 case). Since
    #42 the population is root documents AND shards, each keyed by its
    own URL and each with its own copy of that rule -- a shard whose
    refresh fails keeps serving while its root refreshes fine, and vice
    versa.

    Eviction is LRU by USE, not by fetch time: ``_fetched_at`` tracks
    only "when was this URL last FETCHED" (the TTL check below), while a
    separate ``_last_used`` mapping tracks "when was this URL last
    RETURNED to a caller" (a fresh hit, a fresh fetch, or a stale-copy
    fallback that actually returned a document) and is what eviction
    picks the minimum of. Conflating the two would make a hot entry that
    is hit constantly but fetched only once (the common case for a
    nightly-refreshed document) look exactly as evictable as a cold one
    that happened to be fetched moments ago -- which is the bug this
    class used to have."""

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
        #: "Last USED" (a hit, a fresh fetch, or a stale-copy fallback
        #: that returned a document), kept separate from ``_fetched_at``
        #: so TTL ("last fetched") and eviction ("last used") never
        #: conflate -- see the class docstring. Always popped alongside
        #: ``_docs``/``_fetched_at`` on eviction, so it can never outgrow
        #: ``_maxsize`` either.
        self._last_used: dict[str, float] = {}
        #: Fetch ATTEMPTS (not successes), the same role ``cache.
        #: ReaderCache.opens`` plays for datasets: the "no shard fetch at
        #: all" tests assert on this, and a failed attempt counts --
        #: counting successes only would let a doomed fetch hide.
        self.fetches = 0

    def get_or_fetch(self, url: str) -> Mapping[str, Any] | None:
        with self._lock:
            cached = self._docs.get(url)
            fetched_at = self._fetched_at.get(url, 0.0)
        now = time.monotonic()
        if cached is not None and (now - fetched_at) < self._ttl_s:
            with self._lock:
                self._last_used[url] = now
            return cached

        try:
            with self._lock:
                self.fetches += 1
            raw = self._fetch(url)
            parsed = json.loads(raw)
            if not isinstance(parsed, Mapping):
                raise ValueError("mosaic document is not a JSON object")
        except Exception:
            # Keep serving the stale copy (if any) rather than fail a
            # request over a transient refresh error -- same rule as
            # ``ManifestStore.refresh``. Still re-tries every call while
            # stale, deliberately: there is no background refresh loop
            # for a mosaic document, only this on-demand one. Counts as
            # a use for recency too, but only when a document is
            # actually handed back -- a URL that has never loaded
            # successfully (``cached is None``) touches no dict here.
            if cached is not None:
                with self._lock:
                    self._last_used[url] = now
            return cached

        with self._lock:
            self._docs[url] = parsed
            self._fetched_at[url] = now
            self._last_used[url] = now
            if len(self._docs) > self._maxsize:
                oldest_url = min(self._last_used, key=self._last_used.get)
                self._docs.pop(oldest_url, None)
                self._fetched_at.pop(oldest_url, None)
                self._last_used.pop(oldest_url, None)
        return parsed


def shard_url(root_url: str, prefix: str) -> str | None:
    """The URL (or S3 key -- the fetch callable takes either, whichever
    access mode ``app.py`` configured) of the ``prefix`` shard of the
    mosaic whose ROOT document is at ``root_url``: the root's own string
    with ``.json`` replaced by ``/{prefix}.json``.

    ``sync`` writes the identical pair
    (``mosaics.root_document_key``/``shard_document_key``), so a shard's
    location is always DERIVED from the one URL the manifest carries --
    the manifest never lists shards and nothing here is ever built from a
    request parameter. ``None`` when ``root_url`` does not end in
    ``.json`` (a record shape this build never wrote: treated as a read
    failure by the caller, never as "no coverage")."""
    if not root_url.endswith(".json"):
        return None
    return f"{root_url[: -len('.json')]}/{prefix}.json"


def resolve_hrefs(
    cache: MosaicCache, root_url: str, x: int, y: int, z: int
) -> list[tuple[str, ...]] | None:
    """Every candidate ITEM covering tile ``(x, y, z)`` for the mosaic
    rooted at ``root_url``, each as the ordered tuple of its own bands'
    hrefs (a 1-tuple for a single-asset mosaic -- see
    ``hrefs_for_tile``), through at most two cached fetches (#42, #36
    G5) -- the one lookup ``app.py``'s mosaic branch makes.

    Three outcomes, mapped by the caller onto contracts.md §17's table:

    * ``None`` -- a document that has NEVER fetched successfully (no
      "last good copy" exists): the root, or the one shard this tile
      needs. The caller's 502, exactly as a whole-document fetch failure
      was before sharding: nothing renderable is reachable, and a 404
      would wrongly blame the raster ID or preset.
    * ``[]`` -- fetches fine, no coverage here: the tile's prefix is not
      among the root's own ``shards`` (no fetch made at all -- the
      common case for a tile outside a continental mosaic), the shard
      has no entry for this quadkey, or the request is coarser than the
      index (unreachable past ``app.py``'s minzoom gate). The caller's
      204, same as a plain COG miss.
    * ``None`` also for a sharded root that carries no usable ``shards``
      list at all -- see the comment on that branch: a document this
      build never wrote, where no-coverage and a failed read cannot be
      told apart, so it reports the read error rather than inventing
      emptiness.
    * ``[]`` also for a band-group document whose shape this build never
      wrote (``hrefs_for_tile``'s own structural gate) -- it loaded, so
      "no coverage" is the honest answer, and no tuple is ever built
      from an index the document cannot be trusted to share.
    * a non-empty list -- the ancestor quadkey's own first-wins item
      groups, truncated to ``MAX_MOSAIC_ITEMS_PER_TILE`` by
      ``hrefs_for_tile``.

    A root whose ``prefix_len`` is absent or is not a POSITIVE INTEGER is
    a pre-#42 monolithic document and is read directly (module docstring:
    the rollout-compatibility path)."""
    root = cache.get_or_fetch(root_url)
    if root is None:
        return None

    prefix_len = root.get("prefix_len")
    if not isinstance(prefix_len, int) or prefix_len < 1:
        return hrefs_for_tile(root, x, y, z)

    quadkey_zoom = root.get("quadkey_zoom")
    if not isinstance(quadkey_zoom, int):
        return []
    key = quadkey_for_tile(x, y, z, quadkey_zoom)
    if key is None:
        return []
    prefix = key[:prefix_len]

    # The root's own shard list is what distinguishes "outside this
    # mosaic entirely" (204, and no request at all -- most of the world's
    # tiles, for a continental mosaic) from "this shard should exist and
    # did not load" (502). It is therefore REQUIRED on the sharded path,
    # not optional: without it a missing shard is indistinguishable from
    # an unwritten one, and the two answers are different status codes.
    # ``sync`` always writes it (``mosaics.shard_mosaic``), so a sharded
    # root without one is a document this build never wrote -- reported
    # as a read error, never as coverage, and never followed by a shard
    # fetch that could only be doomed.
    shards = root.get("shards")
    if not isinstance(shards, list):
        return None
    if prefix not in shards:
        return []

    url = shard_url(root_url, prefix)
    if url is None:
        return None
    shard = cache.get_or_fetch(url)
    if shard is None:
        return None
    # The root's own ``quadkey_zoom`` and band order are authoritative
    # for every shard under it (``sync`` repeats both onto each shard it
    # writes, so the shard's own copies are a fallback, not a second
    # source of truth).
    return hrefs_for_tile(shard, x, y, z, quadkey_zoom=quadkey_zoom, assets=root.get("assets"))
