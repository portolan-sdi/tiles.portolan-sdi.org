"""Runtime configuration (task 6 brief; ``docs/contracts.md`` §17).

Read once, from a plain string-to-string mapping (``os.environ`` in
production, a throwaway ``dict`` in tests) -- never per-request, and never
from anything the request itself carries.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import version as _package_version

DEFAULT_PUBLIC_BASE = "https://tiles.portolan-sdi.org"
#: KEEP IN STEP with `infra/lib/raster-data-stack.ts`'s `DATASET_CACHE_SIZE`
#: and with `mosaic.MAX_MOSAIC_ITEMS_PER_TILE`.
#:
#: Review of #111: this was 8 when a mosaic tile read at most 8 COGs -- one
#: per item. A band group makes one item N ranged reads, so a three-band
#: group's tile opens up to `MAX_MOSAIC_ITEMS_PER_TILE` (8) x 3 = 24
#: readers. At 8 the cache evicted 16 of those 24 *during the very request
#: that opened them* and an identical follow-up request scored zero hits,
#: re-opening all 24 against remote S3 -- which made contracts.md §17's "a
#: bounded LRU of DATASET_CACHE_SIZE open readers" untrue for band groups
#: and put every such tile's latency at the mercy of 24 cold opens inside
#: one `TILE_TIMEOUT_S` budget.
#:
#: 32 is that worst case with headroom, and is also exactly what
#: `cache.DEFAULT_MAX_BYTES` (512 MiB) already admits at
#: `_ESTIMATED_COG_READER_BYTES` (16 MiB) -- so the byte bound, not this
#: count, still governs eviction for anything heavier than a COG.
DEFAULT_DATASET_CACHE_SIZE = 32
DEFAULT_TILE_TIMEOUT_S = 25
DEFAULT_MANIFEST_REFRESH_S = 60
DEFAULT_MAX_IMAGE_BYTES = 4194304


@dataclass(frozen=True, slots=True)
class Config:
    """The fixed set of values ``create_app`` needs, resolved once at
    start-up (task 6 brief's exact field list, extended by the final
    review's C1 ruling: engine-internal documents -- the raster manifest
    and, per C3, a ``cog-mosaic`` record's own ``mosaic.json`` -- are read
    via S3 in production, never through the public edge; see
    ``docs/contracts.md`` §18).

    Exactly one access mode is configured, never both:

    - ``raster_manifest_url`` (``file://`` or ``https://``): the dev/test
      path -- ``bin/local.py`` and this package's own test suite, which
      stay fully offline/CDN-free and must keep working unchanged.
    - ``raster_documents_bucket`` + ``raster_manifest_key``: the
      production path -- an S3 ``GetObject`` through the execution role's
      existing grant (``infra/lib/raster-data-stack.ts``), SigV4-signed by
      boto3's default credential chain, using the Lambda runtime's own
      ``AWS_REGION`` (Lambda Web Adapter always sets it; no region
      override needed, unlike the gateway's own multi-region
      ``MANIFEST_REGION``). The SAME bucket is also where a mosaic
      record's own mosaic documents live (``raster/{id}/mosaic.json``
      and, since #42's quadkey-prefix sharding,
      ``raster/{id}/mosaic/{prefix}.json`` -- ``sync``'s own site-bucket
      keys) -- ``app.py`` wires ``MosaicCache`` to fetch from it directly
      by key when this mode is active, deriving a shard's key from the
      record's own root key (``mosaic.shard_url``), never from anything
      in the request.
    """

    public_base: str
    raster_manifest_url: str | None
    raster_documents_bucket: str | None
    raster_manifest_key: str | None
    dataset_cache_size: int
    tile_timeout_s: int
    manifest_refresh_s: int
    max_image_bytes: int
    titiler_version: str


def _required_str(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if value is None or value == "":
        raise ValueError(f"{name} is required and must be a non-empty string")
    return value


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value}")
    return value


def load_config(env: Mapping[str, str]) -> Config:
    """Resolve ``Config`` from ``env`` (task 6 brief's exact variable list
    and defaults, extended by the final review's C1 ruling -- see
    ``Config``'s own docstring for the two access modes). Raises
    ``ValueError`` naming the offending variable on a missing-required,
    non-numeric, out-of-range, or ambiguous-mode value -- never silently
    falls back for anything but the four numeric variables that have a
    real default."""
    public_base = env.get("PUBLIC_BASE") or DEFAULT_PUBLIC_BASE
    raster_manifest_url = env.get("RASTER_MANIFEST_URL") or None
    raster_documents_bucket = env.get("RASTER_DOCUMENTS_BUCKET") or None
    raster_manifest_key = env.get("RASTER_MANIFEST_KEY") or None
    if raster_documents_bucket is not None or raster_manifest_key is not None:
        if raster_documents_bucket is None:
            raise ValueError(
                "RASTER_DOCUMENTS_BUCKET is required and must be a non-empty string "
                "when RASTER_MANIFEST_KEY is set"
            )
        if raster_manifest_key is None:
            raise ValueError(
                "RASTER_MANIFEST_KEY is required and must be a non-empty string "
                "when RASTER_DOCUMENTS_BUCKET is set"
            )
        if raster_manifest_url is not None:
            raise ValueError(
                "RASTER_MANIFEST_URL and RASTER_DOCUMENTS_BUCKET/RASTER_MANIFEST_KEY "
                "are mutually exclusive -- exactly one access mode must be configured"
            )
    elif raster_manifest_url is None:
        raise ValueError(
            "one of RASTER_MANIFEST_URL or RASTER_DOCUMENTS_BUCKET/RASTER_MANIFEST_KEY "
            "is required and must be a non-empty string"
        )
    dataset_cache_size = _positive_int(
        env, "DATASET_CACHE_SIZE", DEFAULT_DATASET_CACHE_SIZE
    )
    tile_timeout_s = _positive_int(env, "TILE_TIMEOUT_S", DEFAULT_TILE_TIMEOUT_S)
    manifest_refresh_s = _positive_int(
        env, "MANIFEST_REFRESH_S", DEFAULT_MANIFEST_REFRESH_S
    )
    max_image_bytes = _positive_int(
        env, "MAX_IMAGE_BYTES", DEFAULT_MAX_IMAGE_BYTES
    )
    return Config(
        public_base=public_base,
        raster_manifest_url=raster_manifest_url,
        raster_documents_bucket=raster_documents_bucket,
        raster_manifest_key=raster_manifest_key,
        dataset_cache_size=dataset_cache_size,
        tile_timeout_s=tile_timeout_s,
        manifest_refresh_s=manifest_refresh_s,
        max_image_bytes=max_image_bytes,
        titiler_version=_package_version("titiler.core"),
    )
