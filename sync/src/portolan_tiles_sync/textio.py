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


def read_text(source: str) -> str:
    """Read ``source`` as UTF-8 text, whether it's a local path or an HTTPS URL.

    An HTTP(S) ``source`` must be ``https://``, except a loopback host
    (``127.0.0.1``, ``::1``, ``localhost``) over plain ``http://`` -- the
    one exception, for a local development server
    (``scripts/e2e-local.sh``, this package's own tests); a redirect to
    anything that rule would refuse is refused too. The read times out
    after ``TIMEOUT_SECONDS`` and is capped at ``MAX_TEXT_BYTES``. Every
    failure is a clear ``ValueError``/``OSError`` naming ``source``.
    """
    if not is_http_url(source):
        return Path(source).read_text(encoding="utf-8")

    if not _is_safe_url(source):
        raise ValueError(
            f"refusing to fetch a non-HTTPS URL: {source} "
            "(http:// is only allowed to a loopback host)"
        )

    opener = build_opener(_SafeRedirectHandler)
    try:
        with opener.open(source, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            data = response.read(MAX_TEXT_BYTES + 1)
    except HTTPError as exc:
        raise OSError(f"could not fetch {source}: HTTP {exc.code} {exc.reason}") from exc
    except URLError as exc:
        raise OSError(f"could not fetch {source}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise OSError(f"could not fetch {source}: timed out after {TIMEOUT_SECONDS}s") from exc

    if len(data) > MAX_TEXT_BYTES:
        raise OSError(f"{source} is larger than the {MAX_TEXT_BYTES}-byte limit for a fetch")
    return data.decode("utf-8")
