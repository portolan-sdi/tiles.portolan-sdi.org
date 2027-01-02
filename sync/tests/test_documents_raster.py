"""Task-15: wiring raster discovery (Task 3) and the preset ladder (Task 4)
into the real sync build -- ``manifest/raster.json``, per-preset
TileJSONs, and the catalog index's ``rasters``/``rasters_unrenderable``
arrays (contracts.md §8, §18).

Every fixture here builds a ``full["rasters"]`` section directly, in the
pre-compaction shape contracts.md §6 documents (a record's own ``presets``
dict keyed by preset id, each value carrying the full field names) --
exactly what a (separate, not-yet-wired) raster-discovery step is meant to
hand ``documents.py``. ``_manifest_fixtures.build_full_and_gateway()``
supplies the rest of a valid ``full``/``gateway`` pair.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import jsonschema
import pytest
from _manifest_fixtures import NOW_ISO, PUBLIC_BASE, build_full_and_gateway

from portolan_tiles_sync import documents, presets, publish

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "manifest-raster.schema.json"


def _raster_record(
    *,
    catalog: str = "unosat",
    collection_id: str = "fwi-rp10",
    kind: str = "cog",
    asset_key: str | list[str] | None = "fwi",
    variable: str | None = None,
    crs: str | None = "EPSG:3857",
    bounds: list[float] | None = (-180.0, -85.0, 180.0, 85.0),
    minzoom: int = 0,
    maxzoom: int = 10,
    levels: list[dict] | None = None,
    presets: dict | None = None,
    title: str | None = "FWI Return Period 10",
    attribution: str | None = "Some Publisher",
    href: str = "https://publisher.example.com/fwi-rp10.tif",
    status: str = "ok",
    warnings: list[str] | None = None,
) -> dict:
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://registry.example.com/collection.json",
        "title": title,
        "description": "A raster description.",
        "kind": kind,
        "asset_key": asset_key,
        "variable": variable,
        "href": href,
        "read_url": href,
        "size": 123,
        "etag": '"e"',
        "last_modified": None,
        "crs": crs,
        "bounds": list(bounds) if bounds else None,
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "band_count": 3,
        "dtype": "uint8",
        "nodata": None,
        "overview_count": 5,
        "levels": levels,
        "presets": presets if presets is not None else {},
        "attribution": attribution,
        "license": "CC-BY-4.0",
        "status": status,
        "first_seen": "2026-01-01T00:00:00Z",
        "last_ok": NOW_ISO,
        "last_probed": NOW_ISO,
        "fail_count": 0,
        "fail_reason": None,
        "warnings": warnings or [],
    }


def _full_with_rasters(rasters: dict) -> tuple[dict, dict]:
    full, gateway = build_full_and_gateway()
    full["rasters"] = rasters
    return full, gateway


# ---------------------------------------------------------------------------
# compact_preset / _compact_raster_record
# ---------------------------------------------------------------------------


def test_compact_preset_maps_every_field_to_its_short_key():
    preset = {
        "title": "ignored",
        "source": "ignored",
        "bidx": [1, 2, 3],
        "rescale": [[0, 255]],
        "colormap": {"1": [255, 0, 0, 255]},
        "colormap_name": "viridis",
        "nodata": 0,
        "resampling": "nearest",
        "sel": {"time": "2024-01-01"},
    }
    assert documents.compact_preset(preset) == {
        "i": [1, 2, 3],
        "r": [[0, 255]],
        "m": {"1": [255, 0, 0, 255]},
        "n": "viridis",
        "d": 0,
        "s": "nearest",
        "e": {"time": "2024-01-01"},
    }


def test_compact_preset_omits_empty_or_null_fields_never_writes_null():
    preset = {
        "bidx": None,
        "rescale": None,
        "colormap": {},
        "colormap_name": None,
        "nodata": None,
        "resampling": "",
        "sel": None,
    }
    compact = documents.compact_preset(preset)
    assert compact == {}
    assert "null" not in json.dumps(compact)


def test_compact_preset_keeps_a_real_nodata_of_zero():
    # a falsy-but-real value must never be mistaken for "unset" (only
    # emptiness -- None / len() == 0 -- is omitted, never Python
    # truthiness: nodata=0 is a legitimate, different value from "no
    # nodata set at all").
    assert documents.compact_preset({"nodata": 0}) == {"d": 0}


def test_a_colour_formula_survives_into_the_compact_preset():
    # task-10 brief, step 1's own test: the exponent a stretch needs has
    # nowhere else to live in the compact preset shape. ``compact_preset``
    # takes a ``Mapping`` (every real call site hands it
    # ``dataclasses.asdict(preset)``, never the ``Preset`` object itself --
    # manifest.py:3562/3647), so the ``Preset`` the brief builds is passed
    # through ``dataclasses.asdict`` here rather than directly, matching
    # that contract; the field name, compact letter and value are exactly
    # the brief's own.
    compact = documents.compact_preset(
        dataclasses.asdict(presets.Preset(rescale=[[0, 2500]], color_formula="gamma rgb 0.55"))
    )
    assert compact["f"] == "gamma rgb 0.55"


def test_an_absent_colour_formula_is_omitted_from_the_compact_preset():
    compact = documents.compact_preset(dataclasses.asdict(presets.Preset(rescale=[[0, 2500]])))
    assert "f" not in compact


def test_an_all_empty_compact_preset_is_a_valid_renderable_dict_not_falsy():
    # CARRY-FORWARD TRAP (Task 4's review): a compact preset may be {} --
    # the all-defaults natural render, Italy's only Zarr preset (no bidx
    # per the C2 ruling, no rescale/colormap/sel at all). The compaction
    # step must never truthy-check this.
    compact = documents.compact_preset({})
    assert compact == {}
    assert not compact  # it IS falsy -- the bug is treating that as absence


def test_a_stepped_mosaic_compacts_its_steps_without_a_url_map():
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 22, "bounds": [0.0, 0.0, 1.0, 1.0]},
        steps=["2025.Q3", "2025.Q4"],
        default_step="2025.Q4",
    )
    compact = documents._compact_raster_record(record)
    assert compact["t"] == {"s": ["2025.Q3", "2025.Q4"], "d": "2025.Q4"}
    assert "m" not in compact["t"]


def test_a_series_compacts_its_per_step_hrefs():
    record = _series_record(
        steps=["2000-01"],
        default_step="2000-01",
        step_urls={"2000-01": "https://example.com/jan.tif"},
    )
    assert documents._compact_raster_record(record)["t"] == {
        "s": ["2000-01"],
        "d": "2000-01",
        "m": {"2000-01": "https://example.com/jan.tif"},
    }


def _long_href_series(count: int) -> tuple[list[str], dict]:
    """A SERIES whose ``step_urls`` alone blows the per-record cap: real
    publisher COG hrefs run to a couple of hundred characters, so a few
    hundred steps of them is past 64 KiB on the url map alone."""
    labels = [f"{2000 + index // 12}-{index % 12 + 1:02d}" for index in range(count)]
    padding = "deeply/nested/publisher/prefix" * 7
    step_urls = {label: f"https://publisher.example.com/{padding}/{label}.tif" for label in labels}
    return labels, step_urls


def test_a_long_href_series_over_the_cap_is_trimmed_from_the_oldest_end():
    """Ruling R14: a record whose compact form exceeds
    ``MAX_RASTER_RECORD_BYTES`` loses its OLDEST steps until it fits,
    rather than being skipped from manifest/raster.json while TileJSON,
    WMTS and OGC go on advertising it (advertise-then-404)."""
    labels, step_urls = _long_href_series(400)
    record = _series_record(steps=labels, default_step=labels[-1], step_urls=step_urls)
    # The premise: untrimmed, this record really is over the cap.
    before = len(json.dumps(documents._compact_raster_record(record)).encode("utf-8"))
    assert before > documents.MAX_RASTER_RECORD_BYTES

    warnings: list[str] = []
    documents.trim_raster_time_axes({"synthcat/lst/mosaic/lst": record}, warnings=warnings)

    compact = documents._compact_raster_record(record)
    assert len(json.dumps(compact).encode("utf-8")) <= documents.MAX_RASTER_RECORD_BYTES
    kept = record["steps"]
    assert 1 < len(kept) < len(labels)
    # The NEWEST end survives, and with it ``default_step`` and the
    # ``read_url`` that names it -- neither moves.
    assert kept == labels[-len(kept) :]
    assert record["default_step"] == labels[-1]
    assert record["read_url"] == step_urls[labels[-1]]
    # Lockstep: everything advertised is still servable, and nothing
    # servable is left unadvertised.
    assert list(record["step_urls"]) == kept
    assert compact["t"]["s"] == kept
    assert list(compact["t"]["m"]) == kept
    assert compact["t"]["d"] == labels[-1]
    assert len(warnings) == 1, warnings
    assert f"the {len(labels) - len(kept)} oldest step(s)" in warnings[0]
    assert "synthcat/lst/mosaic/lst" in warnings[0]


def test_per_step_overviews_are_trimmed_in_lockstep_with_the_axis():
    """Review of PR #117. ``o.s`` is the one per-step map whose entries
    are pure compact-record WEIGHT, so leaving it out of R14's lockstep
    trim is not untidiness -- it is the loop shedding the labels it can
    see while keeping the ~200-byte urls it cannot. A 400-step mosaic of
    long per-step overview hrefs would then be ground down step by step,
    still not fit, and be REMOVED from ``full["rasters"]`` outright:
    every reader loses a record that trimming could have saved, for
    bytes no reader could ever have requested."""
    labels, step_urls = _long_href_series(400)
    record = _series_record(steps=labels, default_step=labels[-1], step_urls=step_urls)
    # A mosaic's overview fallback, plus one long per-step overview href
    # per step -- the shape the live sentinel-2 record has at 36 steps.
    record["kind"] = "cog-mosaic"
    record["overview_href"] = _OVERVIEW_URL
    record["mosaic_minzoom"] = 10
    padding = "deeply/nested/publisher/prefix" * 7
    record["step_overview_hrefs"] = {
        label: f"https://publisher.example.com/{padding}/{label}/overview.tif"
        for label in labels[:-1]
    }

    rasters = {"synthcat/lst/mosaic/lst": record}
    warnings: list[str] = []
    documents.trim_raster_time_axes(rasters, warnings=warnings)

    # The record SURVIVES: trimming converged rather than grinding the
    # axis away and removing it.
    assert "synthcat/lst/mosaic/lst" in rasters, warnings
    compact = documents._compact_raster_record(record)
    assert len(json.dumps(compact).encode("utf-8")) <= documents.MAX_RASTER_RECORD_BYTES
    kept = record["steps"]
    assert len(kept) > 1
    # Lockstep, the assertion this test exists for: no ``o.s`` entry
    # names a step the axis no longer advertises.
    assert set(record["step_overview_hrefs"]) <= set(kept)
    assert set(compact.get("o", {}).get("s", {})) <= set(compact["t"]["s"])


def test_a_trimmed_series_is_then_written_to_the_manifest_not_skipped():
    """The point of trimming rather than skipping: the record survives
    into manifest/raster.json, so the engine can serve every step the
    other documents advertise."""
    labels, step_urls = _long_href_series(400)
    record = _series_record(steps=labels, default_step=labels[-1], step_urls=step_urls)
    full, _gateway = _full_with_rasters({"synthcat/lst/mosaic/lst": record})
    warnings: list[str] = []
    documents.trim_raster_time_axes(full["rasters"], warnings=warnings)

    manifest = documents.build_raster_manifest(full, NOW_ISO, warnings=warnings)

    assert "synthcat/lst/mosaic/lst" in manifest["rasters"]
    assert not any("per-record cap" in w and "skipped" in w for w in warnings), warnings


def test_a_record_within_the_cap_is_left_alone_with_no_warning():
    labels, step_urls = _long_href_series(3)
    record = _series_record(steps=labels, default_step=labels[-1], step_urls=step_urls)
    warnings: list[str] = []
    documents.trim_raster_time_axes({"r": record}, warnings=warnings)

    assert record["steps"] == labels
    assert list(record["step_urls"]) == labels
    assert warnings == []


def _bloated_presets() -> dict:
    """The documented real cause of an over-cap record that no amount of
    step-trimming can fix: an oversized classification colormap."""
    return {
        "classes": {
            "title": "Classes",
            "source": "renders",
            "colormap": {str(value): [value % 256, 0, 0, 255] for value in range(3000)},
        }
    }


def test_a_presets_bloated_single_step_record_is_removed_not_mutilated():
    """Finding 2: an over-cap record whose size is NOT step-driven is
    removed from ``full["rasters"]`` in the trim pass -- so full.json,
    TileJSON, WMTS, OGC and manifest/raster.json stop advertising it
    together. Its single-step axis cannot be trimmed at all (the record's
    own ``read_url`` names that step), so it comes out untouched, and the
    record's one warning is the removal."""
    record = _series_record(
        steps=["2000-01"],
        default_step="2000-01",
        step_urls={"2000-01": "https://publisher.example.com/jan.tif"},
        presets=_bloated_presets(),
    )
    rasters = {"synthcat/lst/mosaic/lst": record}
    warnings: list[str] = []
    documents.trim_raster_time_axes(rasters, warnings=warnings)

    assert rasters == {}
    # The axis is untouched -- there was nothing to shorten.
    assert record["steps"] == ["2000-01"]
    assert list(record["step_urls"]) == ["2000-01"]
    assert len(warnings) == 1, warnings
    assert "synthcat/lst/mosaic/lst" in warnings[0]
    assert "removed" in warnings[0]
    assert "0 oldest step(s) dropped" in warnings[0]
    # Never the kept-record warning: nothing advertises this record now,
    # so "every step still advertised is still servable" would be false.
    assert "still servable" not in warnings[0]


