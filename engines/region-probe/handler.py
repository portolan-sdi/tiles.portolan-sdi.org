"""Region probe Lambda: times short range reads of archive URLs.

One per gateway region (infra/lib/region-probe-stack.ts), invocable only by
the sync job's role. The sync job calls every region's copy with the same
batch of archive URLs and compares the timings to decide which region reads
a given storage group fastest (multi-region gateway plan, Task 5/8).

Python standard library only -- this file is the *whole* deployment
package (no `sync` imports, no third-party packages; see
``infra/lib/region-probe-stack.ts``, which zips this directory as-is).

Input (the Lambda event): ``{"urls": [str, ...]}`` plus optional
``"length"`` (default 16384), ``"timeout_ms"`` (default 5000, max 10000,
clamped not rejected), ``"attempts"`` (default 2, max 3, clamped not
rejected), ``"deadline_ms"`` (default 20000, the overall wall-clock budget
-- kept below the function's 30s Lambda timeout by its default, but not
itself clamped: a caller-supplied value above the Lambda timeout is simply
cut short by Lambda itself).

Output: ``{"region": "<AWS_REGION>", "results": [...]}`` where each result
is, in input order, either ``{"url": ..., "ms": <float>, "status": <int>}``
(the fastest of the attempts that completed) or ``{"url": ..., "error":
"<short reason>"}``. A result never includes anything from the response
beyond its status code and the timing -- no header or body content is ever
read into a string that could end up here.

**Untrusted input, trusted-ish caller**: only the sync job's IAM role can
invoke this function, but the URLs it's asked to read ultimately trace back
to publisher-supplied archive locations, so they get the same treatment as
any other attacker-influenced URL:

- ``https`` only, default port only, no userinfo, no literal IP address as
  the host (a real hostname only) -- checked before any network access, as
  part of input validation (a ``ValueError`` for the whole invocation, same
  as a malformed URL list).
- The hostname is resolved exactly once per URL and the resulting address
  is checked (rejecting a private, loopback or link-local result) *before*
  connecting -- and the connection is made to that same checked address
  (``_PinnedHTTPSConnection``), not re-resolved, so a DNS answer that
  changes between the check and the connect can't smuggle a request to an
  internal address past the check (TOCTOU / "DNS rebinding").
- No redirect is ever followed (``http.client`` doesn't follow redirects on
  its own; a 3xx response is simply recorded as that status).
- A response body is never read past ``length`` bytes, regardless of what
  the server claims or sends.
- A single bad or slow URL is recorded as that URL's ``"error"`` entry, not
  raised -- it never aborts the rest of the batch (the one exception being
  the upfront, pre-read structural validation of the whole event, where a
  bad field is rejected before anything runs at all).
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import time
from urllib.parse import urlsplit

#: Required by the task brief; distinct from the sync job's own probe UA
#: (``portolan_tiles_sync.probe.USER_AGENT``) -- this one is the sync job
#: timing reads *from* a region, not probing publisher archives.
USER_AGENT = "portolan-tiles-sync-region-probe (+https://tiles.portolan-sdi.org)"

_ALLOWED_KEYS = frozenset({"urls", "length", "timeout_ms", "attempts", "deadline_ms"})

_MAX_URLS = 64
_MAX_URL_LENGTH = 2048

_DEFAULT_LENGTH = 16384

_DEFAULT_TIMEOUT_MS = 5000
_MAX_TIMEOUT_MS = 10000

_DEFAULT_ATTEMPTS = 2
_MAX_ATTEMPTS = 3

_DEFAULT_DEADLINE_MS = 20000

#: Same wording as ``portolan_tiles_sync.probe``'s own deadline failure, for
#: one consistent vocabulary across the sync job and the thing it invokes.
_DEADLINE_ERROR = "probe deadline exceeded"

#: Never echo more than this many characters of a caller-supplied value in
#: a validation error message.
_MAX_ECHOED_VALUE_LENGTH = 80


def _truncate(value: object) -> str:
    text = str(value)
    return text if len(text) <= _MAX_ECHOED_VALUE_LENGTH else text[:_MAX_ECHOED_VALUE_LENGTH] + "…"


def _validate_url(url: str, *, field: str) -> None:
    """Syntactic checks only (no I/O): raises ``ValueError`` naming ``field``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ValueError(f"{field} is not a valid URL") from None

    if parts.scheme.lower() != "https":
        raise ValueError(f"{field} must use https")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{field} must not contain userinfo")
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"{field} has an invalid port") from None
    if port is not None:
        raise ValueError(f"{field} must not specify a port (default https port only)")

    hostname = parts.hostname
    if not hostname:
        raise ValueError(f"{field} must have a hostname")
    if _is_literal_ip(hostname):
        raise ValueError(f"{field} must use a hostname, not a literal IP address")


