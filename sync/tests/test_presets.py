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
    # review round 1, C3: exactly one transparent value -> scalar nodata,
    # never a list (titiler's nodata param is never a list).
    assert preset.nodata == 0


def test_classification_with_two_transparent_classes_uses_alpha_zero_entries():
    # Two distinct transparent values (an explicit "background" class
    # plus a separate band nodata value) -> no scalar nodata is set
    # (there is more than one transparent value); each becomes its own
    # alpha=0 colormap entry instead.
    original = {
        "assets": {
            "data": {
                "bands": [
                    {
                        "nodata": 9,
                        "classification:classes": [
                            {"value": 0, "name": "background", "nodata": True},
                            {"value": 1, "name": "water", "color_hint": "1e90ff"},
                        ],
                    }
                ]
            }
        }
    }
    result = presets.from_classification(original, "data")
    preset = result["classes"]
    assert preset.nodata is None
    assert preset.colormap["1"] == [0x1E, 0x90, 0xFF, 255]
    assert preset.colormap["0"] == [0, 0, 0, 0]
    assert preset.colormap["9"] == [0, 0, 0, 0]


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
    # review round 1, C3: exactly one transparent row -> scalar nodata.
    assert preset.nodata == 0
    # row 1 is (1, "Water", 30, 60, 200).
    assert preset.colormap["1"] == [30, 60, 200, 255]


def test_classes_sidecar_with_two_transparent_rows_uses_alpha_zero_entries():
    rows = [
        (0, "No Data", 0, 0, 0),
        (9, "Background", 10, 10, 10),
        (1, "Water", 30, 60, 200),
    ]
    result = presets.from_classes_sidecar(rows)
    preset = result["classes"]
    assert preset.nodata is None
    assert preset.colormap["1"] == [30, 60, 200, 255]
    # each transparent row keeps its own rgb, alpha forced to 0.
    assert preset.colormap["0"] == [0, 0, 0, 0]
    assert preset.colormap["9"] == [10, 10, 10, 0]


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
    assert presets.PRESET_ID_RE.fullmatch("classes")
    assert not presets.PRESET_ID_RE.fullmatch("not a segment!")
    # review round 1, C4: a trailing newline must not pass -- contracts.md
    # §1 ("a trailing newline never passes") -- only .fullmatch() enforces
    # that; Python's bare $ matches just before one regardless of anchors.
    assert not presets.PRESET_ID_RE.fullmatch("classes\n")
    # review round 1, minor 8, ruled: "default" is reserved per contracts
    # §1's literal text.
    assert presets.RESERVED_PRESET_IDS == frozenset({"tilejson", "info", "default"})
    assert presets.LADDER == (
        "override",
        "renders",
        "classes",
        "classes_sidecar",
        "rgb",
        "statistics",
    )
    assert presets.MAX_PRESETS_PER_RASTER == 24


def test_a_preset_id_with_a_trailing_newline_is_rejected():
    original = {"renders": {"classes\n": {"colormap_name": "viridis"}}}
    assert presets.from_renders(original, "data") == {}


def test_default_is_rejected_as_an_override_id_but_kept_as_a_renders_id():
    # final review, I5: "default" is reserved against a rung/override
    # INVENTING the id -- never against a publisher's own STAC `renders`
    # key that happens to be spelled "default" (real render-extension
    # data). "override" (an admin-authored id, not publisher data) still
    # rejects it, same as before.
    original = {"renders": {"default": {"colormap_name": "viridis"}}}
    result = presets.from_renders(original, "data")
    assert set(result) == {"default"}
    assert result["default"].colormap_name == "viridis"

    assert presets.from_override({"default": {"colormap_name": "viridis"}}) == {}


