"""Unit tests for the raster preset ladder (task-4 brief, contracts.md §18).

No network access (global-constraints.md): every ``original`` STAC document
below is a small hand-built ``dict`` representative of the real registry
shapes task-1's survey measured (the renders-key lists named in §18 and in
the task-4 brief), not a byte-for-byte copy fetched over the wire -- offline
unit tests only, per this task's own instructions. The classes-sidecar tests
read the real, tiny committed parquet files under ``fixtures/rasters/``
with ``duckdb`` (``_sidecar_rows`` below), exactly as Task 3's own
``test_classes_sidecar_columns_are_read_with_duckdb`` already does --
``from_classes_sidecar`` itself takes the resulting rows, not the file
(see its docstring: a repo-wide architecture test bans any local-
filesystem write outside ``siteio.py``, which rules out spooling the
sidecar's bytes to a temp file for ``duckdb`` to read, and ``duckdb``
cannot read Parquet from an in-memory buffer without the ``fsspec``
package, which is not installed here).
"""

from __future__ import annotations

import logging
from pathlib import Path

import duckdb

from portolan_tiles_sync import presets, rasters
from portolan_tiles_sync.probe import CogProbe, ZarrLevel, ZarrProbe

FIXTURES = Path(__file__).parent / "fixtures" / "rasters"


def _sidecar_rows(filename: str) -> list[tuple]:
    """Read a fixture sidecar's rows exactly as Task 3's own
    ``test_classes_sidecar_columns_are_read_with_duckdb`` does: ``duckdb``
    for the file I/O, ``rasters.sidecar_column_map`` for the tolerant
    column-name matching -- ``from_classes_sidecar`` itself takes the
    resulting rows, never the file (see its docstring for why)."""
    con = duckdb.connect()
    path = FIXTURES / filename
    columns = con.sql(f"SELECT * FROM read_parquet('{path}') LIMIT 0").columns
    mapping = rasters.sidecar_column_map(columns)
    quoted = {standard: f'"{actual}"' for standard, actual in mapping.items()}
    query = (
        f"SELECT {quoted['value']}, {quoted['classname']}, "
        f"{quoted['red']}, {quoted['green']}, {quoted['blue']} "
        f"FROM read_parquet('{path}') ORDER BY {quoted['value']}"
    )
    return con.sql(query).fetchall()


def _cog_probe(
    *,
    band_count: int = 1,
    dtype: str = "uint8",
    nodata: float | None = None,
    crs: str | None = "EPSG:3857",
    overview_count: int = 3,
    maxzoom: int | None = 14,
) -> CogProbe:
    return CogProbe(
        band_count=band_count,
        dtype=dtype,
        nodata=nodata,
        crs=crs,
        overview_count=overview_count,
        tile_width=256,
        tile_height=256,
        has_internal_tiling=True,
        maxzoom=maxzoom,
    )


def _zarr_probe(*, crs: str | None = "EPSG:4326") -> ZarrProbe:
    return ZarrProbe(
        zarr_format=3,
        consolidated=True,
        crs=crs,
        bounds=(-180.0, -90.0, 180.0, 90.0),
        levels=(ZarrLevel(path=".", factor=1, zoom=14),),
    )


# ---------------------------------------------------------------------------
# Rung 2: from_renders
# ---------------------------------------------------------------------------


def test_renders_preset_ids_are_the_renders_keys_verbatim():
    # epoch-jrc-tmf/annual-change -> {'classes'}
    annual_change = {"renders": {"classes": {"colormap_name": "viridis"}}}
    assert set(presets.from_renders(annual_change, "data")) == {"classes"}

    # wb-fwi/fwi-rp10 -> {'fwi'}
    fwi_rp10 = {"renders": {"fwi": {"colormap_name": "magma"}}}
    assert set(presets.from_renders(fwi_rp10, "data")) == {"fwi"}

    # copernicus-dem/glo-30-2024-1 -> {'overview'}
    glo_30 = {"renders": {"overview": {"colormap_name": "viridis", "rescale": [[0, 4000]]}}}
    assert set(presets.from_renders(glo_30, "data")) == {"overview"}

    # epoch-global-forest-loss-drivers -> {'classification', 'probability-1' .. 'probability-7'}
    drivers = {
        "renders": {
            "classification": {"colormap_name": "viridis"},
            **{f"probability-{i}": {"colormap_name": "magma"} for i in range(1, 8)},
        }
    }
    assert set(presets.from_renders(drivers, "data")) == {
        "classification",
        *(f"probability-{i}" for i in range(1, 8)),
    }


