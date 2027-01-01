"""Probe PMTiles archives over HTTP (task brief, contracts.md §3/§7).

One probe = a ranged GET for bytes 0-16383, then (only if the metadata JSON
does not already fit in that first read) a second ranged GET for the
metadata range from the parsed header. Concurrency is bounded globally and
per host; failures on 429/5xx are retried honouring ``Retry-After`` (capped);
a wall-clock deadline bounds the whole batch (``probe_many``).

An archive the 7-day incremental rule (``needs_probe``) would otherwise skip
instead gets one cheap ``HEAD`` (``check_freshness``) compared against its
previous record's stored validators; ``probe_with_freshness_checks`` is the
orchestrator ``manifest.prepare_manifests`` calls, scheduling those checks
only after everything that must be probed regardless (stale-archive brief).
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx

from . import pmtiles, sanitize
from . import sourcecoop as sourcecoop_mod
from .models import Collection
from .urlsafety import Resolver, ensure_safe_to_fetch

#: Required by contracts.md §4 note in the task brief (the gateway's own UA
#: is unrelated; this is the sync job probing publisher archives).
USER_AGENT = "portolan-tiles-sync (+https://tiles.portolan-sdi.org)"

#: The PMTiles spec's recommended first read: usually holds the header and
#: root directory, often the metadata too.
INITIAL_RANGE_LENGTH = 16384

PER_REQUEST_TIMEOUT = 20.0
MAX_RETRY_AFTER = 30.0
#: Total attempts (first try + retries) for a single ranged request.
MAX_ATTEMPTS = 4
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

#: A host that ignores Range and returns the whole archive is unusable (the
#: gateway only ever reads by range); refuse to read a metadata body bigger
#: than this, even if the archive's own header claims one that size.
#: Review fix round 4, item 2: lowered from 8 MiB to 1 MiB. A real metadata
#: document is a few kilobytes, and what matters more is the *decompressed*
#: bound (``pmtiles.MAX_METADATA_DECOMPRESSED_BYTES``) -- but reading less
#: hostile input in the first place is free.
MAX_METADATA_LENGTH = 1024 * 1024

PER_HOST_LIMIT = 8
GLOBAL_LIMIT = 64

#: Incremental rule (task brief): skip an archive probed within this window.
INCREMENTAL_MAX_AGE = timedelta(days=7)

#: Default wall-clock budget for one whole probing step (task brief).
DEFAULT_PROBE_DEADLINE_SECONDS = 20 * 60.0

#: Freshness check rule (stale-archive brief, point 7): a validator header
#: longer than this is never compared -- treated the same as "absent" --
#: rather than held in memory or echoed anywhere. A real ETag or
#: Last-Modified is a few dozen bytes; this is generous headroom, not a
#: realistic value.
MAX_VALIDATOR_HEADER_LENGTH = 1024

#: ``check_freshness`` outcomes (stale-archive brief). Plain strings, like
#: every other status value in this package (``manifest.STATUSES``,
#: ``ProbeOutcome.fail_reason``) -- no enum.
FRESHNESS_UNCHANGED = "unchanged"
FRESHNESS_CHANGED = "changed"
FRESHNESS_INCONCLUSIVE = "inconclusive"

#: read_url rule (task brief / contracts.md §3 `u`). Defined in
#: ``sourcecoop.py`` now (the Source Cooperative mirror-lookup brief);
#: re-exported here under their original names for backward compatibility
#: with every existing caller/test of this module.
SOURCE_COOP_PREFIX = sourcecoop_mod.SOURCE_COOP_PREFIX
SOURCE_COOP_S3_PREFIX = sourcecoop_mod.SOURCE_COOP_S3_PREFIX


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """Everything ``manifest.py`` needs from probing one archive URL.

    ``href`` is the URL that was probed; ``read_url`` is what to write as
    gateway.json's ``u`` (contracts.md §3) -- the Source Cooperative S3
    rewrite when it applies, else the same as ``href``.
    """

    href: str
    read_url: str
    ok: bool
    status_code: int | None
    accept_ranges: bool
    etag: str | None
    last_modified: str | None
    size: int | None
    header: pmtiles.Header | None
    version: str | None
    vector_layers: list[dict] | None
    fail_reason: str | None
    #: How many vector_layers entries sanitize.bounded_vector_layers
    #: dropped (invalid shape, no usable id, or past the 1,000-layer cap)
    #: -- review fix round 3, item 1b. 0 for a failed probe.
    vector_layers_dropped: int = 0
    #: Review fix round 1, I3: an explicit marker for "this failure is
    #: probe_many's own wall-clock deadline, not anything about the
    #: archive" -- distinguished from every other failure reason without
    #: matching the ``fail_reason`` string. Set only by ``probe_many``;
    #: ``False`` for every other outcome, failed or not.
    deadline_exceeded: bool = False
    #: Source Cooperative mirror-lookup brief: which kind of URL
    #: ``read_url`` ended up being, for a ``href`` under
    #: ``sourcecoop.SOURCE_COOP_PREFIX`` only -- ``"api"`` (the Source
    #: Cooperative API-derived candidate), ``"legacy_guess"`` (the
    #: hardcoded us-west-2 guess), or ``"proxy"`` (no candidate matched,
    #: ``read_url`` is still the proxy ``href``). ``None`` for a non-
    #: Source-Cooperative ``href``, or for a probe that never got as far as
    #: picking a ``read_url`` at all (a failed probe).
    source_coop_kind: str | None = None


class _ResponseTooLarge(Exception):
    """A response body exceeded the requested/allowed length.

    Protects against a non-range host streaming an entire multi-GB archive
    into memory just because we asked for a 16 KiB range.
    """


class _UnsafeUrl(Exception):
    """``urlsafety.ensure_safe_to_fetch`` rejected a URL before any request
    was made (fix round 1, finding 1(b)): a registry-supplied archive URL
    gets the same protection as every admin-supplied one."""


@dataclass(frozen=True, slots=True)
class _RangeResponse:
    """What a capped, streamed ranged GET needs to report back."""

    status_code: int
    headers: httpx.Headers
    content: bytes


def _describe(exc: BaseException) -> str:
    """``TypeName: message``, or just ``TypeName`` when the exception has no
    message at all.

    ``httpx`` raises several transport errors with an empty ``str()``, which
    made a probe failure read ``request error: `` and tell an operator
    nothing (found by task-13's full-registry run: three of 5,013 archives
    failed that way, all transiently). The type name is always available and
    is the one part of an exception that never quotes publisher content."""
    message = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _failed(
    url: str,
    *,
    fail_reason: str,
    status_code: int | None = None,
    deadline_exceeded: bool = False,
) -> ProbeOutcome:
    return ProbeOutcome(
        href=url,
        read_url=url,
        ok=False,
        status_code=status_code,
        accept_ranges=False,
        etag=None,
        last_modified=None,
        size=None,
        header=None,
        version=None,
        vector_layers=None,
        fail_reason=fail_reason,
        deadline_exceeded=deadline_exceeded,
    )


class Limiter:
    """Bounds in-flight requests globally and per host (task brief)."""

    def __init__(self, *, per_host: int = PER_HOST_LIMIT, overall: int = GLOBAL_LIMIT) -> None:
        self._global = asyncio.Semaphore(overall)
        self._per_host_limit = per_host
        self._per_host: dict[str, asyncio.Semaphore] = {}

    def _host_semaphore(self, host: str) -> asyncio.Semaphore:
        semaphore = self._per_host.get(host)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._per_host_limit)
            self._per_host[host] = semaphore
        return semaphore

    def acquire(self, url: str) -> _LimiterSlot:
        # Fix round 2, item 3: a malformed URL (e.g. bad IPv6 brackets) must
        # never crash the caller here -- fall back to bucketing by the raw
        # string itself rather than raising.
        try:
            host = urlsplit(url).netloc
        except ValueError:
            host = url
        return _LimiterSlot(self._global, self._host_semaphore(host))


@dataclass
class _LimiterSlot:
    _global: asyncio.Semaphore
    _host: asyncio.Semaphore

    async def __aenter__(self) -> None:
        await self._global.acquire()
        try:
            await self._host.acquire()
        except BaseException:
            self._global.release()
            raise

    async def __aexit__(self, *exc_info: object) -> None:
        self._host.release()
        self._global.release()


def _retry_delay(response: httpx.Response) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after is None:
        return 1.0
    try:
        seconds = float(retry_after)
    except ValueError:
        # An HTTP-date Retry-After is not expected from a static tile host;
        # fail safe to the cap rather than try to parse it.
        return MAX_RETRY_AFTER
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


async def _stream_one(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], *, cap: int
) -> _RangeResponse:
    """One GET, streamed. A non-206 status is returned without reading the
    body at all (only 206 is ever trusted, see ``probe_archive``); a 206
    body is read up to ``cap`` bytes and aborted past that.
    """
    async with client.stream(
        "GET", url, headers=headers, timeout=PER_REQUEST_TIMEOUT, follow_redirects=False
    ) as response:
        if response.status_code != 206:
            return _RangeResponse(
                status_code=response.status_code, headers=response.headers, content=b""
            )
        chunks = bytearray()
        async for chunk in response.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > cap:
                raise _ResponseTooLarge(f"{url} returned more than the requested {cap} bytes")
        return _RangeResponse(status_code=206, headers=response.headers, content=bytes(chunks))


async def _fetch_range(
    client: httpx.AsyncClient,
    url: str,
    start: int,
    length: int,
    *,
    limiter: Limiter,
    resolver: Resolver | None = None,
) -> _RangeResponse:
    """One ranged GET, retried on 429/5xx honouring ``Retry-After`` (capped).

    This is the single choke point every ranged probe request goes
    through, so the URL-safety check (fix round 1, finding 1(b)) lives
    here: ``urlsafety.ensure_safe_to_fetch`` runs once before the request
    is ever attempted, and ``_UnsafeUrl`` is raised instead of making it.
    """
    unsafe = await ensure_safe_to_fetch(url, resolver=resolver)
    if unsafe:
        raise _UnsafeUrl("; ".join(unsafe))
    headers = {"Range": f"bytes={start}-{start + length - 1}", "User-Agent": USER_AGENT}
    response: _RangeResponse | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        async with limiter.acquire(url):
            response = await _stream_one(client, url, headers, cap=length)
        if response.status_code not in _RETRYABLE_STATUSES or attempt == MAX_ATTEMPTS:
            return response
        await asyncio.sleep(_retry_delay(response))
    assert response is not None  # loop runs at least once
    return response


async def _fetch_head(
    client: httpx.AsyncClient, url: str, *, limiter: Limiter, resolver: Resolver | None = None
) -> _RangeResponse:
    """One ``HEAD`` request against ``url`` -- the freshness check's only
    request (stale-archive brief, point 1): same client, same global/
    per-host ``Limiter``, same per-request timeout, same retry-on-429/5xx
    honouring ``Retry-After`` (capped), and the same URL-safety check as
    every ranged GET in this module, run once before the request is ever
    attempted. No body is ever read (a ``HEAD`` response has none);
    ``content`` on the returned ``_RangeResponse`` is always empty.
    """
    unsafe = await ensure_safe_to_fetch(url, resolver=resolver)
    if unsafe:
        raise _UnsafeUrl("; ".join(unsafe))
    headers = {"User-Agent": USER_AGENT}
    raw: httpx.Response | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        async with limiter.acquire(url):
            raw = await client.request(
                "HEAD", url, headers=headers, timeout=PER_REQUEST_TIMEOUT, follow_redirects=False
            )
        if raw.status_code not in _RETRYABLE_STATUSES or attempt == MAX_ATTEMPTS:
            return _RangeResponse(status_code=raw.status_code, headers=raw.headers, content=b"")
        await asyncio.sleep(_retry_delay(raw))
    assert raw is not None  # loop runs at least once
    return _RangeResponse(status_code=raw.status_code, headers=raw.headers, content=b"")


def _total_size(response: _RangeResponse) -> int | None:
    content_range = response.headers.get("Content-Range", "")
    total = content_range.rsplit("/", 1)[-1] if "/" in content_range else ""
    if total.isdigit():
        return int(total)
    content_length = response.headers.get("Content-Length")
    if content_length is not None and content_length.isdigit():
        return int(content_length)
    return None


async def probe_archive(
    client: httpx.AsyncClient, url: str, *, limiter: Limiter, resolver: Resolver | None = None
) -> ProbeOutcome:
    """Probe one archive URL: header, then metadata if not already in hand.

    Only a ``206 Partial Content`` answer is trusted: the gateway only ever
    reads an archive by range, so a ``200`` means the host ignored ``Range``
    and that archive is unusable -- its body is never read to find that out.
    """
    try:
        response = await _fetch_range(
            client, url, 0, INITIAL_RANGE_LENGTH, limiter=limiter, resolver=resolver
        )
    except _ResponseTooLarge as exc:
        return _failed(url, fail_reason=str(exc))
    except _UnsafeUrl as exc:
        return _failed(url, fail_reason=f"unsafe URL: {exc}")
    except httpx.HTTPError as exc:
        return _failed(url, fail_reason=f"request error: {_describe(exc)}")

    if response.status_code == 200:
        return _failed(url, status_code=200, fail_reason="no range support")
    if response.status_code != 206:
        reason = f"unexpected status {response.status_code}"
        return _failed(url, status_code=response.status_code, fail_reason=reason)

    body = response.content
    accept_ranges = response.headers.get("Accept-Ranges") == "bytes"
    etag = response.headers.get("ETag")
    last_modified = response.headers.get("Last-Modified")
    size = _total_size(response)

    try:
        header = pmtiles.parse_header(body)
    except Exception as exc:  # noqa: BLE001 - any parse failure is a probe failure, not a crash
        return _failed(url, status_code=response.status_code, fail_reason=f"invalid header: {exc}")

    # Task-15 brief / contracts.md §4+§7: the gateway takes the header and
    # root directory from this same first read, and a root directory that
    # does not lie wholly inside it is InvalidHeader there -- the archive
    # never serves. Checked (and any failure returned) before the metadata
    # fetch below, so a refused archive costs no second request.
    if (
        header.root_offset < pmtiles.HEADER_LENGTH
        or header.root_length == 0
        or header.root_offset + header.root_length > len(body)
    ):
        return _failed(
            url,
            status_code=response.status_code,
            fail_reason=f"root directory is not within the first {INITIAL_RANGE_LENGTH} bytes",
        )

    root = body[header.root_offset : header.root_offset + header.root_length]
    try:
        # Amendment 1, requirement A1: one decode gives both limits, so a
        # refused archive -- leaf or tile -- still costs no second request.
        limits = pmtiles.root_directory_limits(root, header)
    except Exception as exc:  # noqa: BLE001 - any parse failure is a probe failure, not a crash
        return _failed(
            url, status_code=response.status_code, fail_reason=f"invalid root directory: {exc}"
        )

    # The gateway reads a leaf directory, or a root-level tile entry, in
    # one read of exactly its pointer's length; either one longer than that
    # single-read limit can never be served -- a leaf takes every tile
    # under it down with it, a tile only itself, but both are the same
    # defect, visible in the same bytes (amendment 1). Only the root
    # directory is inspected -- an oversize leaf or tile one level down
    # cannot be seen without reading leaves, and that is out of scope here
    # (task-15 brief, requirement 3). The leaf check runs first and wins
    # when both are oversize (amendment 1, requirement A2).
    if limits.max_leaf_length > pmtiles.MAX_GATEWAY_READ_BYTES:
        return _failed(
            url,
            status_code=response.status_code,
            fail_reason=(
                f"leaf directory of {limits.max_leaf_length} bytes exceeds the gateway's "
                f"{pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
            ),
        )
    if limits.max_tile_length > pmtiles.MAX_GATEWAY_READ_BYTES:
        return _failed(
            url,
            status_code=response.status_code,
            fail_reason=(
                f"tile of {limits.max_tile_length} bytes exceeds the gateway's "
                f"{pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
            ),
        )

    metadata_end = header.metadata_offset + header.metadata_length
    if header.metadata_length == 0:
        metadata_bytes = b""
    elif metadata_end <= len(body):
        metadata_bytes = body[header.metadata_offset : metadata_end]
    elif header.metadata_length > MAX_METADATA_LENGTH:
        return _failed(
            url,
            status_code=response.status_code,
            fail_reason=(
                f"declared metadata length {header.metadata_length} exceeds the "
                f"{MAX_METADATA_LENGTH}-byte cap"
            ),
        )
    else:
        try:
            metadata_response = await _fetch_range(
                client,
                url,
                header.metadata_offset,
                header.metadata_length,
                limiter=limiter,
                resolver=resolver,
            )
        except _ResponseTooLarge as exc:
            return _failed(url, status_code=response.status_code, fail_reason=str(exc))
        except _UnsafeUrl as exc:
            return _failed(url, status_code=response.status_code, fail_reason=f"unsafe URL: {exc}")
        except httpx.HTTPError as exc:
            return _failed(
                url,
                status_code=response.status_code,
                fail_reason=f"metadata request error: {_describe(exc)}",
            )
        if metadata_response.status_code != 206:
            return _failed(
                url,
                status_code=metadata_response.status_code,
                fail_reason=f"metadata fetch failed with status {metadata_response.status_code}",
            )
        metadata_bytes = metadata_response.content

    try:
        metadata = pmtiles.parse_metadata(metadata_bytes, header)
    except Exception as exc:  # noqa: BLE001 - any parse failure is a probe failure, not a crash
        reason = f"invalid metadata: {exc}"
        return _failed(url, status_code=response.status_code, fail_reason=reason)

    # Review fix round 3, item 1b: the probe input boundary. A hostile or
    # just-malformed metadata document must never let an unbounded
    # vector_layers reach the manifest; a nonzero drop count is a note on
    # this (successful) outcome, never a probe failure.
    bounded_layers, dropped = sanitize.bounded_vector_layers(pmtiles.vector_layers(metadata))

    return ProbeOutcome(
        href=url,
        read_url=url,
        ok=True,
        status_code=response.status_code,
        accept_ranges=accept_ranges,
        etag=etag,
        last_modified=last_modified,
        size=size,
        header=header,
        version=pmtiles.version_token(body),
        vector_layers=bounded_layers,
        fail_reason=None,
        vector_layers_dropped=dropped,
    )


def source_coop_rewrite(url: str) -> str | None:
    """The legacy direct-S3 URL guess for a ``data.source.coop`` URL, or
    ``None`` (``sourcecoop.source_coop_rewrite``, re-exported here for
    backward compatibility)."""
    return sourcecoop_mod.source_coop_rewrite(url)


def _legacy_only_candidates(href: str) -> list[str]:
    """The lookup-unavailable candidate list: just the legacy guess (or
    ``[]`` for a non-Source-Cooperative ``href``) -- today's behaviour,
    unchanged."""
    legacy = sourcecoop_mod.source_coop_rewrite(href)
    return [legacy] if legacy is not None else []


def _classify_source_coop_kind(href: str, read_url: str) -> str | None:
    """Which bucket ``read_url`` falls into, for the build summary (task
    brief item 4) -- ``None`` when ``href`` isn't a Source Cooperative
    proxy URL at all, else ``"api"``, ``"legacy_guess"`` or ``"proxy"``
    (module docstring / ``ProbeOutcome.source_coop_kind``).

    Determined purely by comparing strings -- no side channel from
    ``probe_tileset``'s own candidate loop is needed, since the legacy
    guess is always reproducible from ``href`` alone. In the rare case
    where the API-derived candidate happens to be byte-identical to the
    legacy guess (e.g. a product that is, in fact, mirrored in
    ``us-west-2.opendata.source.coop`` under its exact public path), this
    deliberately reports ``"legacy_guess"`` -- the two are indistinguishable
    as strings, and that's a documented, harmless simplification.
    """
    if not href.startswith(sourcecoop_mod.SOURCE_COOP_PREFIX):
        return None
    if read_url == href:
        return "proxy"
    if read_url == sourcecoop_mod.source_coop_rewrite(href):
        return "legacy_guess"
    return "api"


async def probe_tileset(
    client: httpx.AsyncClient,
    href: str,
    *,
    limiter: Limiter,
    resolver: Resolver | None = None,
    mirror_lookup: sourcecoop_mod.SourceCoopLookup | None = None,
) -> ProbeOutcome:
    """Probe ``href``; prefer a direct-to-storage URL when one serves the
    identical header (contracts.md §3 ``u``, compared via the §3 ``v`` hash).

    ``mirror_lookup`` (``sourcecoop.SourceCoopLookup``) supplies the ordered
    candidate list -- the Source Cooperative API-derived URL first, then
    the legacy us-west-2 guess, for a ``data.source.coop`` ``href``; ``[]``
    for anything else. The first candidate that serves the identical
    archive wins; none matching keeps ``href`` itself (the proxy).

    ``mirror_lookup=None`` (the default) is exactly today's behaviour,
    unchanged: only the legacy guess is ever tried (task brief: "a build
    with the lookup unavailable must behave exactly as today").
    """
    primary = await probe_archive(client, href, limiter=limiter, resolver=resolver)
    if not primary.ok:
        return primary

    if mirror_lookup is not None:
        try:
            candidates = await mirror_lookup.candidates(href)
        except Exception:  # noqa: BLE001 - a lookup bug must never fail a probe;
            # fall back to exactly the lookup-unavailable behaviour below.
            candidates = _legacy_only_candidates(href)
    else:
        candidates = _legacy_only_candidates(href)

    for candidate_url in candidates:
        try:
            candidate_response = await _fetch_range(
                client, candidate_url, 0, pmtiles.HEADER_LENGTH, limiter=limiter, resolver=resolver
            )
        except (_ResponseTooLarge, httpx.HTTPError, _UnsafeUrl):
            continue
        if candidate_response.status_code != 206:
            continue
        candidate_bytes = candidate_response.content[: pmtiles.HEADER_LENGTH]
        if (
            len(candidate_bytes) < pmtiles.HEADER_LENGTH
            or pmtiles.version_token(candidate_bytes) != primary.version
        ):
            continue
        return replace(
            primary,
            read_url=candidate_url,
            source_coop_kind=_classify_source_coop_kind(href, candidate_url),
        )

    return replace(primary, source_coop_kind=_classify_source_coop_kind(href, primary.read_url))


async def probe_many(
    client: httpx.AsyncClient,
    urls: Sequence[str],
    *,
    limiter: Limiter | None = None,
    deadline_seconds: float = DEFAULT_PROBE_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    resolver: Resolver | None = None,
    mirror_lookup: sourcecoop_mod.SourceCoopLookup | None = None,
) -> dict[str, ProbeOutcome]:
    """Probe every URL (``probe_tileset``), bounded by a shared wall-clock deadline.

    A probe still running when the deadline passes is cancelled and counts
    as failed with ``fail_reason="probe deadline exceeded"``.
    """
    limiter = limiter or Limiter()
    deadline_at = clock() + deadline_seconds

    async def _bounded(url: str) -> ProbeOutcome:
        remaining = deadline_at - clock()
        if remaining <= 0:
            return _failed(url, fail_reason="probe deadline exceeded", deadline_exceeded=True)
        try:
            return await asyncio.wait_for(
                probe_tileset(
                    client, url, limiter=limiter, resolver=resolver, mirror_lookup=mirror_lookup
                ),
                timeout=remaining,
            )
        except TimeoutError:
            return _failed(url, fail_reason="probe deadline exceeded", deadline_exceeded=True)
        except Exception as exc:  # noqa: BLE001 - one probe's bug must not crash the batch
            return _failed(url, fail_reason=f"unexpected error: {type(exc).__name__}: {exc}")

    # Belt and suspenders: _bounded already turns every exception into a
    # failed ProbeOutcome, but return_exceptions=True means even something
    # that slips past it (e.g. a BaseException _bounded doesn't catch)
    # still leaves the rest of the batch to finish.
    raw_results = await asyncio.gather(
        *(_bounded(url) for url in urls), return_exceptions=True
    )
    results: list[ProbeOutcome] = []
    for url, result in zip(urls, raw_results, strict=True):
        if isinstance(result, BaseException):
            results.append(
                _failed(url, fail_reason=f"unexpected error: {type(result).__name__}: {result}")
            )
        else:
            results.append(result)
    return dict(zip(urls, results, strict=True))


async def probe_many_rasters(
    client: httpx.AsyncClient,
    hrefs_by_kind: Mapping[str, str],
    *,
    limiter: Limiter | None = None,
    deadline_seconds: float = DEFAULT_PROBE_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    resolver: Resolver | None = None,
) -> dict[str, CogProbe | ZarrProbe | ProbeFailure]:
    """Probe every raster href (``probe_cog`` for ``"cog"``, ``probe_zarr``
    for ``"zarr"``), bounded by a shared wall-clock deadline -- the raster-
    shaped analogue of ``probe_many`` (task 15b), sharing the same
    ``Limiter``/deadline pattern so raster probing never opens a second,
    unbounded concurrency pool against the same hosts tileset probing
    already uses.

    ``hrefs_by_kind`` maps each distinct href to ``"cog"`` or ``"zarr"``;
    an unrecognised kind fails that href rather than guessing.
    """
    limiter = limiter or Limiter()
    deadline_at = clock() + deadline_seconds

    async def _bounded(href: str, kind: str) -> CogProbe | ZarrProbe | ProbeFailure:
        remaining = deadline_at - clock()
        if remaining <= 0:
            return ProbeFailure(fail_reason="probe deadline exceeded")
        if kind == "cog":
            probe_fn = probe_cog
        elif kind == "zarr":
            probe_fn = probe_zarr
        else:
            return ProbeFailure(fail_reason=f"unknown raster kind: {kind!r}")
        try:
            return await asyncio.wait_for(
                probe_fn(client, href, limiter=limiter, resolver=resolver), timeout=remaining
            )
        except TimeoutError:
            return ProbeFailure(fail_reason="probe deadline exceeded")
        except Exception as exc:  # noqa: BLE001 - one probe's bug must not crash the batch
            return ProbeFailure(fail_reason=f"unexpected error: {type(exc).__name__}: {exc}")

    hrefs = list(hrefs_by_kind)
    raw_results = await asyncio.gather(
        *(_bounded(href, hrefs_by_kind[href]) for href in hrefs), return_exceptions=True
    )
    results: dict[str, CogProbe | ZarrProbe | ProbeFailure] = {}
    for href, result in zip(hrefs, raw_results, strict=True):
        if isinstance(result, BaseException):
            results[href] = ProbeFailure(
                fail_reason=f"unexpected error: {type(result).__name__}: {result}"
            )
        else:
            results[href] = result
    return results


def needs_probe(
    *,
    previous_status: str | None,
    previous_last_probed: str | None,
    now: datetime,
    full_probe: bool,
) -> bool:
    """Whether an archive must be (re-)probed this run (task brief, 7-day rule).

    Skipped only when ``--full-probe`` is not set, the previous record's
    status was ``ok``, and it was probed less than 7 days ago.
    """
    if full_probe:
        return True
    if previous_status != "ok" or not previous_last_probed:
        return True
    last_probed = datetime.fromisoformat(previous_last_probed)
    return now - last_probed >= INCREMENTAL_MAX_AGE


# ---------------------------------------------------------------------------
# Freshness checks (stale-archive brief): a cheap HEAD for every archive
# ``needs_probe`` would otherwise skip under the 7-day rule, so a replaced
# archive is noticed on the next run rather than up to 7 days later.
# ---------------------------------------------------------------------------


def _bounded_validator_header(value: str | None) -> str | None:
    """``value``, or ``None`` when it is absent or longer than
    ``MAX_VALIDATOR_HEADER_LENGTH`` (stale-archive brief, point 7: "an
    absurdly long ETag is 'no validator'"). Never logged or echoed -- a
    caller that reports on this only ever says "no validator", never the
    value itself."""
    if value is None or len(value) > MAX_VALIDATOR_HEADER_LENGTH:
        return None
    return value


def _head_content_length(response: _RangeResponse) -> int | None:
    """``Content-Length`` as a non-negative integer, or ``None`` (stale-
    archive brief, point 7: "a Content-Length that is not a non-negative
    integer is 'no validator'") -- the same ``str.isdigit()`` test
    ``_total_size`` already uses for the ranged-GET case."""
    content_length = response.headers.get("Content-Length")
    if content_length is None or not content_length.isdigit():
        return None
    return int(content_length)


def compare_freshness(
    *,
    stored_etag: str | None,
    stored_last_modified: str | None,
    stored_size: int | None,
    head_etag: str | None,
    head_last_modified: str | None,
    head_size: int | None,
) -> str:
    """The freshness decision (stale-archive brief, point 2) for one
    archive: compare the three validators stored on its previous record
    against the same three read from a fresh ``HEAD``.

    Returns ``FRESHNESS_CHANGED`` when a validator present on BOTH sides
    differs (checked first -- a single differing pair settles it, even if
    another pair happens to still agree); ``FRESHNESS_UNCHANGED`` when at
    least one pair is comparable and every comparable pair agrees;
    ``FRESHNESS_INCONCLUSIVE`` when no pair is comparable at all (neither
    side had a usable ETag, Last-Modified or Content-Length) -- "cannot
    tell" is treated the same as "changed" by every caller (full probe),
    but counted separately in the run summary.

    A pair counts as comparable only when BOTH the stored value and the
    freshly-read value are not ``None``. ``head_etag``/``head_last_modified``
    are expected already bounded (``_bounded_validator_header``) and
    ``head_size`` already parsed (``_head_content_length``) -- this
    function does no further validation of its inputs, only the
    comparison.

    ETag and Last-Modified are compared as plain strings, exactly as
    stored and exactly as the ``HEAD`` response sent them: no
    normalisation of a weak (``W/"..."``) ETag to a strong one. A host
    that flips a tag's weak/strong form for byte-identical content will
    therefore read as CHANGED -- one extra, harmless full probe -- rather
    than risk the opposite mistake of calling a real change UNCHANGED.
    """
    pairs = (
        (stored_etag, head_etag),
        (stored_last_modified, head_last_modified),
        (stored_size, head_size),
    )
    comparable = [
        (stored, head) for stored, head in pairs if stored is not None and head is not None
    ]
    if any(stored != head for stored, head in comparable):
        return FRESHNESS_CHANGED
    if comparable:
        return FRESHNESS_UNCHANGED
    return FRESHNESS_INCONCLUSIVE


async def check_freshness(
    client: httpx.AsyncClient,
    url: str,
    *,
    stored_etag: str | None,
    stored_last_modified: str | None,
    stored_size: int | None,
    limiter: Limiter,
    resolver: Resolver | None = None,
) -> str:
    """One archive's freshness check (stale-archive brief, points 1-2 and
    7): a single ``HEAD`` through ``_fetch_head``, compared against the
    validators already stored on its previous record.

    The ``HEAD`` response is never trusted for anything but that
    comparison. Every way it can go wrong -- an unsafe URL, a network
    error or timeout, a redirect the URL-safety/redirect policy refuses
    (returned as an ordinary 3xx since ``_fetch_head`` never follows one),
    or any other non-2xx status including 403/405 -- comes back
    ``FRESHNESS_INCONCLUSIVE``, the same outcome as "no validator was
    comparable". Both mean the same thing to every caller: this is not
    itself a probe failure, and the archive is fully probed this run
    instead so its own outcome decides.
    """
    try:
        response = await _fetch_head(client, url, limiter=limiter, resolver=resolver)
    except (_UnsafeUrl, httpx.HTTPError):
        return FRESHNESS_INCONCLUSIVE
    if not 200 <= response.status_code < 300:
        return FRESHNESS_INCONCLUSIVE
    return compare_freshness(
        stored_etag=stored_etag,
        stored_last_modified=stored_last_modified,
        stored_size=stored_size,
        head_etag=_bounded_validator_header(response.headers.get("ETag")),
        head_last_modified=_bounded_validator_header(response.headers.get("Last-Modified")),
        head_size=_head_content_length(response),
    )


@dataclass(frozen=True, slots=True)
class FreshnessItem:
    """One archive the 7-day rule would skip this run, and the validators
    its previous record stored -- everything ``check_freshness`` needs for
    it (stale-archive brief)."""

    href: str
    stored_etag: str | None
    stored_last_modified: str | None
    stored_size: int | None


@dataclass(frozen=True, slots=True)
class FreshnessSummary:
    """The four counts the build summary reports (stale-archive brief,
    point 6).

    ``not_completed`` (review fix round 1, I3 ruling) is TWO things the
    operator cannot tell apart from the record alone, and does not need
    to: a freshness check that never got to run before the deadline, and
    a freshness-triggered re-probe (a CHANGED or INCONCLUSIVE archive)
    that started but was itself cut off by the same deadline. Either way
    the archive's record is carried forward completely unchanged this
    run -- never counted in ``changed``/``inconclusive_or_failed``, and
    never a probe failure (``fail_count`` does not move) -- so it is
    simply retried, from scratch, on the next run.
    """

    unchanged: int = 0
    changed: int = 0
    inconclusive_or_failed: int = 0
    not_completed: int = 0


@dataclass(frozen=True, slots=True)
class SourceCoopSummary:
    """The build summary line's four counts (task brief item 4: "counts
    only" -- never an exception message, response body, or anything else
    from the Source Cooperative API). ``api``/``legacy_guess``/``proxy``
    are how many of THIS run's successful probe outcomes ended up on each
    kind of ``read_url`` (``ProbeOutcome.source_coop_kind``, counted only
    for a ``href`` under ``sourcecoop.SOURCE_COOP_PREFIX``); a tileset
    this run merely carried forward (a freshness check that came back
    unchanged, so no probe ran at all) is not counted, in the same spirit
    as ``FreshnessSummary``'s own counts being per-run, not cumulative.
    ``lookup_failures`` is ``sourcecoop.SourceCoopLookup.lookup_failures``
    for this run's one lookup object: how many distinct products the
    Source Cooperative API itself could not be read for.
    """

    api: int = 0
    legacy_guess: int = 0
    proxy: int = 0
    lookup_failures: int = 0


def summarize_source_coop_outcomes(
    outcomes: Mapping[str, ProbeOutcome], *, lookup_failures: int
) -> SourceCoopSummary:
    """``SourceCoopSummary`` for one run's probe ``outcomes`` (task brief
    item 4). Only a successful outcome's ``source_coop_kind`` is counted
    (a failed probe's ``read_url``/``source_coop_kind`` describe nothing
    about this run's Source Cooperative activity)."""
    counts = {"api": 0, "legacy_guess": 0, "proxy": 0}
    for outcome in outcomes.values():
        if outcome.ok and outcome.source_coop_kind in counts:
            counts[outcome.source_coop_kind] += 1
    return SourceCoopSummary(
        api=counts["api"],
        legacy_guess=counts["legacy_guess"],
        proxy=counts["proxy"],
        lookup_failures=lookup_failures,
    )


async def probe_with_freshness_checks(
    client: httpx.AsyncClient,
    *,
    must_probe: Sequence[str],
    freshness_candidates: Sequence[FreshnessItem],
    limiter: Limiter | None = None,
    deadline_seconds: float = DEFAULT_PROBE_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    resolver: Resolver | None = None,
    mirror_lookup: sourcecoop_mod.SourceCoopLookup | None = None,
) -> tuple[dict[str, ProbeOutcome], FreshnessSummary]:
    """One probing step, with freshness checks (stale-archive brief).

    ``must_probe`` (never probed, previous status not ``ok``, probed
    7+ days ago, or ``--full-probe``) is fully probed first, through the
    ordinary ``probe_many``, with the WHOLE deadline still ahead of it.
    Only once that finishes do ``freshness_candidates`` -- the archives
    the 7-day rule would otherwise skip -- get their ``HEAD`` checks,
    against whatever of the deadline remains. This ordering (point 3:
    "archives that MUST be probed anyway are not starved by the checks")
    means a freshness check never has a chance to take a concurrency slot
    or wall-clock time away from a probe that has to happen regardless;
    in the worst case (the deadline is already exhausted by ``must_probe``)
    every freshness check is simply not run and the archive is carried
    forward unchanged, exactly like a skipped archive is today.

    An archive whose check comes back ``FRESHNESS_CHANGED`` or
    ``FRESHNESS_INCONCLUSIVE`` is fully probed too, in a second
    ``probe_many`` call against whatever deadline remains after the
    checks. Returns the merged probe outcomes (``must_probe`` plus any
    archive the checks decided to re-probe) and the run's
    ``FreshnessSummary``.

    Review fix round 1, I3: a re-probe this second ``probe_many`` call
    itself cuts off on the deadline (``ProbeOutcome.deadline_exceeded``)
    is NOT a probe failure -- scheduling pressure, not anything about the
    archive -- so that outcome is dropped from the returned mapping
    entirely (the caller then carries the record forward exactly as a
    never-run check would) and counted in ``not_completed`` instead of
    ``changed``/``inconclusive_or_failed``. A re-probe that fails for any
    other reason is an ordinary probe failure, kept and counted as usual.
    """
    limiter = limiter or Limiter()
    deadline_at = clock() + deadline_seconds

    primary_outcomes = await probe_many(
        client,
        must_probe,
        limiter=limiter,
        deadline_seconds=max(deadline_at - clock(), 0.0),
        clock=clock,
        resolver=resolver,
        mirror_lookup=mirror_lookup,
    )

    async def _checked(item: FreshnessItem) -> tuple[str, str | None]:
        remaining = deadline_at - clock()
        if remaining <= 0:
            return item.href, None
        try:
            outcome = await asyncio.wait_for(
                check_freshness(
                    client,
                    item.href,
                    stored_etag=item.stored_etag,
                    stored_last_modified=item.stored_last_modified,
                    stored_size=item.stored_size,
                    limiter=limiter,
                    resolver=resolver,
                ),
                timeout=remaining,
            )
        except TimeoutError:
            return item.href, None
        except Exception:  # noqa: BLE001 - one check's bug must not crash the batch
            return item.href, FRESHNESS_INCONCLUSIVE
        return item.href, outcome

    raw_checks = await asyncio.gather(
        *(_checked(item) for item in freshness_candidates), return_exceptions=True
    )

    unchanged = changed = inconclusive_or_failed = not_completed = 0
    #: href -> whether its check said CHANGED (vs. INCONCLUSIVE) -- needed
    #: after the second probe_many call decides whether each one is a
    #: genuine probe result or itself cut off by the deadline (I3).
    reprobe_was_changed: dict[str, bool] = {}
    for item, result in zip(freshness_candidates, raw_checks, strict=True):
        if isinstance(result, BaseException):
            href, outcome = item.href, FRESHNESS_INCONCLUSIVE
        else:
            href, outcome = result
        if outcome is None:
            not_completed += 1
        elif outcome == FRESHNESS_UNCHANGED:
            unchanged += 1
        elif outcome == FRESHNESS_CHANGED:
            reprobe_was_changed[href] = True
        else:
            reprobe_was_changed[href] = False

    secondary_outcomes: dict[str, ProbeOutcome] = {}
    if reprobe_was_changed:
        raw_secondary = await probe_many(
            client,
            sorted(reprobe_was_changed),
            limiter=limiter,
            deadline_seconds=max(deadline_at - clock(), 0.0),
            clock=clock,
            resolver=resolver,
            mirror_lookup=mirror_lookup,
        )
        for href, outcome in raw_secondary.items():
            if outcome.deadline_exceeded:
                # Scheduling pressure, not a probe result: dropped entirely
                # so the caller carries the record forward unchanged, same
                # as a check that never ran at all.
                not_completed += 1
                continue
            secondary_outcomes[href] = outcome
            if reprobe_was_changed[href]:
                changed += 1
            else:
                inconclusive_or_failed += 1

    summary = FreshnessSummary(
        unchanged=unchanged,
        changed=changed,
        inconclusive_or_failed=inconclusive_or_failed,
        not_completed=not_completed,
    )
    return {**primary_outcomes, **secondary_outcomes}, summary


# ---------------------------------------------------------------------------
# COG probing (task-3 brief, contracts.md §18): exactly two ranged reads,
# never a whole image.
# ---------------------------------------------------------------------------

#: Task-3 brief: the first read is always bytes 0-16383, same shape as
#: PMTiles' own ``INITIAL_RANGE_LENGTH`` but named separately -- the two
#: formats' first reads mean different things and must stay free to
#: change independently.
COG_INITIAL_RANGE_LENGTH = 16384

#: Safety cap on the second, targeted read: never trusted blindly even
#: though it is sized from a value this module itself computed (fix round
#: 1 in spirit, "a declared length is still an input"). Far more generous
#: than any real directory block; this bounds a corrupt or hostile ghost
#: declaration, not real COGs.
MAX_COG_IFD_CHAIN_LENGTH = 8 * 1024 * 1024

#: GDAL's COG driver (``LAYOUT=IFDS_BEFORE_DATA``) writes a short ASCII
#: comment right after the TIFF header declaring exactly how many bytes
#: follow it before the first byte of tile/strip pixel data -- every IFD
#: (main image and every overview) and every tag's external value array
#: is guaranteed to live inside that span. ``probe_cog``'s second read
#: uses this number directly rather than walking the IFD chain blind.
_GHOST_METADATA_LINE_RE = re.compile(rb"GDAL_STRUCTURAL_METADATA_SIZE=(\d+) bytes\n")

_TIFF_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}
_TIFF_TYPE_STRUCT = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i", 11: "f", 12: "d"}

TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_SAMPLES_PER_PIXEL = 277
TAG_TILE_WIDTH = 322
TAG_TILE_LENGTH = 323
TAG_SAMPLE_FORMAT = 339
#: fix round 1, I1: the pixel's ground sample distance in the file's own
#: model (CRS) units -- ``(ScaleX, ScaleY, ScaleZ)`` DOUBLEs -- is what
#: ``zoom_from_gsd`` below turns into a COG's real ``maxzoom``.
TAG_MODEL_PIXEL_SCALE = 33550
TAG_GDAL_NODATA = 42113
TAG_GEO_KEY_DIRECTORY = 34735

_PROJECTED_CS_TYPE_GEO_KEY = 3072
_GEOGRAPHIC_TYPE_GEO_KEY = 2048

#: fix round 1, C1 + I1: both a COG's ``maxzoom`` and a Zarr level's zoom
#: are derived the same way -- a ground sample distance converted to a
#: WebMercator zoom -- rather than from any explicit "zoom" metadata field
#: (review round 1, C1: no real zarr.json sample has one; see
#: ``probe_zarr`` below). WGS84 equatorial radius, matching the Web
#: Mercator (EPSG:3857) definition.
_WEB_MERCATOR_CIRCUMFERENCE_M = 2 * math.pi * 6378137.0

