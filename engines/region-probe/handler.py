"""Region probe Lambda: times short range reads of archive URLs.

One per gateway region (infra/lib/region-probe-stack.ts), invocable only by
the sync job's role. The sync job calls every region's copy with the same
batch of archive URLs and compares the timings to decide which region reads
a given storage group fastest (multi-region gateway plan, Task 5/8).

Python standard library only -- this file is the *whole* deployment
package (no `sync` imports, no third-party packages; see
``infra/lib/region-probe-stack.ts``, which zips this directory as-is).

Input (the Lambda event): ``{"urls": [str, ...]}`` plus optional
``"length"`` (default 16384, clamped to 1-1048576), ``"timeout_ms"``
(default 5000, clamped to 1-10000), ``"attempts"`` (default 2, clamped to
1-3), ``"deadline_ms"`` (default 20000, clamped to 1000-25000 -- kept
below the function's 30s Lambda timeout). None of these numeric fields is
ever rejected for being out of range; every one is clamped into its bound
instead (only the wrong *type*, or a missing/malformed ``urls``, raises).

Output: ``{"region": "<AWS_REGION>", "results": [...]}`` where each result
is, in input order, either ``{"url": ..., "ms": <float>, "status": <int>}``
(the fastest of the attempts that completed) or ``{"url": ..., "error":
"<token>[: <ExceptionClassName>]"}`` -- a fixed, short category token
(``_ERROR_*`` below), optionally followed by the failing exception's
*class name only*, never its message and never anything from a response.
A result never includes anything from the response beyond its status code
and the timing.

**Untrusted input, trusted-ish caller**: only the sync job's IAM role can
invoke this function, but the URLs it's asked to read ultimately trace
back to publisher-supplied archive locations, so they get the same
treatment as any other attacker-influenced URL:

- ``https`` only, default port only, no userinfo, an ASCII hostname (a
  punycode ``xn--`` label is fine; anything non-ASCII is not) that is
  neither a literal IP address nor a legacy numeric encoding of one
  (``2130706433``, ``127.1``, ``0x7f.1``, ``0177.0.0.1`` -- all refused)
  nor has a trailing dot -- checked before any network access, as part of
  input validation (a ``ValueError`` for the whole invocation, same as a
  malformed URL list).
- The hostname is resolved exactly once per URL and the resulting address
  is checked (rejecting a private, loopback or link-local result) *before*
  connecting -- and the connection is made to that same checked address
  (``_PinnedHTTPSConnection``), not re-resolved, so a DNS answer that
  changes between the check and the connect can't smuggle a request to an
  internal address past the check (TOCTOU / "DNS rebinding").
- No redirect is ever followed (``http.client`` doesn't follow redirects on
  its own; a 3xx response is simply recorded as that status).
- A response body is never read past ``length`` bytes, regardless of what
  the server claims or sends, and is read in bounded chunks so the overall
  deadline is honoured *during* a read, not only between requests.
- A single bad or slow URL is recorded as that URL's ``"error"`` entry, not
  raised -- it never aborts the rest of the batch (the one exception being
  the upfront, pre-read structural validation of the whole event, where a
  bad field is rejected before anything runs at all).
- Nothing is cached across invocations: each call opens its own
  connection(s) and closes every one of them (success or failure) before
  returning, so one invocation's `timeout_ms` can never leak into the
  next's.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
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
_MIN_LENGTH = 1
_MAX_LENGTH = 1024 * 1024  # 1,048,576 bytes (review fix round 1, I2)

_DEFAULT_TIMEOUT_MS = 5000
_MAX_TIMEOUT_MS = 10000

_DEFAULT_ATTEMPTS = 2
_MAX_ATTEMPTS = 3

_DEFAULT_DEADLINE_MS = 20000
_MIN_DEADLINE_MS = 1000
_MAX_DEADLINE_MS = 25000  # below the function's 30s Lambda timeout (review fix round 1, I2)

#: Never echo more than this many characters of a caller-supplied value in
#: a validation error message.
_MAX_ECHOED_VALUE_LENGTH = 80

#: Fixed error-category vocabulary (review fix round 1, I3): a per-URL
#: "error" value is built ONLY from one of these tokens, optionally
#: followed by ``": " + type(exc).__name__`` -- never an exception's
#: message, and never anything read from a response. `_error` below is
#: the only place that builds one.
_ERROR_INVALID_URL = "invalid-url"
_ERROR_DNS = "dns"
_ERROR_REFUSED_ADDRESS = "refused-address"
_ERROR_CONNECT = "connect"
_ERROR_TLS = "tls"
_ERROR_TIMEOUT = "timeout"
_ERROR_HTTP_READ = "http-read"
_ERROR_DEADLINE = "deadline"

_MAX_ERROR_LENGTH = 120


def _error(token: str, exc: BaseException | None = None) -> str:
    if exc is None:
        return token
    return f"{token}: {type(exc).__name__}"[:_MAX_ERROR_LENGTH]


def _truncate(value: object) -> str:
    text = str(value)
    return text if len(text) <= _MAX_ECHOED_VALUE_LENGTH else text[:_MAX_ECHOED_VALUE_LENGTH] + "…"


#: A label made only of decimal digits (`0177`, `2130706433`, `127`, `1`,
#: ...) or starting with a hex prefix (`0x7f`) is how legacy/alternative IP
#: literal encodings are written one label at a time; refused the same as
#: an ordinary dotted-quad or IPv6 literal (`_is_literal_ip`), which
#: ``ipaddress.ip_address`` does not recognise on its own (it requires the
#: canonical 4-octet or colon-hex form). Review fix round 1, minor (a).
_DECIMAL_LABEL_RE = re.compile(r"^[0-9]+$")
_HEX_PREFIXED_LABEL_RE = re.compile(r"^0x", re.IGNORECASE)


def _is_legacy_numeric_host(hostname: str) -> bool:
    labels = hostname.split(".")
    if any(_HEX_PREFIXED_LABEL_RE.match(label) for label in labels):
        return True
    return all(_DECIMAL_LABEL_RE.match(label) for label in labels)


def _is_literal_ip(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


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
    if hostname.endswith("."):
        raise ValueError(f"{field} host must not have a trailing dot")
    if not hostname.isascii():
        raise ValueError(
            f"{field} host must be ASCII (use punycode for an internationalized name)"
        )
    if _is_literal_ip(hostname):
        raise ValueError(f"{field} must use a hostname, not a literal IP address")
    if _is_legacy_numeric_host(hostname):
        raise ValueError(
            f"{field} host looks like a legacy numeric IP encoding, not a hostname"
        )


def _validate(event: object) -> tuple[list[str], int, float, int, float]:
    """The whole event, validated. Raises ``ValueError`` (naming the field)
    before any network access is attempted -- the input is treated as
    untrusted even though only the sync role can invoke this function.

    `length` and `deadline_ms` are clamped into their bounds rather than
    rejected when out of range (same pattern as `timeout_ms`/`attempts`);
    only a wrong *type* raises for these two.
    """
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

    length_raw = event.get("length", _DEFAULT_LENGTH)
    if isinstance(length_raw, bool) or not isinstance(length_raw, int):
        raise ValueError(f"'length' must be an integer, got {_truncate(length_raw)}")
    length = max(_MIN_LENGTH, min(length_raw, _MAX_LENGTH))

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
    if isinstance(deadline_ms_raw, bool) or not isinstance(deadline_ms_raw, (int, float)):
        raise ValueError(f"'deadline_ms' must be a number, got {_truncate(deadline_ms_raw)}")
    deadline_ms = max(_MIN_DEADLINE_MS, min(float(deadline_ms_raw), _MAX_DEADLINE_MS))

    return urls, length, timeout_ms, attempts, deadline_ms


class _DnsResolutionFailed(OSError):
    """``socket.getaddrinfo`` itself failed for a host."""


class _AddressRefused(OSError):
    """Resolution succeeded, but no returned address was publicly routable."""


def _resolve_public_address(host: str) -> str:
    """Resolve ``host`` once and return the first address that is not
    private, loopback or link-local (and not multicast/reserved/etc. --
    anything ``ipaddress`` doesn't consider globally routable).
    """
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise _DnsResolutionFailed from exc

    for _family, _type, _proto, _canonname, sockaddr in infos:
        candidate = sockaddr[0]
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.is_global and not address.is_multicast:
            return candidate

    raise _AddressRefused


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


def _open_connection(host: str, *, timeout_s: float) -> http.client.HTTPSConnection:
    """Resolve ``host`` and open one pinned connection to it, with its
    socket timeout set to ``timeout_s`` -- the one seam tests replace to
    avoid real DNS/sockets. No connection is ever kept beyond the call
    that opens it (review fix round 1, I1): there is no module-level
    cache, so nothing about one invocation can leak into the next.
    """
    address = _resolve_public_address(host)
    return _PinnedHTTPSConnection(host, address, timeout=timeout_s)


_READ_CHUNK_BYTES = 65536


class _DeadlineExceeded(Exception):
    """The overall deadline passed while a response body was still being read."""


def _read_bounded(response: http.client.HTTPResponse, *, length: int, deadline_at: float) -> None:
    """Reads (and discards -- only timing matters) up to ``length`` bytes
    of ``response``'s body, in bounded chunks, checking the overall
    deadline between chunks so a slow response is cut off *during* the
    read rather than only noticed on the next request (review fix round 1,
    I1).
    """
    remaining = length
    while remaining > 0:
        if time.monotonic() >= deadline_at:
            raise _DeadlineExceeded
        chunk = response.read(min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        remaining -= len(chunk)


def _timed_read(
    conn: http.client.HTTPSConnection, path: str, *, length: int, deadline_at: float
) -> tuple[float, int]:
    """One ranged GET on an already-open ``conn``: times sending the
    request and reading up to ``length`` bytes of the response, whatever
    its status code. Returns ``(elapsed_ms, status)``.
    """
    headers = {"Range": f"bytes=0-{length - 1}", "User-Agent": USER_AGENT}
    start = time.monotonic()
    conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    _read_bounded(response, length=length, deadline_at=deadline_at)
    elapsed_ms = (time.monotonic() - start) * 1000.0
    status = response.status
    if not response.isclosed():
        # Leftover bytes past our cap -- never reuse this connection again,
        # even for this same URL's remaining attempts.
        conn.close()
    return elapsed_ms, status


def _classify(exc: BaseException) -> str:
    if isinstance(exc, _DnsResolutionFailed):
        return _error(_ERROR_DNS)
    if isinstance(exc, _AddressRefused):
        return _error(_ERROR_REFUSED_ADDRESS)
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return _error(_ERROR_TIMEOUT)
    if isinstance(exc, ssl.SSLError):
        return _error(_ERROR_TLS, exc)
    if isinstance(exc, ConnectionError):
        return _error(_ERROR_CONNECT, exc)
    if isinstance(exc, (ValueError, UnicodeError)):
        return _error(_ERROR_INVALID_URL, exc)
    return _error(_ERROR_HTTP_READ, exc)


def _probe_one(
    url: str, *, timeout_s: float, length: int, attempts: int, deadline_at: float
) -> dict:
    """``attempts`` timed reads of ``url``, keeping the fastest that
    completed. One connection is opened for this URL and reused only
    across its own attempts, and is always closed before returning
    (success or failure -- review fix round 1, I1). A failing attempt is
    retried with a fresh connection on the next attempt, not raised; only
    when every attempt fails (or the deadline cuts the loop off before any
    succeeds) does this return an ``"error"`` entry.
    """
    parts = urlsplit(url)
    host = parts.hostname
    assert host is not None  # validated by `_validate_url` before this is ever called
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    best: tuple[float, int] | None = None
    last_error: str | None = None
    conn: http.client.HTTPSConnection | None = None
    try:
        for _ in range(attempts):
            remaining_s = deadline_at - time.monotonic()
            if remaining_s <= 0:
                last_error = _error(_ERROR_DEADLINE)
                break
            try:
                if conn is None:
                    read_timeout_s = min(timeout_s, remaining_s)
                    conn = _open_connection(host, timeout_s=read_timeout_s)
                ms, status = _timed_read(conn, path, length=length, deadline_at=deadline_at)
            except _DeadlineExceeded:
                last_error = _error(_ERROR_DEADLINE)
                if conn is not None:
                    conn.close()
                conn = None
                break
            except Exception as exc:  # noqa: BLE001 - one attempt's failure must not abort the batch
                last_error = _classify(exc)
                if conn is not None:
                    conn.close()
                conn = None
                continue
            if best is None or ms < best[0]:
                best = (ms, status)
    finally:
        if conn is not None:
            conn.close()

    if best is not None:
        return {"url": url, "ms": best[0], "status": best[1]}
    return {"url": url, "error": last_error or _error(_ERROR_DEADLINE)}


def handler(event: object, context: object) -> dict:
    urls, length, timeout_ms, attempts, deadline_ms = _validate(event)
    timeout_s = timeout_ms / 1000.0
    deadline_at = time.monotonic() + deadline_ms / 1000.0

    results = []
    for url in urls:
        if time.monotonic() >= deadline_at:
            results.append({"url": url, "error": _error(_ERROR_DEADLINE)})
            continue
        results.append(
            _probe_one(
                url, timeout_s=timeout_s, length=length, attempts=attempts, deadline_at=deadline_at
            )
        )

    return {"region": os.environ.get("AWS_REGION", ""), "results": results}