def test_a_renders_key_outside_the_grammar_is_dropped_with_a_warning(caplog):
    original = {"renders": {"not a legal segment!": {"colormap_name": "viridis"}}}
    with caplog.at_level(logging.WARNING, logger="portolan_tiles_sync.presets"):
        result = presets.from_renders(original, "data")
    assert result == {}
    assert "outside the preset-id grammar" in caplog.text


def test_a_renders_entry_naming_another_asset_is_not_this_asset_preset():
    original = {
        "renders": {
            "other": {"assets": ["other-asset"], "colormap_name": "viridis"},
            "mine": {"assets": ["data"], "colormap_name": "magma"},
            "everyone": {"colormap_name": "ylgn"},
        }
    }
    result = presets.from_renders(original, "data")
    assert set(result) == {"mine", "everyone"}


def test_colormap_colormap_name_rescale_nodata_resampling_survive_unchanged():
    original = {
        "renders": {
            "fwi": {
                "bidx": [1],
                "rescale": [[0, 100]],
                "colormap": {"0": [255, 0, 0, 255]},
                "colormap_name": "magma",
                "nodata": [-9999],
                "resampling": "bilinear",
            }
        }
    }
    preset = presets.from_renders(original, "data")["fwi"]
    assert preset.bidx == [1]
    assert preset.rescale == [[0, 100]]
    assert preset.colormap == {"0": [255, 0, 0, 255]}
    assert preset.colormap_name == "magma"
    assert preset.nodata == [-9999]
    assert preset.resampling == "bilinear"


def test_an_unknown_renders_field_is_dropped_with_a_note(caplog):
    original = {
        "renders": {
            "fwi": {
                "colormap_name": "magma",
                "expression": "b1*2",  # not in the preset grammar
            }
        }
    }
    with caplog.at_level(logging.WARNING, logger="portolan_tiles_sync.presets"):
        result = presets.from_renders(original, "data")
    preset = result["fwi"]
    assert preset.colormap_name == "magma"
    assert not hasattr(preset, "expression")
    assert "expression" in caplog.text


# ---------------------------------------------------------------------------
# Rung 3: from_classification
# ---------------------------------------------------------------------------


def test_classification_classes_builds_a_classes_preset():
    original = {
        "assets": {
            "data": {
                "bands": [
                    {
                        "nodata": 0,
                        "classification:classes": [
                            {"value": 0, "name": "background", "nodata": True},
                            {"value": 1, "name": "water", "color_hint": "1e90ff"},
                            {"value": 2, "name": "forest", "color_hint": "228b22"},
                        ],
                    }
                ]
            }
        }
    }
    result = presets.from_classification(original, "data")
    preset = result["classes"]
    assert preset.bidx == [1]
    assert preset.colormap == {"1": [0x1E, 0x90, 0xFF, 255], "2": [0x22, 0x8B, 0x22, 255]}
    assert set(preset.nodata) == {0}


def test_classification_with_an_unresolvable_class_yields_no_preset():
    original = {
        "assets": {
            "data": {
                "bands": [
                    {
                        "classification:classes": [
                            {"value": 1, "name": "water", "color_hint": "1e90ff"},
                            {"value": 2, "name": "mystery"},  # no color_hint, not transparent
                        ]
                    }
                ]
            }
        }
    }
    assert presets.from_classification(original, "data") == {}


# ---------------------------------------------------------------------------
# Rung 4: from_classes_sidecar (controller ruling)
# ---------------------------------------------------------------------------


def test_presets_from_classes_sidecar():
    rows = _sidecar_rows("classes.parquet")
    result = presets.from_classes_sidecar(rows)
    preset = result["classes"]
    assert preset.bidx == [1]
    # row 0 is (0, "No Data", 0, 0, 0) -> transparent, not a colormap entry.
    assert "0" not in preset.colormap
    assert preset.nodata == [0]
    # row 1 is (1, "Water", 30, 60, 200).
    assert preset.colormap["1"] == [30, 60, 200, 255]