def test_a_trimmed_preset_less_record_still_reports_the_steps_it_lost():
    """An over-cap record with NO preset is kept (nothing advertises it,
    and the catalog index's ``rasters_unrenderable`` array still has to
    name it) -- but the steps it lost on the way must still be reported,
    or the axis shrinks in full.json with no record of it anywhere."""
    labels, step_urls = _long_href_series(400)
    record = _series_record(
        steps=labels, default_step=labels[-1], step_urls=step_urls, presets={}
    )
    # Over the cap for a reason trimming cannot fix, so the record never
    # reaches the under-cap branch: the trim grinds its axis to one step
    # and it is kept anyway, having no preset to advertise.
    record["levels"] = [{"zoom": index, "href": "x" * 200} for index in range(400)]
    rasters = {"synthcat/lst/mosaic/lst": record}
    warnings: list[str] = []
    documents.trim_raster_time_axes(rasters, warnings=warnings)

    assert set(rasters) == {"synthcat/lst/mosaic/lst"}
    assert (
        len(json.dumps(documents._compact_raster_record(record)).encode("utf-8"))
        > documents.MAX_RASTER_RECORD_BYTES
    )
    kept = record["steps"]
    assert len(kept) < len(labels)
    assert list(record["step_urls"]) == kept
    assert len(warnings) == 1, warnings
    assert "synthcat/lst/mosaic/lst" in warnings[0]
    assert f"the {len(labels) - len(kept)} oldest step(s)" in warnings[0]


def test_an_over_cap_record_is_advertised_by_nothing_at_all(tmp_path):
    """The advertise/serve agreement end to end: after the trim pass, an
    irreducibly over-cap record has no TileJSON, no manifest record and no
    catalog-index entry -- the four writers cannot disagree."""
    over_cap = _series_record(
        steps=["2000-01"],
        default_step="2000-01",
        step_urls={"2000-01": "https://publisher.example.com/jan.tif"},
        presets=_bloated_presets(),
    )
    fine = _raster_record(presets={"fwi": {"title": "FWI", "source": "renders"}})
    full, gateway = _full_with_rasters(
        {"unosat/series-collection/lst": over_cap, "unosat/fwi-rp10": fine}
    )
    warnings: list[str] = []
    documents.trim_raster_time_axes(full["rasters"], warnings=warnings)
    result = documents.write_documents(tmp_path, full, gateway)

    assert "unosat/series-collection/lst" not in full["rasters"]
    assert documents.renderable_rasters(full).keys() == {"unosat/fwi-rp10"}
    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    assert manifest["rasters"].keys() == {"unosat/fwi-rp10"}
    assert not (tmp_path / "raster" / "unosat" / "series-collection").exists()
    assert not any("series-collection" in key for key in result.keys)
    index = json.loads((tmp_path / "catalogs" / "unosat" / "index.json").read_text())
    assert [entry["id"] for entry in index["rasters"]] == ["unosat/fwi-rp10"]
    # ``build_raster_manifest``'s own cap check is a pure assertion now --
    # it never sees an over-cap record, so it never warns.
    assert not any("per-record cap" in w and "skipped" in w for w in result.warnings)


