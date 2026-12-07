"""The deployed-artifact end-to-end suite (task 9 brief): run only against
a REAL, already-running raster-data instance named by ``E2E_BASE`` --
never against an in-process ``TestClient`` the way every other test
module in this package already does. Marked ``e2e`` and excluded from the
default run (``pyproject.toml``'s own ``addopts``, same discipline
``test_live_zarr.py`` already uses for its own ``network`` marker) --
``raster-data-package``'s CI job is the only thing that ever passes
``-m e2e``, after it has already built the real container image, started
it against ``scripts/e2e-manifest.json``, and waited for ``/healthz`` to
answer 200.

``scripts/e2e-manifest.json`` carries the same four COG records
``scripts/local-tiles.sh`` (task 7) already renders, plus the three live
Zarr records ``tests/test_live_zarr.py`` (task 8) already proves render --
see that manifest's own ``"_note"`` for exactly where every record and
every level list comes from. Every colour count and byte size this file
asserts on was checked directly against the real, running app (this
exact manifest, over real HTTPS, 2026-12-07) before being written down
here, not assumed.

**Divergence from the brief's own wording #1, flagged rather than
silently "fixed"**: the brief says this suite fetches "the six URLs of
Task 7's script". ``task-7-report.md``'s own transcript shows eight
requests against that script (four renders, three 404s, one
identical-bytes pair sharing a path with one of the renders) -- seven
distinct paths. No grouping of Task 7's own checks yields exactly six.
Rather than guess which two of those eight the brief meant to drop, this
file runs all eight -- a superset of "six", never a silently-dropped
subset a future reader might assume still has coverage.

**Divergence #2 (the brief's own Review Focus 4)**: the brief's text asks
for "more than 8 distinct colours" on every rendered tile. Task 7's own
report measured the *actual* colour counts of its four COG tiles at
these exact coordinates: jrc forest-cover = 2, wb-fwi fwi = 2 (both real,
adjudicated binary-ish classified/thresholded rasters -- Task 7's review
round adjudicated this, not a rendering bug), copernicus-dem overview =
3,938, nyc-land-cover classes = 10,209. This file asserts the stricter
">8" bound only where it is actually true (copernicus-dem, nyc-land-cover,
and all three live Zarr tiles below, each independently re-measured
against the real app while writing this file); jrc and wb-fwi get the
same, narrower "more than one colour, not uniform" check Task 7's own
``local-tiles.sh`` already applies to every tile -- a blanket ">8" here
would make this suite permanently and correctly red against real data.
"""

from __future__ import annotations

import io
import os

import httpx
import pytest
from PIL import Image

pytestmark = pytest.mark.e2e

E2E_BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8080")

#: Generous relative to `TILE_TIMEOUT_S`'s own 25 s server-side ceiling --
#: this is how long the *test* waits for a response, not a claim about
#: how long a tile read should take; a cold container plus a cold Zarr
#: shard pull (task 1 R5: up to ~58 MB/tile for the FTW features store)
#: can approach that ceiling on a loaded CI runner.
_CLIENT_TIMEOUT_S = 40.0

WB_FWI_TILE_PATH = "/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png"


def _distinct_colors(body: bytes) -> int:
    """The same check `scripts/local-tiles.sh`'s own `check_image` makes
    (Review Focus 4), ported to Pillow called in-process rather than
    shelled out to a second `python3`: the count of distinct RGBA pixel
    values, or a large sentinel when the image carries more than
    `maxcolors` (never treated as "uniform")."""
    image = Image.open(io.BytesIO(body))
    image.load()
    colors = image.convert("RGBA").getcolors(maxcolors=256 * 256)
    return len(colors) if colors is not None else 256 * 256 + 1


@pytest.fixture(scope="module")
def client():
    with httpx.Client(base_url=E2E_BASE, timeout=_CLIENT_TIMEOUT_S) as http_client:
        yield http_client


# --- /healthz (task 9, step 5 -- by the time this file ever runs, CI's own
#     wait-for-/healthz step has already seen a 200 once; this just checks
#     the deployed app agrees from a fresh request too) ----------------------