def test_classes_sidecar_tolerates_lowercase_columns():
    rows = _sidecar_rows("classes_lowercase.parquet")
    result = presets.from_classes_sidecar(rows)
    assert "classes" in result


def test_sidecar_missing_falls_through_to_rgb():
    original: dict = {}
    probe = _cog_probe(band_count=3, dtype="uint8")
    result, reasons = presets.presets_for(
        original, probe, override=None, asset_key="data", sidecar_rows=None
    )
    assert set(result) == {"natural"}
    assert reasons == ["rgb rung matched"]


def test_sidecar_empty_rows_falls_through_to_rgb():
    original: dict = {}
    probe = _cog_probe(band_count=4, dtype="uint8")
    result, reasons = presets.presets_for(
        original, probe, override=None, asset_key="data", sidecar_rows=()
    )
    assert set(result) == {"natural"}


# ---------------------------------------------------------------------------
# Rung 5: from_rgb
# ---------------------------------------------------------------------------


def test_a_4_band_uint8_cog_gets_a_natural_preset_with_bidx_123():
    # italy, nyc: 4-band uint8 RGBA COGs.
    probe = _cog_probe(band_count=4, dtype="uint8")
    result = presets.from_rgb(probe)
    assert result["natural"].bidx == [1, 2, 3]


def test_a_3_band_uint8_cog_also_gets_a_natural_preset():
    probe = _cog_probe(band_count=3, dtype="uint8")
    assert presets.from_rgb(probe)["natural"].bidx == [1, 2, 3]


def test_a_single_band_uint16_cog_gets_no_rgb_preset():
    probe = _cog_probe(band_count=1, dtype="uint16")
    assert presets.from_rgb(probe) == {}


# ---------------------------------------------------------------------------
# Rung 6: from_statistics
# ---------------------------------------------------------------------------


def test_a_single_band_with_statistics_gets_a_default_preset():
    original = {
        "assets": {
            "data": {"bands": [{"statistics": {"minimum": 0.0, "maximum": 42.5}}]},
        }
    }
    probe = _cog_probe(band_count=1, dtype="float32")
    result = presets.from_statistics(original, probe, "data")
    preset = result["default"]
    assert preset.colormap_name == "viridis"
    assert preset.rescale == [[0.0, 42.5]]


def test_statistics_needs_exactly_one_band():
    original = {"assets": {"data": {"bands": [{"statistics": {"minimum": 0, "maximum": 1}}]}}}
    probe = _cog_probe(band_count=2, dtype="float32")
    assert presets.from_statistics(original, probe, "data") == {}


# ---------------------------------------------------------------------------
# presets_for (the ladder itself)
# ---------------------------------------------------------------------------


def test_no_rung_matching_yields_no_presets_and_a_named_missing_field():
    original: dict = {}
    probe = _cog_probe(band_count=2, dtype="int16")
    result, reasons = presets.presets_for(original, probe, override=None, asset_key="data")
    assert result == {}
    assert len(reasons) == 1
    assert "no rung matched" in reasons[0]
    assert "renders" in reasons[0]
    assert "statistics" in reasons[0]


def test_an_override_beats_every_other_rung():
    original = {"renders": {"classes": {"colormap_name": "viridis"}}}
    override = {"custom": {"colormap_name": "magma"}}
    probe = _cog_probe(band_count=3, dtype="uint8")
    result, reasons = presets.presets_for(original, probe, override=override, asset_key="data")
    assert set(result) == {"custom"}
    assert reasons == ["override rung matched"]


def test_over_max_presets_per_raster_truncates_deterministically():
    renders = {f"band-{i:02d}": {"colormap_name": "viridis"} for i in range(1, 31)}
    original = {"renders": renders}
    probe = _cog_probe(band_count=1, dtype="uint8")
    result, reasons = presets.presets_for(original, probe, override=None, asset_key="data")
    assert len(result) == presets.MAX_PRESETS_PER_RASTER
    assert set(result) == set(sorted(renders)[: presets.MAX_PRESETS_PER_RASTER])
    assert any("truncated" in reason for reason in reasons)