def _is_literal_ip(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def _validate(event: object) -> tuple[list[str], int, float, int, float]:
    """The whole event, validated. Raises ``ValueError`` (naming the field)
    before any network access is attempted -- the input is treated as
    untrusted even though only the sync role can invoke this function."""
    if not isinstance(event, dict):
        raise ValueError("event must be a JSON object")

    unknown = sorted(set(event) - _ALLOWED_KEYS, key=str)
    if unknown:
        names = ", ".join(_truncate(key) for key in unknown)
        raise ValueError(f"unknown field(s): {names}")

    urls = event.get("urls")
    if not isinstance(urls, list):
        raise ValueError("'urls' must be a list")
    if not urls:
        raise ValueError("'urls' must not be empty")
    if len(urls) > _MAX_URLS:
        raise ValueError(f"'urls' must list at most {_MAX_URLS} entries, got {len(urls)}")
    for index, url in enumerate(urls):
        field = f"urls[{index}]"
        if not isinstance(url, str):
            raise ValueError(f"{field} must be a string")
        if len(url) > _MAX_URL_LENGTH:
            raise ValueError(f"{field} exceeds {_MAX_URL_LENGTH} characters (got {len(url)})")
        _validate_url(url, field=field)

    length = event.get("length", _DEFAULT_LENGTH)
    if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
        raise ValueError(f"'length' must be a positive integer, got {_truncate(length)}")

    timeout_ms_raw = event.get("timeout_ms", _DEFAULT_TIMEOUT_MS)
    if (
        isinstance(timeout_ms_raw, bool)
        or not isinstance(timeout_ms_raw, (int, float))
        or timeout_ms_raw <= 0
    ):
        raise ValueError(f"'timeout_ms' must be a positive number, got {_truncate(timeout_ms_raw)}")
    timeout_ms = min(float(timeout_ms_raw), _MAX_TIMEOUT_MS)

    attempts_raw = event.get("attempts", _DEFAULT_ATTEMPTS)
    if isinstance(attempts_raw, bool) or not isinstance(attempts_raw, int) or attempts_raw <= 0:
        raise ValueError(f"'attempts' must be a positive integer, got {_truncate(attempts_raw)}")
    attempts = min(attempts_raw, _MAX_ATTEMPTS)

    deadline_ms_raw = event.get("deadline_ms", _DEFAULT_DEADLINE_MS)
    if (
        isinstance(deadline_ms_raw, bool)
        or not isinstance(deadline_ms_raw, (int, float))
        or deadline_ms_raw <= 0
    ):
        raise ValueError(
            f"'deadline_ms' must be a positive number, got {_truncate(deadline_ms_raw)}"
        )

    return urls, length, timeout_ms, attempts, float(deadline_ms_raw)


def _resolve_public_address(host: str) -> str:
    """Resolve ``host`` once and return the first address that is not
    private, loopback or link-local (and not multicast/reserved/etc. --
    anything ``ipaddress`` doesn't consider globally routable). Raises
    ``OSError`` when resolution fails or nothing it returns qualifies.
    """
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise OSError(f"could not resolve host: {exc}") from exc

    for _family, _type, _proto, _canonname, sockaddr in infos:
        candidate = sockaddr[0]
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.is_global and not address.is_multicast:
            return candidate

    raise OSError("host did not resolve to a public, routable address")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """An ``HTTPSConnection`` that connects to a pre-resolved, pre-checked
    IP address instead of resolving ``host`` again at connect time --
    closing the gap between ``_resolve_public_address``'s check and the
    real connection (a second, independent DNS lookup could otherwise
    return a different, unchecked address -- "DNS rebinding"). TLS still
    verifies the server's certificate against the original ``host`` via
    SNI, exactly as an ordinary ``HTTPSConnection`` would.
    """

    def __init__(self, host: str, address: str, *, timeout: float) -> None:
        super().__init__(host, timeout=timeout)
        self._pinned_address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_address, self.port), timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