#: Equatorial degrees-to-metres approximation, used only to put a
#: geographic (degree-denominated) ground sample distance on the same
#: footing as a projected (metre-denominated) one before the zoom formula
#: below. contracts.md §18 does not require true per-latitude geodesy;
#: validated (fix round 1 report) against all three real Zarr stores'
#: own documented level tables and the real jrc COG's measured ground
#: resolution, all of which this approximation reproduces exactly or to
#: the nearest integer zoom.
_METERS_PER_DEGREE = _WEB_MERCATOR_CIRCUMFERENCE_M / 360.0

#: Every spelling of a already-degrees CRS, prefixed or as bare digits
#: for the same reason ``_WEB_MERCATOR_CRS_CODES`` carries both: an Esri
#: ``spatial_reference`` object's numeric ``wkid`` reaches
#: ``_is_geographic_crs`` through ``_crs_code`` as bare digits, and an
#: ArcGIS service declaring plain ``{"wkid": 4326}`` is a real shape. A
#: geographic CRS missing from this set costs its record the degree
#: bounds it already had, so the two sets must stay symmetric.
_GEOGRAPHIC_CRS_CODES = frozenset(
    {"EPSG:4326", "EPSG:4269", "EPSG:4267", "4326", "4269", "4267"}
)

#: contracts.md §4's slippy-tile Web Mercator latitude limit -- the one
#: definition in this package (``mosaics`` imports it for its own tile
#: math), clamped here for the same reason rio-tiler/morecantile clamp
#: it: ``cos``/``tan`` of a pole is useless to every formula below.
MAX_WEB_MERCATOR_LAT = 85.05112878

