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


def write_rgb_cog(
    path: Path,
    *,
    size: int = 256,
    tile: tuple[int, int, int] = (TILE_Z, TILE_X, TILE_Y),
    values: tuple[int, int, int] = (120, 140, 160),
) -> None:
    """A 3-band uint8 COG, valid data everywhere, covering ``tile`` exactly
    (default ``TILE``) -- the "natural" preset (bidx [1, 2, 3]) fixture.
    ``tile`` is overridable (final review, C4) so a caller can write a
    REAL COG whose true footprint is deliberately some OTHER tile (e.g.
    ``OUTSIDE_TILE``) -- used to prove a mosaic constituent that rio-
    tiler's own reader genuinely refuses with ``TileOutsideBounds``."""
    left, bottom, right, top = tile_bounds(*tile)
    transform = from_bounds(left, bottom, right, top, size, size)
    data = np.zeros((3, size, size), dtype="uint8")
    # ``values`` is overridable (issue #108) so a caller can write two
    # COGs that are byte-distinguishable through the render path -- what
    # proves a per-step overview served THAT step's pixels and not some
    # other date's.
    data[0], data[1], data[2] = values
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


def write_single_band_cog(
    path: Path,
    *,
    value: int,
    nodata: int | None = -32768,
    size: int = 256,
    tile: tuple[int, int, int] = (TILE_Z, TILE_X, TILE_Y),
    fill_value: int | None = None,
) -> None:
    """A 1-band **int16** COG covering ``tile`` exactly, wholly filled with
    ``value`` -- the band-group constituent (task-9 brief, step 1): three of
    these stack into one image whose three bands hold a known triple, which
    is the only way a test can tell "band 2 of item 1" from "band 2 of item
    2" once the stack exists. int16 because that is the real Sentinel-2 L2A
    reflectance dtype whose ``-32768`` fill is what §17's mask rule has to
    answer for.

    ``nodata`` is what the FILE declares. It defaults to the brief's
    ``-32768`` (a constituent that carries its own fill declaration, which
    is the ordinary published case), but a caller proving the PRESET's own
    ``"d"`` actually reaches the read must pass ``nodata=None``: with the
    file declaring the same value, rio-tiler masks it from the dataset's own
    metadata and such a test passes whether or not the preset was plumbed
    through at all.

    ``fill_value``, when given, is written into the **lower half** of the
    raster in place of ``value`` (task-9 review, Important 3): a band that
    is valid over part of the tile and fill over the rest is the only
    fixture that can tell a PER-PIXEL mask union from a global "any fill
    anywhere, drop the whole item" collapse, and the only one that
    exercises first-wins falling through to the next item for *some* of a
    stacked item's pixels. Pass ``tile=`` the tile the test actually
    requests, so "lower half" is the lower half of the rendered tile
    rather than of some coarser ancestor's footprint.
    """
    left, bottom, right, top = tile_bounds(*tile)
    transform = from_bounds(left, bottom, right, top, size, size)
    data = np.full((1, size, size), value, dtype="int16")
    if fill_value is not None:
        data[0, size // 2 :, :] = fill_value
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=size,
        width=size,
        count=1,
        dtype="int16",
        crs="EPSG:3857",
        transform=transform,
        nodata=nodata,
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


#: The exact geographic grid-mapping attributes a real, correctly-CRS'd
#: EPSG:4326 ``spatial_ref`` coordinate variable carries -- copied from a
#: live read of the real Italy store's own group ``"6"`` (task 8 review
#: round 1, Important 1), minus the authority/datum-name chatter that
#: doesn't affect CRS resolution. Writing exactly this (rather than
#: ``rio.write_crs`` and hoping it round-trips through zarr the same way)
#: is what makes ``write_zarr_crs_bug_store`` reproduce the *real* bug
#: shape: live-confirmed that a bare ``rio.write_crs("EPSG:4326")``
#: followed by a zarr round-trip loses the grid_mapping link entirely and
#: comes back with ``.rio.crs is None`` -- a different (and already
#: harmless, since titiler.xarray's own fallback catches `None`) failure
#: mode than Task 1 R4's actual finding.
_WRONG_GEOGRAPHIC_WKT = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],'
    'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433],AUTHORITY["EPSG","4326"]]'
)


