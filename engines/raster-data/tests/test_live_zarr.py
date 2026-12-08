"""The Phase 3 live check (task 8 brief): one real tile from each of the
three live Zarr stores, over real public HTTPS, inside the hard
``TILE_TIMEOUT_S`` (25 s) ceiling (``docs/contracts.md`` §17).

Marked ``network`` and excluded from the default run (``pyproject.toml``'s
``addopts``) -- this is the one place in this suite that is deliberately
NOT offline. The three stores' own ``zarr.json`` metadata is never
re-fetched here: ``levels_from_metadata`` runs against the same committed,
byte-identical documents ``test_zarrlevels.py`` uses, and only the actual
pixel reads below go over the network -- the one thing that cannot be
faked without losing the point of this test.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from portolan_raster_data.app import create_app
from portolan_raster_data.config import load_config
from portolan_raster_data.zarrlevels import levels_from_metadata

pytestmark = pytest.mark.network

FIXTURES = Path(__file__).parent / "fixtures" / "zarr"

ITALY_URL = "https://data.source.coop/mindearth/italy-aerial/italy-aerial.zarr"
PREDICTIONS_URL = "https://data.source.coop/ftw/global-data/predictions/zarr/alpha/global.zarr"
FEATURES_URL = "https://data.source.coop/ftw/global-data/features/zarr/alpha/global.zarr"

#: Rome, inside the Italy store's own bbox -- any WebMercator tile at the
#: finest level's own zoom (18) works; this one was picked at the bbox's
#: centre (task 1 R5's own group-0/6/11 tiles all tiled successfully).
ITALY_TILE = (18, 140245, 97756)
#: Iowa -- one of task 1 R5's addendum regions for both FTW stores, at
#: their shared root zoom (14).
FTW_TILE = (14, 3936, 6082)


def _levels(name: str) -> list:
    doc = json.loads((FIXTURES / name).read_text())
    return levels_from_metadata(doc)


def _record(*, url, variable, crs, levels, sel=None) -> dict:
    zooms = [level.zoom for level in levels]
    preset = {"e": list(sel)} if sel else {}
    # Review round 1, Critical: no "i"/bidx key is added for the Italy
    # "rgba" case, even though it is 4-band -- sync's real Zarr `rgb`
    # preset rung never carries one (Task 4's C2 ruling), and dropping
    # the alpha band via a hand-written bidx here previously meant this
    # test validated a preset shape production never emits, while the
    # real `{}` preset 502'd against the real store (confirmed live in
    # the review). `_render_tile`'s own RGBA-to-mask fold
    # (`_drop_zarr_rgba_alpha_band`) is what has to carry this now.
    return {
        "u": url,
        "k": "zarr",
        "v": variable,
        "c": crs,
        "b": [-180, -85, 180, 85],
        "z": [min(zooms), max(zooms)],
        "l": [{"path": level.path, "factor": level.factor, "zoom": level.zoom} for level in levels],
        "p": {"default": preset},
    }


@pytest.fixture
def live_manifest_url(tmp_path_factory):
    manifest = {
        "schema": 1,
        "generated": "2026-12-07T00:00:00Z",
        "rasters": {
            "live/italy": _record(
                url=ITALY_URL,
                variable="rgba",
                crs="EPSG:3857",
                levels=_levels("italy_zarr.json"),
            ),
            "live/predictions": _record(
                url=PREDICTIONS_URL,
                variable="variables",
                crs="EPSG:4326",
                levels=_levels("ftw_predictions_zarr.json"),
                sel=["time=2024-01-01", "band=field"],
            ),
            "live/features": _record(
                url=FEATURES_URL,
                variable="variables",
                crs="EPSG:4326",
                levels=_levels("ftw_features_zarr.json"),
                sel=["band=s2med_planting:B04"],
            ),
        },
    }
    path = tmp_path_factory.mktemp("raster-data-live-manifest") / "raster.json"
    path.write_text(json.dumps(manifest))
    return f"file://{path}"


@pytest.fixture
def live_app(live_manifest_url):
    config = load_config({"RASTER_MANIFEST_URL": live_manifest_url, "TILE_TIMEOUT_S": "25"})
    app = create_app(config)
    app.state.manifest_store.refresh()
    assert app.state.manifest_store.loaded
    yield app
    app.state.cache.close_all()


def test_one_tile_from_each_of_the_three_live_stores_under_25s(live_app):
    client = TestClient(live_app)
    cases = {
        "italy": ("live/italy", ITALY_TILE),
        "predictions": ("live/predictions", FTW_TILE),
        "features": ("live/features", FTW_TILE),
    }
    timings: dict[str, float] = {}
    for name, (raster_id, (z, x, y)) in cases.items():
        t0 = time.perf_counter()
        resp = client.get(f"/raster/{raster_id}/default/{z}/{x}/{y}.png")
        elapsed = time.perf_counter() - t0
        timings[name] = elapsed
        assert resp.status_code == 200, (name, resp.status_code, resp.text)
        assert len(resp.content) > 0
        # The hard Phase 3 ceiling (docs/contracts.md §17): every
        # advertised tile must answer inside it.
        assert elapsed < 25.0, (name, elapsed)

    # Printed (and captured by `-v`/`-s`) so the measured per-store times
    # can be pasted into the task 8 commit body next to the 25s ceiling
    # and the 4s aspirational target, exactly as the brief asks.
    print("live Zarr tile timings (s):", timings)