#: Absolute ceiling (and the fallback value when no ground sample
#: distance is available at all) for a zoom derived by ``zoom_from_gsd``.
#: Was ``rasters.MAX_RASTER_ZOOM`` duplicated here; same value, same
#: reason (keep this module free of any dependency on ``rasters.py``).
MAX_COMPUTED_ZOOM = 22


def _is_geographic_crs(crs: str | None) -> bool:
    return crs is not None and crs.upper() in _GEOGRAPHIC_CRS_CODES


#: Every spelling of Web Mercator a real store has been seen to declare
#: (``proj:code``/``spatial_reference``): the EPSG code, Esri's own
#: ``102100`` alias for it, and the long-deprecated ``900913``, each
#: either prefixed or as bare digits -- the bare form is what
#: ``_crs_code`` below produces out of an Esri ``spatial_reference``
#: object's own numeric ``wkid``. Matched case-insensitively.
_WEB_MERCATOR_CRS_CODES = frozenset(
    {"EPSG:3857", "EPSG:102100", "EPSG:900913", "3857", "102100", "900913"}
)

#: The northing of ``MAX_WEB_MERCATOR_LAT`` -- the same square extent
#: ``wmts.py``'s own ``_TOP_LEFT_CORNER`` states, derived here from the
#: one latitude limit this module already defines rather than restated as
#: a second literal. Only a clamp: a store whose declared bbox runs past
#: the projection's own valid range must not make ``atan``/``exp`` below
#: produce a latitude no tile grid has.
_HALF_WEB_MERCATOR_EXTENT_M = (_WEB_MERCATOR_CIRCUMFERENCE_M / (2 * math.pi)) * math.log(
    math.tan(math.pi / 4.0 + math.radians(MAX_WEB_MERCATOR_LAT) / 2.0)
)