def test_a_preset_id_equal_to_tilejson_or_info_is_rejected():
    original = {
        "renders": {
            "tilejson": {"colormap_name": "viridis"},
            "info": {"colormap_name": "magma"},
            "ok": {"colormap_name": "ylgn"},
        }
    }
    result = presets.from_renders(original, "data")
    assert set(result) == {"ok"}


def test_preset_id_grammar_and_reserved_constants():
    assert presets.PRESET_ID_RE.match("classes")
    assert not presets.PRESET_ID_RE.match("not a segment!")
    assert presets.RESERVED_PRESET_IDS == frozenset({"tilejson", "info"})
    assert presets.LADDER == (
        "override",
        "renders",
        "classes",
        "classes_sidecar",
        "rgb",
        "statistics",
    )
    assert presets.MAX_PRESETS_PER_RASTER == 24


# ---------------------------------------------------------------------------
# The Zarr branch
# ---------------------------------------------------------------------------


def _ftw_predictions_original() -> dict:
    # task-1-brief.md: variables[time, band, y, x], band names
    # non_field_background/field/field_boundaries, times 2024-01-01/2025-01-01.
    return {
        "cube:dimensions": {
            "time": {
                "type": "temporal",
                "values": ["2024-01-01T00:00:00Z", "2025-01-01T00:00:00Z"],
            },
            "band": {
                "type": "bands",
                "values": ["non_field_background", "field", "field_boundaries"],
            },
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        },
        "cube:variables": {
            "variables": {"dimensions": ["time", "band", "y", "x"], "type": "data"},
        },
    }


def test_zarr_preset_must_pin_sel_for_a_4d_variable():
    original = _ftw_predictions_original()
    probe = _zarr_probe()

    # No sel at all: dropped, falls through to "no rung matched".
    no_sel_override = {"field-forecast": {"colormap_name": "viridis"}}
    result, reasons = presets.zarr_presets_for(original, probe, no_sel_override)
    assert result == {}
    assert "non-spatial dimensions" in reasons[0]

    # sel pins both time and band: kept.
    pinned_override = {
        "field-forecast": {
            "colormap_name": "viridis",
            "sel": {"time": "2024-01-01T00:00:00Z", "band": "field"},
        }
    }
    result, reasons = presets.zarr_presets_for(original, probe, pinned_override)
    assert set(result) == {"field-forecast"}
    assert result["field-forecast"].sel == {"time": "2024-01-01T00:00:00Z", "band": "field"}
    assert reasons == ["override rung matched"]


def test_zarr_rgba_store_gets_a_natural_preset():
    # italy: a `band`-axis variable of 4 values (RGBA), 2 spatial dims.
    original = {
        "cube:dimensions": {
            "band": {"type": "bands", "values": ["red", "green", "blue", "alpha"]},
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        },
        "cube:variables": {"rgba": {"dimensions": ["band", "y", "x"], "type": "data"}},
    }
    probe = _zarr_probe(crs="EPSG:3857")
    result, reasons = presets.zarr_presets_for(original, probe, override=None)
    assert set(result) == {"natural"}
    assert result["natural"].sel is None
    assert reasons == ["rgb rung matched"]


def test_ftw_features_has_no_automatic_preset_and_says_why():
    # ftw features: no cube:variables at all (band names only inside the
    # store's own coordinate, not in STAC) -> override-only.
    original = {
        "cube:dimensions": {
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        }
    }
    probe = _zarr_probe()
    result, reasons = presets.zarr_presets_for(original, probe, override=None)
    assert result == {}
    assert "cube:variables" in reasons[0]
    assert "override-only" in reasons[0]


def test_zarr_override_wins_without_needing_sel_when_variable_has_no_non_spatial_dims():
    original = {
        "cube:dimensions": {
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        },
        "cube:variables": {"elevation": {"dimensions": ["y", "x"], "type": "data"}},
    }
    probe = _zarr_probe()
    override = {"hillshade": {"colormap_name": "viridis"}}
    result, reasons = presets.zarr_presets_for(original, probe, override)
    assert set(result) == {"hillshade"}
    assert reasons == ["override rung matched"]