def test_healthz_is_200(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200


# --- Task 7's four COG renders ----------------------------------------------


def test_jrc_forest_cover_renders_a_non_uniform_png(client):
    """Measured (task-7-report.md, re-confirmed here): 2 distinct colours
    -- a real binary classified mask at this zoom, not a rendering bug."""
    resp = client.get(
        "/raster/epoch-jrc-global-forest-cover-2020/forest-cover-2020-v3/forest-cover/4/8/5.png"
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 1000
    assert _distinct_colors(resp.content) > 1


def test_wb_fwi_renders_a_non_uniform_png(client):
    """Measured (task-7-report.md, re-confirmed here): 2 distinct colours
    -- a real colormap+rescale+nodata threshold result, not a bug."""
    resp = client.get(WB_FWI_TILE_PATH)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 1000
    assert _distinct_colors(resp.content) > 1


def test_copernicus_dem_overview_renders_more_than_8_colours(client):
    """Measured (task-7-report.md): 3,938 distinct colours."""
    resp = client.get("/raster/copernicus-dem/glo-30-2024-1/overview/4/8/5.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert len(resp.content) > 1000
    assert _distinct_colors(resp.content) > 8


def test_nyc_land_cover_classes_renders_more_than_8_colours(client):
    """Measured (task-7-report.md): 10,209 distinct colours."""
    resp = client.get("/raster/nyc-land-cover-2017/land-cover-2017/classes/12/1205/1540.webp")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"
    assert len(resp.content) > 1000
    assert _distinct_colors(resp.content) > 8


# --- Task 7's three must-404 paths, plus its one identical-bytes pair ------


def test_a_bad_extension_404s(client):
    resp = client.get("/raster/wb-fwi/fwi-rp10/fwi/4/8/5.jpg")
    assert resp.status_code == 404


def test_z_over_22_404s(client):
    resp = client.get("/raster/wb-fwi/fwi-rp10/fwi/23/8/5.png")
    assert resp.status_code == 404


def test_an_unknown_raster_id_404s(client):
    resp = client.get("/raster/does-not-exist/x/classes/4/8/5.png")
    assert resp.status_code == 404


def test_a_viewer_query_string_changes_nothing(client):
    clean = client.get(WB_FWI_TILE_PATH)
    dirty = client.get(WB_FWI_TILE_PATH + "?url=/etc/passwd&expression=b1*2")
    assert clean.status_code == 200
    assert dirty.status_code == 200
    assert dirty.content == clean.content


# --- one tile from each of the three live Zarr stores -----------------------
#
# scripts/e2e-manifest.json's own "_note" records why "live/predictions"
# and "live/features" each carry a "r" (rescale) key test_live_zarr.py's
# own manifest never needed: without one, this exact tile renders as a
# single uniform colour (a true fact about naive float-to-uint8 casting,
# not a sign the underlying data is flat -- task 1 R5 measured multi-MB
# real shard reads for this exact tile). With it, colour counts below were
# re-measured against the real, live stores while writing this file.


def test_italy_zarr_tile_renders_more_than_8_colours(client):
    """Measured (checked directly against the live store, 2026-12-07):
    10,149 distinct colours -- a real aerial RGBA photo, unsurprising."""
    resp = client.get("/raster/live/italy/default/18/140245/97756.png")
    assert resp.status_code == 200
    assert len(resp.content) > 0
    assert _distinct_colors(resp.content) > 8


def test_ftw_predictions_zarr_tile_renders_more_than_8_colours(client):
    """Measured (checked directly against the live store, 2026-12-07):
    193 distinct colours, with the manifest's own "r": [[0, 1]] in
    effect."""
    resp = client.get("/raster/live/predictions/default/14/3936/6082.png")
    assert resp.status_code == 200
    assert len(resp.content) > 0
    assert _distinct_colors(resp.content) > 8


def test_ftw_features_zarr_tile_renders_more_than_8_colours(client):
    """Measured (checked directly against the live store, 2026-12-07):
    8,019 distinct colours, with the manifest's own "r": [[0, 3000]] in
    effect."""
    resp = client.get("/raster/live/features/default/14/3936/6082.png")
    assert resp.status_code == 200
    assert len(resp.content) > 0
    assert _distinct_colors(resp.content) > 8
