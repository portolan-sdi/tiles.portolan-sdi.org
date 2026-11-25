"""Parse a PMTiles v3 header and its metadata JSON.

Ported (header layout and field semantics) from the read-only reference
``~/repos/portolan-registry-qgis/portolan_registry_qgis/core/pmtiles.py``,
trimmed to header + metadata parsing: this job never reads individual tiles.

The tile-type mapping is the one this job supports (task brief): archives
with an unknown or unsupported tile type fail to parse here, and ``probe.py``
turns that into a probe failure with a clear ``fail_reason``.
"""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

#: Length of the fixed PMTiles v3 header.
HEADER_LENGTH = 127

#: Archive tile-type code -> name this job understands (task brief). Type 0
#: (unknown) and any other value (e.g. 6, MLT) are not in this mapping.
TILE_TYPES = {1: "mvt", 2: "png", 3: "jpg", 4: "webp", 5: "avif"}

COMPRESSIONS = {0: "unknown", 1: "none", 2: "gzip", 3: "brotli", 4: "zstd"}

#: Tile-type name -> route extension (contracts.md §2/§8). The one shared
#: mapping ``documents.py`` and ``styles.py`` both import (review fix round
#: 1, item 5), rather than each keeping its own private copy.
TILE_EXTENSIONS = {"mvt": "mvt", "png": "png", "jpg": "jpg", "webp": "webp", "avif": "avif"}


def tile_extension(tile_type: str) -> str:
    """The route extension for ``tile_type``.

    Raises ``ValueError`` for anything outside ``TILE_EXTENSIONS``: every
    tile type reaching ``documents.py`` came from this run's own validated
    manifest (``TILE_TYPES`` above already rejects an unsupported type at
    probe time), so an unknown one here is a bug worth surfacing, not
    something to paper over with a silent fallback to ``mvt``.
    """
    try:
        return TILE_EXTENSIONS[tile_type]
    except KeyError:
        raise ValueError(f"unknown tile type: {tile_type!r}") from None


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


#: The most decompressed metadata this job will hold in memory (review fix
#: round 4, item 2). The *compressed* read has always been capped
#: (``probe.MAX_METADATA_LENGTH``), but a small compressed blob can expand
#: without limit: a 972KB gzip blob of publisher-supplied bytes made
#: ``gzip.decompress`` run 9.8s and peak at 1.94GB RSS before the archive
#: was accepted as ``ok``. A real metadata document is a few kilobytes;
#: anything past this is refused as an ordinary probe failure.
MAX_METADATA_DECOMPRESSED_BYTES = 4 * 1024 * 1024

#: How much compressed input is fed to the decompressor at a time.
_DECOMPRESS_INPUT_CHUNK = 64 * 1024


def _too_large(limit: int) -> PmtilesError:
    return PmtilesError(f"metadata larger than {limit // (1024 * 1024)} MiB after decompression")


def _decompress_gzip_bounded(data: bytes, limit: int) -> bytes:
    """Inflate one gzip member, never allocating more than ``limit`` + 1
    bytes of output.

    ``zlib.decompressobj`` with a gzip ``wbits`` is fed the compressed bytes
    in small chunks, and each ``decompress`` call is given a ``max_length``
    of exactly what the limit still allows plus one byte -- so the one byte
    past the limit is what *proves* the output is too large, and nothing
    bigger is ever materialised. Input the decompressor could not consume
    within that output allowance stays in ``unconsumed_tail`` and is fed
    back on the next pass. A stream that ends without the decompressor
    reaching its end marker (truncated), that is not a valid gzip stream at
    all, or that carries anything after its first member ends (a second
    member, or trailing bytes) raises ``PmtilesError`` like any other
    unusable metadata: exactly one member, decoded whole, or nothing.
    """
    obj = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    out = bytearray()
    offset = 0
    try:
        while not obj.eof:
            if obj.unconsumed_tail:
                chunk = obj.unconsumed_tail
            elif offset < len(data):
                chunk = data[offset : offset + _DECOMPRESS_INPUT_CHUNK]
                offset += len(chunk)
            else:
                break
            out.extend(obj.decompress(chunk, limit + 1 - len(out)))
            if len(out) > limit:
                raise _too_large(limit)
        if not obj.eof:
            raise PmtilesError("metadata gzip stream is truncated")
        out.extend(obj.flush())
        # Review fix round 5, item 8: one member, and nothing after it. A
        # multi-member stream used to decode as its first member alone,
        # silently losing the rest -- so what this job parsed was not the
        # metadata the archive carried -- and trailing garbage after a
        # complete stream was accepted just as quietly.
        if obj.unused_data or obj.unconsumed_tail or offset < len(data):
            raise PmtilesError("unexpected data after the gzip stream")
    except zlib.error as exc:
        raise PmtilesError(f"metadata gzip stream is not decodable: {exc}") from None
    if len(out) > limit:
        raise _too_large(limit)
    return bytes(out)


def decompress_metadata(
    data: bytes, compression: str, *, limit: int = MAX_METADATA_DECOMPRESSED_BYTES
) -> bytes:
    """The archive's metadata bytes, decompressed and bounded at ``limit``.

    Raises ``PmtilesError`` -- which ``probe.py`` records as an ordinary
    probe failure, never a crash -- when the output would exceed ``limit``,
    when the stream is truncated or corrupt, or when the archive declares a
    compression this job cannot decompress within a bound.

    ``brotli`` and ``zstd`` (both legal PMTiles internal compressions) are
    refused outright, as they always have been: no brotli or zstd library is
    installed or declared as a dependency here, so such an archive is
    rejected before a single byte is allocated -- the strongest bound
    available. Should support ever be added, it must use the library's
    *incremental* decompressor with a bounded output allowance per call, the
    way the gzip path above does, never a one-shot ``decompress`` of
    publisher-supplied bytes.
    """
    if compression in ("none", "unknown"):
        if len(data) > limit:
            raise _too_large(limit)
        return data
    if compression == "gzip":
        return _decompress_gzip_bounded(data, limit)
    raise PmtilesError(f"{compression} internal compression is not supported")


def parse_metadata(raw: bytes, header: Header) -> dict[str, Any]:
    """Decode the archive's metadata JSON (decompressed per ``header``,
    bounded by ``MAX_METADATA_DECOMPRESSED_BYTES``).

    Returns ``{}`` for empty bytes (no metadata) or a non-object JSON value.
    """
    if not raw:
        return {}
    value = json.loads(decompress_metadata(raw, header.internal_compression))
    return value if isinstance(value, dict) else {}


def vector_layers(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``vector_layers`` array from decoded metadata, or ``[]``."""
    layers = metadata.get("vector_layers")
    return layers if isinstance(layers, list) else []