def _long_label_steps(count: int) -> list[str]:
    """Step labels long enough that the label list ALONE blows the cap --
    a publisher's own partition values may be up to a full path segment
    long, so a few hundred of them reach 64 KiB."""
    return [f"{index:04d}" + "x" * 180 for index in range(count)]


def test_trimming_a_stepped_mosaic_pops_the_dropped_steps_documents(tmp_path):
    """P3-d: a trimmed step's whole per-step document tree must not be
    built or published -- the engine refuses any step absent from the
    manifest's own axis, so those documents are unreachable dead weight."""
    labels = _long_label_steps(400)
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 12, "bounds": [0.0, 0.0, 1.0, 1.0]},
        steps=labels,
        default_step=labels[-1],
    )
    record["step_mosaics"] = {
        label: {"minzoom": 8, "maxzoom": 12, "bounds": [0.0, 0.0, 1.0, 1.0], "items": []}
        for label in labels
    }
    rasters = {_MOSAIC_RASTER_ID: record}
    warnings: list[str] = []
    documents.trim_raster_time_axes(rasters, warnings=warnings)

    kept = record["steps"]
    assert 1 < len(kept) < len(labels)
    assert list(record["step_mosaics"]) == kept
    assert len(warnings) == 1, warnings
    assert "oldest step(s)" in warnings[0]


def test_a_record_with_no_time_axis_has_no_t_key():
    assert "t" not in documents._compact_raster_record(_raster_record())


def test_the_compact_record_carries_the_band_order_in_a():
    # Task-7 brief: "a" is deliberately reused rather than given its own
    # short key (spec §6), and costs no manifest bytes beyond what the
    # key already held for a single asset.
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None},
        asset_key=["B04", "B03", "B02"],
    )
    assert documents._compact_raster_record(record)["a"] == ["B04", "B03", "B02"]


def test_a_single_asset_records_compact_a_is_still_a_bare_string():
    record = _mosaic_record(mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None})
    assert documents._compact_raster_record(record)["a"] == "data"


def test_a_record_whose_only_preset_compacts_to_empty_dict_still_serializes_with_it(
    tmp_path,
):
    # The exact scenario the ledger's carry-forward note calls out: write
    # the manifest and confirm the "natural": {} preset key survives.
    record = _raster_record(
        kind="zarr",
        collection_id="orthophoto-mosaic",
        asset_key="data",
        presets={"natural": {"title": "Natural colour", "source": "rgb"}},
    )
    full, gateway = _full_with_rasters({"unosat/orthophoto-mosaic": record})
    result = documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    rasters = manifest["rasters"]
    assert "unosat/orthophoto-mosaic" in rasters
    presets = rasters["unosat/orthophoto-mosaic"]["p"]
    assert "natural" in presets
    assert presets["natural"] == {}

    # and it still gets a TileJSON -- the empty compact preset must not be
    # treated as "no preset" anywhere downstream either.
    tilejson_path = (
        tmp_path / "raster" / "unosat" / "orthophoto-mosaic" / "natural" / "tilejson.json"
    )
    assert tilejson_path.is_file()
    assert "raster/unosat/orthophoto-mosaic/natural/tilejson.json" in result.keys


# ---------------------------------------------------------------------------
# write_documents: manifest/raster.json + per-preset TileJSON
# ---------------------------------------------------------------------------


def test_write_documents_writes_manifest_raster_json_and_the_tilejsons(tmp_path):
    record = _raster_record(
        presets={
            "fwi": {
                "title": "FWI",
                "source": "renders",
                "bidx": [1],
                "rescale": [[0, 100]],
                "colormap_name": "viridis",
            }
        }
    )
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    result = documents.write_documents(tmp_path, full, gateway)

    manifest_path = tmp_path / "manifest" / "raster.json"
    assert manifest_path.is_file()
    assert "manifest/raster.json" in result.keys
    manifest = json.loads(manifest_path.read_text())
    assert manifest["schema"] == 1
    assert manifest["generated"] == full["generated"]
    entry = manifest["rasters"]["unosat/fwi-rp10"]
    assert entry["u"] == record["read_url"]
    assert entry["k"] == "cog"
    assert entry["a"] == "fwi"
    assert entry["c"] == "EPSG:3857"
    assert entry["z"] == [0, 10]
    assert entry["p"]["fwi"] == {
        "i": [1],
        "r": [[0, 100]],
        "n": "viridis",
    }

    tilejson_path = tmp_path / "raster" / "unosat" / "fwi-rp10" / "fwi" / "tilejson.json"
    assert tilejson_path.is_file()
    assert "raster/unosat/fwi-rp10/fwi/tilejson.json" in result.keys


def test_manifest_raster_json_validates_against_its_schema(tmp_path):
    record = _raster_record(
        kind="zarr",
        levels=[{"path": "0", "factor": 1, "zoom": 10}],
        presets={"fwi": {"bidx": [1], "sel": {"time": "2024-01-01"}}},
    )
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest" / "raster.json").read_text())
    schema = json.loads(SCHEMA_PATH.read_text())
    jsonschema.validate(manifest, schema)


def test_a_band_group_records_manifest_raster_json_validates_against_its_schema(tmp_path):
    # Task-7 brief: "a" is polymorphic (§18 as amended) -- the schema must
    # accept the ordered list a band group writes, not just a bare string.
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None},
        asset_key=["B04", "B03", "B02"],
    )
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: record})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest" / "raster.json").read_text())
    assert manifest["rasters"][_MOSAIC_RASTER_ID]["a"] == ["B04", "B03", "B02"]
    schema = json.loads(SCHEMA_PATH.read_text())
    jsonschema.validate(manifest, schema)


def test_a_raster_with_no_preset_gets_no_tilejson_and_is_listed_as_unrenderable(tmp_path):
    record = _raster_record(presets={}, warnings=["no rung matched: no 'renders'"])
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    result = documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest" / "raster.json").read_text())
    assert "unosat/fwi-rp10" not in manifest["rasters"]
    assert not (tmp_path / "raster" / "unosat" / "fwi-rp10").exists()

    catalog_doc = json.loads((tmp_path / "catalogs" / "unosat" / "index.json").read_text())
    assert catalog_doc["rasters"] == []
    unrenderable = catalog_doc["rasters_unrenderable"]
    assert len(unrenderable) == 1
    assert unrenderable[0]["id"] == "unosat/fwi-rp10"
    assert "no rung matched" in unrenderable[0]["reason"]
    assert result  # the run completed normally


def test_tilejson_contains_no_lambda_url_hostname(tmp_path):
    record = _raster_record(presets={"fwi": {"bidx": [1]}})
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    documents.write_documents(tmp_path, full, gateway)

    tilejson_path = tmp_path / "raster" / "unosat" / "fwi-rp10" / "fwi" / "tilejson.json"
    body = tilejson_path.read_text()
    assert "lambda-url" not in body
    assert PUBLIC_BASE in body


def test_tilejson_tile_template_matches_contracts_section_2():
    record = _raster_record(presets={"fwi": {"bidx": [1]}})
    doc = documents.build_raster_tilejson("unosat/fwi-rp10", "fwi", record)
    assert doc["tiles"] == [f"{PUBLIC_BASE}/raster/unosat/fwi-rp10/fwi/{{z}}/{{x}}/{{y}}.png"]
    assert doc["scheme"] == "xyz"
    assert doc["tileSize"] == 256


def test_one_bad_raster_record_does_not_stop_the_raster_step(tmp_path):
    bad = _raster_record(
        collection_id="broken", href="https://publisher.example.com/broken.tif"
    )
    del bad["minzoom"]  # malformed: _compact_raster_record/build_raster_tilejson need it
    bad["presets"] = {"default": {"bidx": [1]}}
    good = _raster_record(presets={"fwi": {"bidx": [1]}})
    full, gateway = _full_with_rasters(
        {"unosat/broken": bad, "unosat/fwi-rp10": good}
    )
    result = documents.write_documents(tmp_path, full, gateway)

    # the good record's manifest entry and TileJSON are still written...
    manifest = json.loads((tmp_path / "manifest" / "raster.json").read_text())
    assert "unosat/fwi-rp10" in manifest["rasters"]
    assert (tmp_path / "raster" / "unosat" / "fwi-rp10" / "fwi" / "tilejson.json").is_file()
    # ...and the whole run (index.json, lookup.json) is unaffected.
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "lookup.json").exists()
    assert any("broken" in warning for warning in result.warnings), result.warnings