def test_default_is_still_rung_6s_own_hardcoded_output_id():
    # rung 6's own hardcoded {"default": Preset(...)} output
    # (from_statistics constructs that id directly, bypassing
    # _accept_preset_id entirely) -- unaffected by I5's narrower renders
    # exemption, and does not conflict with it (RESERVED_PRESET_IDS's own
    # docstring explains why).
    stats_original = {
        "assets": {"data": {"bands": [{"statistics": {"minimum": 0.0, "maximum": 1.0}}]}}
    }
    probe = _cog_probe(band_count=1, dtype="float32")
    result = presets.from_statistics(stats_original, probe, "data")
    assert set(result) == {"default"}


# ---------------------------------------------------------------------------
# color_formula (task-10 brief): a render-extension passthrough field
# (``_PASSTHROUGH_FIELDS``), validated at parse time -- rio-tiler owns the
# formula's own grammar (never re-parsed here); this module only checks it
# is a non-empty string, dropping the WHOLE preset (not just the field)
# with a warning when it is not, same as every other grammar violation a
# rung can find.
# ---------------------------------------------------------------------------


def test_a_colour_formula_survives_from_renders():
    original = {
        "renders": {"natural": {"rescale": [[0, 2500]], "color_formula": "gamma rgb 0.55"}}
    }
    preset = presets.from_renders(original, "data")["natural"]
    assert preset.color_formula == "gamma rgb 0.55"


def test_a_colour_formula_survives_from_override():
    preset = presets.from_override(
        {"natural": {"rescale": [[0, 2500]], "color_formula": "gamma rgb 0.55"}}
    )["natural"]
    assert preset.color_formula == "gamma rgb 0.55"


def test_an_absent_colour_formula_is_none():
    preset = presets.from_renders({"renders": {"natural": {"rescale": [[0, 2500]]}}}, "data")[
        "natural"
    ]
    assert preset.color_formula is None


def test_a_non_string_colour_formula_drops_the_whole_renders_preset(caplog):
    original = {"renders": {"natural": {"rescale": [[0, 2500]], "color_formula": 3}}}
    with caplog.at_level(logging.WARNING, logger="portolan_tiles_sync.presets"):
        result = presets.from_renders(original, "data")
    assert result == {}
    assert "color_formula" in caplog.text


def test_an_empty_string_colour_formula_drops_the_whole_override_preset(caplog):
    with caplog.at_level(logging.WARNING, logger="portolan_tiles_sync.presets"):
        result = presets.from_override({"natural": {"color_formula": ""}})
    assert result == {}
    assert "color_formula" in caplog.text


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


def _italy_cube_block() -> dict:
    return {
        "cube:dimensions": {
            "band": {"type": "bands", "values": ["red", "green", "blue", "alpha"]},
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        },
        "cube:variables": {"rgba": {"dimensions": ["band", "y", "x"], "type": "data"}},
    }


def test_zarr_rgba_store_gets_a_natural_preset_from_asset_nested_cube_keys():
    # Italy (agea-it-aerial-ortho/orthophoto-mosaic), the real document
    # shape (review round 1, C1, ruled, live-verified): cube:dimensions/
    # cube:variables live under assets.data, not the collection top
    # level, which the collection itself does not carry at all.
    original = {"assets": {"data": _italy_cube_block()}}
    probe = _zarr_probe(crs="EPSG:3857")
    result, reasons = presets.zarr_presets_for(
        original, probe, override=None, asset_key="data"
    )
    assert set(result) == {"natural"}
    assert result["natural"].sel is None
    # review round 1, C2, ruled: a Zarr preset never carries bidx.
    assert result["natural"].bidx is None
    assert reasons == ["rgb rung matched"]


def test_zarr_cube_keys_prefer_the_asset_level_over_the_top_level():
    # C1: "first hit wins" -- an asset-level block shadows a (deliberately
    # different/wrong) top-level one, proving the asset is checked first.
    original = {
        "cube:dimensions": {"y": {"type": "spatial"}, "x": {"type": "spatial"}},
        "cube:variables": {"elevation": {"dimensions": ["y", "x"], "type": "data"}},
        "assets": {"data": _italy_cube_block()},
    }
    probe = _zarr_probe(crs="EPSG:3857")
    result, reasons = presets.zarr_presets_for(
        original, probe, override=None, asset_key="data"
    )
    assert set(result) == {"natural"}
    assert reasons == ["rgb rung matched"]


