"""Shared fixtures for the task 6 test suite: the real COG/Zarr fixtures
(``tests/fixtures/make_fixtures.py``), a matching compact manifest
(``docs/contracts.md`` §18), and small helpers for building a ``Config``
and a ``ManifestStore``-loaded ``FastAPI`` app without ever touching
network or AWS.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# A conda/mamba shell (e.g. ``mamba activate <env>`` in ~/.zshrc) exports
# PROJ_DATA / GDAL_DATA / GDAL_DRIVER_PATH pointing at ITS OWN PROJ and GDAL
# data, and every child process inherits them. rasterio's wheel bundles its
# own, newer PROJ; pointed at a conda proj.db it dies at import time with
# "DATABASE.LAYOUT.VERSION.MINOR = 5 whereas a number >= 6 is expected"
# before a single test collects. These tests are hermetic -- they must read
# the wheel's own data, never the shell's -- so drop the inherited paths
# before anything imports rasterio/rio_tiler below. Production is
# unaffected: the Lambda image controls these variables itself (gdalenv.py).
for _var in ("PROJ_DATA", "PROJ_LIB", "GDAL_DATA", "GDAL_DRIVER_PATH"):
    os.environ.pop(_var, None)

import pytest  # noqa: E402 -- load-bearing: must follow the env-var pops above

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from make_fixtures import (  # noqa: E402
    FOUR_D_BANDS,
    FOUR_D_TIMES,
    TILE_X,
    TILE_Y,
    TILE_Z,
    write_all_fixtures,
)

from portolan_raster_data.app import create_app  # noqa: E402
from portolan_raster_data.config import load_config  # noqa: E402

#: Every fixture's own bounds cover exactly this tile.
GOOD_TILE = (TILE_Z, TILE_X, TILE_Y)

#: Below every record's minzoom in this suite's manifest -- the "below
#: minzoom" 204 case. The minzoom check happens before the dataset is ever
#: opened, so this does not need to be geographically inside any fixture's
#: bounds -- only a grammatically valid ``{z}/{x}/{y}`` (``0 <= x, y <
#: 2**z``).
BELOW_MINZOOM_TILE = (2, 0, 0)

#: ``GOOD_TILE``'s true WebMercator parent -- task 8's "coarse level"
#: requests use this (never ``GOOD_TILE``'s own x/y at a lower z, which
#: would name a wholly unrelated tile elsewhere on the globe).
COARSE_TILE = (TILE_Z - 1, TILE_X // 2, TILE_Y // 2)

#: Raster IDs used throughout this suite's manifest.
RGB_ID = "cat/rgb-cog"
NODATA_ID = "cat/nodata-cog"
PALETTED_ID = "cat/paletted-cog"
ZARR_ID = "cat/zarr-store"
#: task 8: the Italy-shaped CRS-override fixture (item 6) and the 4D-
#: variable-without-a-sel-preset fixture.
ZARR_CRS_BUG_ID = "cat/zarr-crs-bug"
ZARR_4D_ID = "cat/zarr-4d"
#: review round 1, Critical: the real Italy ``rgba`` variable's own
#: shape (4 bands), rendered under sync's real, bidx-free Zarr ``rgb``
#: preset rung (Task 4's C2 ruling -- a Zarr preset never carries bidx).
ZARR_RGBA_ID = "cat/zarr-rgba"
UNKNOWN_ID = "cat/does-not-exist"


@pytest.fixture(autouse=True)
def _no_conda_gdal_env(monkeypatch):
    """This machine's shell carries a conda environment's ``PROJ_DATA``/
    ``GDAL_DATA`` that is incompatible with the ``rasterio==1.5.2`` wheel
    this package pins (task 1 R2's own cross-build warning) -- confirmed
    locally: importing ``rio_tiler`` raises a PROJ database-version error
    with these set. Every test runs with them removed, matching what the
    Lambda container actually gives the process (no conda anywhere)."""
    for name in ("PROJ_DATA", "GDAL_DATA", "GDAL_DRIVER_PATH", "PROJ_NETWORK"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def fixture_paths(tmp_path_factory) -> dict[str, Path]:
    directory = tmp_path_factory.mktemp("raster-data-fixtures")
    return write_all_fixtures(directory)


@pytest.fixture(scope="session")
def manifest_doc(fixture_paths) -> dict:
    """``docs/contracts.md`` §18's compact shape, covering a COG record
    with two presets (one real bidx preset, one deliberately empty --
    "all defaults" is a valid compact preset, never truthy-checked), a
    nodata-only COG record, and a Zarr record."""
    return {
        "schema": 1,
        "generated": "2026-12-07T00:00:00Z",
        "rasters": {
            RGB_ID: {
                "u": str(fixture_paths["rgb_cog"]),
                "k": "cog",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z - 1, 22],
                "p": {
                    "natural": {"i": [1, 2, 3]},
                    "empty": {},
                    # task-10 brief: "f" color_formula, applied after any
                    # rescale -- proven against the same bidx/rescale as
                    # "stretched" so the only difference is the formula.
                    "stretched": {"i": [1, 2, 3], "r": [[0, 255]]},
                    "stretched-gamma": {
                        "i": [1, 2, 3],
                        "r": [[0, 255]],
                        "f": "gamma rgb 0.55",
                    },
                    # Review of #111: `gamma rgb G` is `arr ** (1.0 / G)`, so
                    # G below 1 DARKENS and G above 1 BRIGHTENS. Both
                    # directions are fixtures here because the original test
                    # only asserted "the bytes differ", which passes whichever
                    # way the exponent points -- and the real sentinel-2
                    # override shipped pointing the wrong way.
                    "stretched-gamma-bright": {
                        "i": [1, 2, 3],
                        "r": [[0, 255]],
                        "f": "gamma rgb 1.818",
                    },
                    "bogus-formula": {"i": [1, 2, 3], "f": "not a real formula"},
                },
            },
            NODATA_ID: {
                "u": str(fixture_paths["nodata_cog"]),
                "k": "cog",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z - 1, 22],
                "p": {
                    "default": {"n": "viridis", "r": [[-10000, 10000]]},
                },
            },
            PALETTED_ID: {
                "u": str(fixture_paths["paletted_cog"]),
                "k": "cog",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z - 1, 22],
                "p": {
                    # Deliberately no "m"/"n" key -- the embedded-colormap
                    # fallback fixture (review round 1, I3).
                    "paletted": {},
                },
            },
            ZARR_ID: {
                "u": str(fixture_paths["zarr_store"]),
                "k": "zarr",
                "v": "band",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z - 1, 22],
                # task 8: the two real groups `make_fixtures.write_zarr_store`
                # writes -- root (finest, zoom == TILE_Z, path "." per
                # zarrlevels.ROOT_LEVEL_PATH) and subgroup "1" (one factor-2
                # coarser, zoom == TILE_Z - 1). A request at TILE_Z picks the
                # root (group=None), preserving task 6's own fixture
                # invariant exactly; task 8's own tests pick the coarse
                # level by requesting TILE_Z - 1 instead.
                "l": [
                    {"path": ".", "factor": 1, "zoom": TILE_Z},
                    {"path": "1", "factor": 2, "zoom": TILE_Z - 1},
                ],
                "p": {
                    "default": {},
                },
            },
            ZARR_CRS_BUG_ID: {
                "u": str(fixture_paths["zarr_crs_bug_store"]),
                "k": "zarr",
                "v": "band",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z - 1, 22],
                # task 8, item 6 (review round 1, Important 1): group "0"
                # (finest, real CRS) and group "1" (coarser, carrying its
                # own `spatial_ref` coordinate whose linked attributes are
                # a real, resolvable, but WRONG EPSG:4326 WKT, while its
                # x/y coordinate values stay in projected metres) -- the
                # exact contradiction a live read of the real Italy
                # store's own non-root groups showed (`da.rio.crs` resolves
                # to a definite, wrong EPSG:4326, never `None`), reproduced
                # offline in `write_zarr_crs_bug_store`. Both groups are
                # real subgroup names (never "." or single-level), so
                # `group_and_sel` opens them literally either way.
                "l": [
                    {"path": "0", "factor": 1, "zoom": TILE_Z},
                    {"path": "1", "factor": 2, "zoom": TILE_Z - 1},
                ],
                "p": {
                    "default": {},
                },
            },
            ZARR_4D_ID: {
                "u": str(fixture_paths["zarr_4d_store"]),
                "k": "zarr",
                "v": "variables",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z, 22],
                # Single level, no multiscales (sync's own convention) --
                # group_and_sel treats this as root regardless of path.
                "l": [{"path": "0", "factor": 1, "zoom": TILE_Z}],
                "p": {
                    # Deliberately no "e" sel: the variable has 4 real
                    # dims (time, band, y, x; see FOUR_D_TIMES/FOUR_D_BANDS)
                    # and this preset pins neither, so titiler.xarray's own
                    # `get_variable` sees 4 dims and asserts (task 8 brief's
                    # "4D variable without a sel preset" case).
                    "unpinned": {},
                    # The same variable, correctly pinned -- the control
                    # case proving the store itself is fine and only the
                    # missing sel is the fault. task 15c, Bug 2 (ruled):
                    # "e" is the real §18 DICT wire shape
                    # (``documents.compact_preset`` writes ``Preset.sel``
                    # straight through), never a pre-formatted
                    # "dim=value" string list -- this fixture originally
                    # wrote the latter, which only ever worked by
                    # coincidence with ``zarrlevels.group_and_sel``'s own
                    # prior bug (``list(a_list)`` is a no-op).
                    "pinned": {"e": {"time": FOUR_D_TIMES[0], "band": FOUR_D_BANDS[0]}},
                },
            },
            ZARR_RGBA_ID: {
                "u": str(fixture_paths["zarr_rgba_store"]),
                "k": "zarr",
                "v": "rgba",
                "c": "EPSG:3857",
                "b": [-180, -85, 180, 85],
                "z": [TILE_Z, 22],
                # Single level, no multiscales -- group_and_sel treats
                # this as root regardless of path.
                "l": [{"path": "0", "factor": 1, "zoom": TILE_Z}],
                "p": {
                    # Sync's real Zarr `rgb` preset rung's exact shape
                    # (review round 1, Critical): no "i"/bidx key at all.
                    "natural": {},
                },
            },
        },
    }


@pytest.fixture(scope="session")
def manifest_url(tmp_path_factory, manifest_doc) -> str:
    path = tmp_path_factory.mktemp("raster-data-manifest") / "raster.json"
    path.write_text(json.dumps(manifest_doc))
    return f"file://{path}"


def make_config(manifest_url: str, **overrides):
    env = {"RASTER_MANIFEST_URL": manifest_url, **overrides}
    return load_config(env)


@pytest.fixture
def config(manifest_url):
    return make_config(manifest_url)


@pytest.fixture
def loaded_app(config):
    """``create_app(config)`` with the manifest already refreshed -- never
    via the ASGI lifespan (a bare ``TestClient(app)`` never runs it, so
    tests that need the 503-before-load window just skip this fixture).

    Closes every reader the test opened on teardown, on this (the test's
    own) thread -- never left for GC/interpreter shutdown to attempt from
    an unrelated thread, which is exactly the cross-thread close ``cache.
    py``'s own docstring on ``_close`` explains rasterio's WarpedVRT-backed
    readers cannot survive.
    """
    app = create_app(config)
    app.state.manifest_store.refresh()
    assert app.state.manifest_store.loaded
    yield app
    app.state.cache.close_all()