def _is_web_mercator_crs(crs: str | None) -> bool:
    return crs is not None and crs.upper() in _WEB_MERCATOR_CRS_CODES


def _crs_code(crs: object) -> str | None:
    """One comparable CRS code string out of whatever a store's own CRS
    attribute holds.

    A string (``proj:code``'s ``"EPSG:3857"``) is returned as it stands.
    An Esri ``spatial_reference`` OBJECT -- ``{"wkid": 102100,
    "latestWkid": 3857}``, the Italy store's own second spelling and the
    only one a store that omits ``proj:code`` would carry -- yields its
    ``latestWkid`` in preference to its ``wkid``, because that is where
    Esri puts the modern EPSG code when the two disagree (102100 is its
    own legacy alias for 3857). Stringified bare, which is why
    ``_WEB_MERCATOR_CRS_CODES`` carries the bare-digit spellings too.
    ``None`` for anything else, including an object carrying neither
    key."""
    if isinstance(crs, str):
        return crs
    if isinstance(crs, Mapping):
        for key in ("latestWkid", "wkid"):
            value = crs.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return str(value)
            if isinstance(value, str) and value:
                return value
    return None


def _crs_string(crs: object) -> str | None:
    """The CRS string to RECORD for a store, as against ``_crs_code``'s
    bare code for comparing: contracts.md §18 states a record's ``crs``
    as a clean ``"EPSG:3857"``, and the engine opens the store by handing
    exactly this value to ``rioxarray``'s ``write_crs``
    (``app.py``'s ``_zarr_opener``).

    A string is recorded as the store wrote it. An Esri
    ``spatial_reference`` OBJECT becomes an ``EPSG:`` string rather than
    the ``str()`` of a dict, which rasterio refuses outright ("CRS
    appears to be JSON but is not valid") -- a store that declares its
    CRS only that way would otherwise 502 on every tile while carrying
    perfectly good bounds. Esri's own Web Mercator aliases (``102100``,
    ``900913``) resolve to ``EPSG:3857``, the code they alias, because
    neither names anything in the EPSG database."""
    code = _crs_code(crs)
    if code is None or isinstance(crs, str):
        return code
    if code.upper() in _WEB_MERCATOR_CRS_CODES:
        return "EPSG:3857"
    return f"EPSG:{code}" if code.isdigit() else code


def wgs84_bounds(
    bounds: tuple[float, float, float, float] | None, crs: object
) -> tuple[float, float, float, float] | None:
    """``bounds``, stated in ``crs``'s own units, as WGS84 degrees
    ``(w, s, e, n)`` -- ``docs/contracts.md`` §18's rule that a raster
    record's ``bounds`` is always degrees, whatever its ``crs`` says
    (issue #112: the Italy Zarr store declares ``EPSG:3857`` and a
    ``spatial:bbox`` in METRES, which reached TileJSON 3.0's
    degrees-only ``bounds``/``center`` unconverted, so every client that
    frames a layer from them framed empty ocean).

    Handled without a projection library, because only two families of
    CRS need handling and both are closed-form: a geographic CRS
    (``_GEOGRAPHIC_CRS_CODES``) is already degrees and passes through,
    and Web Mercator inverts analytically. ``None`` for anything else --
    a store in, say, a UTM zone gets no bounds at all rather than wrong
    ones, which is exactly what every ``kind: "cog"`` record already
    carries (``rasters._build_record`` writes ``bounds=None`` there) and
    what ``documents.DEFAULT_RASTER_BOUNDS`` already covers.

    ``crs`` is the store's attribute value as found, not necessarily a
    string: ``_crs_code`` reduces an Esri ``spatial_reference`` object to
    a comparable code first, so a store that declares Web Mercator only
    that way (no ``proj:code``) converts like any other.
    """
    if bounds is None:
        return None
    west, south, east, north = bounds
    code = _crs_code(crs)
    if _is_geographic_crs(code):
        return bounds
    if not _is_web_mercator_crs(code):
        return None
    radius = _WEB_MERCATOR_CIRCUMFERENCE_M / (2 * math.pi)

    def _lon(x: float) -> float:
        return max(-180.0, min(180.0, math.degrees(x / radius)))

    def _lat(y: float) -> float:
        clamped = max(-_HALF_WEB_MERCATOR_EXTENT_M, min(_HALF_WEB_MERCATOR_EXTENT_M, y))
        return math.degrees(2.0 * math.atan(math.exp(clamped / radius)) - math.pi / 2.0)

    return (_lon(west), _lat(south), _lon(east), _lat(north))


def _gsd_in_meters(gsd: float, crs: str | None, latitude: float | None = None) -> float:
    """``gsd`` in metres on the ground.

    A degree of LONGITUDE is ``_METERS_PER_DEGREE`` only on the equator;
    at ``latitude`` it is that times ``cos(latitude)`` (review of #40:
    the correction that stops a geographic-CRS zoom double-counting the
    same cosine -- see ``zoom_from_gsd``). ``latitude=None`` keeps the
    equatorial conversion every pre-#40 caller already gets."""
    if not _is_geographic_crs(crs):
        return gsd
    meters = gsd * _METERS_PER_DEGREE
    if latitude is None:
        return meters
    clamped = max(-MAX_WEB_MERCATOR_LAT, min(MAX_WEB_MERCATOR_LAT, latitude))
    return meters * math.cos(math.radians(clamped))


