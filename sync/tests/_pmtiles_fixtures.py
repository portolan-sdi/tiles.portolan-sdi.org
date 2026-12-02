"""Build small, valid PMTiles v3 archives in memory for tests.

Uses the ``pmtiles`` Python package (dev dependency) to produce real archive
bytes, rather than committing binary fixtures, per the task brief.
"""

from __future__ import annotations

import gzip
import io
from collections.abc import Sequence
from typing import Any

from pmtiles.tile import (
    Compression,
    Entry,
    TileType,
    deserialize_directory,
    deserialize_header,
    serialize_directory,
    serialize_header,
    zxy_to_tileid,
)
from pmtiles.writer import Writer


def build_archive(
    *,
    tile_type: TileType = TileType.MVT,
    tile_compression: Compression = Compression.NONE,
    internal_compression: Compression = Compression.GZIP,
    tiles: dict[tuple[int, int, int], bytes] | None = None,
    bounds: tuple[float, float, float, float] = (-10.0, -20.0, 30.0, 40.0),
    center: tuple[float, float, int] = (10.0, 10.0, 2),
    metadata: dict[str, Any] | None = None,
    leaf_pointers: Sequence[int] | None = None,
    tile_lengths: Sequence[int] | None = None,
    tile_run_length: int = 1,
    root_padding: int = 0,
) -> bytes:
    """Return the raw bytes of a small, decodable PMTiles v3 archive.

    ``tiles`` defaults to one tile at z0/x0/y0. ``min_zoom``/``max_zoom`` in
    the written header come from the actual tiles, as the ``pmtiles`` writer
    computes them that way.

    ``leaf_pointers`` (task-15 brief) adds one extra root-directory entry
    per given byte length, each a leaf-directory pointer (``run_length``
    0) at a tile ID past every real tile. ``tile_lengths`` (amendment 1)
    does the same but for ordinary root-level tile entries (``run_length``
    1) -- the real ``riveratlas`` shape: a root directory with no leaf
    pointers at all, just tile entries whose declared length is itself over
    the gateway's single-read limit. Either way the declared bytes are
    never actually present in the archive: nothing this job builds or
    probes ever reads a leaf directory's or a tile's contents, only the
    root directory's claims about their length, so a fixture can declare a
    52 MB entry without an archive anywhere near that size.

    ``root_padding`` inserts that many zero bytes between the header and
    the root directory, pushing ``root_offset`` later in the archive (so a
    test can build a root directory that does not lie within the probe's
    first 16384-byte read).

    The underlying ``pmtiles`` writer always builds the root directory (and
    metadata) gzip-compressed, regardless of what ``internal_compression``
    it is told; when ``leaf_pointers``, ``tile_lengths``, ``root_padding``,
    or an ``internal_compression`` other than the writer's own ``GZIP`` is
    asked for, the archive it builds is patched afterwards (see
    ``_patch_archive``) rather than hand-assembled from scratch, so every
    other byte (tile data, real directory entries, bounds/zoom fields)
    keeps coming from the real writer.
    """
    if tiles is None:
        tiles = {(0, 0, 0): b"tile-bytes"}
    buffer = io.BytesIO()
    writer = Writer(buffer)
    for (z, x, y), data in sorted(tiles.items(), key=lambda item: zxy_to_tileid(*item[0])):
        writer.write_tile(zxy_to_tileid(z, x, y), data)

    west, south, east, north = bounds
    center_lon, center_lat, center_zoom = center
    header = {
        "tile_type": tile_type,
        "tile_compression": tile_compression,
        "internal_compression": internal_compression,
        "min_lon_e7": round(west * 1e7),
        "min_lat_e7": round(south * 1e7),
        "max_lon_e7": round(east * 1e7),
        "max_lat_e7": round(north * 1e7),
        "center_lon_e7": round(center_lon * 1e7),
        "center_lat_e7": round(center_lat * 1e7),
        "center_zoom": center_zoom,
    }
    writer.finalize(header, metadata or {})
    data = buffer.getvalue()

    if (
        not leaf_pointers
        and not tile_lengths
        and not root_padding
        and internal_compression is Compression.GZIP
    ):
        return data
    return _patch_archive(
        data,
        internal_compression=internal_compression,
        leaf_pointers=leaf_pointers or (),
        tile_lengths=tile_lengths or (),
        tile_run_length=tile_run_length,
        root_padding=root_padding,
    )


def _patch_archive(
    data: bytes,
    *,
    internal_compression: Compression,
    leaf_pointers: Sequence[int],
    tile_lengths: Sequence[int],
    tile_run_length: int,
    root_padding: int,
) -> bytes:
    """Rewrite a ``Writer``-built archive's header/root/metadata in place to
    add fake leaf pointers and/or fake oversize tile entries, move the root
    directory later, and/or honour an ``internal_compression`` the writer
    itself always overrides with GZIP.

    Only the root directory, metadata and header bytes move; real tile data
    and (if present) real leaf-directory bytes are copied through unchanged.
    """
    header_fields = deserialize_header(data[:127])
    root_offset = header_fields["root_offset"]
    root_length = header_fields["root_length"]
    metadata_offset = header_fields["metadata_offset"]
    metadata_length = header_fields["metadata_length"]
    leaf_directory_offset = header_fields["leaf_directory_offset"]
    leaf_directory_length = header_fields["leaf_directory_length"]
    tile_data_offset = header_fields["tile_data_offset"]

    entries = deserialize_directory(data[root_offset : root_offset + root_length])
    next_tile_id = max((e.tile_id + max(e.run_length, 1) for e in entries), default=0)
    for i, length in enumerate(leaf_pointers):
        entries.append(Entry(next_tile_id + i, 0, length, 0))
    next_tile_id += len(leaf_pointers)
    for i, length in enumerate(tile_lengths):
        entries.append(Entry(next_tile_id + i, 0, length, tile_run_length))

    # The writer always gzip-compresses the root directory and metadata
    # (``pmtiles.writer.finalize_header`` hard-codes ``Compression.GZIP``
    # regardless of what was asked for), so start from the decompressed
    # metadata text and re-encode both per the compression this fixture
    # actually wants.
    metadata_text = gzip.decompress(data[metadata_offset : metadata_offset + metadata_length])
    leaves_bytes = data[leaf_directory_offset : leaf_directory_offset + leaf_directory_length]
    tile_data = data[tile_data_offset:]

    if internal_compression is Compression.NONE:
        new_root = gzip.decompress(serialize_directory(entries))
        new_metadata = metadata_text
    elif internal_compression is Compression.GZIP:
        new_root = serialize_directory(entries)
        new_metadata = gzip.compress(metadata_text, mtime=0)
    else:
        raise ValueError(f"build_archive cannot produce a {internal_compression} archive directly")

    new_root_offset = 127 + root_padding
    new_metadata_offset = new_root_offset + len(new_root)
    new_leaf_offset = new_metadata_offset + len(new_metadata)
    new_tile_data_offset = new_leaf_offset + len(leaves_bytes)

    header_fields["internal_compression"] = internal_compression
    header_fields["root_offset"] = new_root_offset
    header_fields["root_length"] = len(new_root)
    header_fields["metadata_offset"] = new_metadata_offset
    header_fields["metadata_length"] = len(new_metadata)
    header_fields["leaf_directory_offset"] = new_leaf_offset
    header_fields["tile_data_offset"] = new_tile_data_offset
    new_header = serialize_header(header_fields)

    return (
        new_header
        + b"\x00" * root_padding
        + new_root
        + new_metadata
        + leaves_bytes
        + tile_data
    )