def write_zarr_crs_bug_store(path: Path, *, size: int = 256) -> None:
    """A two-group Zarr v3 store that reproduces task 1 R4's real Italy-
    store CRS gap (task 8 brief, item 6; review round 1, Important 1):
    group ``"0"`` (finest) is written with ``rio.write_crs`` exactly like
    ``write_zarr_store``'s own root -- tiles fine on its own -- but group
    ``"1"`` (one factor-2 coarser) carries its own ``spatial_ref``
    coordinate variable whose ``grid_mapping``-linked attributes are a
    real, valid, but **wrong** EPSG:4326 WKT (``_WRONG_GEOGRAPHIC_WKT``),
    while its ``x``/``y`` coordinate *values* stay in projected metres --
    the exact contradiction a live read of the real Italy store's own
    group ``"6"``/``"11"`` showed (``da.rio.crs`` resolves to a definite,
    wrong ``EPSG:4326``, never ``None``): rioxarray's own detector is
    confidently wrong here, not merely silent, which is what makes this a
    different (and real) bug from "no CRS at all" -- titiler.xarray's own
    fallback (``da.rio.crs or "epsg:4326"``) already covers the latter for
    free. Confirmed locally: without an override, opening group ``"1"``
    here raises rio-tiler's own ``InvalidGeographicBounds``, the identical
    failure mode R4 measured against the real store; ``app.py``'s own
    opener forcing the record's declared CRS onto every group it opens
    (``rioxarray``'s ``write_crs``) is what this fixture exists to prove
    fixes it."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    xs = np.linspace(left, right, size, endpoint=False) + (right - left) / (2 * size)
    ys = np.linspace(top, bottom, size, endpoint=False) - (top - bottom) / (2 * size)
    data = np.full((size, size), 42, dtype="uint8")

    for group, resolution_data, res_xs, res_ys, wrong_crs in (
        ("0", data, xs, ys, False),
        ("1", data[::2, ::2], xs[::2], ys[::2], True),
    ):
        coords = {"y": res_ys, "x": res_xs}
        if wrong_crs:
            # A real, resolvable, but geographically wrong grid-mapping
            # variable -- not an absent one -- linked the same way
            # rioxarray's own `write_crs` links one (`da.attrs
            # ["grid_mapping"]`, which xarray's CF decoder (`decode_coords
            # ="all"`, titiler.xarray's own `open_zarr` default) promotes
            # to a coordinate and moves into `.encoding` on open).
            coords["spatial_ref"] = xr.DataArray(
                0,
                attrs={
                    "crs_wkt": _WRONG_GEOGRAPHIC_WKT,
                    "spatial_ref": _WRONG_GEOGRAPHIC_WKT,
                    "grid_mapping_name": "latitude_longitude",
                },
            )
        da = xr.DataArray(resolution_data, dims=("y", "x"), coords=coords, name="band")
        if wrong_crs:
            da.attrs["grid_mapping"] = "spatial_ref"
        else:
            da = da.rio.write_crs("EPSG:3857")
        ds = da.to_dataset()
        ds.to_zarr(path, group=group, mode="w" if group == "0" else "a")


#: The 4D fixture's two time steps and two bands -- enough to force
#: titiler.xarray's own ``get_variable`` to see 4 dimensions when no `sel`
#: is applied (task 8 brief: "a 4D variable without a sel preset is a 404,
#: not a 500").
FOUR_D_TIMES = ("2024-01-01", "2024-02-01")
FOUR_D_BANDS = ("red", "nir")


def write_zarr_4d_store(path: Path, *, size: int = 64) -> None:
    """A Zarr v3 store whose one variable has 4 dimensions
    (``time``, ``band``, ``y``, ``x``) and no pyramid -- the shape a
    predictions-like store has, used to exercise the "no `sel` pin on a
    4D variable" render failure (task 8 brief)."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    xs = np.linspace(left, right, size, endpoint=False) + (right - left) / (2 * size)
    ys = np.linspace(top, bottom, size, endpoint=False) - (top - bottom) / (2 * size)
    data = np.full((len(FOUR_D_TIMES), len(FOUR_D_BANDS), size, size), 42, dtype="uint8")
    da = xr.DataArray(
        data,
        dims=("time", "band", "y", "x"),
        coords={
            "time": list(FOUR_D_TIMES),
            "band": list(FOUR_D_BANDS),
            "y": ys,
            "x": xs,
        },
        name="variables",
    )
    da = da.rio.write_crs("EPSG:3857")
    ds = da.to_dataset()
    ds.to_zarr(path, mode="w")