def zoom_from_gsd(gsd: float, crs: str | None, *, latitude: float | None = None) -> int:
    """The WebMercator zoom whose nominal resolution (``circumference /
    (256 * 2**zoom)``) is closest to a ground sample distance of ``gsd``
    native-CRS units, clamped to ``[0, MAX_COMPUTED_ZOOM]`` (fix round 1,
    C1 + I1). Shared by a COG's ``maxzoom`` (from its
    ``ModelPixelScaleTag``) and every Zarr level's zoom (from its
    ``spatial:transform``) -- both are "pixel size in native units",
    the only input this formula needs.

    ``latitude`` (#36 G3, used by ``mosaics.zoom_for_gsd``) is the
    latitude the ground sample distance was measured at. A WebMercator
    tile's own ground resolution is ``circumference · cos(latitude) /
    (256 · 2**zoom)`` -- the equatorial form this function used before,
    and still uses when ``latitude`` is ``None``, overstates the zoom a
    mid-latitude dataset needs to reach its native resolution (a z19
    pixel is 30 cm at the equator but 23 cm at 38.6°N). ``None`` keeps
    the previous value byte-for-byte for every existing caller: a COG
    probe reads a pixel scale without ever knowing where on the globe
    the file sits, and a Zarr store's levels are compared to each other
    rather than to a ground truth.

    ``latitude`` enters in BOTH places or neither (review of #40): the
    ground resolution above, and the degrees→metres conversion of a
    geographic ``gsd`` (``_gsd_in_meters``), because a degree of
    longitude shrinks with the same cosine. For a geographic CRS the two
    cancel exactly and the answer is latitude-INDEPENDENT:
    ``round(log2(360 / (256 · gsd_degrees)))`` -- which is correct,
    since a degree pixel and a WebMercator pixel are stretched by the
    same factor at every latitude. Applying the cosine only to the
    resolution (the first cut of #40 did) made every high-latitude
    geographic mosaic refuse real pixels: ``gwl-fcs30d``'s 0.0002695°
    items came out z11 at 66.5°N instead of the z12 they resolve at
    everywhere. For a PROJECTED (metre) ``gsd`` only the resolution
    factor applies, and the zoom does fall with latitude."""
    meters = _gsd_in_meters(gsd, crs, latitude)
    if meters <= 0:
        return MAX_COMPUTED_ZOOM
    circumference = _WEB_MERCATOR_CIRCUMFERENCE_M
    if latitude is not None:
        clamped = max(-MAX_WEB_MERCATOR_LAT, min(MAX_WEB_MERCATOR_LAT, latitude))
        circumference *= math.cos(math.radians(clamped))
    zoom = round(math.log2(circumference / (256 * meters)))
    return max(0, min(MAX_COMPUTED_ZOOM, zoom))


@dataclass(frozen=True, slots=True)
class CogProbe:
    """Everything ``rasters.records`` needs from one successful COG probe
    (contracts.md §18 ``full.json`` raster-record fields)."""

    band_count: int
    dtype: str
    nodata: float | None
    crs: str | None
    overview_count: int
    tile_width: int | None
    tile_height: int | None
    has_internal_tiling: bool
    #: fix round 1, I1: ``zoom_from_gsd`` applied to ``ModelPixelScaleTag``,
    #: or ``None`` when the COG carries no pixel-scale tag at all (a real
    #: GDAL-written COG always does; ``rasters._build_record`` falls back
    #: to a fixed zoom only in that unexpected case).
    maxzoom: int | None


@dataclass(frozen=True, slots=True)
class ZarrLevel:
    """One entry of a Zarr record's ``levels`` (contracts.md §18)."""

    path: str
    factor: int
    zoom: int


@dataclass(frozen=True, slots=True)
class ZarrProbe:
    """Everything ``rasters.records`` needs from one successful Zarr probe."""

    zarr_format: int | None
    consolidated: bool
    #: The store's own declared CRS, verbatim -- what the engine writes
    #: back onto every group it opens (``app._zarr_opener``).
    crs: str | None
    #: WGS84 degrees ``(w, s, e, n)``, NEVER ``crs``'s own units (issue
    #: #112): the store's declared bbox run through ``wgs84_bounds``, and
    #: ``None`` when the store declares none or declares one in a CRS
    #: this module cannot invert without a projection library.
    bounds: tuple[float, float, float, float] | None
    levels: tuple[ZarrLevel, ...]
    #: Names of the store's own data variables -- consolidated-metadata
    #: arrays whose dimensions include both "x" and "y" (coordinate
    #: arrays never do). Empty when the store has no consolidated
    #: metadata. The rollout's FTW-features fix: a store with no
    #: STAC-visible ``cube:variables`` but exactly one data variable
    #: still has an unambiguous name to render with.
    data_vars: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProbeFailure:
    """A failed COG or Zarr probe -- the shared failure shape for both
    (contracts.md §8: every raster probe failure is a warning, never an
    abort; ``rasters.records`` is what turns this into one)."""

    fail_reason: str


@dataclass(frozen=True, slots=True)
class _IfdEntry:
    tag: int
    type: int
    count: int
    raw_value_field: bytes


@dataclass(frozen=True, slots=True)
class _TiffFormat:
    """Which of classic TIFF (magic 42, 4-byte offsets) or BigTIFF (magic
    43, 8-byte offsets) a header turned out to be (fix round 1, C2: the
    real jrc COG -- ``epoch/jrc-global-forest-cover-2020`` -- is BigTIFF,
    confirmed from its live first bytes; the original implementation
    only understood classic TIFF and rejected it outright)."""

    endian: str
    big: bool

    @property
    def offset_fmt(self) -> str:
        return "Q" if self.big else "I"

    @property
    def offset_size(self) -> int:
        return 8 if self.big else 4

    @property
    def count_field_fmt(self) -> str:
        return "Q" if self.big else "H"

    @property
    def count_field_size(self) -> int:
        return 8 if self.big else 2

    @property
    def header_length(self) -> int:
        return 16 if self.big else 8

    @property
    def entry_size(self) -> int:
        """tag(2) + type(2) + count(offset_size) + value/offset(offset_size)."""
        return 4 + 2 * self.offset_size


def _parse_tiff_header(buf: bytes) -> tuple[_TiffFormat, int]:
    """``(format, ifd0_offset)`` from a classic TIFF (magic 42) or
    BigTIFF (magic 43, fix round 1 C2) header. Any other byte-order
    marker or magic number is reported as an ordinary parse failure,
    not a crash."""
    if len(buf) < 8:
        raise ValueError("buffer too short for a TIFF header")
    order = buf[0:2]
    if order == b"II":
        endian = "<"
    elif order == b"MM":
        endian = ">"
    else:
        raise ValueError(f"not a TIFF byte-order marker: {order!r}")
    magic = struct.unpack_from(endian + "H", buf, 2)[0]
    if magic == 42:
        ifd0_offset = struct.unpack_from(endian + "I", buf, 4)[0]
        return _TiffFormat(endian=endian, big=False), ifd0_offset
    if magic == 43:
        if len(buf) < 16:
            raise ValueError("buffer too short for a BigTIFF header")
        offset_byte_size = struct.unpack_from(endian + "H", buf, 4)[0]
        if offset_byte_size != 8:
            raise ValueError(f"unexpected BigTIFF offset byte size {offset_byte_size}")
        ifd0_offset = struct.unpack_from(endian + "Q", buf, 8)[0]
        return _TiffFormat(endian=endian, big=True), ifd0_offset
    raise ValueError(f"unexpected TIFF magic number {magic}")


def _directory_end_offset(buf: bytes, header_length: int) -> int | None:
    """Byte offset (from file start) where the GDAL COG ghost comment's
    own text ends, or ``None`` when the comment isn't present --
    immediately after the header, as GDAL always places it (8 bytes for
    classic TIFF, 16 for BigTIFF -- fix round 1, C2).

    task 15b fix: despite this function's name (kept for the smallest
    diff; callers must not trust it as "where the IFD chain ends"), the
    returned offset lands at or one alignment byte before IFD0's own
    offset in every real GDAL COG measured so far -- it tells a caller
    nothing about how far the IFD chain (which starts there and
    continues through every overview and external tag array) actually
    extends. ``probe_cog`` only uses it, when it usefully exceeds
    ``ifd0_offset``, as an exact second-read span for the rarer case
    where it genuinely does cover more; otherwise it falls back to the
    same blind, capped read a missing marker already got (fix round 1,
    I5)."""
    match = _GHOST_METADATA_LINE_RE.match(buf, header_length)
    if match is None or match.start() != header_length:
        return None
    return match.end() + int(match.group(1))


def _parse_ifd(buf: bytes, offset: int, fmt: _TiffFormat) -> tuple[dict[int, _IfdEntry], int]:
    """One IFD's tag entries (by tag id) and its "next IFD" offset."""
    count_size = fmt.count_field_size
    if offset + count_size > len(buf):
        raise ValueError("an IFD's entry count is outside the read buffer")
    count = struct.unpack_from(fmt.endian + fmt.count_field_fmt, buf, offset)[0]
    entries: dict[int, _IfdEntry] = {}
    pos = offset + count_size
    entry_size = fmt.entry_size
    value_size = fmt.offset_size
    for _ in range(count):
        if pos + entry_size > len(buf):
            raise ValueError("an IFD entry is outside the read buffer")
        tag, type_ = struct.unpack_from(fmt.endian + "HH", buf, pos)
        value_count = struct.unpack_from(fmt.endian + fmt.offset_fmt, buf, pos + 4)[0]
        value_start = pos + 4 + value_size
        entries[tag] = _IfdEntry(
            tag=tag,
            type=type_,
            count=value_count,
            raw_value_field=buf[value_start : value_start + value_size],
        )
        pos += entry_size
    if pos + value_size > len(buf):
        raise ValueError("an IFD's next-IFD offset is outside the read buffer")
    next_offset = struct.unpack_from(fmt.endian + fmt.offset_fmt, buf, pos)[0]
    return entries, next_offset


def _entry_bytes(buf: bytes, entry: _IfdEntry, fmt: _TiffFormat) -> bytes:
    size = _TIFF_TYPE_SIZE.get(entry.type)
    if size is None:
        raise ValueError(f"unsupported TIFF tag type {entry.type}")
    total = size * entry.count
    value_size = fmt.offset_size
    if total <= value_size:
        return entry.raw_value_field[:total]
    offset = struct.unpack_from(fmt.endian + fmt.offset_fmt, entry.raw_value_field, 0)[0]
    if offset < 0 or offset + total > len(buf):
        raise ValueError("an external tag value is outside the read buffer")
    return buf[offset : offset + total]


def _entry_values(buf: bytes, entry: _IfdEntry, fmt: _TiffFormat) -> list[float]:
    type_fmt = _TIFF_TYPE_STRUCT.get(entry.type)
    if type_fmt is None:
        raise ValueError(f"unsupported TIFF tag type {entry.type} for a numeric read")
    raw = _entry_bytes(buf, entry, fmt)
    return list(struct.unpack_from(fmt.endian + type_fmt * entry.count, raw, 0))


def _entry_ascii(buf: bytes, entry: _IfdEntry, fmt: _TiffFormat) -> str:
    raw = _entry_bytes(buf, entry, fmt)
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")


