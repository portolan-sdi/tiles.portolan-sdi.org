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
DEFAULT_DATASET_CACHE_SIZE = 8
DEFAULT_TILE_TIMEOUT_S = 25
DEFAULT_MANIFEST_REFRESH_S = 60
DEFAULT_MAX_IMAGE_BYTES = 4194304


@dataclass(frozen=True, slots=True)
class Config:
    """The fixed set of values ``create_app`` needs, resolved once at
    start-up (task 6 brief's exact field list)."""

    public_base: str
    raster_manifest_url: str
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
    and defaults). Raises ``ValueError`` naming the offending variable on a
    missing-required, non-numeric, or out-of-range value -- never silently
    falls back for anything but the four variables that have a real
    default."""
    public_base = env.get("PUBLIC_BASE") or DEFAULT_PUBLIC_BASE
    raster_manifest_url = _required_str(env, "RASTER_MANIFEST_URL")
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
        dataset_cache_size=dataset_cache_size,
        tile_timeout_s=tile_timeout_s,
        manifest_refresh_s=manifest_refresh_s,
        max_image_bytes=max_image_bytes,
        titiler_version=_package_version("titiler.core"),
    )
