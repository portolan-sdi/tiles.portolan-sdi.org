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

import json
from pathlib import Path

import jsonschema
from _manifest_fixtures import NOW_ISO, PUBLIC_BASE, build_full_and_gateway

from portolan_tiles_sync import documents, publish

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "manifest-raster.schema.json"


def _raster_record(
    *,
    catalog: str = "unosat",
    collection_id: str = "fwi-rp10",
    kind: str = "cog",
    asset_key: str | None = "fwi",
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


def test_an_all_empty_compact_preset_is_a_valid_renderable_dict_not_falsy():
    # CARRY-FORWARD TRAP (Task 4's review): a compact preset may be {} --
    # the all-defaults natural render, Italy's only Zarr preset (no bidx
    # per the C2 ruling, no rescale/colormap/sel at all). The compaction
    # step must never truthy-check this.
    compact = documents.compact_preset({})
    assert compact == {}
    assert not compact  # it IS falsy -- the bug is treating that as absence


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

    unrenderable_entries = {entry["id"]: entry for entry in doc["rasters_unrenderable"]}
    assert set(unrenderable_entries) == {"unosat/no-renders"}
    assert "no rung matched" in unrenderable_entries["unosat/no-renders"]["reason"]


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


def _mosaic_record(*, mosaic: dict, asset_key: str = "data") -> dict:
    record = _raster_record(
        kind="cog-mosaic",
        collection_id="glo-30-2024-1",
        asset_key=asset_key,
        crs=None,
        bounds=mosaic.get("bounds"),
        minzoom=mosaic["minzoom"],
        maxzoom=mosaic["maxzoom"],
        href=None,
        presets={"default": {}},
    )
    record["mosaic"] = mosaic
    return record


_MOSAIC_RASTER_ID = "copernicus-dem/glo-30-2024-1/mosaic/dem"
_MOSAIC_KEY = f"raster/{_MOSAIC_RASTER_ID}/mosaic.json"


def test_mosaic_json_is_written_compact_not_pretty_printed(tmp_path):
    # task-17 brief, live-verification finding: a mosaic.json's size is
    # dominated by a large array of small integers -- the usual 2-space
    # indent every other generated document gets would itself push every
    # one of this phase's three real target collections over
    # MAX_DOCUMENT_BYTES (measured up to ~1.7x over, pretty-printed).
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

    path = tmp_path / _MOSAIC_KEY
    assert path.is_file()
    text = path.read_text()
    assert "\n" not in text, "a compact mosaic.json must be exactly one line"
    assert json.loads(text) == mosaic


def test_an_oversized_mosaic_json_is_skipped_with_a_warning_naming_its_compact_size(tmp_path):
    # A document this large under json_body's pretty-printing would be
    # even bigger -- the warning's own byte count must be the COMPACT
    # size actually checked against the cap, not json_body's.
    big_tiles = {f"{i:08d}": [0, 1, 2, 3] for i in range(400_000)}
    mosaic = {
        "quadkey_zoom": 8,
        "minzoom": 8,
        "maxzoom": 22,
        "bounds": [-180.0, -85.0, 180.0, 85.0],
        "items": ["https://example.com/a.tif"],
        "tiles": big_tiles,
        "item_count": 1,
    }
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _mosaic_record(mosaic=mosaic)})
    result = documents.write_documents(tmp_path, full, gateway)

    assert not (tmp_path / _MOSAIC_KEY).exists()
    assert _MOSAIC_KEY not in result.keys
    matching = [w for w in result.warnings if "mosaic.json not written" in w]
    assert len(matching) == 1
    compact_size = len(documents.siteio.compact_json_body(mosaic).encode("utf-8"))
    assert str(compact_size) in matching[0]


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


def test_the_overview_tilejson_advertises_the_whole_range(tmp_path):
    # §8's static per-preset TileJSON reads the record's own minzoom, so
    # the overview's reach shows up in every document built from it --
    # not only in the engine's own tilejson.json.
    record = _overview_mosaic_record()
    tilejson = documents.build_raster_tilejson(_MOSAIC_RASTER_ID, "default", record)
    assert tilejson["minzoom"] == 0
    assert tilejson["maxzoom"] == 12
