"""The raster manifest (``docs/contracts.md`` §18): ``manifest/raster.json``.

Loaded at cold start and refreshed in the background every
``MANIFEST_REFRESH_S`` -- the cadence is the caller's job (``app.py``'s
background task), exactly as it is for ``pmtiles-gateway/src/manifest.rs``'s
own ``ManifestStore``, so this module only implements the fetch-and-parse
primitive and tests can drive a refresh at exactly the moment they need to,
rather than waiting on a timer.

"Last good copy wins" (``docs/contracts.md`` §3/§18): any refresh failure --
unreachable source, invalid JSON, not a JSON object, an unsupported
``schema`` -- leaves the previously loaded manifest (if any) in place and is
logged, never raised. With no manifest ever loaded, ``loaded`` is ``False``
and ``get()`` returns ``None`` -- the 503 case (§17's table) reads exactly
that.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Callable, Mapping
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)

#: Highest ``schema`` value this build understands (``docs/contracts.md``
#: §18, same convention as ``pmtiles-gateway``'s ``SUPPORTED_SCHEMA``).
SUPPORTED_SCHEMA = 1

#: Read timeout for a single manifest fetch. Independent of
#: ``TILE_TIMEOUT_S`` -- this is a background refresh, never on the request
#: path.
FETCH_TIMEOUT_S = 10.0


def fetch_url(url: str, *, timeout: float = FETCH_TIMEOUT_S) -> bytes:
    """The default ``fetch`` for ``ManifestStore``: an HTTP(S) or ``file://``
    GET with the standard library only (no new runtime dependency for a
    once-a-minute background fetch). ``urllib`` handles ``file://``
    natively, which is what lets tests point ``RASTER_MANIFEST_URL`` at a
    fixture file and stay fully offline."""
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
        return response.read()


class ManifestStore:
    """Holds the current raster manifest (if any has ever loaded) and
    knows how to refresh it. Thread-safe: ``get()``/``loaded`` and
    ``refresh()`` may be called from different threads (a background
    refresh loop and the request-handling threads alike)."""

    def __init__(self, fetch: Callable[[], bytes]) -> None:
        self._fetch = fetch
        self._lock = Lock()
        self._manifest: Mapping[str, Any] | None = None

    @property
    def loaded(self) -> bool:
        """Whether any manifest has ever loaded successfully -- the 503
        case (``docs/contracts.md`` §17's table) reads this before doing
        anything else."""
        with self._lock:
            return self._manifest is not None

    def get(self) -> Mapping[str, Any] | None:
        """The manifest currently in effect, or ``None`` if none has ever
        loaded successfully."""
        with self._lock:
            return self._manifest

    def refresh(self) -> None:
        """Attempt to (re)load the manifest right now. Any failure is
        logged and leaves the previous manifest (if any) in place -- never
        raises, so a caller can call this from a background loop with no
        try/except of its own."""
        try:
            raw = self._fetch()
            manifest = json.loads(raw)
            if not isinstance(manifest, Mapping):
                raise ValueError("manifest document is not a JSON object")
            schema = manifest.get("schema")
            if not isinstance(schema, int) or schema > SUPPORTED_SCHEMA:
                raise ValueError(f"unsupported manifest schema {schema!r}")
        except Exception:
            logger.exception(
                "raster manifest refresh failed; keeping the last good copy"
            )
            return
        with self._lock:
            self._manifest = manifest