def test_a_document_over_8mib_is_skipped_with_a_warning_not_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 10)
    record = _raster_record(presets={"fwi": {"bidx": [1], "rescale": [[0, 1000]]}})
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    result = documents.write_documents(tmp_path, full, gateway)

    tilejson_key = "raster/unosat/fwi-rp10/fwi/tilejson.json"
    assert not (tmp_path / tilejson_key).exists()
    assert any(tilejson_key in warning and "10" in warning for warning in result.warnings), (
        result.warnings
    )
    # the run goes on: other documents are still written.
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "lookup.json").exists()


def test_manifest_raster_json_is_critical_and_survives_the_8mib_cap(tmp_path, monkeypatch):
    # 2026-12-30 outage: the manifest crossed MAX_DOCUMENT_BYTES, was
    # skipped with a warning, and publish --delete removed it from the
    # bucket -- the raster Lambda then held /healthz at 503 and every
    # /raster request 502ed. The manifest is critical: written past the
    # per-document cap, hard-failing only at MAX_CRITICAL_DOCUMENT_BYTES.
    monkeypatch.setattr(documents, "MAX_DOCUMENT_BYTES", 10)
    record = _raster_record(presets={"fwi": {"bidx": [1], "rescale": [[0, 1000]]}})
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    result = documents.write_documents(tmp_path, full, gateway)

    assert (tmp_path / "manifest" / "raster.json").is_file()
    assert "manifest/raster.json" in result.keys
    assert not any("manifest/raster.json not written" in w for w in result.warnings), (
        result.warnings
    )


def test_manifest_raster_json_past_the_critical_limit_stops_the_build(tmp_path, monkeypatch):
    # The limit must bite the raster manifest, not lookup.json/index.json,
    # which write_documents pre-measures against the same constant: keep it
    # comfortably above this fixture's lookup/index sizes and pad only the
    # raster manifest past it.
    monkeypatch.setattr(documents, "MAX_CRITICAL_DOCUMENT_BYTES", 200_000)
    real_build = documents.build_raster_manifest

    def padded(full, now_iso, *, warnings):
        doc = real_build(full, now_iso, warnings=warnings)
        return {**doc, "pad": "x" * 300_000}

    monkeypatch.setattr(documents, "build_raster_manifest", padded)
    record = _raster_record(presets={"fwi": {"bidx": [1], "rescale": [[0, 1000]]}})
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    with pytest.raises(documents.DocumentTooLargeError, match="manifest/raster.json"):
        documents.write_documents(tmp_path, full, gateway)


# ---------------------------------------------------------------------------
# catalogs/{catalog}/index.json: rasters / rasters_unrenderable
# ---------------------------------------------------------------------------


def test_catalog_index_carries_rasters_and_rasters_unrenderable():
    renderable = _raster_record(
        collection_id="fwi-rp10", presets={"fwi": {"bidx": [1]}, "overview": {"bidx": [1, 2, 3]}}
    )
    unrenderable = _raster_record(
        collection_id="no-renders",
        href="https://publisher.example.com/no-renders.tif",
        presets={},
        warnings=["no rung matched: no 'renders'; no 'classification:classes'"],
    )
    full, _gateway = _full_with_rasters(
        {"unosat/fwi-rp10": renderable, "unosat/no-renders": unrenderable}
    )
    doc = documents.build_catalog_index("unosat", full)

    rasters = {entry["id"]: entry for entry in doc["rasters"]}
    assert set(rasters) == {"unosat/fwi-rp10"}
    entry = rasters["unosat/fwi-rp10"]
    assert entry["kind"] == "cog"
    assert set(entry["presets"]) == {"fwi", "overview"}
    assert entry["tilejson_url"] == (
        f"{PUBLIC_BASE}/raster/unosat/fwi-rp10/{{preset}}/tilejson.json"
    )
    assert entry["tiles_url"] == (
        f"{PUBLIC_BASE}/raster/unosat/fwi-rp10/{{preset}}/{{z}}/{{x}}/{{y}}.png"
    )

    # raster-preview brief part 2: the entry carries the same bounds that
    # record's own per-preset TileJSON does, so the catalog page's preview
    # map can frame the record from the index document alone.
    assert entry["bounds"] == documents.build_raster_tilejson(
        "unosat/fwi-rp10", "fwi", renderable
    )["bounds"]
    assert entry["bounds"] == [-180.0, -85.0, 180.0, 85.0]

    unrenderable_entries = {entry["id"]: entry for entry in doc["rasters_unrenderable"]}
    assert set(unrenderable_entries) == {"unosat/no-renders"}
    assert "no rung matched" in unrenderable_entries["unosat/no-renders"]["reason"]


def test_catalog_index_marks_a_temporal_raster_and_only_a_temporal_one():
    """P3-k: finding the temporal rasters of a catalog must not mean
    fetching one TileJSON per (record, preset). Present only on an entry
    whose record carries a time axis -- never a ``false`` on every other
    entry."""
    plain = _raster_record(collection_id="fwi-rp10", presets={"fwi": {"bidx": [1]}})
    temporal = _series_record(
        steps=["2000-01", "2000-02"],
        default_step="2000-02",
        step_urls={
            "2000-01": "https://publisher.example.com/jan.tif",
            "2000-02": "https://publisher.example.com/feb.tif",
        },
    )
    full, _gateway = _full_with_rasters(
        {"unosat/fwi-rp10": plain, "unosat/series-collection/lst": temporal}
    )
    doc = documents.build_catalog_index("unosat", full)

    entries = {entry["id"]: entry for entry in doc["rasters"]}
    assert entries["unosat/series-collection/lst"]["temporal"] is True
    assert "temporal" not in entries["unosat/fwi-rp10"]


def test_catalog_index_entry_names_the_assets_the_record_renders():
    """Every raster record of one collection inherits that collection's
    title verbatim (``rasters.candidates``), so a collection published as
    several band records read identically on the catalog page and only the
    preset told them apart. The entry now names the record's own asset
    keys -- the one thing that says WHICH asset of the collection it is --
    always as a list, so a client needs no type check."""
    group = _raster_record(
        collection_id="mosaics",
        kind="cog-mosaic",
        asset_key=["B04", "B03", "B02"],
        presets={"natural": {"bidx": [1, 2, 3]}},
    )
    single = _raster_record(
        collection_id="blue", asset_key="B02", presets={"blue": {"bidx": [1]}}
    )
    full, _gateway = _full_with_rasters(
        {"unosat/mosaics": group, "unosat/blue": single}
    )
    doc = documents.build_catalog_index("unosat", full)

    entries = {entry["id"]: entry for entry in doc["rasters"]}
    assert entries["unosat/mosaics"]["assets"] == ["B04", "B03", "B02"]
    assert entries["unosat/blue"]["assets"] == ["B02"]


def test_catalog_index_entry_names_a_zarr_variable_when_there_is_no_asset_key():
    """A Zarr record addresses a VARIABLE where a COG addresses an asset
    (§18); it is the same "which part of the collection is this" answer, so
    it goes in the same field rather than a second one the page would have
    to know about."""
    record = _raster_record(
        collection_id="store",
        kind="zarr",
        asset_key=None,
        variable="lst",
        presets={"lst": {"bidx": [1]}},
    )
    full, _gateway = _full_with_rasters({"unosat/store/lst": record})
    doc = documents.build_catalog_index("unosat", full)
    entries = {entry["id"]: entry for entry in doc["rasters"]}
    assert entries["unosat/store/lst"]["assets"] == ["lst"]


def test_catalog_index_entry_carries_no_assets_member_when_it_knows_of_none():
    # Absent rather than an empty list, the same way ``temporal`` is absent
    # rather than false: nothing to say, nothing written.
    record = _raster_record(
        collection_id="bare",
        asset_key=None,
        variable=None,
        presets={"d": {"bidx": [1]}},
    )
    full, _gateway = _full_with_rasters({"unosat/bare": record})
    doc = documents.build_catalog_index("unosat", full)
    assert "assets" not in doc["rasters"][0]