def _crs_from_geokeys(
    buf: bytes, entries: Mapping[int, _IfdEntry], fmt: _TiffFormat
) -> tuple[str | None, bool]:
    """``(crs, is_geographic)`` -- ``is_geographic`` is true only when the
    matched key is ``GeographicTypeGeoKey`` (fix round 1, I1: needed to
    decide whether a ``ModelPixelScaleTag`` GSD is in degrees or metres
    before ``zoom_from_gsd`` can use it)."""
    entry = entries.get(TAG_GEO_KEY_DIRECTORY)
    if entry is None:
        return None, False
    try:
        values = _entry_values(buf, entry, fmt)
    except ValueError:
        return None, False
    if len(values) < 4:
        return None, False
    num_keys = int(values[3])
    for i in range(num_keys):
        base = 4 + i * 4
        if base + 4 > len(values):
            break
        key_id, tag_location, _count, value_offset = (int(v) for v in values[base : base + 4])
        if tag_location != 0:
            continue
        if key_id == _PROJECTED_CS_TYPE_GEO_KEY:
            return f"EPSG:{value_offset}", False
        if key_id == _GEOGRAPHIC_TYPE_GEO_KEY:
            return f"EPSG:{value_offset}", True
    return None, False


def _dtype_name(bits: int, sample_format: int) -> str:
    if sample_format == 3:
        return f"float{bits}"
    if sample_format == 2:
        return f"int{bits}"
    return f"uint{bits}"


def _walk_ifd_chain(
    buf: bytes, fmt: _TiffFormat, ifd0_offset: int
) -> tuple[dict[int, _IfdEntry], int]:
    """IFD0's own entries, plus how many further IFDs the "next IFD
    offset" chain holds (the COG's overview count: contracts.md §18).

    A cycle (a next-offset pointing back at an IFD already seen) stops
    the walk rather than looping forever -- defensive against a corrupt
    or hostile chain; it is never expected from a real COG.
    """
    entries0, next_offset = _parse_ifd(buf, ifd0_offset, fmt)
    seen = {ifd0_offset}
    overview_count = 0
    offset = next_offset
    while offset != 0 and offset not in seen:
        seen.add(offset)
        _, offset = _parse_ifd(buf, offset, fmt)
        overview_count += 1
    return entries0, overview_count


async def probe_cog(
    client: httpx.AsyncClient, href: str, *, limiter: Limiter, resolver: Resolver | None = None
) -> CogProbe | ProbeFailure:
    """Probe one COG href: exactly two ranged reads, never a whole image
    (task-3 brief).

    Read 1 is the TIFF header plus GDAL's COG "structural metadata" ghost
    comment (module-level docs above ``_directory_end_offset``). That
    comment's declared size covers only its own text -- it never bounds
    the IFD chain (the main image's IFD, every overview IFD chained
    after it, and every tag's external value array) that follows it, a
    real-world finding task 15b's fix made (see this function's body)
    after Task 3's own "exact span for the IFD chain" premise turned out
    to be a misreading of what GDAL's marker promises. Read 2 is
    therefore always a capped, blind read of the chain (fix round 1, I5
    ruling, now applied unconditionally rather than only when no marker
    is found at all): ``[0, MAX_COG_IFD_CHAIN_LENGTH)``, read once, never
    guessed smaller and never a third request.

    If the chain still doesn't fit in that capped read, the probe fails
    with a reason distinct from an ordinary corrupt-chain failure, naming
    the missing/unreliable marker as the reason a precise read wasn't
    possible.
    """
    try:
        first = await _fetch_range(
            client, href, 0, COG_INITIAL_RANGE_LENGTH, limiter=limiter, resolver=resolver
        )
    except _ResponseTooLarge as exc:
        return ProbeFailure(fail_reason=str(exc))
    except _UnsafeUrl as exc:
        return ProbeFailure(fail_reason=f"unsafe URL: {exc}")
    except httpx.HTTPError as exc:
        return ProbeFailure(fail_reason=f"request error: {_describe(exc)}")

    if first.status_code != 206:
        return ProbeFailure(fail_reason=f"unexpected status {first.status_code}")

    try:
        fmt, ifd0_offset = _parse_tiff_header(first.content)
    except ValueError as exc:
        return ProbeFailure(fail_reason=f"invalid TIFF header: {exc}")

    directory_end = _directory_end_offset(first.content, fmt.header_length)
    # task 15b fix: a real GDAL COG ghost comment's declared size covers
    # only the comment's OWN text, ending at (or one alignment byte
    # before) IFD0's own offset -- never past it. Confirmed against a
    # live World Bank FWI COG (this fix's trigger: ``directory_end`` came
    # out one byte *before* ``ifd0_offset``, so the "exact span" read
    # didn't even reach IFD0's first byte) -- the same pattern Task 3's
    # own fix round 1 saw against the real jrc COG and mis-read as
    # harmless alignment padding, since no automated test ever ran a
    # real network ``probe_cog`` against either to notice the second
    # read was coming back empty. The marker therefore never actually
    # bounds the IFD chain (main IFD + every overview + external tag
    # arrays); whenever it doesn't even reach past IFD0, it is treated
    # exactly like "no marker found" (fix round 1, I5's blind, capped
    # read) rather than trusted.
    used_ghost_marker = directory_end is not None and directory_end > ifd0_offset
    if not used_ghost_marker:
        directory_end = MAX_COG_IFD_CHAIN_LENGTH
    elif directory_end > MAX_COG_IFD_CHAIN_LENGTH:
        return ProbeFailure(
            fail_reason=(
                f"declared IFD chain of {directory_end} bytes exceeds the "
                f"{MAX_COG_IFD_CHAIN_LENGTH}-byte cap"
            )
        )

    try:
        second = await _fetch_range(
            client, href, 0, directory_end, limiter=limiter, resolver=resolver
        )
    except _ResponseTooLarge as exc:
        return ProbeFailure(fail_reason=str(exc))
    except _UnsafeUrl as exc:
        return ProbeFailure(fail_reason=f"unsafe URL: {exc}")
    except httpx.HTTPError as exc:
        return ProbeFailure(fail_reason=f"IFD-chain request error: {_describe(exc)}")

    if second.status_code != 206:
        return ProbeFailure(
            fail_reason=f"unexpected status {second.status_code} reading the IFD chain"
        )

    buf = second.content
    try:
        entries, overview_count = _walk_ifd_chain(buf, fmt, ifd0_offset)
    except ValueError as exc:
        if not used_ghost_marker:
            return ProbeFailure(
                fail_reason=(
                    "no GDAL structural-metadata marker found, and the IFD chain "
                    f"still extends past the {MAX_COG_IFD_CHAIN_LENGTH}-byte "
                    f"blind-read cap: {exc}"
                )
            )
        return ProbeFailure(fail_reason=f"invalid IFD chain: {exc}")

    try:
        bits_entry = entries.get(TAG_BITS_PER_SAMPLE)
        bits = int(_entry_values(buf, bits_entry, fmt)[0]) if bits_entry is not None else 8
        samples_entry = entries.get(TAG_SAMPLES_PER_PIXEL)
        band_count = int(_entry_values(buf, samples_entry, fmt)[0]) if samples_entry else 1
        format_entry = entries.get(TAG_SAMPLE_FORMAT)
        sample_format = int(_entry_values(buf, format_entry, fmt)[0]) if format_entry else 1
    except ValueError as exc:
        return ProbeFailure(fail_reason=f"invalid IFD chain: {exc}")

    nodata: float | None = None
    nodata_entry = entries.get(TAG_GDAL_NODATA)
    if nodata_entry is not None:
        try:
            nodata = float(_entry_ascii(buf, nodata_entry, fmt))
        except (ValueError, UnicodeDecodeError):
            nodata = None

    crs, _is_geographic = _crs_from_geokeys(buf, entries, fmt)

    tile_width = tile_height = None
    width_entry = entries.get(TAG_TILE_WIDTH)
    height_entry = entries.get(TAG_TILE_LENGTH)
    if width_entry is not None and height_entry is not None:
        try:
            tile_width = int(_entry_values(buf, width_entry, fmt)[0])
            tile_height = int(_entry_values(buf, height_entry, fmt)[0])
        except ValueError:
            tile_width = tile_height = None

    # fix round 1, I1: a COG's maxzoom from its real ground resolution,
    # not a fixed constant -- ``rasters._build_record`` derives minzoom
    # from ``overview_count`` the same way it already does for Zarr.
    maxzoom: int | None = None
    pixel_scale_entry = entries.get(TAG_MODEL_PIXEL_SCALE)
    if pixel_scale_entry is not None:
        try:
            scale_values = _entry_values(buf, pixel_scale_entry, fmt)
        except ValueError:
            scale_values = []
        if scale_values:
            gsd = abs(scale_values[0])
            if gsd > 0:
                maxzoom = zoom_from_gsd(gsd, crs)

    return CogProbe(
        band_count=band_count,
        dtype=_dtype_name(bits, sample_format),
        nodata=nodata,
        crs=crs,
        overview_count=overview_count,
        tile_width=tile_width,
        tile_height=tile_height,
        has_internal_tiling=tile_width is not None and tile_height is not None,
        maxzoom=maxzoom,
    )


# ---------------------------------------------------------------------------
# Zarr probing (task-3 brief, contracts.md §18): one capped GET of
# ``{href}/zarr.json``.
# ---------------------------------------------------------------------------

#: Measured against the three real stores (fix round 1, C1 -- fetched
#: 2026-12-07, see ``tests/fixtures/README.md``): Italy's ``zarr.json``
#: is 97,679 B, FTW predictions' is 133,913 B, FTW features' is 9,500 B.
#: 2 MiB is generous headroom over all three, not a realistic value.
MAX_ZARR_METADATA_BYTES = 2 * 1024 * 1024

ZARR_METADATA_FILENAME = "zarr.json"

#: Confirmed against all three real stores (fix round 1, C1): both
#: ``proj:code`` and ``spatial:bbox`` are present on every one of them.
#: Checked case-insensitively, first match wins; the second key in each
#: tuple is kept as a fallback for a store shaped differently from the
#: three sampled so far.
_ZARR_CRS_ATTRIBUTE_KEYS = ("proj:code", "spatial_reference")
_ZARR_BOUNDS_ATTRIBUTE_KEYS = ("spatial:bbox", "service_extent")


def _attr_lookup(attributes: Mapping[str, object], keys: Sequence[str]) -> object | None:
    if not isinstance(attributes, Mapping):
        return None
    lowered: dict[str, object] | None = None
    for key in keys:
        if key in attributes:
            return attributes[key]
        if lowered is None:
            lowered = {str(k).lower(): v for k, v in attributes.items()}
        if key.lower() in lowered:
            return lowered[key.lower()]
    return None


