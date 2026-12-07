"""Writes the raster fixtures task 6's tests exercise against a real
rasterio/zarr stack (task 6 brief): a 3-band uint8 COG, a 1-band float32
COG with nodata, and a two-level Zarr v3 store, each into a caller-supplied
directory. Run locally, at test-session time, fully offline -- never
network-dependent, never committed as the (many-small-file, for Zarr)
binaries themselves.

Every fixture's bounds are exactly one WebMercatorQuad tile's own bounds
(``TILE``, below), computed with the same ``morecantile`` TileMatrixSet
titiler/rio-tiler use -- so a request for that exact tile reads the whole
raster at 1:1 (no resampling ambiguity to reason about), and a request for
an adjacent sibling tile at the same zoom is geographically outside the
dataset's bounds (``rio_tiler.errors.TileOutsideBounds``) while still being
a mathematically valid ``{z}/{x}/{y}``.
"""

from __future__ import annotations

from pathlib import Path

import morecantile
import numpy as np
import rasterio
import rioxarray  # noqa: F401 -- registers the `.rio` accessor
import xarray as xr
from rasterio.transform import from_bounds

#: The tile every "normal" fixture is built to exactly cover.
TILE_Z, TILE_X, TILE_Y = 5, 10, 11
#: A sibling tile at the same zoom, used by the "outside bounds" tests --
#: mathematically valid (``0 <= x < 2**z``) but geographically disjoint
#: from every fixture's bounds.
OUTSIDE_TILE = (TILE_Z, TILE_X + 1, TILE_Y)

_TMS = morecantile.tms.get("WebMercatorQuad")


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """``(left, bottom, right, top)`` in EPSG:3857, exactly as rio-tiler's
    own ``tms.xy_bounds`` computes it -- so a fixture built from this is
    pixel-for-pixel aligned to the tile grid raster-data renders against."""
    bounds = _TMS.xy_bounds(morecantile.Tile(x=x, y=y, z=z))
    return (bounds.left, bounds.bottom, bounds.right, bounds.top)


def write_rgb_cog(path: Path, *, size: int = 256) -> None:
    """A 3-band uint8 COG, valid data everywhere, covering ``TILE`` exactly
    -- the "natural" preset (bidx [1, 2, 3]) fixture."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    transform = from_bounds(left, bottom, right, top, size, size)
    data = np.zeros((3, size, size), dtype="uint8")
    data[0] = 120
    data[1] = 140
    data[2] = 160
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=size,
        width=size,
        count=3,
        dtype="uint8",
        crs="EPSG:3857",
        transform=transform,
        tiled=True,
        blockxsize=256,
        blockysize=256,
    ) as dst:
        dst.write(data)


def write_nodata_cog(path: Path, *, size: int = 256) -> None:
    """A 1-band float32 COG covering ``TILE`` exactly, wholly filled with
    its own declared nodata value -- the "wholly nodata tile" 204 fixture."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    transform = from_bounds(left, bottom, right, top, size, size)
    nodata_value = -9999.0
    data = np.full((1, size, size), nodata_value, dtype="float32")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=size,
        width=size,
        count=1,
        dtype="float32",
        crs="EPSG:3857",
        transform=transform,
        nodata=nodata_value,
        tiled=True,
        blockxsize=256,
        blockysize=256,
    ) as dst:
        dst.write(data)


#: The paletted fixture's one data value and its embedded GDAL colormap
#: entry (review round 1, I3) -- deliberately *not* reproducible from any
#: preset's own "m"/"n" key, so a test reading it back only sees this
#: exact color if the dataset's own embedded colormap was actually used.
PALETTED_VALUE = 7
PALETTED_RGBA = (11, 22, 33, 255)


def write_paletted_cog(path: Path, *, size: int = 256) -> None:
    """A 1-band uint8 COG covering ``TILE`` exactly, wholly filled with
    ``PALETTED_VALUE`` and carrying its own embedded GDAL colormap mapping
    that value to ``PALETTED_RGBA`` -- the "embedded colormap, no preset
    colormap" fixture (review round 1, I3)."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    transform = from_bounds(left, bottom, right, top, size, size)
    data = np.full((1, size, size), PALETTED_VALUE, dtype="uint8")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=size,
        width=size,
        count=1,
        dtype="uint8",
        crs="EPSG:3857",
        transform=transform,
        tiled=True,
        blockxsize=256,
        blockysize=256,
    ) as dst:
        dst.write(data)
        dst.write_colormap(1, {PALETTED_VALUE: PALETTED_RGBA})


def write_zarr_store(path: Path, *, size: int = 256) -> None:
    """A two-level Zarr v3 store: the finest level at the **root** group
    (titiler.xarray's ``open_zarr(url)`` with no ``group=`` always opens
    the root, task 1 R4(d)'s confirmed, measured behaviour -- never a
    numbered subgroup), plus one coarser level under subgroup ``"1"`` so a
    genuinely two-level store exists on disk, per the brief. CRS is written
    via ``rioxarray`` the same way task 1 R4 confirmed works out of the box
    for a *correctly CRS-tagged* group -- this fixture never needs the
    per-group CRS-override workaround task 1 found Italy's real non-root
    groups need, since it writes a correct CRS at both groups from the
    start. raster-data's task 6 scope always reads ``group=None`` (root,
    finest); level selection across ``"l"`` is a later task's job
    (``docs/contracts.md`` §18, ``zarrlevels.py``)."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    xs = np.linspace(left, right, size, endpoint=False) + (right - left) / (2 * size)
    ys = np.linspace(top, bottom, size, endpoint=False) - (top - bottom) / (2 * size)
    data = np.full((size, size), 42, dtype="uint8")

    for group, resolution_data, res_xs, res_ys in (
        (None, data, xs, ys),
        ("1", data[::2, ::2], xs[::2], ys[::2]),
    ):
        da = xr.DataArray(
            resolution_data,
            dims=("y", "x"),
            coords={"y": res_ys, "x": res_xs},
            name="band",
        )
        da = da.rio.write_crs("EPSG:3857")
        ds = da.to_dataset()
        if group is None:
            ds.to_zarr(path, mode="w")
        else:
            ds.to_zarr(path, group=group, mode="a")


def write_all_fixtures(directory: Path) -> dict[str, Path]:
    """Writes every fixture into ``directory`` and returns their paths by
    name (``rgb_cog``, ``nodata_cog``, ``zarr_store``)."""
    directory.mkdir(parents=True, exist_ok=True)
    rgb_cog = directory / "rgb.tif"
    nodata_cog = directory / "nodata.tif"
    paletted_cog = directory / "paletted.tif"
    zarr_store = directory / "two_level.zarr"
    write_rgb_cog(rgb_cog)
    write_nodata_cog(nodata_cog)
    write_paletted_cog(paletted_cog)
    write_zarr_store(zarr_store)
    return {
        "rgb_cog": rgb_cog,
        "nodata_cog": nodata_cog,
        "paletted_cog": paletted_cog,
        "zarr_store": zarr_store,
    }


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/raster-data-fixtures")
    paths = write_all_fixtures(target)
    for name, p in paths.items():
        print(f"{name}: {p}")