def test_catalog_index_rasters_only_lists_this_catalogs_own_records():
    full, _gateway = build_full_and_gateway()
    full["rasters"] = {
        "unosat/a": _raster_record(catalog="unosat", collection_id="a", presets={"d": {}}),
        "trimet/b": _raster_record(catalog="trimet", collection_id="b", presets={"d": {}}),
    }
    doc = documents.build_catalog_index("unosat", full)
    assert [entry["id"] for entry in doc["rasters"]] == ["unosat/a"]


# ---------------------------------------------------------------------------
# index.json endpoints
# ---------------------------------------------------------------------------


def test_index_json_endpoints_name_the_two_new_templates():
    assert documents.ENDPOINTS["raster_tiles"] == (
        f"{PUBLIC_BASE}/raster/{{raster_id}}/{{preset}}/{{z}}/{{x}}/{{y}}.png"
    )
    assert documents.ENDPOINTS["raster_tilejson"] == (
        f"{PUBLIC_BASE}/raster/{{raster_id}}/{{preset}}/tilejson.json"
    )


# ---------------------------------------------------------------------------
# publish.py: headers + invalidation + deletion (task-15 brief)
# ---------------------------------------------------------------------------


def test_headers_for_key_raster_json():
    content_type, cache_control = publish.headers_for_key(
        "raster/unosat/fwi-rp10/fwi/tilejson.json"
    )
    assert content_type == "application/json"
    assert cache_control == publish.JSON_CACHE_CONTROL


def test_headers_for_key_manifest_raster_json_is_no_store():
    content_type, cache_control = publish.headers_for_key("manifest/raster.json")
    assert content_type == "application/json"
    assert cache_control == publish.NO_STORE_CACHE_CONTROL


def test_invalidation_collapses_raster_keys_to_one_path():
    keys = [
        "raster/unosat/fwi-rp10/fwi/tilejson.json",
        "raster/unosat/fwi-rp10/overview/tilejson.json",
    ]
    assert publish.compute_invalidation_paths(keys) == ["/raster/*"]


def test_adding_2000_new_raster_keys_does_not_exceed_max_invalidation_paths():
    keys = [f"raster/unosat/collection-{i}/preset/tilejson.json" for i in range(2000)]
    paths = publish.compute_invalidation_paths(keys)
    assert len(paths) <= publish.MAX_INVALIDATION_PATHS
    assert paths == ["/raster/*"]


def test_raster_keys_are_ordinary_deletion_candidates():
    # never NEVER_DELETE -- a raster key removed from the local tree (a
    # record that stopped matching any preset, or was retired) must be an
    # ordinary deletion candidate like a tileset's own tilejson.json.
    key = "raster/unosat/fwi-rp10/fwi/tilejson.json"
    assert key not in publish.NEVER_DELETE_KEYS
    assert not key.startswith(publish.NEVER_DELETE_PREFIXES)
    deletions = publish.plan_deletions([], [key])
    assert deletions == [key]


# ---------------------------------------------------------------------------
# raster/{raster ID}/mosaic.json (task-17 brief, contracts.md §8/§18)
# ---------------------------------------------------------------------------


_ITEMS_URL = "https://publisher.example.com/glo-30-2024-1/items.parquet"


def _mosaic_record(
    *,
    mosaic: dict,
    asset_key: str | list[str] = "data",
    items_url: str | None = _ITEMS_URL,
    presets: dict | None = None,
    raster_id: str | None = None,
    steps: list[str] | None = None,
    default_step: str | None = None,
) -> dict:
    record = _raster_record(
        kind="cog-mosaic",
        collection_id="glo-30-2024-1",
        asset_key=asset_key,
        crs=None,
        bounds=mosaic.get("bounds"),
        minzoom=mosaic["minzoom"],
        maxzoom=mosaic["maxzoom"],
        href=None,
        presets={"default": {}} if presets is None else presets,
    )
    # contracts.md §6/§8: a mosaic's read_url is the private site-bucket
    # key, never a public URL -- so it is never a lookup key either.
    record["read_url"] = documents.raster_mosaic_url(
        _MOSAIC_RASTER_ID if raster_id is None else raster_id
    )
    record["items_url"] = items_url
    record["mosaic"] = mosaic
    record["steps"] = steps
    record["default_step"] = default_step
    # contracts.md §6: a stepped mosaic's per-step URL is derived from its
    # own read_url -- never a url map.
    record["step_urls"] = None
    return record


def _series_record(
    *,
    steps: list[str],
    default_step: str,
    step_urls: dict[str, str],
    asset_key: str = "data",
    items_url: str | None = _ITEMS_URL,
    presets: dict | None = None,
) -> dict:
    # contracts.md §6's one exception: a time series is a ``kind: "cog"``
    # record (its default step's own COG), discovered through a
    # collection's item mirror, so it keeps that mirror in ``items_url``
    # exactly like a mosaic.
    record = _raster_record(
        kind="cog",
        collection_id="series-collection",
        asset_key=asset_key,
        href=step_urls[default_step],
        presets={"default": {}} if presets is None else presets,
    )
    record["items_url"] = items_url
    record["steps"] = steps
    record["default_step"] = default_step
    record["step_urls"] = step_urls
    return record


_MOSAIC_RASTER_ID = "copernicus-dem/glo-30-2024-1/mosaic/dem"
_MOSAIC_KEY = f"raster/{_MOSAIC_RASTER_ID}/mosaic.json"
#: #42: the one shard a single-quadkey fixture produces -- quadkey
#: "03032000" at prefix_len 1.
_MOSAIC_SHARD_KEY = f"raster/{_MOSAIC_RASTER_ID}/mosaic/0.json"


def test_mosaic_documents_are_written_compact_not_pretty_printed(tmp_path):
    # task-17 brief, live-verification finding: a mosaic document's size
    # is dominated by a large array of small integers -- the usual
    # 2-space indent every other generated document gets would itself
    # push every one of this phase's three real target collections over
    # MAX_DOCUMENT_BYTES (measured up to ~1.7x over, pretty-printed).
    # #42: the root and every shard alike go through that same encoder.
    mosaic = {
        "quadkey_zoom": 8,
        "minzoom": 8,
        "maxzoom": 22,
        "bounds": [-180.0, -85.0, 180.0, 85.0],
        "items": ["https://example.com/a.tif", "https://example.com/b.tif"],
        "tiles": {"03032000": [0, 1]},
        "item_count": 2,
    }
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _mosaic_record(mosaic=mosaic)})
    documents.write_documents(tmp_path, full, gateway)

    root_path = tmp_path / _MOSAIC_KEY
    shard_path = tmp_path / _MOSAIC_SHARD_KEY
    assert root_path.is_file() and shard_path.is_file()
    for path in (root_path, shard_path):
        assert "\n" not in path.read_text(), "a compact mosaic document must be one line"

    root = json.loads(root_path.read_text())
    assert root["prefix_len"] == 1
    assert root["shards"] == ["0"]
    assert root["item_count"] == 2
    assert "items" not in root and "tiles" not in root

    shard = json.loads(shard_path.read_text())
    assert shard["tiles"] == {"03032000": [0, 1]}
    assert shard["items"] == mosaic["items"]


def test_an_oversized_mosaic_shard_is_skipped_with_a_warning_naming_its_compact_size(tmp_path):
    # A document this large under json_body's pretty-printing would be
    # even bigger -- the warning's own byte count must be the COMPACT
    # size actually checked against the cap, not json_body's.
    #
    # #42: sharding is what normally keeps a mosaic under the cap, so the
    # payload here is one the SPLIT cannot help: 200,000 distinct item
    # hrefs all indexed under a SINGLE quadkey, which every prefix length
    # down to the quadkey zoom leaves in one shard. The root document
    # (small, and the one the engine fetches first) is still written --
    # §8's "one item costs only itself", now per shard.
    items = [f"https://example.com/{i:06d}-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tif"
             for i in range(200_000)]
    mosaic = {
        "quadkey_zoom": 8,
        "minzoom": 8,
        "maxzoom": 22,
        "bounds": [-180.0, -85.0, 180.0, 85.0],
        "items": items,
        "tiles": {"03032000": list(range(len(items)))},
        "item_count": len(items),
    }
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _mosaic_record(mosaic=mosaic)})
    result = documents.write_documents(tmp_path, full, gateway)

    # prefix_len 8 (one shard per indexed quadkey) is where the search
    # gives up here, so the one shard is keyed by the whole quadkey.
    oversized_key = f"raster/{_MOSAIC_RASTER_ID}/mosaic/03032000.json"
    assert not (tmp_path / oversized_key).exists()
    assert oversized_key not in result.keys
    assert (tmp_path / _MOSAIC_KEY).is_file()
    assert _MOSAIC_KEY in result.keys
    matching = [w for w in result.warnings if "mosaic/03032000.json not written" in w]
    assert len(matching) == 1
    shard = {"quadkey_zoom": 8, "items": items, "tiles": {"03032000": list(range(len(items)))}}
    compact_size = len(documents.siteio.compact_json_body(shard).encode("utf-8"))
    assert str(compact_size) in matching[0]