def test_zarr_variable_resolves_the_top_level_cube_variables_key():
    # task 15c, Bug 1: FTW's real shape -- cube:variables at the
    # collection top level, single key "variables" (also the store's
    # real Zarr array name, live-verified).
    original = {
        "cube:variables": {"variables": {"dimensions": ["time", "band", "y", "x"], "type": "data"}}
    }
    assert presets.zarr_variable(original) == "variables"


def test_zarr_variable_resolves_the_asset_nested_cube_variables_key():
    # task 15c, Bug 1: Italy's real shape -- cube:variables nested under
    # assets.data, single key "rgba" (review round 1, C1, live-verified).
    original = {"assets": {"data": _italy_cube_block()}}
    assert presets.zarr_variable(original, asset_key="data") == "rgba"


def test_zarr_variable_prefers_a_hint_that_is_a_real_cube_variables_key():
    original = {
        "cube:variables": {
            "alpha": {"dimensions": ["y", "x"], "type": "data"},
            "beta": {"dimensions": ["y", "x"], "type": "data"},
        }
    }
    assert presets.zarr_variable(original, hint="beta") == "beta"


def test_zarr_variable_ignores_a_hint_that_is_not_a_real_cube_variables_key():
    original = {"cube:variables": {"alpha": {"dimensions": ["y", "x"], "type": "data"}}}
    assert presets.zarr_variable(original, hint="nonexistent") == "alpha"


def test_zarr_variable_is_none_with_no_cube_variables_at_all():
    # task 15c: a real limitation, not a guess -- e.g. ftw features, whose
    # band names live only in the store's own coordinate, never in STAC.
    original = {"cube:dimensions": {"y": {"type": "spatial"}, "x": {"type": "spatial"}}}
    assert presets.zarr_variable(original) is None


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


# ---------------------------------------------------------------------------
# Ledger ruling 2026-12-07 (sel threshold): a non-spatial dimension of size
# 1 auto-squeezes and needs no sel pin; one of size >1 does; 0 such
# dimensions needs no sel pin for any preset (review round 1, I5/I6, ruled).
# ---------------------------------------------------------------------------


def test_zarr_sel_a_singleton_non_spatial_dim_needs_no_pin():
    # time has exactly one value -> auto-squeezes, no sel needed at all.
    original = {
        "cube:dimensions": {
            "time": {"type": "temporal", "values": ["2024-01-01T00:00:00Z"]},
            "y": {"type": "spatial"},
            "x": {"type": "spatial"},
        },
        "cube:variables": {"snapshot": {"dimensions": ["time", "y", "x"], "type": "data"}},
    }
    probe = _zarr_probe()
    override = {"snapshot-style": {"colormap_name": "viridis"}}  # no sel at all
    result, reasons = presets.zarr_presets_for(original, probe, override)
    assert set(result) == {"snapshot-style"}
    assert reasons == ["override rung matched"]


def test_zarr_sel_one_real_dim_unpinned_is_rejected():
    # time has 5 values (not a singleton, not a bands-typed axis either,
    # so there is no natural-rgb fallback) -> an override without a sel
    # pin for it is dropped, and no rung matches.
    original = {
        "cube:dimensions": {
            "time": {
                "type": "temporal",
                "values": [f"2024-0{i}-01T00:00:00Z" for i in range(1, 6)],
            },
            "y": {"type": "spatial"},
            "x": {"type": "spatial"},
        },
        "cube:variables": {"timeseries": {"dimensions": ["time", "y", "x"], "type": "data"}},
    }
    probe = _zarr_probe()
    override = {"unpinned": {"colormap_name": "viridis"}}  # no sel
    result, reasons = presets.zarr_presets_for(original, probe, override)
    assert result == {}
    assert "non-spatial dimension of size >1" in reasons[0]
    assert "time" in reasons[0]