#: One connection per host, reused across attempts (and across URLs that
#: share a host) within -- and, incidentally, across -- a Lambda
#: execution environment's warm invocations: reuse is the whole point of
#: timing "warm" reads, matching the measured cold/warm split this probe
#: exists to produce (see the multi-region gateway plan's measurements).
#: A connection that turns out to be unusable (closed by the peer, or left
#: with an unread body -- see ``_timed_read``) is dropped and removed here,
#: so a stale entry from an earlier invocation self-heals on next use
#: rather than wedging every later read against that host.
_connections: dict[str, http.client.HTTPSConnection] = {}


def _timed_read(url: str, *, timeout_s: float, length: int) -> tuple[float, int]:
    """One ranged read of ``url``: ``time.monotonic()`` around sending the
    request and reading up to ``length`` bytes of the response, whatever
    its status code. Returns ``(elapsed_ms, status)``.

    This is the module's one network seam; tests monkeypatch it directly
    rather than mocking sockets. Raises on any failure to get a timed
    response at all (DNS/connection/TLS/timeout) -- the caller
    (``_probe_one``) is what turns that into a per-URL error entry.
    """
    parts = urlsplit(url)
    host = parts.hostname
    assert host is not None  # validated by `_validate_url` before this is ever called
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    conn = _connections.get(host)
    if conn is None:
        address = _resolve_public_address(host)
        conn = _PinnedHTTPSConnection(host, address, timeout=timeout_s)
        _connections[host] = conn

    headers = {"Range": f"bytes=0-{length - 1}", "User-Agent": USER_AGENT}
    try:
        start = time.monotonic()
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        response.read(length)
        elapsed_ms = (time.monotonic() - start) * 1000.0
        status = response.status
        # A response that still has unread bytes past our cap (whatever its
        # status) is not safe to reuse -- the next request on this
        # connection would read this one's leftovers -- so drop it rather
        # than trust it again.
        if not response.isclosed():
            _connections.pop(host, None)
            conn.close()
    except Exception:
        _connections.pop(host, None)
        conn.close()
        raise

    return elapsed_ms, status


def _describe(exc: BaseException) -> str:
    message = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _probe_one(
    url: str, *, timeout_s: float, length: int, attempts: int, deadline_at: float
) -> dict:
    """``attempts`` timed reads of ``url``, keeping the fastest that
    completed. A failing attempt is retried with the next attempt, not
    raised; only when every attempt fails (or the deadline cuts the loop
    off before any succeeds) does this return an ``"error"`` entry.
    """
    best: tuple[float, int] | None = None
    last_error: str | None = None
    for _ in range(attempts):
        if time.monotonic() >= deadline_at:
            break
        try:
            ms, status = _timed_read(url, timeout_s=timeout_s, length=length)
        except Exception as exc:  # noqa: BLE001 - one URL's failure must not abort the batch
            last_error = _describe(exc)
            continue
        if best is None or ms < best[0]:
            best = (ms, status)

    if best is not None:
        return {"url": url, "ms": best[0], "status": best[1]}
    return {"url": url, "error": last_error or _DEADLINE_ERROR}


def handler(event: object, context: object) -> dict:
    urls, length, timeout_ms, attempts, deadline_ms = _validate(event)
    timeout_s = timeout_ms / 1000.0
    deadline_at = time.monotonic() + deadline_ms / 1000.0

    results = []
    for url in urls:
        if time.monotonic() >= deadline_at:
            results.append({"url": url, "error": _DEADLINE_ERROR})
            continue
        results.append(
            _probe_one(
                url, timeout_s=timeout_s, length=length, attempts=attempts, deadline_at=deadline_at
            )
        )

    return {"region": os.environ.get("AWS_REGION", ""), "results": results}
