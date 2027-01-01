"""Read a small text document from a local path or an HTTPS URL.

Shared by ``crawl.py`` (the registry's ``catalogs.json``/``collections.parquet``
sources) and ``manifest.py`` (re-reading ``catalogs.json`` for
``portolan_registry:generated``), which previously each had their own copy
of this logic (review finding).

review I2: the registry URL is operator-configured (``--registry-parquet``/
``--registry-catalogs``), not publisher-supplied, so this does not need
``urlsafety.py``'s private-address defences for publisher URLs -- but it is
on the critical path of every run, so a stalled or oversized response must
fail fast and clearly rather than hang the job or exhaust memory.
"""

from __future__ import annotations

import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

#: Hosts an operator-configured registry URL may reach over plain
#: ``http://``, exactly so a local development server
#: (``scripts/e2e-local.sh``, this package's own tests) can serve
#: ``catalogs.json`` without a certificate. Every other host -- including
#: a redirect target -- must be ``https://``.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: The most text this job will read for one document. ``catalogs.json`` is
#: a few KB; this is generous headroom without being unbounded.
MAX_TEXT_BYTES = 64 * 1024 * 1024

#: Connect + read timeout, in seconds, for an HTTP(S) read.
TIMEOUT_SECONDS = 30.0

#: How many times a transient read is attempted before it is given up on.
#: This document is on the critical path of a ~35-minute run, and a single
#: malformed or unavailable response used to fail the whole job: the
#: 2026-12-31 sync died on ``'utf-8' codec can't decode byte 0xb5 in
#: position 15`` reading ``catalogs.json``, which fetches cleanly before
#: and after. One retry is not enough to ride out a CDN serving a bad
#: cached object for a few seconds; many would delay a genuine outage's
#: clear failure, which §1 wants fast.
MAX_ATTEMPTS = 3

#: Seconds to wait before each retry, so ``MAX_ATTEMPTS - 1`` entries.
#: Short on purpose: the failures this rides out are a CDN edge serving a
#: bad or missing object briefly, not a registry that is down -- for that,
#: failing in a few seconds with a clear message beats a long stall.
RETRY_BACKOFF_SECONDS = (1.0, 3.0)

#: HTTP statuses worth retrying. A 4xx is the registry's considered answer
#: ("no such object"), so retrying it only delays the clear failure --
#: EXCEPT 429, which is explicitly "ask again later". Everything 5xx is the
#: server failing to answer rather than answering.
_RETRYABLE_STATUSES = frozenset({429})


def is_http_url(source: str) -> bool:
    """Whether ``source`` is an ``http://``/``https://`` URL rather than a local path."""
    return source.startswith("http://") or source.startswith("https://")


def _is_safe_url(url: str) -> bool:
    """``https://`` always; ``http://`` only to a loopback host."""
    parsed = urlsplit(url)
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Refuse a redirect ``_is_safe_url`` would reject.

    The default ``urlopen`` follows a redirect through its own handlers
    with no scheme/host check at all, so an ``https://`` source could be
    silently redirected to ``http://`` or (without the loopback exception)
    anywhere at all.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        if not _is_safe_url(newurl):
            raise URLError(f"refusing to follow a redirect to an unsafe URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_once(source: str) -> tuple[bytes, str | None]:
    """One HTTP(S) attempt: ``(body, Content-Encoding)``.

    Raises exactly what ``read_text`` documents, and nothing is retried
    here -- the caller decides what is transient.
    """
    opener = build_opener(_SafeRedirectHandler)
    try:
        with opener.open(source, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            data = response.read(MAX_TEXT_BYTES + 1)
            encoding = response.headers.get("Content-Encoding")
    except HTTPError as exc:
        raise OSError(f"could not fetch {source}: HTTP {exc.code} {exc.reason}") from exc
    except URLError as exc:
        raise OSError(f"could not fetch {source}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise OSError(f"could not fetch {source}: timed out after {TIMEOUT_SECONDS}s") from exc

    if len(data) > MAX_TEXT_BYTES:
        raise OSError(f"{source} is larger than the {MAX_TEXT_BYTES}-byte limit for a fetch")
    return data, encoding


def _is_retryable(exc: BaseException) -> bool:
    """Whether ``exc`` is worth another attempt.

    A size-cap refusal and an unsafe-URL refusal are deterministic: the
    same request would be refused the same way, so they are NOT retried
    even though both are ``OSError``/``ValueError``. What is retried is a
    response the registry failed to give rather than chose to give.
    """
    cause = exc.__cause__
    if isinstance(exc, UnicodeDecodeError):
        return True
    if isinstance(cause, HTTPError):
        return cause.code >= 500 or cause.code in _RETRYABLE_STATUSES
    return isinstance(cause, (URLError, TimeoutError))


def read_text(source: str) -> str:
    """Read ``source`` as UTF-8 text, whether it's a local path or an HTTPS URL.

    An HTTP(S) ``source`` must be ``https://``, except a loopback host
    (``127.0.0.1``, ``::1``, ``localhost``) over plain ``http://`` -- the
    one exception, for a local development server
    (``scripts/e2e-local.sh``, this package's own tests); a redirect to
    anything that rule would refuse is refused too. The read times out
    after ``TIMEOUT_SECONDS`` and is capped at ``MAX_TEXT_BYTES``. Every
    failure is a clear ``ValueError``/``OSError`` naming ``source``.

    A transient failure -- a 5xx, a 429, a network error, a timeout, or a
    body that is not UTF-8 at all -- is retried up to ``MAX_ATTEMPTS``
    times with ``RETRY_BACKOFF_SECONDS`` between attempts. A 4xx and a
    size-cap refusal are not retried: both are the registry's considered
    answer, and retrying only delays a clear failure. The last attempt's
    error is what surfaces, so a persistent outage still reads the same as
    it did before this retry existed.
    """
    if not is_http_url(source):
        return Path(source).read_text(encoding="utf-8")

    if not _is_safe_url(source):
        raise ValueError(
            f"refusing to fetch a non-HTTPS URL: {source} "
            "(http:// is only allowed to a loopback host)"
        )

    # Bound before the loop so the diagnostic below cannot reference an
    # unset name however the loop exits, now or after a later edit.
    last: BaseException = OSError(f"could not fetch {source}: no attempt was made")
    data, encoding = b"", None
    for attempt in range(MAX_ATTEMPTS):
        try:
            data, encoding = _fetch_once(source)
            return data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            last = exc
            if attempt == MAX_ATTEMPTS - 1 or not _is_retryable(exc):
                break
            time.sleep(RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)])

    if isinstance(last, UnicodeDecodeError):
        # Name what came back, not just where it broke: the one real
        # occurrence could not be diagnosed afterwards because neither the
        # Content-Encoding nor the leading bytes were recorded, and the URL
        # fetched cleanly by the time anyone looked.
        raise OSError(
            f"could not fetch {source}: the response is not UTF-8 text "
            f"({last}); Content-Encoding: {encoding or 'none'}; "
            f"first bytes: {data[:16]!r}"
        ) from last
    raise last
