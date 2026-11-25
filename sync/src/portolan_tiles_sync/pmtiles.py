"""Parse a PMTiles v3 header and its metadata JSON.

Ported (header layout and field semantics) from the read-only reference
``~/repos/portolan-registry-qgis/portolan_registry_qgis/core/pmtiles.py``,
trimmed to header + metadata parsing: this job never reads individual tiles.

The tile-type mapping is the one this job supports (task brief): archives
with an unknown or unsupported tile type fail to parse here, and ``probe.py``
turns that into a probe failure with a clear ``fail_reason``.
"""

from __future__ import annotations

import gzip
import json
import struct
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

#: Length of the fixed PMTiles v3 header.
HEADER_LENGTH = 127

#: Archive tile-type code -> name this job understands (task brief). Type 0
#: (unknown) and any other value (e.g. 6, MLT) are not in this mapping.
TILE_TYPES = {1: "mvt", 2: "png", 3: "jpg", 4: "webp", 5: "avif"}

COMPRESSIONS = {0: "unknown", 1: "none", 2: "gzip", 3: "brotli", 4: "zstd"}


class PmtilesError(ValueError):
    """The bytes are not a PMTiles v3 header/metadata this job can decode."""


@dataclass(frozen=True, slots=True)
class Header:
    """The fields of the fixed 127-byte PMTiles v3 header this job needs."""

    root_offset: int
    root_length: int
    metadata_offset: int
    metadata_length: int
    internal_compression: str
    tile_compression: str
    tile_type: str
    min_zoom: int
    max_zoom: int
    bounds: tuple[float, float, float, float]
    center: tuple[float, float, int]


def parse_header(data: bytes) -> Header:
    """Decode the fixed header from the first bytes of a PMTiles v3 archive.

    Raises:
        PmtilesError: not PMTiles, not version 3, too short, or an unsupported
            tile type (see ``TILE_TYPES``).
    """
    if len(data) < HEADER_LENGTH or data[:7] != b"PMTiles":
        raise PmtilesError("not a PMTiles v3 archive")
    if data[7] != 3:
        raise PmtilesError(f"PMTiles version {data[7]} is not supported; version 3 is")

    numbers = struct.unpack_from("<11Q", data, 8)
    flags = struct.unpack_from("<BBBBBB", data, 96)
    west, south, east, north = struct.unpack_from("<iiii", data, 102)
    center_zoom = data[118]
    center_lon, center_lat = struct.unpack_from("<ii", data, 119)

    tile_type_code = flags[3]
    tile_type = TILE_TYPES.get(tile_type_code)
    if tile_type is None:
        raise PmtilesError(f"unsupported archive tile type {tile_type_code}")

    return Header(
        root_offset=numbers[0],
        root_length=numbers[1],
        metadata_offset=numbers[2],
        metadata_length=numbers[3],
        internal_compression=COMPRESSIONS.get(flags[1], "unknown"),
        tile_compression=COMPRESSIONS.get(flags[2], "unknown"),
        tile_type=tile_type,
        min_zoom=flags[4],
        max_zoom=flags[5],
        bounds=(west / 1e7, south / 1e7, east / 1e7, north / 1e7),
        center=(center_lon / 1e7, center_lat / 1e7, center_zoom),
    )


def version_token(data: bytes) -> str:
    """First 12 hex characters of SHA-256 over bytes 0-126 (contracts.md §3)."""
    return sha256(data[:HEADER_LENGTH]).hexdigest()[:12]


def _decompress(data: bytes, compression: str) -> bytes:
    if compression in ("none", "unknown"):
        return data
    if compression == "gzip":
        return gzip.decompress(data)
    raise PmtilesError(f"{compression} internal compression is not supported")


def parse_metadata(raw: bytes, header: Header) -> dict[str, Any]:
    """Decode the archive's metadata JSON (decompressed per ``header``).

    Returns ``{}`` for empty bytes (no metadata) or a non-object JSON value.
    """
    if not raw:
        return {}
    value = json.loads(_decompress(raw, header.internal_compression))
    return value if isinstance(value, dict) else {}


def vector_layers(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``vector_layers`` array from decoded metadata, or ``[]``."""
    layers = metadata.get("vector_layers")
    return layers if isinstance(layers, list) else []