# ---------------------------------------------------------------------------
# The raster TileJSON's own shape (contracts.md §8, issue #41 / #36 G4)
# ---------------------------------------------------------------------------


def test_raster_tilejson_carries_every_field_a_maplibre_raster_source_needs():
    # #36 G4 names the set explicitly: tilejson, tiles, minzoom, maxzoom,
    # bounds, attribution, tileSize: 256. tileSize is the one field a
    # raster source needs and a vector TileJSON has no concept of -- and
    # it is §17's own fixed tile size, so it is always the integer 256,
    # never a string and never derived from anything.
    record = _raster_record(presets={"fwi": {"bidx": [1]}}, minzoom=3, maxzoom=11)
    doc = documents.build_raster_tilejson("unosat/fwi-rp10", "fwi", record)

    assert doc["tilejson"] == "3.0.0"
    assert doc["tiles"] == [f"{PUBLIC_BASE}/raster/unosat/fwi-rp10/fwi/{{z}}/{{x}}/{{y}}.png"]
    assert doc["minzoom"] == 3
    assert doc["maxzoom"] == 11
    assert doc["bounds"] == [-180.0, -85.0, 180.0, 85.0]
    assert doc["attribution"] == "Some Publisher"
    assert doc["tileSize"] == 256
    assert isinstance(doc["tileSize"], int)
    assert doc["scheme"] == "xyz"
    # A raster tileset carries no vector_layers (contracts.md §8) -- and a
    # raster record has no version token, so no portolan:version either.
    assert "vector_layers" not in doc
    assert "portolan:version" not in doc


def test_raster_tilejson_portolan_source_is_the_href_the_lookup_keys_it_under():
    # issue #41: the href-lookup round trip, closed from the other end --
    # exactly the string by_raster_href keys this record under.
    record = _raster_record(presets={"fwi": {}})
    doc = documents.build_raster_tilejson("unosat/fwi-rp10", "fwi", record)
    assert doc["portolan:source"] == "https://publisher.example.com/fwi-rp10.tif"
    assert doc["portolan:source"] == documents.raster_lookup_href(record)


def test_raster_tilejson_portolan_source_of_a_mosaic_is_its_item_mirror():
    # Not its read_url, which is the private site-bucket key the edge
    # never serves (contracts.md §18), and not its own href, which is None.
    record = _mosaic_record(mosaic={"minzoom": 8, "maxzoom": 22, "bounds": [0.0, 0.0, 1.0, 1.0]})
    doc = documents.build_raster_tilejson(_MOSAIC_RASTER_ID, "default", record)
    assert doc["portolan:source"] == _ITEMS_URL
    assert record["read_url"] not in json.dumps(doc)


def test_raster_tilejson_omits_portolan_source_when_there_is_no_such_href():
    # Omitted entirely, never written null (contracts.md §8).
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 22, "bounds": [0.0, 0.0, 1.0, 1.0]}, items_url=None
    )
    doc = documents.build_raster_tilejson(_MOSAIC_RASTER_ID, "default", record)
    assert "portolan:source" not in doc


def test_raster_tilejson_omits_steps_when_the_record_has_no_time_axis():
    record = _raster_record(presets={"fwi": {}})
    doc = documents.build_raster_tilejson("unosat/fwi-rp10", "fwi", record)
    assert "steps" not in doc
    assert "default_step" not in doc


def test_raster_tilejson_carries_the_step_list_so_one_fetch_is_enough(tmp_path):
    # Task 5 brief: the whole step list in one TileJSON is what makes
    # animating through steps one fetch instead of N, and is why no
    # per-step TileJSON route exists (that would cost edge byte budget).
    mosaic = {
        "quadkey_zoom": 8,
        "minzoom": 8,
        "maxzoom": 22,
        "bounds": [-180.0, -85.0, 180.0, 85.0],
        "items": ["https://example.com/a.tif"],
        "tiles": {"03032000": [0]},
        "item_count": 1,
    }
    record = _mosaic_record(
        mosaic=mosaic,
        steps=["2025.Q3", "2025.Q4"],
        default_step="2025.Q4",
        presets={"natural": {}},
    )
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: record})
    documents.write_documents(tmp_path, full, gateway)

    doc = json.loads((tmp_path / f"raster/{_MOSAIC_RASTER_ID}/natural/tilejson.json").read_text())
    assert doc["steps"] == ["2025.Q3", "2025.Q4"]
    assert doc["default_step"] == "2025.Q4"


# ---------------------------------------------------------------------------
# lookup.json / lookup/{prefix}.json raster branch (issue #41, #36 G4)
# ---------------------------------------------------------------------------

_COG_HREF = "https://publisher.example.com/fwi-rp10.tif"


def test_raster_lookup_href_of_a_cog_is_its_own_asset_href():
    record = _raster_record(presets={"fwi": {}})
    assert documents.raster_lookup_href(record) == _COG_HREF


def test_raster_lookup_href_of_a_zarr_is_its_store_href():
    record = _raster_record(
        kind="zarr",
        asset_key=None,
        variable="temperature",
        href="https://publisher.example.com/store.zarr",
        presets={"default": {}},
    )
    assert documents.raster_lookup_href(record) == "https://publisher.example.com/store.zarr"


def test_raster_lookup_href_of_a_mosaic_is_its_item_mirror_not_its_read_url():
    record = _mosaic_record(mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None})
    assert documents.raster_lookup_href(record) == _ITEMS_URL
    assert record["href"] is None
    assert record["read_url"] == f"raster/{_MOSAIC_RASTER_ID}/mosaic.json"


def test_raster_lookup_href_is_none_for_a_mosaic_with_no_item_mirror_recorded():
    record = _mosaic_record(mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None}, items_url=None)
    assert documents.raster_lookup_href(record) is None


def test_raster_lookup_href_ignores_a_non_string_href():
    # The same hostile-input discipline build_lookup's own by_href has
    # (fix round 2, F1: an unhashable href must never abort a document).
    record = _raster_record(presets={"fwi": {}})
    record["href"] = {"nested": "dict"}
    assert documents.raster_lookup_href(record) is None


# ---------------------------------------------------------------------------
# raster_lookup_hrefs -- every href a client can discover in STAC
# (task-5 brief; closes contracts.md §6's "keys it under both" promise)
# ---------------------------------------------------------------------------


def test_raster_lookup_hrefs_of_a_plain_cog_is_just_its_own_href():
    record = _raster_record(presets={"fwi": {}})
    assert documents.raster_lookup_hrefs(record) == [_COG_HREF]


def test_the_declared_overview_href_is_keyed_into_the_lookup():
    record = _overview_mosaic_record()  # overview_href set
    hrefs = documents.raster_lookup_hrefs(record)
    assert record["overview_href"] in hrefs
    assert record["items_url"] in hrefs


def test_a_mosaic_with_no_overview_has_no_overview_href_to_key():
    record = _mosaic_record(mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None})
    hrefs = documents.raster_lookup_hrefs(record)
    assert hrefs == [_ITEMS_URL]


def test_a_band_group_record_is_reachable_from_both_the_mirror_and_the_collection():
    # Spec call 5: the browser holds the collection URL, and
    # "B04-B03-B02" (the raster ID's own synthesized segment) is no
    # asset key it knows -- so the collection href has to be keyed too.
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None},
        asset_key=["B04", "B03", "B02"],
    )
    hrefs = documents.raster_lookup_hrefs(record)
    assert record["items_url"] in hrefs
    assert record["collection_href"] in hrefs