def test_zarr_sel_mixed_singleton_and_real_only_the_real_dim_needs_pinning():
    # time (size 1, auto-squeezes) + band (size 3, a real dim) -- an
    # override that pins only "band" is accepted; "time" needs no pin.
    original = {
        "cube:dimensions": {
            "time": {"type": "temporal", "values": ["2024-01-01T00:00:00Z"]},
            "band": {"type": "bands", "values": ["a", "field", "c"]},
            "y": {"type": "spatial"},
            "x": {"type": "spatial"},
        },
        "cube:variables": {
            "variables": {"dimensions": ["time", "band", "y", "x"], "type": "data"}
        },
    }
    probe = _zarr_probe()
    override = {"field-only": {"colormap_name": "viridis", "sel": {"band": "field"}}}
    result, reasons = presets.zarr_presets_for(original, probe, override)
    assert set(result) == {"field-only"}
    assert result["field-only"].sel == {"band": "field"}
    assert reasons == ["override rung matched"]

    # The same override without even the (actually required) band pin is
    # dropped -- but this variable's lone size>1 dim ("band", 3 values,
    # bands-typed) then falls through to the automatic natural-rgb rung.
    unpinned = {"field-only": {"colormap_name": "viridis"}}
    result, reasons = presets.zarr_presets_for(original, probe, unpinned)
    assert set(result) == {"natural"}
    assert reasons == ["rgb rung matched"]


# ---------------------------------------------------------------------------
# sources/overrides.yaml's real FTW entries, exercised through the ladder
# (ftw-overrides brief, 2026-12-07): the two FTW Zarr stores are
# admin-override-only by construction (predictions-zarr has two non-spatial
# dimensions of size >1, no automatic rung can pin both;
# s2-planting-harvest-composites-zarr has no `cube:variables` at all), so
# the override rung is the *only* way either store ever gets a preset.
# These tests use the committed overrides.yaml's own preset fields
# (sync/tests/test_sources_raster_overrides.py checks the file parses to
# the same dicts), not a hand-duplicated copy, so a future edit to the
# live overrides.yaml is exercised here automatically.
# ---------------------------------------------------------------------------


def _ftw_overrides_from_the_real_file() -> dict:
    from pathlib import Path

    from portolan_tiles_sync.sources import load_overrides_file

    path = Path(__file__).parent.parent.parent / "sources" / "overrides.yaml"
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    return result.overrides.rasters


def test_ftw_predictions_gets_fields_and_boundaries_from_the_real_override():
    # predictions-zarr: variables[time=2, band=3, y, x] -- both non-spatial
    # dims are size >1, so only an override pinning both can ever produce a
    # preset (contracts.md §18's "override-only" case). This uses the exact
    # fields the real sources/overrides.yaml carries for
    # "global-data/predictions-zarr".
    original = _ftw_predictions_original()
    probe = _zarr_probe()
    raster_overrides = _ftw_overrides_from_the_real_file()
    override = raster_overrides["global-data/predictions-zarr"].presets

    result, reasons = presets.zarr_presets_for(original, probe, override)

    assert set(result) == {"fields", "boundaries"}
    assert reasons == ["override rung matched"]
    assert result["fields"].sel == {"time": "2025-01-01", "band": "field"}
    assert result["fields"].rescale == [[0, 1]]
    assert result["fields"].colormap_name == "viridis"
    assert result["boundaries"].sel == {"time": "2025-01-01", "band": "field_boundaries"}
    assert result["boundaries"].rescale == [[0, 1]]
    assert result["boundaries"].colormap_name == "magma"


def test_ftw_predictions_has_exactly_one_override_entry():
    # The store once had a second, identical override entry under a
    # separate registry id, "ftw-global-data-2e" (task-1-brief.md). The
    # registry has folded that entry into "global-data", so the duplicate
    # matched nothing and is gone; one entry is now the whole truth.
    raster_overrides = _ftw_overrides_from_the_real_file()

    matching = [key for key in raster_overrides if key.endswith("/predictions-zarr")]

    assert matching == ["global-data/predictions-zarr"]


