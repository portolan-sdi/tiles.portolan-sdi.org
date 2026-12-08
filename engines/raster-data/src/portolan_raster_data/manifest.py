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
    """The dev/test ``fetch`` for ``ManifestStore``: an HTTP(S) or
    ``file://`` GET with the standard library only (no new runtime
    dependency for a once-a-minute background fetch). ``urllib`` handles
    ``file://`` natively, which is what lets tests point
    ``RASTER_MANIFEST_URL`` at a fixture file and stay fully offline.

    Never used in production (final review, C1): ``RASTER_MANIFEST_URL``
    pointed at the public ``https://`` host cannot work -- two separate
    mechanisms (the edge's own route allowlist, and CloudFront's own
    explicit `DenyCloudFrontManifestAccess` bucket-policy statement)
    deliberately keep ``manifest/raster.json`` unreachable from outside
    the account. See :func:`fetch_s3`, production's own fetch."""
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
        return response.read()


def fetch_s3(
    bucket: str, key: str, *, timeout: float = FETCH_TIMEOUT_S, client: Any = None
) -> bytes:
    """Production's ``fetch`` for ``ManifestStore`` (final review, C1;
    ``docs/contracts.md`` §18: "engine-internal documents are read via S3,
    never through the public edge"): a plain ``s3:GetObject``, SigV4-
    signed by boto3's default credential chain (the execution role's
    existing grant on exactly this key -- ``infra/lib/raster-data-
    stack.ts``), against the Lambda Web Adapter runtime's own
    ``AWS_REGION`` -- no explicit region override, unlike the gateway's
    own multi-region ``MANIFEST_REGION`` (raster-data only ever runs in
    one region this phase).

    ``client`` is injectable (``None`` builds a real ``boto3.client("s3",
    ...)`` lazily, so the dev/test path -- :func:`fetch_url`,
    ``bin/local.py``, this package's own test suite -- never pays for it
    and never needs AWS credentials at all): tests pass a real
    ``boto3.client("s3", region_name=...)`` driven by
    ``botocore.stub.Stubber``, the same offline-signing-proof pattern
    ``sync/tests/test_routing_table.py`` already uses, never a hand-
    rolled fake."""
    if client is None:
        import boto3
        from botocore.config import Config as BotoConfig

        client = boto3.client(
            "s3", config=BotoConfig(connect_timeout=timeout, read_timeout=timeout)
        )
    response = client.get_object(Bucket=bucket, Key=key)
    return response["Body"].read()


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