def test_a_single_asset_mosaic_does_not_key_its_collection_href():
    # The 101-live-mosaics byte-for-byte constraint: a single-asset
    # mosaic's collection href is set on every fixture here (it is a
    # real field on every mosaic record) but must NOT become a new
    # lookup key -- only a band group earns the second handle.
    record = _mosaic_record(mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None})
    assert record["collection_href"]
    hrefs = documents.raster_lookup_hrefs(record)
    assert record["collection_href"] not in hrefs


def test_a_series_keys_every_steps_item_href():
    record = _series_record(
        steps=["2000-01", "2000-02"],
        default_step="2000-02",
        step_urls={
            "2000-01": "https://ex.com/jan.tif",
            "2000-02": "https://ex.com/feb.tif",
        },
    )
    hrefs = documents.raster_lookup_hrefs(record)
    assert {"https://ex.com/jan.tif", "https://ex.com/feb.tif"} <= set(hrefs)
    # contracts.md §6's "one exception": a series is identified by TWO
    # hrefs -- its own href (the default step's COG) and its items_url
    # (the mirror) -- and both must be keyed.
    assert record["href"] in hrefs
    assert record["items_url"] in hrefs


def test_a_step_overview_href_resolves_to_the_raster_through_the_shards(tmp_path):
    record = _overview_mosaic_record()
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: record})
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    prefix = documents.href_shard_prefix(record["overview_href"])
    entries = shards[prefix]["by_raster_href"][record["overview_href"]]
    assert entries[0]["id"] == _MOSAIC_RASTER_ID


def test_a_band_group_is_reachable_through_the_shards_by_both_hrefs():
    record = _mosaic_record(
        mosaic={"minzoom": 8, "maxzoom": 22, "bounds": None},
        asset_key=["B04", "B03", "B02"],
        raster_id="s2/mosaics/mosaic/B04-B03-B02",
    )
    full, gateway = _full_with_rasters({"s2/mosaics/mosaic/B04-B03-B02": record})
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    by_mirror = doc["by_raster_href"][record["items_url"]]
    by_collection = doc["by_raster_href"][record["collection_href"]]
    assert by_mirror == by_collection
    assert by_mirror[0]["asset_key"] == ["B04", "B03", "B02"]


def test_build_lookup_raster_branch_keys_a_cog_by_its_publisher_href():
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets={"fwi": {}})})
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    assert doc["by_raster_href"][_COG_HREF] == [
        {"id": "unosat/fwi-rp10", "kind": "cog", "asset_key": "fwi", "presets": ["fwi"]}
    ]
    # And the raster never leaks into the vector branch, whose values
    # every existing client turns straight into /vector/{id}/tilejson.json.
    assert _COG_HREF not in doc["by_href"]
    assert "unosat/fwi-rp10" not in {tid for ids in doc["by_href"].values() for tid in ids}


def test_by_raster_href_values_are_typed_entries_never_bare_ids():
    # issue #41's own requirement: a value must be distinguishable from a
    # vector tileset ID. Raster and tileset IDs share one namespace
    # (contracts.md §18 makes an identical string a collision), so the
    # distinction lives in the shape, not in the string.
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets={"fwi": {}})})
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    for entries in doc["by_raster_href"].values():
        assert all(isinstance(entry, dict) for entry in entries)
        assert all(set(entry) <= {"id", "kind", "asset_key", "presets"} for entry in entries)
    for ids in doc["by_href"].values():
        assert all(isinstance(tileset_id, str) for tileset_id in ids)


def test_by_raster_href_groups_two_mosaics_of_one_item_mirror_by_asset_key():
    # The reason an entry carries asset_key at all: one collection-mirror
    # URL is the key for one mosaic per COG item asset key.
    mosaic = {"minzoom": 8, "maxzoom": 22, "bounds": [6.0, 0.0, 8.0, 1.0]}
    full, gateway = _full_with_rasters(
        {
            "copernicus-dem/glo-30-2024-1/mosaic/hem": _mosaic_record(
                mosaic=mosaic,
                asset_key="hem",
                raster_id="copernicus-dem/glo-30-2024-1/mosaic/hem",
            ),
            _MOSAIC_RASTER_ID: _mosaic_record(mosaic=mosaic, asset_key="dem"),
        }
    )
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    entries = doc["by_raster_href"][_ITEMS_URL]
    # Sorted by id, deterministically, whatever order the records arrived in.
    assert [entry["id"] for entry in entries] == [
        "copernicus-dem/glo-30-2024-1/mosaic/dem",
        "copernicus-dem/glo-30-2024-1/mosaic/hem",
    ]
    assert [entry["asset_key"] for entry in entries] == ["dem", "hem"]
    assert all(entry["kind"] == "cog-mosaic" for entry in entries)


def test_by_raster_href_omits_asset_key_rather_than_writing_null():
    record = _raster_record(
        kind="zarr",
        asset_key=None,
        variable="temperature",
        href="https://publisher.example.com/store.zarr",
        presets={"default": {}},
    )
    full, gateway = _full_with_rasters({"unosat/store/temperature": record})
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    entry = doc["by_raster_href"]["https://publisher.example.com/store.zarr"][0]
    assert "asset_key" not in entry
    assert entry == {"id": "unosat/store/temperature", "kind": "zarr", "presets": ["default"]}


def test_a_raster_with_no_preset_is_absent_from_the_raster_branch():
    # contracts.md §18: no presets means no tiles and no TileJSON, so an
    # href resolving to it would be a dead end. It stays visible as the
    # catalog index's own rasters_unrenderable entry instead.
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets={})})
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    assert doc["by_raster_href"] == {}


def test_by_raster_href_preset_ids_are_bounded_by_count():
    presets = {f"preset-{i:03d}": {} for i in range(80)}
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets=presets)})
    doc = documents.build_lookup(full, gateway, NOW_ISO)
    entry = doc["by_raster_href"][_COG_HREF][0]
    assert len(entry["presets"]) == documents.MAX_PRESET_IDS_IN_LOOKUP_ENTRY
    # Whole ids only -- a cut preset id would resolve to nothing.
    assert entry["presets"] == sorted(presets)[: documents.MAX_PRESET_IDS_IN_LOOKUP_ENTRY]


def test_lookup_shard_resolves_a_cog_href_the_same_way_lookup_json_does():
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets={"fwi": {}})})
    lookup = documents.build_lookup(full, gateway, NOW_ISO)
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    prefix = documents.href_shard_prefix(_COG_HREF)
    assert shards[prefix]["by_raster_href"][_COG_HREF] == lookup["by_raster_href"][_COG_HREF]


def test_raster_branch_shard_union_equals_lookup_json_with_no_duplicates():
    mosaic = {"minzoom": 8, "maxzoom": 22, "bounds": [6.0, 0.0, 8.0, 1.0]}
    full, gateway = _full_with_rasters(
        {
            "unosat/fwi-rp10": _raster_record(presets={"fwi": {}}),
            _MOSAIC_RASTER_ID: _mosaic_record(mosaic=mosaic),
        }
    )
    lookup = documents.build_lookup(full, gateway, NOW_ISO)
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    seen: dict[str, list[dict]] = {}
    for prefix, shard in shards.items():
        for href, entries in shard["by_raster_href"].items():
            assert href not in seen, f"{href!r} duplicated across shards"
            assert documents.href_shard_prefix(href) == prefix
            seen[href] = entries
    assert seen == lookup["by_raster_href"]
    assert len(seen) == 2


def test_write_documents_resolves_a_bare_cog_href_to_a_tilejson_it_actually_wrote(tmp_path):
    """#36 success criterion 4, end to end: a client holding only a COG
    asset href reaches a working TileJSON without knowing the catalog ID
    -- one shard fetch, then one TileJSON fetch, both really on disk."""
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets={"fwi": {}})})
    result = documents.write_documents(tmp_path, full, gateway)

    # 1. the client hashes the href it holds and fetches that one shard.
    prefix = documents.href_shard_prefix(_COG_HREF)
    shard = json.loads((tmp_path / "lookup" / f"{prefix}.json").read_text())
    entry = shard["by_raster_href"][_COG_HREF][0]
    raster_id, preset_id = entry["id"], entry["presets"][0]

    # 2. the raster ID and preset it found name a document that exists.
    tilejson_key = f"raster/{raster_id}/{preset_id}/tilejson.json"
    assert tilejson_key in result.keys
    doc = json.loads((tmp_path / tilejson_key).read_text())
    assert doc["tileSize"] == 256
    assert doc["tiles"] == [f"{PUBLIC_BASE}/raster/{raster_id}/{preset_id}/{{z}}/{{x}}/{{y}}.png"]
    # 3. and it is the record the client's own href names.
    assert doc["portolan:source"] == _COG_HREF

    # The whole-index document resolves it identically.
    lookup = json.loads((tmp_path / "lookup.json").read_text())
    assert lookup["by_raster_href"][_COG_HREF] == shard["by_raster_href"][_COG_HREF]


