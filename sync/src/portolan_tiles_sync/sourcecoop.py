"""Direct-S3 URL candidates for a ``data.source.coop`` archive (contracts.md
§3 ``u``).

The gateway reads every PMTiles archive from the ``read_url`` this job
records. For an archive published behind Source Cooperative's proxy
(``https://data.source.coop/<account>/<product>/<rest>``, ~1.1 s per read),
``probe.probe_tileset`` prefers a direct-to-storage URL when it serves the
identical archive (same version token) -- that proxy read is otherwise the
slowest leg of every probe and every gateway tile read for the archive.

Before this module, the only direct-URL candidate ever tried was a single
hardcoded guess: ``SOURCE_COOP_S3_PREFIX`` + the path after the proxy
prefix, assuming every product lives in the ``us-west-2.opendata.source.coop``
bucket in ``us-west-2`` under a prefix identical to its public path. That
guess is wrong whenever a product is mirrored in another region or under a
different prefix -- it simply never matches, so ``probe_tileset`` falls back
to the (slow) proxy, silently, forever.

``SourceCoopLookup`` adds a SECOND, better candidate, read from Source
Cooperative's own public API (unauthenticated, read-only):

- ``GET https://source.coop/api/v1/products/<account>/<product>`` ->
  ``metadata.primary_mirror`` (a connection id) and
  ``metadata.mirrors[<id>] = {"connection_id": ..., "prefix": "..."}``.
- ``GET https://source.coop/api/v1/data-connections`` -> a list of
  ``{"data_connection_id": ..., "details": {"provider": ..., "bucket": ...,
  "region": ..., "base_prefix": ..., optional "endpoint": ...}}``.

``candidates()`` returns the API-derived URL FIRST, then the legacy
us-west-2 guess (kept as a permanent fallback -- not a stepping stone to
delete later -- so an API outage, or any shape this module refuses, can
never regress the ~2,090 archives the legacy guess already serves direct
today); duplicates removed. ``probe.probe_tileset`` tries them in order and
keeps the first that serves the identical archive; none matching keeps the
proxy URL, exactly as before this module existed.

**Untrusted input, every response.** Both API endpoints are public and
unauthenticated, and ``source.coop`` is not itself a publisher -- but its
*response bodies* describe arbitrary third-party storage locations, so they
get the same treatment as any other untrusted input: a bounded read (there
is no existing async, bounded, streamed-GET-to-JSON helper in this package
to reuse -- the closest, ``probe._stream_one``, is tied to a ranged 206
response; this module's ``_fetch_json`` follows the same cap-while-
streaming shape for a plain GET), a request timeout, and a strict shape
check on every field this module actually uses. Anything that doesn't fit
-- wrong type, missing key, non-``s3`` provider, a present ``endpoint``, a
region or bucket that doesn't look like a real one, an unsafe-looking
prefix, a network error, a timeout, an oversized body, an HTTP error status
-- simply yields no API candidate for that product. Nothing here ever
raises for an API/network/shape problem; the legacy guess (or, failing
that, the proxy) is always still tried.

**The archive-header check proves shape, not content.** ``probe_tileset``
only accepts a candidate that serves the SAME VERSION TOKEN (a hash of the
PMTiles header) as the publisher's own archive -- that proves the
candidate serves bytes shaped like the right archive, never that Source
Cooperative (or anyone else) actually controls where those bytes live.
Source Cooperative's data-connections API lets ANY account holder register
an s3 connection to a bucket THEY themselves control, and a malicious one
could mirror a byte-identical copy of someone else's archive there just to
get this module to point the gateway at it. That is why ``_lookup_mirror``
additionally requires ``bucket == f"{region}.opendata.source.coop"`` --
Source Cooperative's own fixed, managed bucket-naming convention -- after
the region/bucket shape checks: a connection pointing anywhere else (a
real, well-formed, same-region bucket that simply isn't one of theirs, or
one whose bucket/region pair doesn't even match itself) gets no API
candidate at all, not merely a candidate the header check might reject.

**Caching and the lookup_failures count.** One connections-list fetch per
``SourceCoopLookup`` (effectively once per build), one product fetch per
distinct ``<account>/<product>`` (successes AND failures both cached, so a
product that failed once is never retried for the rest of this build), safe
under the concurrency ``probe.py`` runs probes at (an ``asyncio.Lock`` per
key, the same "cache the in-flight future" shape ``probe.Limiter`` uses for
its per-host semaphores). ``lookup_failures`` counts distinct products
where the fetch itself could not even be parsed into a decision one way or
the other (a network error, a timeout, an HTTP error status, or a response
that isn't the JSON shape the API contract promises) -- NOT a well-formed
response that simply isn't eligible for a direct URL (a ``gcs``/``azure``/
custom-``endpoint`` connection, or a region/bucket/prefix that fails the
strict checks below): that is an ordinary, expected "no API candidate"
outcome, not a failure. This split is this module's own choice (the task
brief does not fix it); it keeps the summary line's ``lookup_failures``
meaning "the API could not be read", not "this product happens to be on
GCS".

Past ``MAX_PRODUCT_LOOKUPS`` distinct products in one build, every further
product simply gets no API candidate (the legacy guess only) -- a
deliberate, documented memory/request bound, not a failure.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

#: read_url rule (task brief / contracts.md §3 `u`): the proxy prefix a
#: ``data.source.coop`` archive URL always starts with.
SOURCE_COOP_PREFIX = "https://data.source.coop/"

#: The legacy guess, kept as a permanent fallback (module docstring).
SOURCE_COOP_S3_PREFIX = "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/"

#: Required on every request this module makes, matching ``probe.USER_AGENT``
#: in spirit (a separate literal, not an import, to avoid a dependency cycle:
#: ``probe.py`` imports this module, not the other way around).
_USER_AGENT = "portolan-tiles-sync (+https://tiles.portolan-sdi.org)"

_API_ROOT = "https://source.coop/api/v1"
_CONNECTIONS_URL = f"{_API_ROOT}/data-connections"
_PRODUCT_URL_TEMPLATE = f"{_API_ROOT}/products/{{account}}/{{product}}"

#: Connect + read timeout for one API request (task brief).
API_TIMEOUT_SECONDS = 10.0

#: The most response body this module will ever read for one request. Both
#: endpoints' real payloads are tiny (a product record, or the fixed list of
#: configured connections); this is generous headroom while still being a
#: hard, bounded cap -- never streamed-and-trusted past this point.
MAX_API_RESPONSE_BYTES = 1024 * 1024

#: Task brief: cap distinct product lookups at 2,000 per build.
MAX_PRODUCT_LOOKUPS = 2000

#: Strict "looks like a real AWS region" shape (task brief): two letters,
#: one or more more hyphenated lowercase-letter segments, a trailing digit
#: segment -- ``us-west-2``, ``eu-central-1``, ``ca-central-1``,
#: ``us-gov-west-1``, but not ``us-west-2.attacker.example``.
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")

#: Strict S3 bucket-name shape (task brief): lowercase letters, digits,
#: dots, hyphens, 3-63 characters -- not ``evil.com/x`` (a literal ``/``
#: is refused by this alone).
_BUCKET_RE = re.compile(r"^[a-z0-9.-]{3,63}$")

#: A prefix/base_prefix is refused outright if it contains any of these.
_UNSAFE_PREFIX_CHARS_RE = re.compile(r"[\\?#\x00-\x1f\x7f]")


def source_coop_rewrite(url: str) -> str | None:
    """The legacy direct-S3 URL guess for a ``data.source.coop`` URL, or
    ``None`` (unchanged from the pre-existing ``probe.source_coop_rewrite``;
    kept here as the one definition, re-exported by ``probe.py`` for
    backward compatibility)."""
    if not url.startswith(SOURCE_COOP_PREFIX):
        return None
    rest = url[len(SOURCE_COOP_PREFIX) :]
    return f"{SOURCE_COOP_S3_PREFIX}{rest}"


def _safe_prefix(value: Any) -> str | None:
    """``value`` normalised to end in ``/`` when non-empty, or ``None`` when
    it is not a string, starts with ``/``, contains ``..``, or contains a
    backslash/control character/``?``/``#`` (task brief)."""
    if not isinstance(value, str):
        return None
    if value == "":
        return ""
    if value.startswith("/"):
        return None
    if ".." in value:
        return None
    if _UNSAFE_PREFIX_CHARS_RE.search(value):
        return None
    return value if value.endswith("/") else f"{value}/"