def _gsd_from_transform(entry: Mapping[str, object]) -> float | None:
    """The ground sample distance from a ``"spatial:transform"`` affine
    array's first element -- fix round 1, C1: the real field every
    sampled level/dataset entry (and every store's own top-level
    ``attributes``) actually carries, unlike the invented ``"zoom"`` key
    this task originally assumed."""
    transform = entry.get("spatial:transform")
    if not isinstance(transform, (list, tuple)) or not transform:
        return None
    try:
        return abs(float(transform[0]))
    except (TypeError, ValueError):
        return None


def _level_from_entry(
    entry: Mapping[str, object], *, default_crs: str | None
) -> tuple[str, float, str | None] | None:
    """One level's ``(identifier, ground sample distance, crs)`` (fix
    round 1, C1): Italy's object-shaped ``multiscales.layout`` keys each
    level ``"asset"``; the OME-NGFF list shape keys each one ``"path"``.
    Neither real document has a "zoom" field anywhere -- the caller
    turns the GSD into a zoom via ``zoom_from_gsd`` once every entry's
    GSD is known (factor is relative to the finest one, computed there
    too, not read from any per-entry field)."""
    identifier = entry.get("path")
    if identifier is None:
        identifier = entry.get("asset")
    if identifier is None:
        return None
    gsd = _gsd_from_transform(entry)
    if gsd is None:
        return None
    crs_raw = entry.get("crs", default_crs)
    crs = _crs_string(crs_raw)
    return str(identifier), gsd, crs


def _raw_level_entries(multiscales: object) -> list[Mapping[str, object]] | None:
    """Both real shapes (fix round 1, C1): Italy's ``multiscales`` is an
    object whose ``"layout"`` key **is itself** the 12-entry level list
    (not a sibling ``"levels"`` array, as this task originally assumed);
    FTW's is a list whose first element carries a ``"datasets"`` array
    (the OME-NGFF shape). ``None`` when ``multiscales`` is absent or
    neither shape is recognised."""
    if isinstance(multiscales, Mapping) and isinstance(multiscales.get("layout"), list):
        return [entry for entry in multiscales["layout"] if isinstance(entry, Mapping)]
    if isinstance(multiscales, list) and multiscales and isinstance(multiscales[0], Mapping):
        datasets = multiscales[0].get("datasets")
        if isinstance(datasets, list):
            return [entry for entry in datasets if isinstance(entry, Mapping)]
    return None


def _data_vars_from_consolidated(document: Mapping[str, object]) -> tuple[str, ...]:
    """Array names whose dimensions include both ``x`` and ``y``, read
    from zarr v3 consolidated metadata (``dimension_names``, with the
    zarr v2 ``_ARRAY_DIMENSIONS`` attribute as the fallback spelling) --
    the store's own data variables, as distinct from its coordinate
    arrays. Empty tuple when there is no consolidated metadata."""
    consolidated = document.get("consolidated_metadata")
    metadata = consolidated.get("metadata") if isinstance(consolidated, Mapping) else None
    if not isinstance(metadata, Mapping):
        return ()
    names: list[str] = []
    for name, node in sorted(metadata.items()):
        if not isinstance(node, Mapping) or node.get("node_type") != "array":
            continue
        dims = node.get("dimension_names")
        if not isinstance(dims, (list, tuple)):
            attrs = node.get("attributes")
            dims = attrs.get("_ARRAY_DIMENSIONS") if isinstance(attrs, Mapping) else None
        if isinstance(dims, (list, tuple)) and "x" in dims and "y" in dims:
            names.append(str(name))
    return tuple(names)


def _levels_from_multiscales(
    multiscales: object, *, default_crs: str | None
) -> list[ZarrLevel] | None:
    """``None`` when ``multiscales`` is absent or neither real shape is
    recognised (``_raw_level_entries``); otherwise every level's zoom is
    ``zoom_from_gsd`` of its own ground sample distance, and its factor
    is that GSD's ratio to the finest (smallest-GSD) level's -- both
    derived, not read from any explicit per-entry field (fix round 1,
    C1)."""
    raw = _raw_level_entries(multiscales)
    if not raw:
        return None
    parsed = [
        level
        for entry in raw
        if (level := _level_from_entry(entry, default_crs=default_crs)) is not None
    ]
    if not parsed:
        return None
    finest_gsd = min(gsd for _, gsd, _ in parsed)
    if finest_gsd <= 0:
        return None
    return [
        ZarrLevel(
            path=identifier,
            factor=max(1, round(gsd / finest_gsd)),
            zoom=zoom_from_gsd(gsd, crs),
        )
        for identifier, gsd, crs in parsed
    ]


async def _fetch_capped_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    cap: int,
    limiter: Limiter,
    resolver: Resolver | None = None,
) -> _RangeResponse:
    """A plain (non-ranged) GET, capped and streamed like every other
    fetch in this module: retried on 429/5xx honouring ``Retry-After``
    (capped), the same URL-safety check run once before any request."""
    unsafe = await ensure_safe_to_fetch(url, resolver=resolver)
    if unsafe:
        raise _UnsafeUrl("; ".join(unsafe))
    headers = {"User-Agent": USER_AGENT}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        async with limiter.acquire(url):
            async with client.stream(
                "GET", url, headers=headers, timeout=PER_REQUEST_TIMEOUT, follow_redirects=False
            ) as response:
                if response.status_code != 200:
                    if response.status_code not in _RETRYABLE_STATUSES or attempt == MAX_ATTEMPTS:
                        return _RangeResponse(
                            status_code=response.status_code, headers=response.headers, content=b""
                        )
                    delay = _retry_delay(response)
                    await asyncio.sleep(delay)
                    continue
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > cap:
                        raise _ResponseTooLarge(
                            f"{url} returned more than the requested {cap}-byte cap"
                        )
                return _RangeResponse(
                    status_code=200, headers=response.headers, content=bytes(chunks)
                )
    raise AssertionError("unreachable: the loop above always returns or raises")


async def probe_zarr(
    client: httpx.AsyncClient, href: str, *, limiter: Limiter, resolver: Resolver | None = None
) -> ZarrProbe | ProbeFailure:
    """Probe one Zarr store: a single capped GET of ``{href}/zarr.json``
    (task-3 brief), bounded at ``MAX_ZARR_METADATA_BYTES``."""
    url = href.rstrip("/") + "/" + ZARR_METADATA_FILENAME
    try:
        response = await _fetch_capped_get(
            client, url, cap=MAX_ZARR_METADATA_BYTES, limiter=limiter, resolver=resolver
        )
    except _ResponseTooLarge as exc:
        return ProbeFailure(fail_reason=str(exc))
    except _UnsafeUrl as exc:
        return ProbeFailure(fail_reason=f"unsafe URL: {exc}")
    except httpx.HTTPError as exc:
        return ProbeFailure(fail_reason=f"request error: {_describe(exc)}")

    if response.status_code != 200:
        return ProbeFailure(fail_reason=f"unexpected status {response.status_code}")

    try:
        document = json.loads(response.content)
    except ValueError as exc:
        return ProbeFailure(fail_reason=f"invalid JSON: {exc}")
    if not isinstance(document, dict):
        return ProbeFailure(fail_reason="zarr.json is not an object")

    attributes = document.get("attributes")
    attributes = attributes if isinstance(attributes, Mapping) else {}

    crs_raw = _attr_lookup(attributes, _ZARR_CRS_ATTRIBUTE_KEYS)
    crs = _crs_string(crs_raw)

    bounds_raw = _attr_lookup(attributes, _ZARR_BOUNDS_ATTRIBUTE_KEYS)
    bounds: tuple[float, float, float, float] | None = None
    if isinstance(bounds_raw, (list, tuple)) and len(bounds_raw) == 4:
        try:
            bounds = tuple(float(v) for v in bounds_raw)  # type: ignore[assignment]
        except (TypeError, ValueError):
            bounds = None
    # Issue #112: the store states its bbox in its OWN CRS's units, and
    # every consumer of a record's ``bounds`` -- TileJSON 3.0, the
    # catalog index, WMTS's tile-matrix limits, OGC API's bbox -- wants
    # WGS84 degrees. Converted here, at the one place a store's own
    # declared bbox and its own declared CRS are both in hand -- from
    # ``crs_raw``, the attribute as found, because a store that declares
    # its CRS only as an Esri ``spatial_reference`` object carries it in
    # that object's ``wkid``/``latestWkid``, which ``str()`` would bury.
    bounds = wgs84_bounds(bounds, crs_raw)

    levels = _levels_from_multiscales(attributes.get("multiscales"), default_crs=crs)
    if levels is None:
        # fix round 1, C1: FTW features has no multiscales at all, but
        # carries the exact same "spatial:transform" GSD on its own
        # top-level attributes that every multiscales level entry has --
        # the real document's own single-level ground resolution, not an
        # invented "raster:zoom" attribute.
        gsd = _gsd_from_transform(attributes)
        zoom_int = zoom_from_gsd(gsd, crs) if gsd else MAX_COMPUTED_ZOOM
        # "." (the store root), NEVER "0": the engine's zarrlevels module
        # opens the manifest path literally as a zarr group, and "0" is a
        # real subgroup name on pyramid stores (Italy's finest level) --
        # the engine's own ROOT_LEVEL_PATH sentinel for "no subgroup" is
        # ".". Writing "0" here sent the first live FTW-features tile
        # reads to a group that does not exist (GroupNotFoundError -> 502,
        # rollout 2026-12-08).
        levels = [ZarrLevel(path=".", factor=1, zoom=zoom_int)]

    zarr_format_raw = document.get("zarr_format")
    return ZarrProbe(
        zarr_format=zarr_format_raw if isinstance(zarr_format_raw, int) else None,
        consolidated="consolidated_metadata" in document,
        data_vars=_data_vars_from_consolidated(document),
        crs=crs,
        bounds=bounds,
        levels=tuple(levels),
    )


# ---------------------------------------------------------------------------
# Classes-sidecar rung (task-3 controller ruling, contracts.md §18 preset
# ladder rung 4).
# ---------------------------------------------------------------------------


def classes_sidecar_url(collection: Collection) -> str | None:
    """The classes-sidecar asset's absolute href for one collection, or
    ``None`` when it has none (``collection.metadata_assets``, populated
    by ``crawl.metadata_asset_candidates``). The first match wins when a
    collection somehow carries more than one -- not expected in practice,
    and never a reason to fail the probe."""
    assets = collection.metadata_assets
    return assets[0].href if assets else None