def test_ftw_features_gets_planting_nir_from_the_real_override():
    # s2-planting-harvest-composites-zarr: no cube:variables at all (the
    # real registry STAC, verified live 2026-12-07) -- band names
    # (s2med_planting:*, s2med_harvest:*, N_VALID_PIXELS) live only in the
    # store's own band coordinate, never in STAC, so this record can never
    # get an automatic preset and depends entirely on the override rung.
    original = {
        "cube:dimensions": {
            "y": {"type": "spatial", "axis": "y"},
            "x": {"type": "spatial", "axis": "x"},
        }
    }
    probe = _zarr_probe()
    raster_overrides = _ftw_overrides_from_the_real_file()
    override = raster_overrides["global-data/s2-planting-harvest-composites-zarr"].presets

    result, reasons = presets.zarr_presets_for(original, probe, override)

    assert set(result) == {"planting-nir"}
    assert reasons == ["override rung matched"]
    assert result["planting-nir"].sel == {"time": "2025-01-01", "band": "s2med_planting:B08"}
    assert result["planting-nir"].rescale == [[0, 3000]]
    assert result["planting-nir"].colormap_name == "ylgn"


def test_ftw_features_has_exactly_one_override_entry():
    # Same story as predictions-zarr above: the "ftw-global-data-2e"
    # duplicate is gone because that registry id is gone.
    raster_overrides = _ftw_overrides_from_the_real_file()

    matching = [
        key for key in raster_overrides if key.endswith("/s2-planting-harvest-composites-zarr")
    ]

    assert matching == ["global-data/s2-planting-harvest-composites-zarr"]


# ---------------------------------------------------------------------------
# no_rung_can_match: refusing a mosaic nobody can serve before it is built
#
# FTW's nine ftw-raster-YYYY collections (catalog id global-data; they
# were registered as ftw-global-data-2e when this was written) each
# declare a 2-band uint8
# "data" asset (field-interior and field-boundary probability), carry no
# renders, no classification:classes, no classes sidecar and no per-band
# statistics -- so the rgb rung (3 or 4 bands) and the statistics rung (a
# single band) both always missed. Each run scanned 14,593 item rows nine
# times to find that out, and said nothing. Verified live 2026-12-14: all
# 26 candidates this refuses already 404 in production.
# ---------------------------------------------------------------------------


_COG_TYPE = "image/tiff; application=geotiff; profile=cloud-optimized"


def _bands(count: int, *, statistics: dict | None = None) -> list[dict]:
    out: list[dict] = [{"name": f"b{i}", "data_type": "uint8"} for i in range(count)]
    if statistics is not None and out:
        out[0]["statistics"] = statistics
    return out


def _ftw_like(band_count: int, **extra) -> dict:
    return {"item_assets": {"data": {"type": _COG_TYPE, "bands": _bands(band_count)}}, **extra}


def test_no_rung_can_match_refuses_a_two_band_asset():
    reason = presets.no_rung_can_match(_ftw_like(2), "data")
    assert reason is not None
    assert "declares 2 band(s)" in reason
    assert "'rgb' rung" in reason
    assert "'statistics' rung" in reason


def test_no_rung_can_match_refuses_a_five_band_asset():
    """5+ bands is outside every probe-shaped rung at any dtype, the same
    way 2 is."""
    assert presets.no_rung_can_match(_ftw_like(5), "data") is not None
    assert presets.no_rung_can_match(_ftw_like(9), "data") is not None


def test_no_rung_can_match_never_pre_judges_one_three_or_four_bands():
    """Deliberately conservative: for these the declared count still
    leaves a rung that might match once the real pixels are probed, so
    wrong metadata must cost a build, never a servable mosaic."""
    for count in (1, 3, 4):
        assert presets.no_rung_can_match(_ftw_like(count), "data") is None, count


def test_no_rung_can_match_never_pre_judges_an_asset_with_no_declared_bands():
    assert presets.no_rung_can_match({"item_assets": {"data": {"type": _COG_TYPE}}}, "data") is None
    assert presets.no_rung_can_match({}, "data") is None