async def _fetch_json(client: httpx.AsyncClient, url: str) -> tuple[int | None, Any]:
    """One bounded, timed-out GET -- ``(status_code, data)``. ``status_code``
    is ``None`` when the request itself never completed (a network error or
    timeout); otherwise it is the real HTTP status, and ``data`` is the
    parsed JSON body when the status was 200 and the body parsed cleanly,
    else ``None`` (a non-200 status, a body over ``MAX_API_RESPONSE_BYTES``,
    or a body that isn't valid JSON). Returning the status lets a caller
    tell "the resource plainly doesn't exist" (404) apart from every other
    kind of failure (``_lookup_mirror`` does, for ``lookup_failures``).

    Mirrors ``probe._stream_one``'s "cap while streaming" shape for a plain
    (non-ranged) GET: the body is read in chunks and the read is aborted the
    moment it would exceed the cap, rather than trusting any
    ``Content-Length`` the server claims.

    These requests go directly through ``client`` -- NOT through
    ``probe.Limiter`` (the per-host/global concurrency bound every archive
    read goes through): the only bound on how many of these are ever made
    is ``MAX_PRODUCT_LOOKUPS`` distinct products per build (35 today), which
    already caps it far below a concern.
    """
    try:
        async with client.stream(
            "GET",
            url,
            headers={"User-Agent": _USER_AGENT},
            timeout=API_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if status != 200:
                return status, None
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > MAX_API_RESPONSE_BYTES:
                    return status, None
            body = bytes(chunks)
    except httpx.HTTPError:
        return None, None
    try:
        return 200, json.loads(body)
    except (TypeError, ValueError, UnicodeDecodeError):
        return 200, None


@dataclass(frozen=True, slots=True)
class _Mirror:
    """One product's validated, eligible primary mirror."""

    region: str
    bucket: str
    base_prefix: str
    prefix: str


class SourceCoopLookup:
    """Resolves ``data.source.coop`` hrefs into direct-S3 URL candidates via
    Source Cooperative's public API, caching for the lifetime of this
    object (meant to be constructed once per build and shared across every
    probe, the same way ``probe.Limiter`` is).
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        max_products: int = MAX_PRODUCT_LOOKUPS,
    ) -> None:
        self._client = client
        self._max_products = max_products
        self._connections_lock = asyncio.Lock()
        self._connections_tried = False
        self._connections: dict[str, Mapping[str, Any]] | None = None
        self._product_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._product_cache: dict[tuple[str, str], _Mirror | None] = {}
        #: Distinct products whose API fetch itself failed/was unparseable
        #: (module docstring: NOT a well-formed-but-ineligible response).
        self.lookup_failures = 0

    def _lock_for(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._product_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._product_locks[key] = lock
        return lock

    async def _get_connections(self) -> dict[str, Mapping[str, Any]] | None:
        async with self._connections_lock:
            if self._connections_tried:
                return self._connections
            # Review round 1, item 2: ``_connections_tried`` is set only
            # AFTER this await returns -- a cancellation while it is still
            # in flight (``probe_many``/``asyncio.wait_for`` cancels a probe
            # that runs past the shared deadline) must leave this lookup
            # retryable, never permanently stuck reporting "unavailable"
            # for the rest of the build. A real failure (bad shape, a
            # network error, a non-200 status) still gets cached below, as
            # before.
            _status, data = await _fetch_json(self._client, _CONNECTIONS_URL)
            self._connections_tried = True
            if not isinstance(data, list):
                self._connections = None
                return None
            by_id: dict[str, Mapping[str, Any]] = {}
            for entry in data:
                if not isinstance(entry, Mapping):
                    continue
                connection_id = entry.get("data_connection_id")
                details = entry.get("details")
                if isinstance(connection_id, str) and isinstance(details, Mapping):
                    by_id[connection_id] = details
            self._connections = by_id
            return by_id

    async def _get_mirror(self, account: str, product: str) -> _Mirror | None:
        key = (account, product)
        if key in self._product_cache:
            return self._product_cache[key]
        if len(self._product_cache) >= self._max_products:
            # Task brief: beyond the cap, no further product lookup is even
            # attempted -- the legacy guess only. Never cached (so it costs
            # nothing, but also never counts as a "failure").
            return None
        async with self._lock_for(key):
            if key in self._product_cache:
                return self._product_cache[key]
            if len(self._product_cache) >= self._max_products:
                return None
            mirror = await self._lookup_mirror(account, product)
            self._product_cache[key] = mirror
            return mirror

    async def _lookup_mirror(self, account: str, product: str) -> _Mirror | None:
        connections = await self._get_connections()
        if connections is None:
            self.lookup_failures += 1
            return None

        url = _PRODUCT_URL_TEMPLATE.format(
            account=quote(account, safe=""), product=quote(product, safe="")
        )
        status, data = await _fetch_json(self._client, url)
        if status == 404:
            # Review round 1, item 5: an unlisted or restricted product is
            # a permanent, expected state, not the API being unreachable
            # or broken -- an ordinary "no API candidate", never counted
            # in lookup_failures.
            return None
        if not isinstance(data, Mapping):
            self.lookup_failures += 1
            return None
        metadata = data.get("metadata")
        if not isinstance(metadata, Mapping):
            self.lookup_failures += 1
            return None
        primary_mirror_id = metadata.get("primary_mirror")
        mirrors = metadata.get("mirrors")
        if not isinstance(primary_mirror_id, str) or not isinstance(mirrors, Mapping):
            self.lookup_failures += 1
            return None
        mirror_entry = mirrors.get(primary_mirror_id)
        if not isinstance(mirror_entry, Mapping):
            self.lookup_failures += 1
            return None
        connection_id = mirror_entry.get("connection_id")
        if not isinstance(connection_id, str):
            self.lookup_failures += 1
            return None
        connection = connections.get(connection_id)
        if connection is None:
            self.lookup_failures += 1
            return None

        # Past this point the API gave us a complete, well-shaped answer --
        # it may still be ineligible (gcs/azure/custom endpoint, or a
        # region/bucket/prefix that fails the strict checks below), but
        # that is an ordinary "no API candidate" outcome, not a failure.
        if connection.get("provider") != "s3":
            return None
        endpoint = connection.get("endpoint")
        if endpoint not in (None, ""):
            return None
        region = connection.get("region")
        bucket = connection.get("bucket")
        if not isinstance(region, str) or not _REGION_RE.fullmatch(region):
            return None
        if not isinstance(bucket, str) or not _BUCKET_RE.fullmatch(bucket):
            return None
        # Review round 1, item 1: the archive-header check (probe_tileset)
        # only proves a candidate serves bytes with the SAME SHAPE (version
        # token) as the publisher's own archive -- it proves nothing about
        # who controls the bucket those bytes came from. Any Source
        # Cooperative account holder can register their own s3 data
        # connection pointing at a bucket THEY control (21 such connections
        # exist on the live API today), and a malicious one could mirror a
        # byte-identical copy of someone else's archive there to get this
        # module to redirect the gateway to it. So only Source
        # Cooperative's OWN managed buckets -- the fixed
        # "<region>.opendata.source.coop" naming convention -- are ever
        # trusted as an API-derived candidate; anything else (a real,
        # well-formed, same-region bucket that just isn't one of theirs, or
        # a bucket/region pair that doesn't even match itself) gets no API
        # candidate, falling back to the legacy guess.
        if bucket != f"{region}.opendata.source.coop":
            return None
        base_prefix = _safe_prefix(connection.get("base_prefix", ""))
        prefix = _safe_prefix(mirror_entry.get("prefix", ""))
        if base_prefix is None or prefix is None:
            return None
        return _Mirror(region=region, bucket=bucket, base_prefix=base_prefix, prefix=prefix)

    async def candidates(self, href: str) -> list[str]:
        """Ordered, deduplicated direct-URL candidates for ``href`` -- the
        API-derived one (when the primary mirror's connection is eligible),
        then the legacy guess. ``[]`` when ``href`` is not a
        ``data.source.coop`` URL at all.
        """
        if not href.startswith(SOURCE_COOP_PREFIX):
            return []
        rest_all = href[len(SOURCE_COOP_PREFIX) :]
        legacy_url = f"{SOURCE_COOP_S3_PREFIX}{rest_all}"

        api_url: str | None = None
        segments = rest_all.split("/", 2)
        if len(segments) >= 2 and segments[0] and segments[1]:
            account, product = segments[0], segments[1]
            rest = segments[2] if len(segments) == 3 else ""
            mirror = await self._get_mirror(account, product)
            if mirror is not None:
                api_url = (
                    f"https://s3.{mirror.region}.amazonaws.com/{mirror.bucket}/"
                    f"{mirror.base_prefix}{mirror.prefix}{rest}"
                )

        ordered = [url for url in (api_url, legacy_url) if url is not None]
        seen: set[str] = set()
        deduplicated: list[str] = []
        for url in ordered:
            if url not in seen:
                seen.add(url)
                deduplicated.append(url)
        return deduplicated
