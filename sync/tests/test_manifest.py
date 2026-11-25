"""Unit tests for manifest.py: status rules, retirement, circuit breaker,
gateway/full assembly, schema validation, and a golden end-to-end build
against the Task 3 fixtures with mocked probes (contracts.md §3, §6, §7).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import TileType
from test_probe import make_client, make_range_server

from portolan_tiles_sync import manifest
from portolan_tiles_sync import pmtiles as pmtiles_mod
from portolan_tiles_sync.manifest import (
    BreakerResult,
    build_tileset_record,
    catalog_entry,
    evaluate_circuit_breaker,
    gateway_entry,
    header_dict,
    load_previous_full,
    previous_ids_mapping,
    read_registry_generated,
    retire_record,
    set_basemaps,
    set_gateway_basemaps,
    set_styles,
    should_write,
    tile_type_to_kind,
    tileset_belongs_in_gateway,
    write_manifest_json,
)
from portolan_tiles_sync.models import Catalog, TilesetCandidate
from portolan_tiles_sync.probe import ProbeOutcome

FIXTURES = Path(__file__).parent / "fixtures"
COLLECTIONS_PARQUET = str(FIXTURES / "collections-sample.parquet")
CATALOGS_JSON = str(FIXTURES / "catalogs-sample.json")
SCHEMA_DIR = Path(__file__).parent.parent.parent / "schema"

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()


def make_candidate(
    catalog: str = "cat",
    collection_id: str = "col",
    href: str = "https://example.com/a.pmtiles",
    title: str | None = "Title",
    description: str | None = "Desc",
    license_: str | None = "CC-BY-4.0",
    attribution: str | None = "Someone",
    default_layers: tuple[str, ...] = ("roads",),
) -> TilesetCandidate:
    return TilesetCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href="https://example.com/collection.json",
        href=href,
        default_layers=default_layers,
        title=title,
        description=description,
        license=license_,
        attribution=attribution,
    )


def make_probe(**overrides) -> ProbeOutcome:
    header = pmtiles_mod.parse_header(build_archive())
    defaults = dict(
        href="https://example.com/a.pmtiles",
        read_url="https://example.com/a.pmtiles",
        ok=True,
        status_code=200,
        accept_ranges=True,
        etag='"e1"',
        last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        size=1234,
        header=header,
        version="abcdef012345",
        vector_layers=[{"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 5}],
        fail_reason=None,
    )
    defaults.update(overrides)
    return ProbeOutcome(**defaults)


def make_previous_record(**overrides) -> dict:
    record = {
        "catalog": "cat",
        "collection_id": "col",
        "collection_href": "https://example.com/collection.json",
        "title": "Old title",
        "description": "Old desc",
        "kind": "vector",
        "href": "https://example.com/a.pmtiles",
        "read_url": "https://example.com/a.pmtiles",
        "version": "111111111111",
        "size": 999,
        "etag": '"old"',
        "last_modified": "Sun, 01 Jan 2025 00:00:00 GMT",
        "header": {
            "tile_type": "mvt",
            "tile_compression": "none",
            "minzoom": 0,
            "maxzoom": 4,
            "bounds": [-1.0, -1.0, 1.0, 1.0],
            "center": [0.0, 0.0, 0],
        },
        "vector_layers": [{"id": "old-layer", "fields": {}, "minzoom": 0, "maxzoom": 4}],
        "default_layers": ["old-layer"],
        "attribution": "Old attribution",
        "license": "Old license",
        "status": "ok",
        "first_seen": "2026-01-01T00:00:00+00:00",
        "last_ok": "2026-11-18T00:00:00+00:00",
        "last_probed": "2026-11-18T00:00:00+00:00",
        "fail_count": 0,
        "fail_reason": None,
        "retired_since": None,
        "styles": ["a-style"],
    }
    record.update(overrides)
    return record


# --- tile_type_to_kind / header_dict ----------------------------------------


def test_tile_type_to_kind_mvt_is_vector():
    assert tile_type_to_kind("mvt") == "vector"


@pytest.mark.parametrize("tile_type", ["png", "jpg", "webp", "avif"])
def test_tile_type_to_kind_images_are_raster(tile_type):
    assert tile_type_to_kind(tile_type) == "raster"


def test_header_dict_shape():
    header = pmtiles_mod.parse_header(build_archive(tile_type=TileType.MVT))
    result = header_dict(header)
    assert result == {
        "tile_type": "mvt",
        "tile_compression": "none",
        "minzoom": header.min_zoom,
        "maxzoom": header.max_zoom,
        "bounds": list(header.bounds),
        "center": list(header.center),
    }


# --- build_tileset_record: success ------------------------------------------


def test_build_tileset_record_success_with_no_previous_is_fresh():
    candidate = make_candidate()
    probe = make_probe()
    record = build_tileset_record(candidate=candidate, previous=None, probe=probe, now=NOW_ISO)
    assert record["status"] == "ok"
    assert record["fail_count"] == 0
    assert record["fail_reason"] is None
    assert record["first_seen"] == NOW_ISO
    assert record["last_ok"] == NOW_ISO
    assert record["last_probed"] == NOW_ISO
    assert record["retired_since"] is None
    assert record["styles"] == []
    assert record["kind"] == "vector"
    assert record["version"] == probe.version
    assert record["read_url"] == probe.read_url
    assert record["default_layers"] == ["roads"]


def test_build_tileset_record_success_carries_forward_first_seen_and_styles():
    candidate = make_candidate()
    previous = make_previous_record(first_seen="2020-05-01T00:00:00+00:00", styles=["x", "y"])
    probe = make_probe()
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["first_seen"] == "2020-05-01T00:00:00+00:00"
    assert record["styles"] == ["x", "y"]
    assert record["status"] == "ok"
    assert record["fail_count"] == 0


def test_build_tileset_record_success_refreshes_candidate_fields():
    candidate = make_candidate(title="New title", attribution="New attribution")
    previous = make_previous_record()
    probe = make_probe()
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["title"] == "New title"
    assert record["attribution"] == "New attribution"


# --- build_tileset_record: failure, carry-forward, thresholds --------------


def test_build_tileset_record_failure_carries_forward_header_version_vector_layers():
    candidate = make_candidate()
    previous = make_previous_record(fail_count=0, status="ok")
    probe = make_probe(
        ok=False, fail_reason="unexpected status 503", header=None, version=None, vector_layers=None
    )
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["header"] == previous["header"]
    assert record["version"] == previous["version"]
    assert record["vector_layers"] == previous["vector_layers"]
    assert record["read_url"] == previous["read_url"]
    assert record["etag"] == previous["etag"]
    assert record["size"] == previous["size"]
    assert record["last_modified"] == previous["last_modified"]
    assert record["fail_reason"] == "unexpected status 503"


def test_build_tileset_record_failure_increments_fail_count_and_sets_last_probed():
    candidate = make_candidate()
    previous = make_previous_record(fail_count=1, status="ok", last_ok="2026-11-01T00:00:00+00:00")
    probe = make_probe(ok=False, fail_reason="boom")
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["fail_count"] == 2
    assert record["last_probed"] == NOW_ISO
    assert record["last_ok"] == "2026-11-01T00:00:00+00:00"


def test_build_tileset_record_failure_below_threshold_keeps_previous_status():
    candidate = make_candidate()
    previous = make_previous_record(fail_count=1, status="ok")
    probe = make_probe(ok=False, fail_reason="boom")
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["fail_count"] == 2
    assert record["status"] == "ok"


def test_build_tileset_record_failure_at_three_becomes_degraded():
    candidate = make_candidate()
    previous = make_previous_record(fail_count=2, status="ok")
    probe = make_probe(ok=False, fail_reason="boom")
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["fail_count"] == 3
    assert record["status"] == "degraded"


def test_build_tileset_record_failure_at_seven_becomes_unavailable():
    candidate = make_candidate()
    previous = make_previous_record(fail_count=6, status="degraded")
    probe = make_probe(ok=False, fail_reason="boom")
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["fail_count"] == 7
    assert record["status"] == "unavailable"


def test_build_tileset_record_success_resets_fail_count_and_status():
    candidate = make_candidate()
    previous = make_previous_record(fail_count=5, status="degraded")
    probe = make_probe(ok=True)
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["fail_count"] == 0
    assert record["status"] == "ok"


def test_build_tileset_record_brand_new_failure_is_unavailable_and_never_ok():
    candidate = make_candidate()
    probe = make_probe(
        ok=False, fail_reason="dns error", header=None, version=None, vector_layers=None
    )
    record = build_tileset_record(candidate=candidate, previous=None, probe=probe, now=NOW_ISO)
    assert record["fail_count"] == 1
    assert record["status"] == "unavailable"
    assert record["last_ok"] is None
    assert record["header"] is None


# --- build_tileset_record: incremental skip (probe=None) --------------------


def test_build_tileset_record_skip_carries_forward_probe_fields_and_last_probed():
    candidate = make_candidate(title="Refreshed title")
    previous = make_previous_record(last_probed="2026-11-20T00:00:00+00:00")
    record = build_tileset_record(candidate=candidate, previous=previous, probe=None, now=NOW_ISO)
    assert record["last_probed"] == "2026-11-20T00:00:00+00:00"
    assert record["version"] == previous["version"]
    assert record["header"] == previous["header"]
    assert record["status"] == previous["status"]
    assert record["fail_count"] == previous["fail_count"]
    assert record["title"] == "Refreshed title"


# --- retire_record ------------------------------------------------------------


def test_retire_record_marks_newly_missing_tileset_retired():
    previous = make_previous_record(status="ok")
    result = retire_record(previous, now=NOW_ISO, now_dt=NOW)
    assert result["status"] == "retired"
    assert result["retired_since"] == NOW_ISO


def test_retire_record_keeps_already_retired_within_30_days():
    retired_since = (NOW - timedelta(days=10)).isoformat()
    previous = make_previous_record(status="retired", retired_since=retired_since)
    result = retire_record(previous, now=NOW_ISO, now_dt=NOW)
    assert result["status"] == "retired"
    assert result["retired_since"] == retired_since


def test_retire_record_drops_after_30_days():
    retired_since = (NOW - timedelta(days=30)).isoformat()
    previous = make_previous_record(status="retired", retired_since=retired_since)
    result = retire_record(previous, now=NOW_ISO, now_dt=NOW)
    assert result is None


def test_retire_record_keeps_at_29_days():
    retired_since = (NOW - timedelta(days=29)).isoformat()
    previous = make_previous_record(status="retired", retired_since=retired_since)
    result = retire_record(previous, now=NOW_ISO, now_dt=NOW)
    assert result is not None
    assert result["status"] == "retired"


# --- gateway inclusion / entry ------------------------------------------------


@pytest.mark.parametrize("status", ["ok", "degraded", "unavailable", "retired"])
def test_tileset_belongs_in_gateway_when_ever_succeeded(status):
    record = make_previous_record(status=status, last_ok="2026-01-01T00:00:00+00:00")
    assert tileset_belongs_in_gateway(record) is True


def test_tileset_belongs_in_gateway_false_when_never_succeeded():
    record = make_previous_record(status="unavailable", last_ok=None)
    assert tileset_belongs_in_gateway(record) is False


def test_gateway_entry_shape():
    record = make_previous_record()
    entry = gateway_entry(record)
    assert entry == {
        "u": record["read_url"],
        "v": record["version"],
        "t": "mvt",
        "z": [0, 4],
    }


# --- catalog_entry -------------------------------------------------------------


def test_catalog_entry_shape():
    catalog = Catalog(
        id="cat",
        title="Cat Title",
        href="https://example.com/cat.json",
        status="valid",
        deprecated=False,
        stac_valid=True,
    )
    entry = catalog_entry(catalog, tileset_count=3)
    assert entry == {
        "title": "Cat Title",
        "source": "registry",
        "catalog_url": "https://example.com/cat.json",
        "stac_valid": True,
        "tileset_count": 3,
        "warnings": [],
    }


# --- circuit breaker -----------------------------------------------------------


def test_circuit_breaker_never_trips_with_no_previous_tilesets():
    result = evaluate_circuit_breaker({}, {"a": make_previous_record()})
    assert result.tripped is False


def test_circuit_breaker_does_not_trip_below_threshold():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(100)}
    new = dict(previous)
    # Change 4 of 100 (< max(5, 20) threshold of 20 -> not tripped).
    for i in range(4):
        new[f"t{i}"] = make_previous_record(status="degraded")
    result = evaluate_circuit_breaker(previous, new)
    assert result.tripped is False
    assert result.changed_or_removed == 4


def test_circuit_breaker_trips_when_changed_exceeds_threshold():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(1000)}
    new = dict(previous)
    for i in range(60):  # 6% > 5%, well above the 20 minimum too
        new[f"t{i}"] = make_previous_record(status="degraded")
    result = evaluate_circuit_breaker(previous, new)
    assert result.tripped is True
    assert result.changed_or_removed == 60


def test_circuit_breaker_trips_when_more_than_200_removed_even_if_small_percentage():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(100_000)}
    new = {k: v for i, (k, v) in enumerate(previous.items()) if i >= 201}
    result = evaluate_circuit_breaker(previous, new)
    assert result.tripped is True
    assert result.removed == 201


def test_should_write_false_when_tripped_and_not_forced():
    breaker = BreakerResult(tripped=True, changed_or_removed=999, removed=0, threshold=20)
    assert should_write(breaker, force=False) is False


def test_should_write_true_when_tripped_but_forced():
    breaker = BreakerResult(tripped=True, changed_or_removed=999, removed=0, threshold=20)
    assert should_write(breaker, force=True) is True


def test_should_write_true_when_not_tripped():
    breaker = BreakerResult(tripped=False, changed_or_removed=0, removed=0, threshold=20)
    assert should_write(breaker, force=False) is True


# --- styles/basemaps hooks ------------------------------------------------------


def test_set_styles_replaces_full_manifest_styles_section():
    full = {"styles": {}, "basemaps": {}}
    set_styles(full, {"cat/col/style": {"tileset_ids": [], "result": "ok", "notes": []}})
    assert full["styles"] == {"cat/col/style": {"tileset_ids": [], "result": "ok", "notes": []}}


def test_set_basemaps_replaces_full_manifest_basemaps_section():
    full = {"styles": {}, "basemaps": {}}
    set_basemaps(full, {"world": {"build": "b1"}})
    assert full["basemaps"] == {"world": {"build": "b1"}}


def test_set_gateway_basemaps_replaces_gateway_basemaps_section():
    gateway = {"basemaps": {}}
    entry = {"u": "https://x", "v": "v", "t": "mvt", "z": [0, 1]}
    set_gateway_basemaps(gateway, {"world/b1": entry})
    assert gateway["basemaps"] == {"world/b1": entry}


# --- write_manifest_json: sorted keys + trailing newline -----------------------


def test_write_manifest_json_sorts_keys_and_ends_with_newline(tmp_path):
    data = {"b": 1, "a": {"z": 1, "y": 2}}
    path = tmp_path / "out.json"
    write_manifest_json(path, data)
    text = path.read_text()
    assert text == json.dumps(data, sort_keys=True, indent=2) + "\n"


# --- load_previous_full / previous_ids_mapping ---------------------------------


def test_load_previous_full_returns_none_for_missing_path(tmp_path):
    assert load_previous_full(tmp_path / "missing.json") is None


def test_load_previous_full_returns_none_for_none_path():
    assert load_previous_full(None) is None


def test_load_previous_full_loads_existing_json(tmp_path):
    path = tmp_path / "full.json"
    path.write_text(json.dumps({"tilesets": {}}))
    assert load_previous_full(path) == {"tilesets": {}}


def test_previous_ids_mapping_includes_retired_tilesets():
    full = {
        "tilesets": {
            "cat/col-a": make_previous_record(catalog="cat", collection_id="col-a", href="https://x/a.pmtiles"),
            "cat/col-b": make_previous_record(
                catalog="cat", collection_id="col-b", href="https://x/b.pmtiles", status="retired"
            ),
        }
    }
    mapping = previous_ids_mapping(full)
    assert mapping[("cat", "col-a", "https://x/a.pmtiles")] == "cat/col-a"
    assert mapping[("cat", "col-b", "https://x/b.pmtiles")] == "cat/col-b"


def test_previous_ids_mapping_empty_for_none():
    assert previous_ids_mapping(None) == {}


# --- read_registry_generated ---------------------------------------------------


def test_read_registry_generated_reads_the_live_fixture_field():
    value = read_registry_generated(CATALOGS_JSON)
    expected = json.loads(Path(CATALOGS_JSON).read_text())["portolan_registry:generated"]
    assert value == expected


# --- schema validation ----------------------------------------------------------


def _load_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / name).read_text())


def test_minimal_full_manifest_validates_against_schema():
    schema = _load_schema("manifest-full.schema.json")
    catalog = Catalog("cat", "T", "https://x", "valid", False, True)
    full = {
        "schema": 1,
        "generated": NOW_ISO,
        "registry_generated": NOW_ISO,
        "catalogs": {"cat": catalog_entry(catalog, tileset_count=1)},
        "tilesets": {"cat/col": make_previous_record()},
        "styles": {},
        "basemaps": {},
        "warnings": [],
    }
    jsonschema.validate(full, schema)


def test_minimal_gateway_manifest_validates_against_schema():
    schema = _load_schema("manifest-gateway.schema.json")
    gateway = {
        "schema": 1,
        "generated": NOW_ISO,
        "vector": {"cat/col": gateway_entry(make_previous_record())},
        "basemaps": {},
    }
    jsonschema.validate(gateway, schema)


# --- golden end-to-end build (mocked probes) ------------------------------------


def test_golden_build_from_task3_fixtures_validates_and_covers_statuses():
    archive = build_archive(
        tile_type=TileType.MVT,
        metadata={"vector_layers": [{"id": "layer", "fields": {}, "minzoom": 0, "maxzoom": 5}]},
    )
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW,
                client=client,
            )

    result = asyncio.run(run())

    full_schema = _load_schema("manifest-full.schema.json")
    gateway_schema = _load_schema("manifest-gateway.schema.json")
    jsonschema.validate(result.full, full_schema)
    jsonschema.validate(result.gateway, gateway_schema)

    assert result.full["tilesets"]
    assert all(r["status"] == "ok" for r in result.full["tilesets"].values())
    assert set(result.gateway["vector"]) == set(result.full["tilesets"])
    assert result.breaker.tripped is False
    # hydroatlas-mirror/hydroatlas/basinatlas has 13 distinct archives (fixtures/README.md).
    hydro_ids = [tid for tid in result.full["tilesets"] if tid.startswith("hydroatlas-mirror/")]
    assert len(hydro_ids) == 13


# --- assemble_manifests: retirement / scoping / warnings (pure, no I/O) --------


def test_assemble_manifests_retires_a_vanished_natural_key():
    previous_full = {
        "tilesets": {
            "cat/col": make_previous_record(
                catalog="cat", collection_id="col", href="https://x/a.pmtiles", status="ok"
            ),
        },
        "catalogs": {},
    }
    catalog = Catalog(
        id="cat", title="T", href="https://x", status="valid", deprecated=False, stac_valid=True
    )
    result = manifest.assemble_manifests(
        all_catalogs=[catalog],
        candidates=[],  # the tileset's natural key is gone from this run's inputs
        previous_full=previous_full,
        outcomes={},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert result.full["tilesets"]["cat/col"]["status"] == "retired"
    assert result.full["tilesets"]["cat/col"]["retired_since"] == NOW_ISO
    # gateway.json keeps serving a freshly-retired tileset (it has a last_ok).
    assert "cat/col" in result.gateway["vector"]


def test_assemble_manifests_removes_a_tileset_retired_more_than_30_days_ago():
    retired_since = (NOW - timedelta(days=30)).isoformat()
    previous_full = {
        "tilesets": {
            "cat/col": make_previous_record(
                catalog="cat",
                collection_id="col",
                href="https://x/a.pmtiles",
                status="retired",
                retired_since=retired_since,
            ),
        },
        "catalogs": {},
    }
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous_full,
        outcomes={},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat/col" not in result.full["tilesets"]
    assert "cat/col" not in result.gateway["vector"]


def test_assemble_manifests_freezes_tilesets_outside_relevant_catalogs():
    previous_full = {
        "tilesets": {
            "other/col": make_previous_record(
                catalog="other", collection_id="col", href="https://x/a.pmtiles", status="ok"
            ),
        },
        "catalogs": {"other": {"title": "Other", "source": "registry", "catalog_url": None,
                                "stac_valid": None, "tileset_count": 1, "warnings": []}},
    }
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=previous_full,
        outcomes={},
        relevant_catalog_ids={"cat"},  # "other" is out of scope for this (dev) run
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    # Untouched: not retired, not recomputed, carried over byte-for-byte.
    assert result.full["tilesets"]["other/col"] == previous_full["tilesets"]["other/col"]
    assert result.full["catalogs"]["other"] == previous_full["catalogs"]["other"]


def test_assemble_manifests_includes_crawl_warnings_in_full_manifest():
    warning = "catalog id 'x-foo' starts with the reserved 'x-' prefix; excluded"
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=None,
        outcomes={},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[warning],
        registry_generated=None,
    )
    assert result.full["warnings"] == [warning]


def test_assemble_manifests_surfaces_tileset_id_collision_warnings():
    candidate_a = make_candidate(catalog="cat", collection_id="a b", href="https://x/a.pmtiles")
    candidate_b = make_candidate(catalog="cat", collection_id="a-b", href="https://x/b.pmtiles")
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[candidate_a, candidate_b],
        previous_full=None,
        outcomes={
            "https://x/a.pmtiles": make_probe(href="https://x/a.pmtiles", read_url="https://x/a.pmtiles"),
            "https://x/b.pmtiles": make_probe(href="https://x/b.pmtiles", read_url="https://x/b.pmtiles"),
        },
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert "cat/a-b" in result.full["tilesets"]
    assert "cat/a-b-2" in result.full["tilesets"]
    assert any("collision" in warning for warning in result.full["warnings"])