def test_no_rung_can_match_yields_to_every_metadata_rung():
    """Each rung whose input lives in the collection keeps a 2-band asset
    buildable -- the predicate only refuses what nothing could match."""
    assert presets.no_rung_can_match(_ftw_like(2, renders={"x": {"bidx": [1]}}), "data") is None
    classes = {
        "item_assets": {
            "data": {
                "type": _COG_TYPE,
                "bands": [
                    {"data_type": "uint8", "classification:classes": [{"value": 1, "name": "a"}]},
                    {"data_type": "uint8"},
                ],
            }
        }
    }
    assert presets.no_rung_can_match(classes, "data") is None


def test_per_band_statistics_does_not_rescue_an_unservable_band_count():
    """Review of this PR, finding 2. ``from_statistics`` refuses anything
    but ``band_count == 1``, so ``statistics`` on a 2-band asset cannot
    earn that rung however complete it is -- and scientific metadata
    carries it routinely, so suppressing the refusal on its presence made
    exactly those collections pay the full scan this check avoids."""
    stats = {
        "item_assets": {
            "data": {
                "type": _COG_TYPE,
                "bands": _bands(2, statistics={"minimum": 0, "maximum": 255}),
            }
        }
    }
    assert presets.no_rung_can_match(stats, "data") is not None
    # And the ladder agrees: a 2-band probe earns nothing from the
    # statistics rung even with the statistics right there.
    probe = CogProbe(
        band_count=2,
        dtype="uint8",
        nodata=None,
        crs="EPSG:3857",
        overview_count=4,
        tile_width=512,
        tile_height=512,
        has_internal_tiling=True,
        maxzoom=16,
    )
    found, _reasons = presets.presets_for(stats, probe, None, asset_key="data", sidecar_rows=[])
    assert found == {}


def test_per_band_statistics_still_keeps_a_single_band_asset_buildable():
    """One band WITH statistics is the rung's own case, and one band
    without it is simply not pre-judged -- either way, never refused."""
    for statistics in ({"minimum": 0, "maximum": 255}, None):
        original = {
            "item_assets": {
                "data": {"type": _COG_TYPE, "bands": _bands(1, statistics=statistics)}
            }
        }
        assert presets.no_rung_can_match(original, "data") is None, statistics


def test_no_rung_can_match_yields_to_an_override_or_a_sidecar():
    """Ladder rung 1 is overrides.yaml, and classes_sidecar is rung 4 --
    neither is visible in ``original``, so the caller states them."""
    assert presets.no_rung_can_match(_ftw_like(2), "data", has_override=True) is None
    assert presets.no_rung_can_match(_ftw_like(2), "data", has_sidecar=True) is None
    # Both false is the refusing case, so the default must not be lenient.
    assert presets.no_rung_can_match(_ftw_like(2), "data") is not None


def test_no_rung_can_match_agrees_with_the_ladder_it_predicts():
    """The predicate and ``presets_for`` must not drift: what it refuses,
    the ladder really does earn nothing for."""
    original = _ftw_like(2)
    assert presets.no_rung_can_match(original, "data") is not None
    probe = CogProbe(
        band_count=2,
        dtype="uint8",
        nodata=None,
        crs="EPSG:3857",
        overview_count=4,
        tile_width=512,
        tile_height=512,
        has_internal_tiling=True,
        maxzoom=16,
    )
    found, reasons = presets.presets_for(original, probe, None, asset_key="data", sidecar_rows=[])
    assert found == {}
    assert "no rung matched" in reasons[0]
    assert "not a 3- or 4-band uint8 asset" in reasons[0]
    assert "no single-band 'statistics'" in reasons[0]


def _single_band_probe() -> CogProbe:
    """A band group's representative probe: ONE band, because each of a
    group's constituent COGs is single-band by construction."""
    return CogProbe(
        band_count=1,
        dtype="int16",
        nodata=-32768,
        crs="EPSG:3857",
        overview_count=4,
        tile_width=512,
        tile_height=512,
        has_internal_tiling=True,
        maxzoom=16,
    )


