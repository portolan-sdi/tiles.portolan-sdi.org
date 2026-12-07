"""Build small, valid-enough COG byte strings in memory for tests.

Follows ``_pmtiles_fixtures.py``'s own precedent (its module docstring:
"rather than committing binary fixtures"): a tiny real TIFF, built here with
``struct``, rather than a binary blob checked into ``tests/fixtures/``. It
is a *minimal* TIFF -- just enough tags for ``probe.probe_cog`` to exercise
every field it reads (band count, dtype, nodata, CRS via a one-key
GeoKeyDirectory, ground sample distance via ModelPixelScaleTag, tiling, and
an overview IFD chained through the standard "next IFD offset") -- not a
renderable image (no actual tile data, no TileOffsets/TileByteCounts).

Supports both classic TIFF (``big=False``, magic 42, 4-byte offsets) and
BigTIFF (``big=True``, magic 43, 8-byte offsets): fix round 1, C2 found the
real jrc COG (``epoch/jrc-global-forest-cover-2020``) is BigTIFF, which the
original implementation could not parse at all.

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

# TIFF tag type codes (TIFF 6.0 §2).
_SHORT = 3
_LONG = 4
_ASCII = 2
_DOUBLE = 12

TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC = 262
TAG_SAMPLES_PER_PIXEL = 277
TAG_TILE_WIDTH = 322
TAG_TILE_LENGTH = 323
TAG_SAMPLE_FORMAT = 339
TAG_MODEL_PIXEL_SCALE = 33550
TAG_GDAL_NODATA = 42113
TAG_GEO_KEY_DIRECTORY = 34735

PROJECTED_CS_TYPE_GEO_KEY = 3072
GEOGRAPHIC_TYPE_GEO_KEY = 2048


def _header_length(big: bool) -> int:
    return 16 if big else 8


def _value_size(big: bool) -> int:
    """Width, in bytes, of both an IFD entry's ``Count`` field and its
    ``Value/Offset`` field -- 4 for classic TIFF, 8 for BigTIFF."""
    return 8 if big else 4


@dataclass
class _Entry:
    tag: int
    type: int
    count: int
    raw: bytes  # exactly ``type size * count`` bytes, unpadded


@dataclass
class _IfdSpec:
    entries: list[_Entry] = field(default_factory=list)

    def short(self, tag: int, value: int) -> None:
        self.entries.append(_Entry(tag, _SHORT, 1, struct.pack("<H", value)))

    def short_array(self, tag: int, values: list[int]) -> None:
        payload = struct.pack(f"<{len(values)}H", *values)
        self.entries.append(_Entry(tag, _SHORT, len(values), payload))

    def long(self, tag: int, value: int) -> None:
        self.entries.append(_Entry(tag, _LONG, 1, struct.pack("<I", value)))

    def ascii(self, tag: int, text: str) -> None:
        payload = text.encode("ascii") + b"\0"
        self.entries.append(_Entry(tag, _ASCII, len(payload), payload))

    def double_array(self, tag: int, values: list[float]) -> None:
        payload = struct.pack(f"<{len(values)}d", *values)
        self.entries.append(_Entry(tag, _DOUBLE, len(values), payload))


def _geokey_directory(epsg: int, *, geographic: bool = False) -> list[int]:
    # KeyDirectoryVersion, KeyRevision, MinorRevision, NumberOfKeys, then
    # one key: GeographicTypeGeoKey or ProjectedCSTypeGeoKey (both have
    # TIFFTagLocation=0, i.e. the value is inline), Count=1, Value=epsg.
    key_id = GEOGRAPHIC_TYPE_GEO_KEY if geographic else PROJECTED_CS_TYPE_GEO_KEY
    return [1, 1, 0, 1, key_id, 0, 1, epsg]


def _layout_ifd(
    offset: int, spec: _IfdSpec, *, next_offset: int, big: bool
) -> tuple[bytes, int]:
    """Serialize one IFD (directory + external values) starting at
    ``offset``; returns ``(bytes, end_offset)``. Classic TIFF: a 2-byte
    entry count, 12-byte entries (2+2+4+4), a 4-byte next-IFD offset.
    BigTIFF: an 8-byte entry count, 20-byte entries (2+2+8+8), an 8-byte
    next-IFD offset (fix round 1, C2)."""
    value_size = _value_size(big)
    count_field_size = 8 if big else 2
    count_field_fmt = "Q" if big else "H"
    value_count_fmt = "Q" if big else "I"
    offset_fmt = "Q" if big else "I"
    entry_size = 4 + 2 * value_size

    directory_size = count_field_size + len(spec.entries) * entry_size + value_size
    external_start = offset + directory_size
    out = bytearray()
    out += struct.pack(f"<{count_field_fmt}", len(spec.entries))
    external = bytearray()
    cursor = external_start
    for entry in spec.entries:
        if len(entry.raw) <= value_size:
            value_field = entry.raw.ljust(value_size, b"\0")
        else:
            value_field = struct.pack(f"<{offset_fmt}", cursor)
            external += entry.raw
            cursor += len(entry.raw)
        out += (
            struct.pack(f"<HH{value_count_fmt}", entry.tag, entry.type, entry.count)
            + value_field
        )
    out += struct.pack(f"<{offset_fmt}", next_offset)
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
    geographic: bool = False,
    pixel_scale: tuple[float, float, float] | None = None,
    overview_count: int = 1,
    big: bool = False,
) -> bytes:
    """A minimal little-endian TIFF with ``band_count`` 8-bit bands, an
    optional GDAL_NODATA tag, an optional one-key GeoKeyDirectory (EPSG
    code, geographic or projected per ``geographic``), an optional
    ModelPixelScaleTag (``pixel_scale``, for ``probe.zoom_from_gsd``),
    optional tiling (``tile_size=None`` -> no TileWidth/TileLength tags at
    all, i.e. not internally tiled), and ``overview_count`` further IFDs
    chained via the ordinary TIFF "next IFD offset" (0 for none).

    ``big=True`` writes a BigTIFF (magic 43, 8-byte offsets) instead of a
    classic TIFF (magic 42, 4-byte offsets) -- fix round 1, C2: the real
    jrc COG is BigTIFF.
    """
    header_length = _header_length(big)
    ifd0_offset = header_length + GHOST_LINE_LENGTH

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
        main.short_array(TAG_GEO_KEY_DIRECTORY, _geokey_directory(epsg, geographic=geographic))
    if pixel_scale is not None:
        main.double_array(TAG_MODEL_PIXEL_SCALE, list(pixel_scale))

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
    # (every entry's size is already fixed, known from ``spec.entries``
    # alone) and the directories are built in a second.
    value_size = _value_size(big)
    count_field_size = 8 if big else 2
    entry_size = 4 + 2 * value_size
    offsets: list[int] = []
    cursor = ifd0_offset
    for spec in ifd_specs:
        offsets.append(cursor)
        directory_size = count_field_size + len(spec.entries) * entry_size + value_size
        external_size = sum(len(e.raw) for e in spec.entries if len(e.raw) > value_size)
        cursor += directory_size + external_size
    blocks = []
    for i, spec in enumerate(ifd_specs):
        next_offset = offsets[i + 1] if i + 1 < len(offsets) else 0
        block, end = _layout_ifd(offsets[i], spec, next_offset=next_offset, big=big)
        assert end == (offsets[i + 1] if i + 1 < len(offsets) else cursor)
        blocks.append(block)

    directory_bytes = b"".join(blocks)
    directory_end = ifd0_offset + len(directory_bytes)
    ghost_size = directory_end - (header_length + GHOST_LINE_LENGTH)

    if big:
        header = (
            b"II"
            + struct.pack("<H", 43)
            + struct.pack("<H", 8)
            + struct.pack("<H", 0)
            + struct.pack("<Q", ifd0_offset)
        )
    else:
        header = b"II" + struct.pack("<H", 42) + struct.pack("<I", ifd0_offset)
    ghost_line = GHOST_PREFIX + f"{ghost_size:0{_GHOST_DIGITS}d}".encode("ascii") + GHOST_SUFFIX
    assert len(ghost_line) == GHOST_LINE_LENGTH
    # A few bytes standing in for tile/strip pixel data, never read by the probe.
    pixel_filler = b"\x00" * 16
    return header + ghost_line + directory_bytes + pixel_filler
