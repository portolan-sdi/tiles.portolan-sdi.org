"""Probe PMTiles archives over HTTP (task brief, contracts.md §3/§7).

One probe = a ranged GET for bytes 0-16383, then (only if the metadata JSON
does not already fit in that first read) a second ranged GET for the
metadata range from the parsed header. Concurrency is bounded globally and
per host; failures on 429/5xx are retried honouring ``Retry-After`` (capped);
a wall-clock deadline bounds the whole batch (``probe_many``).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx

from . import pmtiles, sanitize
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

#: read_url rule (task brief / contracts.md §3 `u`).
SOURCE_COOP_PREFIX = "https://data.source.coop/"
SOURCE_COOP_S3_PREFIX = "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/"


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


def _failed(url: str, *, fail_reason: str, status_code: int | None = None) -> ProbeOutcome:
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
    """The direct-S3 URL candidate for a ``data.source.coop`` URL, or ``None``."""
    if not url.startswith(SOURCE_COOP_PREFIX):
        return None
    rest = url[len(SOURCE_COOP_PREFIX) :]
    return f"{SOURCE_COOP_S3_PREFIX}{rest}"


async def probe_tileset(
    client: httpx.AsyncClient, href: str, *, limiter: Limiter, resolver: Resolver | None = None
) -> ProbeOutcome:
    """Probe ``href``; prefer the Source Cooperative S3 URL when it serves the
    identical header (contracts.md §3 ``u``, compared via the §3 ``v`` hash).
    """
    primary = await probe_archive(client, href, limiter=limiter, resolver=resolver)
    if not primary.ok:
        return primary

    s3_url = source_coop_rewrite(href)
    if s3_url is None:
        return primary

    try:
        s3_response = await _fetch_range(
            client, s3_url, 0, pmtiles.HEADER_LENGTH, limiter=limiter, resolver=resolver
        )
    except (_ResponseTooLarge, httpx.HTTPError, _UnsafeUrl):
        return primary
    if s3_response.status_code != 206:
        return primary

    s3_bytes = s3_response.content[: pmtiles.HEADER_LENGTH]
    if len(s3_bytes) < pmtiles.HEADER_LENGTH or pmtiles.version_token(s3_bytes) != primary.version:
        return primary

    return replace(primary, read_url=s3_url)


async def probe_many(
    client: httpx.AsyncClient,
    urls: Sequence[str],
    *,
    limiter: Limiter | None = None,
    deadline_seconds: float = DEFAULT_PROBE_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    resolver: Resolver | None = None,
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
            return _failed(url, fail_reason="probe deadline exceeded")
        try:
            return await asyncio.wait_for(
                probe_tileset(client, url, limiter=limiter, resolver=resolver), timeout=remaining
            )
        except TimeoutError:
            return _failed(url, fail_reason="probe deadline exceeded")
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
