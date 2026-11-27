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

#: contracts.md §4: "any single upstream read is refused above 8 MiB" --
#: mirrors the gateway's own ``MAX_UPSTREAM_READ_BYTES`` in
#: ``engines/pmtiles-gateway/src/archive.rs`` (test is ``length > max_read``).
#: The gateway reads a leaf directory in one read of exactly its pointer's
#: ``length`` bytes, so a leaf longer than this can never be served.
MAX_GATEWAY_READ_BYTES = 8 * 1024 * 1024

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
    #: Task-15 brief: header bytes 40-47 and 48-55 (``numbers[4]``,
    #: ``numbers[5]`` of ``parse_header``'s existing unpack), needed to find
    #: and bound-check the root directory's leaf pointers.
    leaf_directory_offset: int
    leaf_directory_length: int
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

    min_zoom = flags[4]
    max_zoom = flags[5]
    if not (0 <= min_zoom <= max_zoom <= 30):
        raise PmtilesError(f"header zoom range {min_zoom}-{max_zoom} is outside 0-30")

    return Header(
        root_offset=numbers[0],
        root_length=numbers[1],
        metadata_offset=numbers[2],
        metadata_length=numbers[3],
        leaf_directory_offset=numbers[4],
        leaf_directory_length=numbers[5],
        internal_compression=COMPRESSIONS.get(flags[1], "unknown"),
        tile_compression=COMPRESSIONS.get(flags[2], "unknown"),
        tile_type=tile_type,
        min_zoom=min_zoom,
        max_zoom=max_zoom,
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

#: The most decompressed root-directory bytes this job will hold in memory
#: (task-15 brief), for the same reason as ``MAX_METADATA_DECOMPRESSED_BYTES``
#: above: the *compressed* read is already capped by ``probe.py``'s initial
#: 16384-byte range, but a small compressed blob can still expand without
#: limit.
MAX_ROOT_DIRECTORY_DECOMPRESSED_BYTES = 4 * 1024 * 1024

#: How much compressed input is fed to the decompressor at a time.
_DECOMPRESS_INPUT_CHUNK = 64 * 1024


def _too_large(limit: int, *, what: str = "metadata") -> PmtilesError:
    return PmtilesError(f"{what} larger than {limit // (1024 * 1024)} MiB after decompression")


def _decompress_gzip_bounded(data: bytes, limit: int, *, what: str = "metadata") -> bytes:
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
                raise _too_large(limit, what=what)
        if not obj.eof:
            raise PmtilesError(f"{what} gzip stream is truncated")
        out.extend(obj.flush())
        # Review fix round 5, item 8: one member, and nothing after it. A
        # multi-member stream used to decode as its first member alone,
        # silently losing the rest -- so what this job parsed was not the
        # metadata the archive carried -- and trailing garbage after a
        # complete stream was accepted just as quietly.
        if obj.unused_data or obj.unconsumed_tail or offset < len(data):
            raise PmtilesError("unexpected data after the gzip stream")
    except zlib.error as exc:
        raise PmtilesError(f"{what} gzip stream is not decodable: {exc}") from None
    if len(out) > limit:
        raise _too_large(limit, what=what)
    return bytes(out)


def _decompress_bounded(
    data: bytes, compression: str, *, limit: int, what: str = "metadata"
) -> bytes:
    """``data`` decompressed per ``compression`` and bounded at ``limit``.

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

    Shared by ``decompress_metadata`` (metadata JSON) and
    ``max_leaf_directory_length`` (the root directory, task-15 brief): same
    rules, same bound, just a different ``what`` for the error message and
    a different caller-supplied ``limit``.
    """
    if compression in ("none", "unknown"):
        if len(data) > limit:
            raise _too_large(limit, what=what)
        return data
    if compression == "gzip":
        return _decompress_gzip_bounded(data, limit, what=what)
    raise PmtilesError(f"{compression} internal compression is not supported")


def decompress_metadata(
    data: bytes, compression: str, *, limit: int = MAX_METADATA_DECOMPRESSED_BYTES
) -> bytes:
    """The archive's metadata bytes, decompressed and bounded at ``limit``.

    See ``_decompress_bounded`` for the rules (bounded gzip, unsupported
    codecs refused outright).
    """
    return _decompress_bounded(data, compression, limit=limit)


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


#: PMTiles v3 varints are unsigned LEB128, at most 10 bytes (70 bits of
#: payload for a 64-bit value) -- the same bound the reference Go/Rust
#: implementations use.
_MAX_VARINT_BYTES = 10
_MAX_UINT64 = 2**64 - 1


def _read_uvarint(data: bytes, pos: int) -> tuple[int, int]:
    """Read one unsigned LEB128 varint from ``data`` at ``pos``.

    Returns ``(value, new_pos)``. Raises ``PmtilesError`` -- never any other
    exception -- for a varint that runs past the end of ``data``, that is
    longer than 10 bytes, or whose value exceeds 2**64 - 1: the three
    hostile shapes the task brief calls out, each caught in O(1) extra work.
    """
    value = 0
    shift = 0
    for _ in range(_MAX_VARINT_BYTES):
        if pos >= len(data):
            raise PmtilesError("root directory varint runs past the end of the data")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            if value > _MAX_UINT64:
                raise PmtilesError("root directory varint exceeds 2**64 - 1")
            return value, pos
        shift += 7
    raise PmtilesError("root directory varint is longer than 10 bytes")


@dataclass(frozen=True, slots=True)
class RootDirectoryLimits:
    """The largest single-read length ``root`` names, split by kind.

    ``max_leaf_length``: the largest ``length`` among entries whose
    ``run_length`` is 0 (leaf-directory pointers). ``max_tile_length``: the
    largest ``length`` among entries whose ``run_length`` is 1 or more
    (ordinary tile entries, addressed directly from the root -- amendment 1:
    the gateway reads one of these in one read of its ``length`` too, the
    same defect as an oversize leaf, visible in the same bytes). ``0`` for
    either kind with no entries.
    """

    max_leaf_length: int
    max_tile_length: int


def root_directory_limits(root: bytes, header: Header) -> RootDirectoryLimits:
    """The largest leaf-pointer and largest tile-entry ``length`` named by
    ``root``, decoded once (amendment 1, requirement A1: ``probe_archive``
    decompresses and decodes the root directory exactly once, however many
    of its limits it then checks).

    ``root`` is decompressed per ``header.internal_compression`` (same
    rules, and the same bound, as ``decompress_metadata``), then decoded as
    a PMTiles v3 directory: an entry count, then that many tile-ID deltas,
    run lengths, lengths and offsets, all unsigned LEB128 varints. Only the
    run-length and length columns matter here; the tile-ID column is walked
    (not interpreted) to reach them, and the offset column is never read at
    all.

    Only the root directory is inspected here. A leaf directory that itself
    points at an oversize leaf or tile cannot be seen without reading
    leaves, and doing that is out of scope for this probe (task-15 brief).

    Raises ``PmtilesError`` for anything hostile or malformed -- an entry
    count of 0, an entry count larger than the bytes actually available (so
    a huge claimed count never drives unbounded work), or a truncated/
    oversized varint -- and never allocates a list sized from the claimed
    count before that count has been checked against the data in hand.
    """
    data = _decompress_bounded(
        root,
        header.internal_compression,
        limit=MAX_ROOT_DIRECTORY_DECOMPRESSED_BYTES,
        what="root directory",
    )
    count, pos = _read_uvarint(data, 0)
    if count == 0:
        raise PmtilesError("root directory has no entries")
    # Each of the three columns this function walks (tile-ID delta,
    # run_length, length) needs at least one byte per entry, so a count
    # whose 3x can never be satisfied by the bytes remaining is rejected
    # before doing any of that walking (review D1: this used to compare
    # against 1x, disagreeing with this very comment).
    if 3 * count > len(data) - pos:
        raise PmtilesError("root directory entry count exceeds the bytes available")

    # Tile-ID delta column: must be walked to reach run_length/length, but
    # its values are never used.
    for _ in range(count):
        _, pos = _read_uvarint(data, pos)

    run_lengths: list[int] = []
    for _ in range(count):
        value, pos = _read_uvarint(data, pos)
        run_lengths.append(value)

    largest_leaf_length = 0
    largest_tile_length = 0
    for run_length in run_lengths:
        length, pos = _read_uvarint(data, pos)
        if run_length == 0:
            largest_leaf_length = max(largest_leaf_length, length)
        else:
            largest_tile_length = max(largest_tile_length, length)
    # The offset column follows; this function never reads it.
    return RootDirectoryLimits(
        max_leaf_length=largest_leaf_length, max_tile_length=largest_tile_length
    )


def max_leaf_directory_length(root: bytes, header: Header) -> int:
    """The largest ``length`` among ``root``'s leaf-directory pointers, or 0
    when there are none. A standalone convenience wrapper over
    ``root_directory_limits``; ``probe_archive`` calls that directly so it
    only decodes the root directory once.
    """
    return root_directory_limits(root, header).max_leaf_length