def test_write_documents_resolves_an_item_mirror_href_to_a_mosaics_tilejson(tmp_path):
    mosaic = {
        "quadkey_zoom": 8,
        "minzoom": 8,
        "maxzoom": 22,
        "bounds": [6.0, 0.0, 8.0, 1.0],
        "items": ["https://example.com/a.tif"],
        "tiles": {"03032000": [0]},
        "item_count": 1,
    }
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _mosaic_record(mosaic=mosaic)})
    result = documents.write_documents(tmp_path, full, gateway)

    prefix = documents.href_shard_prefix(_ITEMS_URL)
    shard = json.loads((tmp_path / "lookup" / f"{prefix}.json").read_text())
    entry = shard["by_raster_href"][_ITEMS_URL][0]
    assert entry["id"] == _MOSAIC_RASTER_ID
    assert entry["asset_key"] == "data"
    assert f"raster/{_MOSAIC_RASTER_ID}/{entry['presets'][0]}/tilejson.json" in result.keys


def test_the_raster_branch_counts_toward_lookup_jsons_own_hard_limit(tmp_path, monkeypatch):
    # issue #41: same size caps, same exit-code-4 behaviour (contracts.md
    # §6/§8). by_raster_href is part of lookup.json, so a raster branch
    # alone can trip the all-or-nothing critical limit -- and when it does
    # the whole step writes nothing, rather than a site without its index.
    rasters = {
        f"unosat/collection-{i:04d}": _raster_record(
            collection_id=f"collection-{i:04d}",
            href=f"https://publisher.example.com/{i:04d}.tif",
            presets={"fwi": {}},
        )
        for i in range(50)
    }
    full, gateway = _full_with_rasters(rasters)
    monkeypatch.setattr(documents, "MAX_CRITICAL_DOCUMENT_BYTES", 2048)
    try:
        documents.write_documents(tmp_path, full, gateway)
    except documents.DocumentTooLargeError as exc:
        assert "lookup.json" in str(exc)
    else:
        raise AssertionError("expected lookup.json to trip MAX_CRITICAL_DOCUMENT_BYTES")
    assert list(tmp_path.rglob("*")) == []


# ---------------------------------------------------------------------------
# #36 G3 / #40: the compact "o" sub-object (contracts.md §18)
# ---------------------------------------------------------------------------

_OVERVIEW_URL = "https://publisher.example.com/overview-2022.tif"


def _overview_mosaic_record(*, overview_preset: dict | None = None, switch_zoom: int = 8) -> dict:
    mosaic = {
        "quadkey_zoom": 8,
        "minzoom": switch_zoom,
        "maxzoom": 12,
        "bounds": [-180.0, -60.0, 180.0, 80.0],
        "items": ["https://example.com/a.tif"],
        "tiles": {"03032000": [0]},
        "item_count": 1,
    }
    record = _mosaic_record(mosaic=mosaic)
    record["read_url"] = documents.raster_mosaic_url(_MOSAIC_RASTER_ID)
    # What manifest._attach_mosaic_overviews writes: minzoom 0 (the
    # overview serves everything below the item index's own floor), the
    # floor itself under mosaic_minzoom, and the overview's own href.
    record["minzoom"] = 0
    record["mosaic_minzoom"] = switch_zoom
    record["overview_href"] = _OVERVIEW_URL
    record["overview_preset"] = overview_preset
    return record


def test_the_compact_record_carries_the_overview_sub_object(tmp_path):
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _overview_mosaic_record()})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    record = manifest["rasters"][_MOSAIC_RASTER_ID]
    assert record["o"] == {"u": _OVERVIEW_URL, "z": 8}
    # The advertised range starts at 0: one XYZ URL, overview then mosaic.
    assert record["z"] == [0, 12]
    jsonschema.validate(manifest, json.loads(SCHEMA_PATH.read_text()))


def test_the_compact_overview_carries_its_neutral_preset_when_there_is_one(tmp_path):
    full, gateway = _full_with_rasters(
        {_MOSAIC_RASTER_ID: _overview_mosaic_record(overview_preset={"bidx": [1, 2, 3]})}
    )
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    record = manifest["rasters"][_MOSAIC_RASTER_ID]
    # Compacted through the same §18 key map every other preset uses.
    assert record["o"]["p"] == {"i": [1, 2, 3]}
    jsonschema.validate(manifest, json.loads(SCHEMA_PATH.read_text()))


def test_a_record_without_an_overview_has_no_o_key_at_all(tmp_path):
    full, gateway = _full_with_rasters({"unosat/fwi-rp10": _raster_record(presets={"fwi": {}})})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    assert "o" not in manifest["rasters"]["unosat/fwi-rp10"]


_STEP_OVERVIEWS = {
    "2025.Q3": "https://publisher.example.com/2025.Q3/overview.tif",
    "2025.Q4": "https://publisher.example.com/2025.Q4/overview.tif",
}


def test_the_compact_overview_carries_the_per_step_map(tmp_path):
    # Issue #108: ``o.u`` stays the DEFAULT step's own overview and
    # ``o.s`` carries every OTHER step the build resolved one for, so the
    # engine can serve a non-default step's own pixels below the switch
    # zoom instead of 204ing (contracts.md R10(b)).
    record = _overview_mosaic_record()
    record["steps"] = ["2025.Q3", "2025.Q4", "2026.Q1"]
    record["default_step"] = "2026.Q1"
    record["step_overview_hrefs"] = dict(_STEP_OVERVIEWS)
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: record})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    compact = manifest["rasters"][_MOSAIC_RASTER_ID]
    assert compact["o"]["u"] == _OVERVIEW_URL
    assert compact["o"]["s"] == _STEP_OVERVIEWS
    # The default step is NOT repeated in the map -- ``o.u`` is already
    # its answer, and the engine only ever looks ``o.s`` up for a step
    # that is not the default.
    assert "2026.Q1" not in compact["o"]["s"]
    jsonschema.validate(manifest, json.loads(SCHEMA_PATH.read_text()))


def test_the_compact_overview_omits_an_empty_per_step_map(tmp_path):
    # Never ``"s": {}`` -- the presence-gated rule §18 states for every
    # key in this shape, the same one ``"p"`` and ``"t"`` already follow.
    record = _overview_mosaic_record()
    record["steps"] = ["2025.Q4", "2026.Q1"]
    record["default_step"] = "2026.Q1"
    record["step_overview_hrefs"] = {}
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: record})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    assert "s" not in manifest["rasters"][_MOSAIC_RASTER_ID]["o"]


def test_a_record_with_no_time_axis_carries_no_per_step_overview_map(tmp_path):
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _overview_mosaic_record()})
    documents.write_documents(tmp_path, full, gateway)

    manifest = json.loads((tmp_path / "manifest/raster.json").read_text())
    compact = manifest["rasters"][_MOSAIC_RASTER_ID]
    assert "t" not in compact
    assert "s" not in compact["o"]


def test_the_overview_tilejson_advertises_the_whole_range(tmp_path):
    # §8's static per-preset TileJSON reads the record's own minzoom, so
    # the overview's reach shows up in every document built from it --
    # not only in the engine's own tilejson.json.
    record = _overview_mosaic_record()
    tilejson = documents.build_raster_tilejson(_MOSAIC_RASTER_ID, "default", record)
    assert tilejson["minzoom"] == 0
    assert tilejson["maxzoom"] == 12


def test_catalog_index_raster_entry_falls_back_to_the_default_bounds():
    # §8: a record with no bounds of its own advertises web-mercator's full
    # extent in its TileJSON; the catalog-index entry says the same thing,
    # so the page's preview map never frames a record somewhere its tiles
    # are not (raster-preview brief part 2).
    record = _raster_record(bounds=None, presets={"fwi": {"bidx": [1]}})
    full, _gateway = _full_with_rasters({"unosat/fwi-rp10": record})
    entry = documents.build_catalog_index("unosat", full)["rasters"][0]
    assert entry["bounds"] == list(documents.DEFAULT_RASTER_BOUNDS)
