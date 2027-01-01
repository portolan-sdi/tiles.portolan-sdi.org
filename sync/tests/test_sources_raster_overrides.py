"""Unit tests for per-raster admin overrides (task-4 brief / contracts.md
§18): the ``rasters`` block of ``sources/overrides.yaml``, validated
against the closed ``schema/sources-overrides.schema.json`` and loaded by
``sources.load_overrides_file``.

Offline only (global-constraints.md): no network access, no real schema
file is needed beyond the one already committed under ``schema/``.
"""

from __future__ import annotations

from pathlib import Path

from portolan_tiles_sync.sources import (
    EMPTY_OVERRIDES,
    RasterOverrideEntry,
    load_overrides_file,
    schema_errors_for,
)


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


# ---------------------------------------------------------------------------
# Schema: schema/sources-overrides.schema.json's new `rasters` block
# ---------------------------------------------------------------------------


def test_overrides_schema_accepts_an_empty_rasters_block():
    errors = schema_errors_for({"rasters": {}}, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_accepts_a_well_formed_raster_override():
    data = {
        "rasters": {
            "cat/col/data": {
                "title": "Nicer Title",
                "attribution": "Nicer Co",
                "presets": {
                    "custom": {
                        "bidx": [1, 2, 3],
                        "rescale": [[0, 255], [0, 255], [0, 255]],
                        "colormap_name": "viridis",
                        "colormap": {"0": [255, 0, 0, 255]},
                        "nodata": [0],
                        "resampling": "bilinear",
                        "sel": {"time": "2024-01-01", "band": "field"},
                    }
                },
            }
        }
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_accepts_a_colour_formula():
    data = {
        "rasters": {
            "cat/col/data": {
                "presets": {"natural": {"rescale": [[0, 2500]], "color_formula": "gamma rgb 0.55"}}
            }
        }
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_rejects_an_empty_colour_formula():
    data = {"rasters": {"cat/col/data": {"presets": {"natural": {"color_formula": ""}}}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_a_non_string_colour_formula():
    data = {"rasters": {"cat/col/data": {"presets": {"natural": {"color_formula": 3}}}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_an_unknown_preset_field():
    data = {
        "rasters": {
            "cat/col/data": {
                "presets": {"custom": {"colormap_name": "viridis", "expression": "b1*2"}}
            }
        }
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_a_preset_id_outside_the_grammar():
    data = {
        "rasters": {
            "cat/col/data": {"presets": {"not a legal segment!": {"colormap_name": "viridis"}}}
        }
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_a_preset_id_with_a_trailing_newline():
    # review round 1, C4: contracts.md §1 is explicit that "a trailing
    # newline never passes" any id-grammar check in this codebase; a bare
    # unanchored-for-\n "$" (jsonschema's patternProperties uses
    # re.search, same Python semantics as .match()) would let it through.
    data = {
        "rasters": {"cat/col/data": {"presets": {"classes\n": {"colormap_name": "viridis"}}}}
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_an_unknown_raster_override_field():
    data = {"rasters": {"cat/col/data": {"read_url": "https://example.com/x.tif"}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_an_empty_raster_override_entry():
    data = {"rasters": {"cat/col/data": {}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_accepts_a_mosaic_flag():
    # task-17 brief: ``rasters.{id}.mosaic``.
    data = {"rasters": {"copernicus-dem/glo-30-2024-1/dem": {"mosaic": True}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_rejects_a_non_boolean_mosaic_flag():
    data = {"rasters": {"copernicus-dem/glo-30-2024-1/dem": {"mosaic": "yes"}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_accepts_an_ordered_assets_list():
    # task-1 brief: an ordered band group -- first entry is band 1 (red).
    data = {"rasters": {"c/coll/mosaic/B04-B03-B02": {"assets": ["B04", "B03", "B02"]}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_rejects_an_empty_assets_list():
    data = {"rasters": {"c/coll/mosaic/x": {"assets": []}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_rejects_an_assets_entry_that_is_not_a_segment():
    data = {"rasters": {"c/coll/mosaic/x": {"assets": ["B04/B03"]}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_accepts_a_quadkey_zoom_in_range():
    # task-1 brief (controller ruling): per-record mosaic floor, 8-14.
    data = {"rasters": {"c/coll/mosaic/x": {"quadkey_zoom": 10}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_rejects_a_quadkey_zoom_outside_the_range():
    data = {"rasters": {"c/coll/mosaic/x": {"quadkey_zoom": 20}}}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_overrides_schema_accepts_mosaic_hosts():
    # #36's "Host safety" / #39: the operator's own additions to the
    # registry-derived mosaic item-href allowlist, in deny.yaml's own
    # ``{host, reason}`` entry shape.
    data = {
        "mosaic_hosts": [
            {"host": "naipeuwest.blob.core.windows.net", "reason": "NAIP's own COGs"}
        ]
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


def test_overrides_schema_rejects_a_mosaic_host_without_a_reason():
    data = {"mosaic_hosts": [{"host": "example.com"}]}
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors != []


def test_load_overrides_file_parses_mosaic_hosts_lowercased(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        mosaic_hosts:
          - host: NAIPeuwest.Blob.Core.Windows.NET
            reason: NAIP's own COGs live here
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.overrides.mosaic_hosts == {
        "naipeuwest.blob.core.windows.net": "NAIP's own COGs live here"
    }


def test_load_overrides_file_rejects_case_insensitive_duplicate_mosaic_hosts(tmp_path: Path):
    # Review of #39, finding 4: hostnames are matched case-insensitively,
    # so these two entries are one host with two reasons -- last-wins
    # would hide whichever reason an operator reads the file for. An ID
    # error, the same way every other admin file treats a duplicate, so
    # validate-sources catches it before merge.
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        mosaic_hosts:
          - host: imagery.example.com
            reason: first reason
          - host: Imagery.Example.COM
            reason: second reason
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.overrides is None
    # The whole message, compared exactly: a `"<host>" in <error text>`
    # assertion reads to CodeQL as URL substring sanitization, and this
    # says more anyway -- which host, and why it is one host.
    assert result.id_errors == (
        "overrides.yaml: mosaic_hosts lists host 'imagery.example.com' more than once "
        "(hostnames are matched case-insensitively)",
    )


def test_load_overrides_file_leaves_mosaic_hosts_empty_when_absent(tmp_path: Path):
    path = _write(tmp_path, "overrides.yaml", "rasters:\n  cat/col/data:\n    title: X\n")
    result = load_overrides_file(path)
    assert result.overrides.mosaic_hosts == {}


def test_overrides_schema_still_accepts_tilesets_beside_rasters():
    data = {
        "tilesets": {"some-catalog/some/tileset": {"title": "Nicer"}},
        "rasters": {"cat/col/data": {"title": "Nicer Raster"}},
    }
    errors = schema_errors_for(data, "sources-overrides.schema.json", filename="x")
    assert errors == []


# ---------------------------------------------------------------------------
# load_overrides_file: parsing rasters.<raster ID>
# ---------------------------------------------------------------------------


def test_empty_overrides_has_no_rasters():
    assert EMPTY_OVERRIDES.rasters == {}


def test_load_overrides_file_accepts_an_empty_mapping_with_no_rasters(tmp_path: Path):
    path = _write(tmp_path, "overrides.yaml", "{}\n")
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert result.overrides.rasters == {}


def test_load_overrides_file_parses_raster_presets(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          cat/col/data:
            title: Nicer Raster Title
            attribution: Nicer Co
            presets:
              custom:
                colormap_name: viridis
                bidx: [1]
              field-forecast:
                colormap_name: magma
                sel:
                  time: "2024-01-01"
                  band: field
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    entry = result.overrides.rasters["cat/col/data"]
    assert isinstance(entry, RasterOverrideEntry)
    assert entry.title == "Nicer Raster Title"
    assert entry.attribution == "Nicer Co"
    assert entry.presets["custom"] == {"colormap_name": "viridis", "bidx": [1]}
    assert entry.presets["field-forecast"]["sel"] == {"time": "2024-01-01", "band": "field"}


def test_load_overrides_file_parses_a_colour_formula(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          cat/col/data:
            presets:
              natural:
                rescale: [[0, 2500]]
                color_formula: "gamma rgb 0.55"
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    entry = result.overrides.rasters["cat/col/data"]
    assert entry.presets["natural"]["color_formula"] == "gamma rgb 0.55"


def test_load_overrides_file_parses_the_mosaic_flag(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          copernicus-dem/glo-30-2024-1/dem:
            mosaic: true
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    entry = result.overrides.rasters["copernicus-dem/glo-30-2024-1/dem"]
    assert entry.mosaic is True


def test_load_overrides_file_leaves_an_absent_mosaic_flag_unset(tmp_path: Path):
    # #39 (#36 G2a): ``mosaic`` is three-state now that candidates are
    # auto-detected -- an entry with no ``mosaic:`` key at all says
    # NOTHING about mosaicing (the collection's own metadata decides),
    # which is a different answer from an explicit ``mosaic: false``.
    path = _write(tmp_path, "overrides.yaml", "rasters:\n  cat/col/data:\n    title: X\n")
    result = load_overrides_file(path)
    assert result.overrides.rasters["cat/col/data"].mosaic is None


def test_load_overrides_file_parses_an_explicit_mosaic_false(tmp_path: Path):
    # #39: the suppressor -- ``manifest._mosaic_targets`` drops exactly
    # this id even when auto-detection proposed it.
    path = _write(
        tmp_path, "overrides.yaml", "rasters:\n  cat/col/mosaic/data:\n    mosaic: false\n"
    )
    result = load_overrides_file(path)
    assert result.overrides.rasters["cat/col/mosaic/data"].mosaic is False


def test_load_overrides_file_parses_an_ordered_assets_list(tmp_path: Path):
    # The order IS the band order: first key -> band 1 -> red.
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          c/coll/mosaic/B04-B03-B02:
            mosaic: true
            assets: [B04, B03, B02]
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    entry = result.overrides.rasters["c/coll/mosaic/B04-B03-B02"]
    assert entry.assets == ("B04", "B03", "B02")


def test_load_overrides_file_leaves_an_absent_assets_list_as_none(tmp_path: Path):
    # Never an empty tuple -- "absent" and "an empty group" are different.
    path = _write(
        tmp_path, "overrides.yaml", "rasters:\n  c/coll/mosaic/B04:\n    mosaic: true\n"
    )
    result = load_overrides_file(path)
    assert result.overrides.rasters["c/coll/mosaic/B04"].assets is None


def test_load_overrides_file_parses_a_quadkey_zoom(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          c/coll/mosaic/data:
            mosaic: true
            quadkey_zoom: 10
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    entry = result.overrides.rasters["c/coll/mosaic/data"]
    assert entry.quadkey_zoom == 10


def test_load_overrides_file_leaves_an_absent_quadkey_zoom_as_none(tmp_path: Path):
    path = _write(tmp_path, "overrides.yaml", "rasters:\n  c/coll/mosaic/data:\n    mosaic: true\n")
    result = load_overrides_file(path)
    assert result.overrides.rasters["c/coll/mosaic/data"].quadkey_zoom is None


def test_load_overrides_file_parses_tilesets_and_rasters_together(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        tilesets:
          some-catalog/some/tileset:
            title: Nicer Title
        rasters:
          cat/col/data:
            title: Nicer Raster Title
        """,
    )
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.overrides.tilesets["some-catalog/some/tileset"].title == "Nicer Title"
    assert result.overrides.rasters["cat/col/data"].title == "Nicer Raster Title"


def test_load_overrides_file_rejects_a_malformed_raster_preset(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          cat/col/data:
            presets:
              custom:
                expression: "b1*2"
        """,
    )
    result = load_overrides_file(path)
    assert result.overrides is None
    assert result.schema_errors != ()


def test_load_overrides_file_rejects_an_empty_raster_override_entry(tmp_path: Path):
    path = _write(
        tmp_path,
        "overrides.yaml",
        """
        rasters:
          cat/col/data: {}
        """,
    )
    result = load_overrides_file(path)
    assert result.overrides is None
    assert result.schema_errors != ()


def test_the_real_overrides_yaml_still_loads():
    """sources/overrides.yaml itself must stay well-formed against the
    schema this task changed. ``tilesets`` stays empty, but ``rasters``
    now carries task-17's own opt-in mosaic entries (contracts.md §18) --
    this asserts the real file loads AND that each named raster ID is
    still recognized as a mosaic opt-in, not that the file is empty."""
    path = Path(__file__).parent.parent.parent / "sources" / "overrides.yaml"
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    assert result.id_errors == ()
    assert result.overrides.tilesets == {}
    mosaic_ids = {
        raster_id
        for raster_id, entry in result.overrides.rasters.items()
        if entry.mosaic
    }
    assert mosaic_ids == {
        "copernicus-dem/glo-30-2024-1/mosaic/dem",
        "copernicus-dem/glo-30-2024-1/mosaic/hem",
        "copernicus-dem/glo-30-2024-1/mosaic/edm",
        "copernicus-dem/glo-30-2024-1/mosaic/flm",
        "copernicus-dem/glo-30-2024-1/mosaic/wbm",
        "glc-fcs30d/glc_fcs30d/mosaic/data",
        "gwl-fcs30d/gwl-fcs30d/mosaic/data",
        "sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02",
    }


def test_the_real_overrides_yaml_carries_the_two_ftw_zarr_overrides():
    """The two FTW (Fields of The World) Zarr stores live under the
    ``global-data`` catalog -- this admin override is the only path to a
    preset for either store (contracts.md §18's ladder has no automatic
    rung for a multi-dimensional Zarr variable, or for a store with no
    STAC ``cube:variables`` at all). Both raster IDs must carry a
    well-formed entry.

    Each store once had a second, identical entry under a separate
    registry id, ``ftw-global-data-2e``; see
    ``test_no_override_names_the_retired_ftw_catalog_id`` for why there is
    exactly one entry per store now."""
    path = Path(__file__).parent.parent.parent / "sources" / "overrides.yaml"
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    rasters = result.overrides.rasters

    predictions = rasters["global-data/predictions-zarr"]
    assert set(predictions.presets) == {"fields", "boundaries"}
    assert predictions.presets["fields"]["sel"] == {"time": "2025-01-01", "band": "field"}
    assert predictions.presets["boundaries"]["sel"] == {
        "time": "2025-01-01",
        "band": "field_boundaries",
    }

    features = rasters["global-data/s2-planting-harvest-composites-zarr"]
    assert set(features.presets) == {"planting-nir"}
    assert features.presets["planting-nir"]["sel"] == {
        "time": "2025-01-01",
        "band": "s2med_planting:B08",
    }


def test_the_real_overrides_yaml_keys_the_ftw_year_mosaics_to_global_data():
    """FTW's nine ``ftw-raster-YYYY`` collections each need an override to
    earn a preset at all (two uint8 bands match no automatic rung), and the
    override's catalog segment must be the registry id their collections
    actually carry: ``global-data``.

    They were first written against ``ftw-global-data-2e``, a registry
    entry that has since been folded into ``global-data`` -- the 2e tree is
    now a child of ``ftw/global-data/catalog.json`` and its collections are
    indexed with ``portolan_registry:id = global-data``. For four months
    every one of these keys therefore matched nothing and the nine mosaics
    served no tiles, which a non-matching key only warns about."""
    path = Path(__file__).parent.parent.parent / "sources" / "overrides.yaml"
    result = load_overrides_file(path)
    assert result.schema_errors == ()
    rasters = result.overrides.rasters

    for year in range(2017, 2026):
        entry = rasters[f"global-data/ftw-raster-{year}/mosaic/data"]
        assert set(entry.presets) == {"fields", "outlines"}
        assert entry.presets["fields"]["bidx"] == [1]
        assert entry.presets["outlines"]["bidx"] == [2]


def test_no_override_names_the_retired_ftw_catalog_id():
    """``ftw-global-data-2e`` is no longer a registry catalog id, so no
    override key may name it. A key that matches no record is a warning and
    never an error -- the only thing standing between a silently dead
    override and a noisy one is this test."""
    path = Path(__file__).parent.parent.parent / "sources" / "overrides.yaml"
    result = load_overrides_file(path)
    assert result.schema_errors == ()

    retired = "ftw-global-data-2e"
    dead = [key for key in result.overrides.rasters if key.split("/")[0] == retired]
    assert dead == [], f"override keys name the retired catalog id {retired!r}: {dead}"
    dead_tilesets = [key for key in result.overrides.tilesets if key.split("/")[0] == retired]
    assert dead_tilesets == []
