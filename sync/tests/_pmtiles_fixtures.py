"""Build small, valid PMTiles v3 archives in memory for tests.

Uses the ``pmtiles`` Python package (dev dependency) to produce real archive
bytes, rather than committing binary fixtures, per the task brief.
"""

from __future__ import annotations

import io
from typing import Any

from pmtiles.tile import Compression, TileType, zxy_to_tileid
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
) -> bytes:
    """Return the raw bytes of a small PMTiles v3 archive.

    ``tiles`` defaults to one tile at z0/x0/y0. ``min_zoom``/``max_zoom`` in
    the written header come from the actual tiles, as the ``pmtiles`` writer
    computes them that way.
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
    return buffer.getvalue()