def write_zarr_rgba_store(path: Path, *, size: int = 256) -> None:
    """A single-group, 4-band (RGBA) Zarr v3 store -- Italy's own
    ``rgba`` variable's real shape (``dims=["band", "y", "x"]``, no
    pyramid needed for this fixture's purpose). Review round 1, Critical:
    sync's real Zarr ``rgb`` preset rung emits ``{"natural": Preset()}``
    (no ``bidx``, Task 4's C2 ruling) for exactly this shape, and that
    combination -- a bare 4-band read, PNG output -- is what 502s against
    the real store (rio-tiler's render step appends its own mask as a 5th
    band). The lower-right quadrant's alpha band is 0 (transparent) so a
    test can tell the fix actually folds the source's own alpha into the
    output mask, not merely drops it to get 3 bands that happen to
    render."""
    left, bottom, right, top = tile_bounds(TILE_Z, TILE_X, TILE_Y)
    xs = np.linspace(left, right, size, endpoint=False) + (right - left) / (2 * size)
    ys = np.linspace(top, bottom, size, endpoint=False) - (top - bottom) / (2 * size)
    data = np.zeros((4, size, size), dtype="uint8")
    data[0] = 120
    data[1] = 140
    data[2] = 160
    data[3] = 255
    half = size // 2
    data[3, half:, half:] = 0

    da = xr.DataArray(data, dims=("band", "y", "x"), coords={"y": ys, "x": xs}, name="rgba")
    da = da.rio.write_crs("EPSG:3857")
    ds = da.to_dataset()
    ds.to_zarr(path, mode="w")


def write_all_fixtures(directory: Path) -> dict[str, Path]:
    """Writes every fixture into ``directory`` and returns their paths by
    name (``rgb_cog``, ``nodata_cog``, ``zarr_store``, plus task 8's
    ``zarr_crs_bug_store``/``zarr_4d_store``, and review round 1's
    ``zarr_rgba_store``)."""
    directory.mkdir(parents=True, exist_ok=True)
    rgb_cog = directory / "rgb.tif"
    nodata_cog = directory / "nodata.tif"
    paletted_cog = directory / "paletted.tif"
    zarr_store = directory / "two_level.zarr"
    zarr_crs_bug_store = directory / "crs_bug.zarr"
    zarr_4d_store = directory / "four_d.zarr"
    zarr_rgba_store = directory / "rgba.zarr"
    write_rgb_cog(rgb_cog)
    write_nodata_cog(nodata_cog)
    write_paletted_cog(paletted_cog)
    write_zarr_store(zarr_store)
    write_zarr_crs_bug_store(zarr_crs_bug_store)
    write_zarr_4d_store(zarr_4d_store)
    write_zarr_rgba_store(zarr_rgba_store)
    return {
        "rgb_cog": rgb_cog,
        "nodata_cog": nodata_cog,
        "paletted_cog": paletted_cog,
        "zarr_store": zarr_store,
        "zarr_crs_bug_store": zarr_crs_bug_store,
        "zarr_4d_store": zarr_4d_store,
        "zarr_rgba_store": zarr_rgba_store,
    }


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/raster-data-fixtures")
    paths = write_all_fixtures(target)
    for name, p in paths.items():
        print(f"{name}: {p}")
