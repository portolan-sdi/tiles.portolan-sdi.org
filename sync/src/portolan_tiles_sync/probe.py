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

from . import pmtiles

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
        return _LimiterSlot(self._global, self._host_semaphore(urlsplit(url).netloc))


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


async def _fetch_range(
    client: httpx.AsyncClient, url: str, start: int, length: int, *, limiter: Limiter
) -> httpx.Response:
    """One ranged GET, retried on 429/5xx honouring ``Retry-After`` (capped)."""
    headers = {"Range": f"bytes={start}-{start + length - 1}", "User-Agent": USER_AGENT}
    response: httpx.Response | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        async with limiter.acquire(url):
            response = await client.get(url, headers=headers, timeout=PER_REQUEST_TIMEOUT)
        if response.status_code not in _RETRYABLE_STATUSES or attempt == MAX_ATTEMPTS:
            return response
        await asyncio.sleep(_retry_delay(response))
    assert response is not None  # loop runs at least once
    return response


def _total_size(response: httpx.Response) -> int | None:
    content_range = response.headers.get("Content-Range", "")
    total = content_range.rsplit("/", 1)[-1] if "/" in content_range else ""
    if total.isdigit():
        return int(total)
    content_length = response.headers.get("Content-Length")
    if content_length is not None and content_length.isdigit():
        return int(content_length)
    return None


async def probe_archive(client: httpx.AsyncClient, url: str, *, limiter: Limiter) -> ProbeOutcome:
    """Probe one archive URL: header, then metadata if not already in hand."""
    try:
        response = await _fetch_range(client, url, 0, INITIAL_RANGE_LENGTH, limiter=limiter)
    except httpx.HTTPError as exc:
        return _failed(url, fail_reason=f"request error: {exc}")

    if response.status_code not in (200, 206):
        reason = f"unexpected status {response.status_code}"
        return _failed(url, status_code=response.status_code, fail_reason=reason)

    body = response.content
    accept_ranges = response.headers.get("Accept-Ranges") == "bytes"
    etag = response.headers.get("ETag")
    last_modified = response.headers.get("Last-Modified")
    size = _total_size(response)

    try:
        header = pmtiles.parse_header(body)
    except pmtiles.PmtilesError as exc:
        return _failed(url, status_code=response.status_code, fail_reason=str(exc))

    metadata_end = header.metadata_offset + header.metadata_length
    if header.metadata_length == 0:
        metadata_bytes = b""
    elif metadata_end <= len(body):
        metadata_bytes = body[header.metadata_offset : metadata_end]
    else:
        try:
            metadata_response = await _fetch_range(
                client, url, header.metadata_offset, header.metadata_length, limiter=limiter
            )
        except httpx.HTTPError as exc:
            return _failed(
                url, status_code=response.status_code, fail_reason=f"metadata request error: {exc}"
            )
        if metadata_response.status_code not in (200, 206):
            return _failed(
                url,
                status_code=metadata_response.status_code,
                fail_reason=f"metadata fetch failed with status {metadata_response.status_code}",
            )
        metadata_bytes = metadata_response.content

    try:
        metadata = pmtiles.parse_metadata(metadata_bytes, header)
    except pmtiles.PmtilesError as exc:
        return _failed(url, status_code=response.status_code, fail_reason=str(exc))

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
        vector_layers=pmtiles.vector_layers(metadata),
        fail_reason=None,
    )


def source_coop_rewrite(url: str) -> str | None:
    """The direct-S3 URL candidate for a ``data.source.coop`` URL, or ``None``."""
    if not url.startswith(SOURCE_COOP_PREFIX):
        return None
    rest = url[len(SOURCE_COOP_PREFIX) :]
    return f"{SOURCE_COOP_S3_PREFIX}{rest}"


async def probe_tileset(client: httpx.AsyncClient, href: str, *, limiter: Limiter) -> ProbeOutcome:
    """Probe ``href``; prefer the Source Cooperative S3 URL when it serves the
    identical header (contracts.md §3 ``u``, compared via the §3 ``v`` hash).
    """
    primary = await probe_archive(client, href, limiter=limiter)
    if not primary.ok:
        return primary

    s3_url = source_coop_rewrite(href)
    if s3_url is None:
        return primary

    try:
        s3_response = await _fetch_range(client, s3_url, 0, pmtiles.HEADER_LENGTH, limiter=limiter)
    except httpx.HTTPError:
        return primary
    if s3_response.status_code not in (200, 206):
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
                probe_tileset(client, url, limiter=limiter), timeout=remaining
            )
        except TimeoutError:
            return _failed(url, fail_reason="probe deadline exceeded")

    results = await asyncio.gather(*(_bounded(url) for url in urls))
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