def test_a_band_group_earns_nothing_from_a_metadata_rung(caplog):
    """Review of #111: every rung but ``override`` describes ONE band, and
    the engine applies the winning preset to the whole N-band stack.

    ``classes``/``classes_sidecar``/``statistics`` always mint a colormap,
    and ``rio_tiler.colormap.apply_cmap`` raises for any input with more
    than one band -- reached outside the mosaic branch's
    ``allowed_exceptions``, so the record would have been advertised with a
    ``default`` preset and then 502'd on every tile forever. The safe
    documented outcome is no presets at all, so that is what a group with
    no override gets."""
    stats = {"minimum": 0, "maximum": 2500}
    original = {
        "item_assets": {
            key: {"type": _COG_TYPE, "bands": _bands(1, statistics=stats)}
            for key in ("B04", "B03", "B02")
        }
    }
    group = ["B04", "B03", "B02"]

    # The ladder: a single asset with this metadata earns the statistics
    # rung, so the group's refusal is the GROUP's doing, not missing data.
    single, _reasons = presets.presets_for(
        original, _single_band_probe(), None, asset_key="B04"
    )
    assert single, "fixture must be rich enough for a single asset to earn a preset"

    found, reasons = presets.presets_for(original, _single_band_probe(), None, asset_key=group)
    assert found == {}
    assert "band group earns a preset only from an overrides.yaml" in reasons[0]

    # And it is refused BEFORE the scan is paid for, which is what
    # no_rung_can_match exists to do.
    refusal = presets.no_rung_can_match(original, group)
    assert refusal is not None
    assert "3-band group" in refusal


def test_a_band_group_still_earns_its_override_preset():
    """The gate above must not cost the one rung a band group is meant to
    use -- this is how the live sentinel-2 record renders at all."""
    override = {"natural": {"rescale": [[0, 2500]], "color_formula": "gamma rgb 1.818"}}
    found, reasons = presets.presets_for(
        {}, _single_band_probe(), override, asset_key=["B04", "B03", "B02"]
    )
    # `_finalize` only truncates; it invents no "default" alias, so the
    # override's own preset ids are exactly what comes back.
    assert set(found) == {"natural"}
    assert reasons == ["override rung matched"]
    assert presets.no_rung_can_match({}, ["B04", "B03", "B02"], has_override=True) is None


def test_a_one_key_group_is_not_treated_as_a_band_group():
    """A length-1 ``assets:`` degenerates to an ordinary single-asset
    mosaic everywhere else (``rasters.mosaic_record`` writes a bare string
    for it), so it must keep its ordinary ladder too."""
    original = {
        "item_assets": {
            "data": {"type": _COG_TYPE, "bands": _bands(1, statistics={"minimum": 0, "maximum": 9})}
        }
    }
    found, reasons = presets.presets_for(
        original, _single_band_probe(), None, asset_key=["data"]
    )
    assert found, reasons
    assert presets.no_rung_can_match(original, ["data"]) is None


def test_first_asset_key_resolves_to_the_first_key_not_any_other():
    """``_first_asset_key`` is the normalizer behind this branch's own
    documented CRITICAL fix (a band group's ``list`` asset_key used to
    raise ``TypeError: unhashable type: 'list'`` and silently empty the
    record's presets).

    Its "FIRST key" contract was unpinned: returning the group's LAST key
    instead survived the whole suite. Since the band-group gate in
    ``presets_for`` that contract is no longer load-bearing for rung
    selection, but the helper is still the one place a group is narrowed
    to a single validation entry, so its meaning is pinned here directly
    rather than inferred from a caller."""
    assert presets._first_asset_key(["B04", "B03", "B02"]) == "B04"
    assert presets._first_asset_key(("B04", "B03", "B02")) == "B04"
    # A bare string and None pass straight through, unchanged.
    assert presets._first_asset_key("data") == "data"
    assert presets._first_asset_key(None) is None
    # An empty sequence has no first key, and must not raise.
    assert presets._first_asset_key([]) is None
