"""Build small, valid-enough COG byte strings in memory for tests.

Follows ``_pmtiles_fixtures.py``'s own precedent (its module docstring:
"rather than committing binary fixtures"): a tiny real TIFF, built here with
``struct``, rather than a binary blob checked into ``tests/fixtures/``. It
is a *minimal* classic (non-BigTIFF), little-endian TIFF -- just enough tags
for ``probe.probe_cog`` to exercise every field it reads (band count,
dtype, nodata, CRS via a one-key GeoKeyDirectory, tiling, and an overview
IFD chained through the standard "next IFD offset") -- not a renderable
image (no actual tile data, no TileOffsets/TileByteCounts).

It also writes the GDAL COG driver's own "structural metadata" ghost
comment right after the header (``GDAL_STRUCTURAL_METADATA_SIZE=NNNNNNNN
bytes\\n``, a fixed-width 46-byte line so the IFD0 offset is a compile-time
constant): ``probe.probe_cog``'s two range reads rely on it to size its
second, targeted read. See ``probe.py``'s ``probe_cog`` docstring.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

GHOST_PREFIX = b"GDAL_STRUCTURAL_METADATA_SIZE="
GHOST_SUFFIX = b" bytes\n"
#: Zero-padded decimal digits in the ghost line -- fixed width so the
#: line's own length (and therefore IFD0's offset) never depends on the
#: declared value.
_GHOST_DIGITS = 8
GHOST_LINE_LENGTH = len(GHOST_PREFIX) + _GHOST_DIGITS + len(GHOST_SUFFIX)
HEADER_LENGTH = 8
IFD0_OFFSET = HEADER_LENGTH + GHOST_LINE_LENGTH

# TIFF tag type codes (TIFF 6.0 §2).
_SHORT = 3
_LONG = 4
_ASCII = 2
_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC = 262
TAG_SAMPLES_PER_PIXEL = 277
TAG_TILE_WIDTH = 322
TAG_TILE_LENGTH = 323
TAG_SAMPLE_FORMAT = 339
TAG_GDAL_NODATA = 42113
TAG_GEO_KEY_DIRECTORY = 34735

PROJECTED_CS_TYPE_GEO_KEY = 3072


@dataclass
class _Entry:
    tag: int
    type: int
    count: int
    inline: bytes | None = None  # exactly 4 bytes, already padded
    external: bytes | None = None  # written after the directory if not None


@dataclass
class _IfdSpec:
    entries: list[_Entry] = field(default_factory=list)

    def short(self, tag: int, value: int) -> None:
        self.entries.append(_Entry(tag, _SHORT, 1, struct.pack("<HH", value, 0)))

    def short_array(self, tag: int, values: list[int]) -> None:
        payload = struct.pack(f"<{len(values)}H", *values)
        if len(payload) <= 4:
            self.entries.append(_Entry(tag, _SHORT, len(values), payload.ljust(4, b"\0")))
        else:
            self.entries.append(_Entry(tag, _SHORT, len(values), external=payload))

    def long(self, tag: int, value: int) -> None:
        self.entries.append(_Entry(tag, _LONG, 1, struct.pack("<I", value)))

    def ascii(self, tag: int, text: str) -> None:
        payload = text.encode("ascii") + b"\0"
        if len(payload) <= 4:
            self.entries.append(_Entry(tag, _ASCII, len(payload), payload.ljust(4, b"\0")))
        else:
            self.entries.append(_Entry(tag, _ASCII, len(payload), external=payload))


def _geokey_directory(epsg: int) -> list[int]:
    # KeyDirectoryVersion, KeyRevision, MinorRevision, NumberOfKeys, then
    # one key: ProjectedCSTypeGeoKey, TIFFTagLocation=0 (value is inline),
    # Count=1, Value=epsg.
    return [1, 1, 0, 1, PROJECTED_CS_TYPE_GEO_KEY, 0, 1, epsg]


def _layout_ifd(offset: int, spec: _IfdSpec, *, next_offset: int) -> tuple[bytes, int]:
    """Serialize one IFD (directory + external values) starting at
    ``offset``; returns ``(bytes, end_offset)``."""
    directory_size = 2 + len(spec.entries) * 12 + 4
    external_start = offset + directory_size
    out = bytearray()
    out += struct.pack("<H", len(spec.entries))
    external = bytearray()
    cursor = external_start
    for entry in spec.entries:
        if entry.external is not None:
            value_field = struct.pack("<I", cursor)
            external += entry.external
            cursor += len(entry.external)
        else:
            value_field = entry.inline
        out += struct.pack("<HHI", entry.tag, entry.type, entry.count) + value_field
    out += struct.pack("<I", next_offset)
    out += bytes(external)
    assert offset + len(out) == cursor
    return bytes(out), cursor


def build_cog_bytes(
    *,
    band_count: int = 3,
    width: int = 256,
    height: int = 256,
    tile_size: int | None = 256,
    nodata: str | None = "0",
    epsg: int | None = 32633,
    overview_count: int = 1,
) -> bytes:
    """A minimal classic little-endian TIFF with ``band_count`` 8-bit
    bands, an optional GDAL_NODATA tag, an optional one-key
    GeoKeyDirectory (EPSG code), optional tiling (``tile_size=None`` -> no
    TileWidth/TileLength tags at all, i.e. not internally tiled), and
    ``overview_count`` further IFDs chained via the ordinary TIFF
    "next IFD offset" (0 for none).
    """
    main = _IfdSpec()
    main.long(TAG_IMAGE_WIDTH, width)
    main.long(TAG_IMAGE_LENGTH, height)
    main.short_array(TAG_BITS_PER_SAMPLE, [8] * band_count)
    main.short(TAG_COMPRESSION, 1)
    main.short(TAG_PHOTOMETRIC, 2 if band_count >= 3 else 1)
    main.short(TAG_SAMPLES_PER_PIXEL, band_count)
    if tile_size is not None:
        main.short(TAG_TILE_WIDTH, tile_size)
        main.short(TAG_TILE_LENGTH, tile_size)
    main.short(TAG_SAMPLE_FORMAT, 1)
    if nodata is not None:
        main.ascii(TAG_GDAL_NODATA, nodata)
    if epsg is not None:
        main.short_array(TAG_GEO_KEY_DIRECTORY, _geokey_directory(epsg))

    ifd_specs = [main]
    for level in range(overview_count):
        factor = 2 ** (level + 1)
        overview = _IfdSpec()
        overview.long(TAG_IMAGE_WIDTH, max(1, width // factor))
        overview.long(TAG_IMAGE_LENGTH, max(1, height // factor))
        overview.short(TAG_COMPRESSION, 1)
        overview.short(TAG_PHOTOMETRIC, 2 if band_count >= 3 else 1)
        overview.short(TAG_SAMPLES_PER_PIXEL, band_count)
        if tile_size is not None:
            overview.short(TAG_TILE_WIDTH, tile_size)
            overview.short(TAG_TILE_LENGTH, tile_size)
        ifd_specs.append(overview)

    # Each IFD's directory needs to declare the offset of the NEXT ifd
    # before it is serialized, so offsets are computed in one pass first
    # (every entry's size is already fixed: 12 bytes each, known from
    # ``spec.entries`` alone) and the directories are built in a second.
    offsets: list[int] = []
    cursor = IFD0_OFFSET
    for spec in ifd_specs:
        offsets.append(cursor)
        directory_size = 2 + len(spec.entries) * 12 + 4
        external_size = sum(len(e.external) for e in spec.entries if e.external is not None)
        cursor += directory_size + external_size
    blocks = []
    for i, spec in enumerate(ifd_specs):
        next_offset = offsets[i + 1] if i + 1 < len(offsets) else 0
        block, end = _layout_ifd(offsets[i], spec, next_offset=next_offset)
        assert end == (offsets[i + 1] if i + 1 < len(offsets) else cursor)
        blocks.append(block)

    directory_bytes = b"".join(blocks)
    directory_end = IFD0_OFFSET + len(directory_bytes)
    ghost_size = directory_end - (HEADER_LENGTH + GHOST_LINE_LENGTH)

    header = b"II" + struct.pack("<H", 42) + struct.pack("<I", IFD0_OFFSET)
    ghost_line = (
        GHOST_PREFIX + f"{ghost_size:0{_GHOST_DIGITS}d}".encode("ascii") + GHOST_SUFFIX
    )
    assert len(ghost_line) == GHOST_LINE_LENGTH
    # A few bytes standing in for tile/strip pixel data, never read by the probe.
    pixel_filler = b"\x00" * 16
    return header + ghost_line + directory_bytes + pixel_filler
