"""Unit tests for manifest.py: status rules, retirement, circuit breaker,
gateway/full assembly, schema validation, and a golden end-to-end build
against the Task 3 fixtures with mocked probes (contracts.md §3, §6, §7).
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jsonschema
import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import TileType
from test_probe import make_client, make_range_server

from portolan_tiles_sync import manifest, probe
from portolan_tiles_sync import pmtiles as pmtiles_mod
from portolan_tiles_sync.manifest import (
    BreakerResult,
    UnusablePreviousManifestError,
    build_tileset_record,
    catalog_entry,
    checked_previous_full,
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
    version_shaped_tileset_ids,
    write_manifest_json,
)
from portolan_tiles_sync.models import Catalog, TilesetCandidate
from portolan_tiles_sync.probe import Limiter, ProbeOutcome, probe_archive

FIXTURES = Path(__file__).parent / "fixtures"
COLLECTIONS_PARQUET = str(FIXTURES / "collections-sample.parquet")
CATALOGS_JSON = str(FIXTURES / "catalogs-sample.json")
SCHEMA_DIR = Path(__file__).parent.parent.parent / "schema"

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()

#: task 15b: ``collections-sample.parquet`` carries two raster assets (a
#: Pergamino COG, an FTW Zarr store) alongside every tileset these
#: freshness-check tests exercise -- unrelated to what they assert, but
#: now probed every ``prepare_manifests`` run alongside tilesets.
_FIXTURE_RASTER_HREFS = (
    "https://data.source.coop/nlebovits/pergamino-ide/imagenes/ortofotos_10cm_2022/overview.tif",
    "https://data.source.coop/ftw/global-data/features/zarr/alpha/global.zarr",
)


def _ignoring_raster_probes(handler):
    """Wrap a test's own mock handler so a request for one of
    ``_FIXTURE_RASTER_HREFS`` gets an immediate, harmless 404 instead of
    reaching (and tripping) the handler's own tileset-specific HEAD/GET
    bookkeeping and assertions."""

    def wrapped(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if any(url == href or url.startswith(href + "/") for href in _FIXTURE_RASTER_HREFS):
            return httpx.Response(404)
        return handler(request)

    return wrapped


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


def test_build_tileset_record_oversize_leaf_probe_failure_carries_forward_and_fail_counts():
    # task-15 brief / contracts.md §7: an archive whose root directory
    # names a leaf directory longer than the gateway's single-read limit
    # fails its probe exactly like any other probe failure -- the
    # previous good header/version/vector_layers carry forward and
    # fail_count/fail_reason behave the same way.
    oversize = pmtiles_mod.MAX_GATEWAY_READ_BYTES + 1
    archive = build_archive(leaf_pointers=[oversize])
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_archive(client, "https://example.com/a.pmtiles", limiter=Limiter())

    probe = asyncio.run(run())
    assert probe.ok is False
    assert probe.fail_reason == (
        f"leaf directory of {oversize} bytes exceeds the gateway's "
        f"{pmtiles_mod.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )

    candidate = make_candidate()
    previous = make_previous_record(fail_count=0, status="ok")
    record = build_tileset_record(candidate=candidate, previous=previous, probe=probe, now=NOW_ISO)
    assert record["header"] == previous["header"]
    assert record["version"] == previous["version"]
    assert record["vector_layers"] == previous["vector_layers"]
    assert record["fail_count"] == 1
    assert record["status"] == "ok"
    assert record["fail_reason"] == probe.fail_reason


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


def test_build_tileset_record_brand_new_failure_returns_none():
    # contracts.md §7: "A tileset that has never been probed successfully is
    # not written anywhere." build_tileset_record signals that by returning
    # None; assemble_manifests turns it into a warning instead of a record.
    candidate = make_candidate()
    probe = make_probe(
        ok=False, fail_reason="dns error", header=None, version=None, vector_layers=None
    )
    record = build_tileset_record(candidate=candidate, previous=None, probe=probe, now=NOW_ISO)
    assert record is None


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


# --- version_shaped_tileset_ids (PR #19 review, finding 2) -------------------


def test_version_shaped_tileset_ids_empty_for_an_ordinary_gateway():
    gateway = {"vector": {"cat/coll": {}, "cat/other": {}}}
    assert version_shaped_tileset_ids(gateway) == []


def test_version_shaped_tileset_ids_finds_a_version_shaped_final_segment():
    gateway = {
        "vector": {
            "cat/coll": {},
            "cat/coll/aaaaaaaaaaaa": {},
            "other/9c1b4f0a72de": {},
        }
    }
    assert version_shaped_tileset_ids(gateway) == [
        "cat/coll/aaaaaaaaaaaa",
        "other/9c1b4f0a72de",
    ]


def test_version_shaped_tileset_ids_ignores_wrong_shape_or_case():
    gateway = {
        "vector": {
            "cat/aaaaaaaaaaa": {},  # 11 chars
            "cat/AAAAAAAAAAAA": {},  # uppercase
            "cat/zzzzzzzzzzzz": {},  # not hex
        }
    }
    assert version_shaped_tileset_ids(gateway) == []


def test_version_shaped_tileset_ids_handles_missing_vector_key():
    assert version_shaped_tileset_ids({}) == []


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


# --- circuit breaker: exact boundaries ------------------------------------------


def test_circuit_breaker_changed_or_removed_equal_to_threshold_does_not_trip():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(1000)}
    new = dict(previous)
    for i in range(50):  # == max(5% of 1000, 20) == 50
        new[f"t{i}"] = make_previous_record(status="degraded")
    result = evaluate_circuit_breaker(previous, new)
    assert result.threshold == 50
    assert result.changed_or_removed == 50
    assert result.tripped is False


def test_circuit_breaker_changed_or_removed_one_past_threshold_trips():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(1000)}
    new = dict(previous)
    for i in range(51):  # one past the threshold of 50
        new[f"t{i}"] = make_previous_record(status="degraded")
    result = evaluate_circuit_breaker(previous, new)
    assert result.threshold == 50
    assert result.changed_or_removed == 51
    assert result.tripped is True


def test_circuit_breaker_removed_exactly_200_does_not_trip():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(100_000)}
    new = {k: v for i, (k, v) in enumerate(previous.items()) if i >= 200}
    result = evaluate_circuit_breaker(previous, new)
    assert result.removed == 200
    # Below the 5%-of-100000 threshold too, so only the >200 rule is at play.
    assert result.tripped is False


def test_circuit_breaker_removed_201_trips():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(100_000)}
    new = {k: v for i, (k, v) in enumerate(previous.items()) if i >= 201}
    result = evaluate_circuit_breaker(previous, new)
    assert result.removed == 201
    assert result.tripped is True


def test_circuit_breaker_threshold_uses_the_20_minimum_for_small_totals():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(10)}
    result = evaluate_circuit_breaker(previous, dict(previous))
    # max(0.05 * 10, 20) == 20, not 0.5.
    assert result.threshold == 20


def test_circuit_breaker_threshold_uses_5_percent_when_it_exceeds_the_minimum():
    previous = {f"t{i}": make_previous_record(status="ok") for i in range(500)}
    result = evaluate_circuit_breaker(previous, dict(previous))
    # max(0.05 * 500, 20) == 25.
    assert result.threshold == 25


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
    write_manifest_json(tmp_path, "out.json", data)
    text = (tmp_path / "out.json").read_text()
    assert text == json.dumps(data, sort_keys=True, indent=2) + "\n"


def test_write_manifest_json_writes_through_siteio(tmp_path):
    # contracts.md §8 / task-6 brief part A: every write into the output
    # tree goes through the one confining writer.
    write_manifest_json(tmp_path, "manifest/full.json", {"a": 1})
    assert (tmp_path / "manifest" / "full.json").read_text() == '{\n  "a": 1\n}\n'


# --- load_previous_full / previous_ids_mapping ---------------------------------


def test_load_previous_full_returns_none_for_missing_path(tmp_path):
    assert load_previous_full(tmp_path / "missing.json") is None


def test_load_previous_full_returns_none_for_none_path():
    assert load_previous_full(None) is None


def test_load_previous_full_loads_existing_json(tmp_path):
    path = tmp_path / "full.json"
    path.write_text(json.dumps({"tilesets": {}}))
    assert load_previous_full(path) == {"tilesets": {}}


# --- M2 (fix round 2): skipped keys, and the too-many-skipped threshold -------


def test_set_skipped_fills_in_skipped_and_the_true_count():
    full: dict = {}
    manifest.set_skipped(full, ["a", "b", "c"])
    assert full["skipped"] == ["a", "b", "c"]
    assert full["skipped_count"] == 3


def test_set_skipped_caps_the_shown_list_at_one_thousand_but_keeps_the_true_count():
    keys = [f"vector/cat/{i}/tilejson.json" for i in range(1_200)]
    full: dict = {}
    manifest.set_skipped(full, keys)
    assert len(full["skipped"]) == manifest.MAX_SKIPPED_KEYS_SHOWN
    assert full["skipped_count"] == 1_200


@pytest.mark.parametrize(
    ("skipped_count", "intended_total", "expected"),
    [
        pytest.param(0, 1000, False, id="none-skipped"),
        pytest.param(50, 100_000, False, id="fifty-is-not-more-than-fifty"),
        pytest.param(51, 100_000, True, id="fifty-one-trips-the-absolute-threshold"),
        pytest.param(2, 100, True, id="two-percent-trips-the-fraction-threshold"),
        pytest.param(1, 100, False, id="one-percent-is-not-more-than-one-percent"),
        pytest.param(0, 0, False, id="nothing-intended-never-trips"),
    ],
)
def test_too_many_skipped_thresholds(skipped_count, intended_total, expected):
    assert manifest.too_many_skipped(skipped_count, intended_total) is expected


# --- M3 (fix round 2): an unusable previous manifest is a clean exit-3 error --


def test_load_previous_full_raises_cleanly_for_unparseable_json(tmp_path):
    path = tmp_path / "full.json"
    path.write_text("{not json")
    with pytest.raises(UnusablePreviousManifestError, match=re.escape(str(path))):
        load_previous_full(path)


def test_checked_previous_full_raises_cleanly_for_a_json_array():
    with pytest.raises(UnusablePreviousManifestError, match="list"):
        checked_previous_full([{"tilesets": {}}])


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("a string", id="string"),
        pytest.param(42, id="int"),
        pytest.param(True, id="bool"),
        pytest.param(["a", "b"], id="list"),
    ],
)
def test_checked_previous_full_raises_cleanly_for_any_non_object_root(value):
    with pytest.raises(UnusablePreviousManifestError):
        checked_previous_full(value)


def test_checked_previous_full_still_accepts_none_as_no_previous_manifest():
    """``None`` means "there is no previous manifest" and must stay that
    way -- it is not the same thing as "the file exists but is unusable"."""
    assert checked_previous_full(None) == (None, [])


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
    document = json.loads(Path(CATALOGS_JSON).read_text())
    value = read_registry_generated(document)
    assert value == document["portolan_registry:generated"]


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
        "rasters": {},
        "styles": {},
        "basemaps": {},
        "warnings": [],
    }
    jsonschema.validate(full, schema)


@pytest.mark.parametrize("field", ["header", "version", "kind"])
def test_full_schema_rejects_a_tileset_with_null_header_version_or_kind(field):
    # Every WRITTEN tileset record has succeeded at least once (contracts.md
    # §7: a never-successful one is never written), so these three fields
    # are never null for a record that exists at all.
    schema = _load_schema("manifest-full.schema.json")
    record = dict(make_previous_record())
    record[field] = None
    full = {
        "schema": 1,
        "generated": NOW_ISO,
        "registry_generated": NOW_ISO,
        "catalogs": {},
        "tilesets": {"cat/col": record},
        "styles": {},
        "basemaps": {},
        "warnings": [],
    }
    with pytest.raises(jsonschema.ValidationError):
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


def test_gateway_schema_rejects_an_uppercase_version_token():
    # The Rust gateway compares `v` byte-for-byte against its own lowercase
    # computation; an uppercase token would 503 every tile for that archive.
    schema = _load_schema("manifest-gateway.schema.json")
    entry = gateway_entry(make_previous_record(version="abcdef012345"))
    gateway = {
        "schema": 1,
        "generated": NOW_ISO,
        "vector": {"cat/col": {**entry, "v": entry["v"].upper()}},
        "basemaps": {},
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(gateway, schema)


def test_build_tileset_record_from_a_successful_probe_always_validates_against_schema():
    # Review C2: the gap was that a tileset record built from a successful
    # probe was never checked against the project's own schemas before
    # this fix wave -- only a previously-written record was (via
    # checked_previous_full). A header with an out-of-range zoom can no
    # longer reach parse_header's caller (pmtiles.py bounds it), so this
    # pins that build_tileset_record's output, and its gateway_entry, are
    # schema-valid for every probe outcome the probe layer can now produce.
    full_schema = _load_schema("manifest-full.schema.json")
    tileset_schema = {**full_schema["$defs"]["tileset"], "$defs": full_schema["$defs"]}
    tileset_validator = jsonschema.Draft7Validator(tileset_schema)

    gateway_schema = _load_schema("manifest-gateway.schema.json")
    entry_schema = {**gateway_schema["$defs"]["entry"], "$defs": gateway_schema["$defs"]}
    entry_validator = jsonschema.Draft7Validator(entry_schema)

    candidate = make_candidate()
    probe = make_probe()
    record = build_tileset_record(candidate=candidate, previous=None, probe=probe, now=NOW_ISO)

    tileset_validator.validate(record)
    entry_validator.validate(gateway_entry(record))


# --- prepare_manifests: owned HTTP client is safe by default -------------------


def test_prepare_manifests_constructs_its_own_client_with_redirects_disabled(monkeypatch):
    captured: dict = {}
    real_async_client = httpx.AsyncClient

    class RecordingClient(real_async_client):
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(manifest.httpx, "AsyncClient", RecordingClient)

    async def run():
        # catalog_filter=set() selects no catalogs, so there are no
        # candidates and no real HTTP request is ever made -- this only
        # tests how the client is constructed.
        return await manifest.prepare_manifests(
            registry_parquet=COLLECTIONS_PARQUET,
            registry_catalogs=CATALOGS_JSON,
            previous_path=None,
            catalog_filter=set(),
            full_probe=False,
            probe_deadline_seconds=5.0,
            now=NOW,
        )

    asyncio.run(run())
    assert captured.get("follow_redirects") is False


# --- golden end-to-end build (mocked probes) ------------------------------------


def test_prepare_manifests_drops_a_tileset_with_a_naive_last_probed_without_crashing(tmp_path):
    # Review I4: a previous manifest's last_probed with no UTC offset used
    # to reach probe.needs_probe's `now - last_probed` and raise an
    # unhandled TypeError, aborting the whole run. _parseable_timestamp now
    # requires an aware timestamp, so contracts.md §6's own shape check
    # drops the record (with a warning) before that arithmetic, and the
    # tileset is simply re-probed fresh this run instead of crashing it.
    archive = build_archive(
        tile_type=TileType.MVT,
        metadata={"vector_layers": [{"id": "layer", "fields": {}, "minzoom": 0, "maxzoom": 5}]},
    )
    client = make_client(make_range_server(archive))

    async def run_first():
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

    first = asyncio.run(run_first())
    assert first.full["tilesets"], "fixture must produce at least one tileset"
    tileset_id, record = next(iter(first.full["tilesets"].items()))
    poisoned_full = dict(first.full)
    poisoned_full["tilesets"] = {
        **first.full["tilesets"],
        tileset_id: {**record, "last_probed": "2026-11-25T04:31:07"},  # no UTC offset
    }
    previous_path = tmp_path / "previous-full.json"
    previous_path.write_text(json.dumps(poisoned_full))
    client2 = make_client(make_range_server(archive))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=1),
                client=client2,
            )

    second = asyncio.run(run_second())  # must not raise

    jsonschema.validate(second.full, _load_schema("manifest-full.schema.json"))
    jsonschema.validate(second.gateway, _load_schema("manifest-gateway.schema.json"))
    assert any(
        tileset_id in w and "invalid record shape" in w and "dropped" in w
        for w in second.warnings
    )
    # Dropped, not carried forward: re-probed fresh this run rather than
    # keeping the (now-unparseable-as-aware) previous first_seen/last_probed.
    assert second.full["tilesets"][tileset_id]["first_seen"] != record["first_seen"]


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


# --- freshness checks (stale-archive brief): the live bug's regression test ---

# A single-archive collection from fixtures/README.md ("geoconnex/wwdh:usbr:rise"
# -- absolute pmtiles href) stood in for "the replaced archive".
REPLACED_HREF = "https://storage.googleapis.com/harvest-geoconnex-us/exports/pmtiles/wwdh:usbr:rise.pmtiles"
REPLACED_TILESET_ID = "geoconnex/wwdh:usbr:rise"


def _run_first_build(client: httpx.AsyncClient):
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

    return asyncio.run(run())


def _write_previous(tmp_path: Path, full: dict) -> Path:
    previous_path = tmp_path / "previous-full.json"
    previous_path.write_text(json.dumps(full))
    return previous_path


def test_prepare_manifests_notices_a_replaced_archive_within_the_seven_day_window(tmp_path):
    """The live bug (stale-archive-brief.md): a publisher replaces an
    archive underneath an unchanged manifest record, and the sync run less
    than 7 days later must still notice it -- via one HEAD, not by waiting
    out the incremental rule -- and write the NEW version, etag and size.
    """
    etag_v1, etag_v2 = '"e1"', '"e2"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )
    archive_v2 = build_archive(
        metadata={
            "vector_layers": [{"id": "layer-replaced", "fields": {}, "minzoom": 0, "maxzoom": 5}]
        }
    )
    assert len(archive_v1) != len(archive_v2)  # the bug report: 1.56 GB instead of 1.35 GB

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    first_record = first.full["tilesets"][REPLACED_TILESET_ID]
    assert first_record["href"] == REPLACED_HREF
    assert first_record["etag"] == etag_v1
    assert first_record["size"] == len(archive_v1)
    previous_path = _write_previous(tmp_path, first.full)

    head_calls: list[str] = []
    get_calls: list[str] = []
    range_server_v2 = make_range_server(archive_v2, etag=etag_v2, last_modified=last_modified)

    def build2_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "HEAD":
            head_calls.append(url)
            if url == REPLACED_HREF:
                return httpx.Response(
                    200,
                    headers={
                        "ETag": etag_v2,
                        "Last-Modified": last_modified,
                        "Content-Length": str(len(archive_v2)),
                    },
                )
            return httpx.Response(
                200,
                headers={
                    "ETag": etag_v1,
                    "Last-Modified": last_modified,
                    "Content-Length": str(len(archive_v1)),
                },
            )
        get_calls.append(url)
        assert url == REPLACED_HREF, (
            f"unexpected ranged GET for {url!r}: an unchanged archive must never get one"
        )
        return range_server_v2(request)

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),  # well inside the 7-day window
                client=client2,
            )

    second = asyncio.run(run_second())

    # Every archive got exactly one HEAD, and the replaced one additionally
    # got exactly one ranged GET (its full probe) -- no other archive was
    # ever read beyond that single HEAD.
    assert len(head_calls) == len(first.full["tilesets"])
    assert len(set(head_calls)) == len(head_calls)  # no href HEAD-checked twice
    assert get_calls == [REPLACED_HREF]

    second_record = second.full["tilesets"][REPLACED_TILESET_ID]
    assert second_record["etag"] == etag_v2
    assert second_record["size"] == len(archive_v2)
    assert second_record["version"] != first_record["version"]
    assert second_record["last_probed"] == manifest.iso_z(NOW + timedelta(hours=6))
    assert second_record["status"] == "ok"

    # Every other tileset is carried forward byte-for-byte, including its
    # unchanged last_probed -- exactly as a skipped archive is today.
    for tileset_id, record in first.full["tilesets"].items():
        if tileset_id == REPLACED_TILESET_ID:
            continue
        assert second.full["tilesets"][tileset_id] == record

    assert second.freshness.changed == 1
    assert second.freshness.unchanged == len(first.full["tilesets"]) - 1
    assert second.freshness.inconclusive_or_failed == 0
    assert second.freshness.not_completed == 0


# --- Source Cooperative mirror-lookup brief, item 3: forced re-evaluation ----


def test_prepare_manifests_forces_a_full_probe_for_a_tileset_still_on_the_source_coop_proxy(
    tmp_path,
):
    """A tileset whose previous manifest's read_url still starts with the
    Source Cooperative proxy must get a full probe this run -- even well
    inside the 7-day window -- so the ~74 affected archives can pick up a
    direct URL on THIS run instead of waiting out the week.
    """
    etag = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )
    client1 = make_client(make_range_server(archive, etag=etag, last_modified=last_modified))
    first = _run_first_build(client1)
    previous_full = json.loads(json.dumps(first.full))
    # Simulate: this tileset was previously served through the Source
    # Cooperative proxy (its read_url was never rewritten to a direct URL).
    previous_full["tilesets"][REPLACED_TILESET_ID]["read_url"] = (
        "https://data.source.coop/someone/thing/old.pmtiles"
    )
    previous_path = _write_previous(tmp_path, previous_full)

    head_calls: list[str] = []
    get_calls: list[str] = []

    def build2_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "HEAD":
            head_calls.append(url)
            return httpx.Response(
                200,
                headers={
                    "ETag": etag,
                    "Last-Modified": last_modified,
                    "Content-Length": str(len(archive)),
                },
            )
        get_calls.append(url)
        assert url == REPLACED_HREF, (
            f"unexpected ranged GET for {url!r}: only the forced re-evaluation "
            "target should ever get a full probe this run"
        )
        return make_range_server(archive, etag=etag, last_modified=last_modified)(request)

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),  # well inside the 7-day window
                client=client2,
            )

    second = asyncio.run(run_second())

    assert get_calls == [REPLACED_HREF]
    # every OTHER archive got only the cheap HEAD freshness check -- the
    # forced tileset is not among them (it went straight to a full probe).
    assert REPLACED_HREF not in head_calls
    assert len(head_calls) == len(first.full["tilesets"]) - 1

    second_record = second.full["tilesets"][REPLACED_TILESET_ID]
    # the forced full probe found no direct-URL candidate at all (no
    # mirror_lookup wired through this test's bare client calls, and this
    # href isn't a data.source.coop URL to begin with) -- it must still end
    # at a working read_url: the real href, not the stale proxy guess.
    assert second_record["read_url"] == REPLACED_HREF
    assert second_record["status"] == "ok"
    # a forced re-evaluation is a full probe, never counted as a freshness
    # check (it never went through check_freshness at all).
    assert second.freshness.unchanged == len(first.full["tilesets"]) - 1
    assert second.freshness.changed == 0
    assert second.freshness.inconclusive_or_failed == 0


def test_prepare_manifests_does_not_force_a_probe_for_a_tileset_already_on_a_direct_url(
    tmp_path,
):
    """A tileset already on a direct URL (an earlier run already rewrote
    read_url away from the proxy) must not be forced into a full probe --
    it keeps the ordinary 7-day/freshness-check cadence like any other
    archive (task brief: "must not cause re-probes of tilesets already on
    a direct URL").
    """
    etag = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )
    client1 = make_client(make_range_server(archive, etag=etag, last_modified=last_modified))
    first = _run_first_build(client1)
    previous_full = json.loads(json.dumps(first.full))
    already_direct_url = (
        "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/"
        "someone/thing/already-direct.pmtiles"
    )
    previous_full["tilesets"][REPLACED_TILESET_ID]["read_url"] = already_direct_url
    previous_path = _write_previous(tmp_path, previous_full)

    head_calls: list[str] = []

    def build2_handler(request: httpx.Request) -> httpx.Response:
        if request.method != "HEAD":
            raise AssertionError(
                f"unexpected ranged GET for {request.url!r}: already on a direct URL, "
                "well inside the 7-day window -- must not be force-probed"
            )
        head_calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={
                "ETag": etag,
                "Last-Modified": last_modified,
                "Content-Length": str(len(archive)),
            },
        )

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())

    assert len(head_calls) == len(first.full["tilesets"])
    second_record = second.full["tilesets"][REPLACED_TILESET_ID]
    assert second_record["read_url"] == already_direct_url  # carried forward, untouched
    assert second.freshness.unchanged == len(first.full["tilesets"])


def test_still_on_source_coop_proxy_true_for_the_proxy_prefix():
    assert manifest._still_on_source_coop_proxy(
        {"read_url": "https://data.source.coop/someone/thing/file.pmtiles"}
    )


def test_still_on_source_coop_proxy_false_for_a_direct_url():
    assert not manifest._still_on_source_coop_proxy(
        {"read_url": "https://s3.eu-central-1.amazonaws.com/bucket/file.pmtiles"}
    )


def test_still_on_source_coop_proxy_false_for_a_non_string_read_url():
    assert not manifest._still_on_source_coop_proxy({"read_url": None})


# --- review round 1, item 3: PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP off-switch ---


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "True"])
def test_sourcecoop_lookup_disabled_true_values(monkeypatch, value):
    monkeypatch.setenv("PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP", value)
    assert manifest._sourcecoop_lookup_disabled() is True


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "", "yes"])
def test_sourcecoop_lookup_disabled_false_values(monkeypatch, value):
    monkeypatch.setenv("PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP", value)
    assert manifest._sourcecoop_lookup_disabled() is False


def test_sourcecoop_lookup_disabled_false_when_unset(monkeypatch):
    monkeypatch.delenv("PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP", raising=False)
    assert manifest._sourcecoop_lookup_disabled() is False


def test_prepare_manifests_env_var_disables_lookup_and_the_forced_reprobe(tmp_path, monkeypatch):
    """With the off-switch set, a tileset still on the Source Cooperative
    proxy must NOT be forced into a full probe (the forcing would have no
    effect anyway, since the lookup that could move it off the proxy is
    disabled too) -- it gets exactly the ordinary HEAD freshness check,
    same as before this whole feature existed.
    """
    monkeypatch.setenv("PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP", "1")
    etag = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )
    client1 = make_client(make_range_server(archive, etag=etag, last_modified=last_modified))
    first = _run_first_build(client1)
    previous_full = json.loads(json.dumps(first.full))
    previous_full["tilesets"][REPLACED_TILESET_ID]["read_url"] = (
        "https://data.source.coop/someone/thing/old.pmtiles"
    )
    previous_path = _write_previous(tmp_path, previous_full)

    head_calls: list[str] = []
    get_calls: list[str] = []

    def build2_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            head_calls.append(str(request.url))
        else:
            get_calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={
                "ETag": etag,
                "Last-Modified": last_modified,
                "Content-Length": str(len(archive)),
            },
        )

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())

    # the forced re-evaluation must not happen with the lookup disabled:
    # every archive, including the one still on the proxy, gets only the
    # ordinary cheap HEAD freshness check -- no ranged GET at all.
    assert get_calls == []
    assert len(head_calls) == len(first.full["tilesets"])

    second_record = second.full["tilesets"][REPLACED_TILESET_ID]
    assert second_record["read_url"] == "https://data.source.coop/someone/thing/old.pmtiles"
    assert second.freshness.unchanged == len(first.full["tilesets"])
    assert second.source_coop == probe.SourceCoopSummary()


def test_prepare_manifests_no_freshness_check_restores_pre_fix_behavior(tmp_path):
    """``--no-freshness-check`` (stale-archive brief, point 4): no HEAD is
    ever sent, and a replaced archive within the 7-day window is carried
    forward unchanged -- today's (buggy, by design under this flag)
    behaviour, kept for emergencies and tests."""
    etag_v1 = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    previous_path = _write_previous(tmp_path, first.full)

    calls: list[str] = []

    def build2_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise AssertionError("no request of any kind should be made when nothing needs probing")

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
                no_freshness_check=True,
            )

    second = asyncio.run(run_second())

    assert calls == []
    assert second.full["tilesets"] == first.full["tilesets"]
    assert second.freshness.unchanged == 0
    assert second.freshness.changed == 0
    assert second.freshness.inconclusive_or_failed == 0
    assert second.freshness.not_completed == 0


def test_prepare_manifests_full_probe_sends_no_heads(tmp_path):
    """``--full-probe`` (stale-archive brief, point 4) is unchanged:
    everything is fully probed and no HEAD is ever sent."""
    etag_v1 = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    previous_path = _write_previous(tmp_path, first.full)

    head_calls: list[str] = []
    range_server = make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified)

    def build2_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            head_calls.append(str(request.url))
            return httpx.Response(200)
        return range_server(request)

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=True,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())

    assert head_calls == []
    assert all(r["status"] == "ok" for r in second.full["tilesets"].values())
    assert second.freshness.unchanged == 0
    assert second.freshness.changed == 0
    assert second.freshness.inconclusive_or_failed == 0
    assert second.freshness.not_completed == 0


def test_prepare_manifests_changed_archive_whose_reprobe_fails_carries_forward_per_section_7(
    tmp_path,
):
    """Review fix round 1, I1: a freshness check that correctly says
    CHANGED does not mean the new archive is usable. When the triggered
    full probe itself FAILS (here: the host answers every ranged GET with
    503), contracts.md §7's ordinary failed-probe rule applies exactly as
    it would for any other failed probe: `version`/`etag`/`last_modified`/
    `size`/`header`/`vector_layers` stay at the OLD (good) values,
    `last_ok` is untouched, `last_probed` moves to this run, `fail_count`
    goes from 0 to 1 (status unchanged -- below the degraded threshold),
    and `fail_reason` names the failure. This is a regression test: it
    may already pass against the code as it stands (the freshness check
    only decides WHETHER to re-probe; what happens on a failed re-probe
    was already correct via the existing `build_tileset_record` failure
    branch) -- it exists to keep it that way.
    """
    etag_v1, etag_v2 = '"e1"', '"e2"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    first_record = first.full["tilesets"][REPLACED_TILESET_ID]
    assert first_record["fail_count"] == 0
    previous_path = _write_previous(tmp_path, first.full)

    def build2_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "HEAD":
            if url == REPLACED_HREF:
                return httpx.Response(
                    200, headers={"ETag": etag_v2, "Last-Modified": last_modified}
                )
            return httpx.Response(
                200,
                headers={
                    "ETag": etag_v1,
                    "Last-Modified": last_modified,
                    "Content-Length": str(len(archive_v1)),
                },
            )
        assert url == REPLACED_HREF, f"unexpected ranged GET for {url!r}"
        # Retry-After: 0 keeps the probe's own retry loop from sleeping for
        # real; after MAX_ATTEMPTS the probe fails with "unexpected status
        # 503" -- not a deadline issue, an ordinary probe failure.
        return httpx.Response(503, headers={"Retry-After": "0"})

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())
    second_record = second.full["tilesets"][REPLACED_TILESET_ID]

    # The old, good values are carried forward -- never the new etag the
    # HEAD reported, since the probe that would have confirmed it failed.
    assert second_record["version"] == first_record["version"]
    assert second_record["etag"] == first_record["etag"]
    assert second_record["last_modified"] == first_record["last_modified"]
    assert second_record["size"] == first_record["size"]
    assert second_record["header"] == first_record["header"]
    assert second_record["vector_layers"] == first_record["vector_layers"]
    assert second_record["last_ok"] == first_record["last_ok"]
    # ...but last_probed and fail_count do move, per contracts.md §7.
    assert second_record["last_probed"] == manifest.iso_z(NOW + timedelta(hours=6))
    assert second_record["fail_count"] == 1
    assert second_record["fail_reason"] == "unexpected status 503"
    assert second_record["status"] == "ok"  # fail_count 1 < 3: not yet degraded

    # A freshness-triggered re-probe that fails for a REAL reason (not the
    # deadline) is counted as the "changed" classification that triggered
    # it -- never moved into not_completed, which is deadline-only (I3).
    assert second.freshness.changed == 1
    assert second.freshness.not_completed == 0


def test_prepare_manifests_host_with_no_head_validators_is_probed_every_run(tmp_path):
    """Review fix round 1, I2(a): a host that answers HEAD with none of
    ETag, Last-Modified or Content-Length gives compare_freshness nothing
    comparable -- INCONCLUSIVE -- so the archive is fully probed this run
    (and will be every run, since the host never changes), counted as
    inconclusive_or_failed, never as a probe failure on the HEAD alone."""
    no_validator_id = "catalog/imh"
    no_validator_href = "https://utrecht.blob.core.windows.net/catalog/imh/imh.pmtiles"
    etag_v1 = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    assert no_validator_id in first.full["tilesets"]
    previous_path = _write_previous(tmp_path, first.full)

    get_calls: list[str] = []
    range_server = make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified)

    def build2_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "HEAD":
            if url == no_validator_href:
                return httpx.Response(200)  # no ETag, no Last-Modified, no Content-Length
            return httpx.Response(
                200,
                headers={
                    "ETag": etag_v1,
                    "Last-Modified": last_modified,
                    "Content-Length": str(len(archive_v1)),
                },
            )
        get_calls.append(url)
        assert url == no_validator_href, f"unexpected ranged GET for {url!r}"
        return range_server(request)

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())

    assert get_calls == [no_validator_href]
    record = second.full["tilesets"][no_validator_id]
    assert record["fail_count"] == 0  # the full probe succeeded
    assert record["status"] == "ok"
    assert record["last_probed"] == manifest.iso_z(NOW + timedelta(hours=6))
    assert second.freshness.inconclusive_or_failed == 1
    assert second.freshness.changed == 0
    assert second.freshness.not_completed == 0
    assert second.freshness.unchanged == len(first.full["tilesets"]) - 1


def test_prepare_manifests_head_405_is_probed_but_never_itself_a_failure(tmp_path):
    """Review fix round 1, I2(b): a HEAD answered 405 is INCONCLUSIVE (any
    non-2xx status), so the archive is fully probed this run -- and that
    405 never counts as, or causes, a probe failure by itself: when the
    full probe it triggers succeeds, fail_count resets to 0 exactly as any
    other successful probe, with no trace of the HEAD's own 405."""
    target_id = "catalog/overig"
    target_href = "https://utrecht.blob.core.windows.net/catalog/overig/overig.pmtiles"
    etag_v1 = '"e1"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    assert target_id in first.full["tilesets"]
    first_record = first.full["tilesets"][target_id]
    previous_path = _write_previous(tmp_path, first.full)

    get_calls: list[str] = []
    range_server = make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified)

    def build2_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "HEAD":
            if url == target_href:
                return httpx.Response(405)
            return httpx.Response(
                200,
                headers={
                    "ETag": etag_v1,
                    "Last-Modified": last_modified,
                    "Content-Length": str(len(archive_v1)),
                },
            )
        get_calls.append(url)
        assert url == target_href, f"unexpected ranged GET for {url!r}"
        return range_server(request)

    client2 = make_client(_ignoring_raster_probes(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())

    assert get_calls == [target_href]
    record = second.full["tilesets"][target_id]
    assert record["fail_count"] == 0
    assert record["status"] == "ok"
    assert record["version"] == first_record["version"]
    assert record["last_ok"] == manifest.iso_z(NOW + timedelta(hours=6))
    assert second.freshness.inconclusive_or_failed == 1
    assert second.freshness.changed == 0
    assert second.freshness.not_completed == 0


def test_prepare_manifests_second_phase_deadline_carries_forward_unchanged_and_is_not_a_failure(
    tmp_path,
):
    """Review fix round 1, I3 ruling: a CHANGED archive whose triggered
    re-probe is itself cut off by the shared wall-clock deadline is NOT a
    probe failure -- the record is carried forward byte-for-byte (fail_count
    included), never touched, and counted in the renamed fourth summary
    number (not_completed) rather than in `changed`."""
    etag_v1, etag_v2 = '"e1"', '"e2"'
    last_modified = "Mon, 01 Jan 2026 00:00:00 GMT"
    archive_v1 = build_archive(
        metadata={"vector_layers": [{"id": "layer1", "fields": {}, "minzoom": 0, "maxzoom": 5}]}
    )

    client1 = make_client(make_range_server(archive_v1, etag=etag_v1, last_modified=last_modified))
    first = _run_first_build(client1)
    first_record = first.full["tilesets"][REPLACED_TILESET_ID]
    previous_path = _write_previous(tmp_path, first.full)

    async def build2_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "HEAD":
            if url == REPLACED_HREF:
                return httpx.Response(
                    200, headers={"ETag": etag_v2, "Last-Modified": last_modified}
                )
            return httpx.Response(
                200,
                headers={
                    "ETag": etag_v1,
                    "Last-Modified": last_modified,
                    "Content-Length": str(len(archive_v1)),
                },
            )
        assert url == REPLACED_HREF
        await asyncio.sleep(1.0)  # far longer than the tiny deadline below
        return httpx.Response(200, content=b"irrelevant")

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(build2_handler))

    async def run_second():
        async with client2:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=previous_path,
                catalog_filter=None,
                full_probe=False,
                # Generous enough for every HEAD (all instant mock
                # responses) but far too little for the one GET that
                # sleeps a full second.
                probe_deadline_seconds=0.3,
                now=NOW + timedelta(hours=6),
                client=client2,
            )

    second = asyncio.run(run_second())
    second_record = second.full["tilesets"][REPLACED_TILESET_ID]

    assert second_record == first_record  # untouched, including fail_count and last_probed
    assert second.freshness.changed == 0
    assert second.freshness.inconclusive_or_failed == 0
    assert second.freshness.not_completed >= 1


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


def test_assemble_manifests_warns_about_dropped_vector_layers():
    # review fix round 3, item 1b: a nonzero ProbeOutcome.vector_layers_dropped
    # becomes a run-level warning naming the tileset and the count, never a
    # probe failure.
    candidate = make_candidate()
    probe_outcome = make_probe(vector_layers_dropped=3)
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[candidate],
        previous_full=None,
        outcomes={candidate.href: probe_outcome},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert result.full["tilesets"]["cat/col"]["status"] == "ok"
    assert any(
        "cat/col" in warning and "3" in warning and "vector_layers" in warning
        for warning in result.warnings
    ), result.warnings


def test_assemble_manifests_no_warning_when_nothing_dropped():
    candidate = make_candidate()
    probe_outcome = make_probe(vector_layers_dropped=0)
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[candidate],
        previous_full=None,
        outcomes={candidate.href: probe_outcome},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert result.warnings == []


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


# --- a never-successfully-probed tileset is never written (contracts.md §7) ---


def test_assemble_manifests_excludes_a_brand_new_tileset_whose_first_probe_fails():
    candidate = make_candidate(catalog="cat", collection_id="col", href="https://x/new.pmtiles")
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[candidate],
        previous_full=None,
        outcomes={
            "https://x/new.pmtiles": make_probe(
                href="https://x/new.pmtiles",
                read_url="https://x/new.pmtiles",
                ok=False,
                fail_reason="connection refused",
                header=None,
                version=None,
                vector_layers=None,
            )
        },
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert result.full["tilesets"] == {}
    assert result.gateway["vector"] == {}
    assert len(result.full["warnings"]) == 1
    warning = result.full["warnings"][0]
    assert "cat" in warning and "col" in warning
    assert "cat/col" in warning  # the ID it would have had
    assert "connection refused" in warning
    # Its ID is not reserved: nothing in full.json's tilesets maps to it.
    assert previous_ids_mapping(result.full) == {}


def test_assemble_manifests_never_successful_candidate_does_not_trip_the_breaker():
    # 50 previous tilesets, all unchanged this run, plus one brand-new
    # candidate whose first probe fails. The brand-new one must not count
    # as "changed or removed" -- it was never part of the previous manifest.
    previous_tilesets = {
        f"t{i}": make_previous_record(
            status="ok", collection_id=f"col-{i}", href=f"https://x/{i}.pmtiles"
        )
        for i in range(50)
    }
    previous_full = {"tilesets": previous_tilesets, "catalogs": {}}
    candidates = [
        make_candidate(catalog="cat", collection_id=f"col-{i}", href=f"https://x/{i}.pmtiles")
        for i in range(50)
    ]
    candidates.append(
        make_candidate(catalog="cat", collection_id="brand-new", href="https://x/n.pmtiles")
    )
    outcomes = {
        f"https://x/{i}.pmtiles": make_probe(
            href=f"https://x/{i}.pmtiles", read_url=f"https://x/{i}.pmtiles"
        )
        for i in range(50)
    }
    outcomes["https://x/n.pmtiles"] = make_probe(
        href="https://x/n.pmtiles",
        read_url="https://x/n.pmtiles",
        ok=False,
        fail_reason="boom",
        header=None,
        version=None,
        vector_layers=None,
    )

    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=candidates,
        previous_full=previous_full,
        outcomes=outcomes,
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert result.breaker.tripped is False
    assert result.breaker.changed_or_removed == 0
    assert result.breaker.removed == 0
    assert "cat/brand-new" not in result.full["tilesets"]
    assert len(result.full["tilesets"]) == 50


# --- prepare_manifests: sources/ merge (task 7) ---------------------------------

EXTRA_TILESETS_YAML = """\
kind: tilesets
title: Cool Maps
catalog_url: https://example.com/coolmaps/catalog.json
added_by: alice
added: "2026-11-20"
reason: "a reason that is at least twenty characters long"
tilesets:
  - id: roads
    kind: vector
    href: https://example.com/a.pmtiles
"""


def test_prepare_manifests_merges_an_extra_tilesets_source(tmp_path):
    archive = build_archive(metadata={"vector_layers": []})
    client = make_client(make_range_server(archive))

    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    (sources_dir / "extra" / "coolmaps.yaml").write_text(EXTRA_TILESETS_YAML)

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter={"x-coolmaps"},
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
                sources_dir=sources_dir,
            )

    result = asyncio.run(run())
    assert "x-coolmaps/roads" in result.full["tilesets"]
    assert result.full["catalogs"]["x-coolmaps"]["source"] == "extra"
    assert "x-coolmaps/roads" in result.gateway["vector"]


def test_prepare_manifests_applies_deny_from_sources_dir(tmp_path):
    archive = build_archive(metadata={"vector_layers": []})
    client = make_client(make_range_server(archive))

    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    (sources_dir / "extra" / "coolmaps.yaml").write_text(EXTRA_TILESETS_YAML)
    (sources_dir / "deny.yaml").write_text(
        'catalogs:\n  - id: x-coolmaps\n    reason: "test deny"\n    added: "2026-11-20"\n'
    )

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter={"x-coolmaps"},
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
                sources_dir=sources_dir,
            )

    result = asyncio.run(run())
    assert "x-coolmaps" not in result.full["catalogs"]
    assert not any(tid.startswith("x-coolmaps/") for tid in result.full["tilesets"])


def test_prepare_manifests_applies_overrides_from_sources_dir(tmp_path):
    archive = build_archive(metadata={"vector_layers": []})
    client = make_client(make_range_server(archive))

    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    (sources_dir / "extra" / "coolmaps.yaml").write_text(EXTRA_TILESETS_YAML)
    (sources_dir / "overrides.yaml").write_text(
        "tilesets:\n  x-coolmaps/roads:\n    title: Nicer Title\n"
    )

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter={"x-coolmaps"},
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
                sources_dir=sources_dir,
            )

    result = asyncio.run(run())
    assert result.full["tilesets"]["x-coolmaps/roads"]["title"] == "Nicer Title"


def test_prepare_manifests_shares_one_limiter_between_probing_and_overrides(tmp_path, monkeypatch):
    # Fix round 1, item 7: apply_overrides must reuse the run's own
    # limiter instead of constructing a fresh one.
    from portolan_tiles_sync import probe as probe_mod

    construct_count = {"n": 0}
    real_limiter_cls = probe_mod.Limiter

    class CountingLimiter(real_limiter_cls):
        def __init__(self, *args, **kwargs):
            construct_count["n"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(probe_mod, "Limiter", CountingLimiter)

    archive = build_archive(metadata={"vector_layers": []})
    client = make_client(make_range_server(archive))

    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    (sources_dir / "extra" / "coolmaps.yaml").write_text(EXTRA_TILESETS_YAML)
    (sources_dir / "overrides.yaml").write_text(
        "tilesets:\n  x-coolmaps/roads:\n    title: Nicer Title\n"
    )

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter={"x-coolmaps"},
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
                sources_dir=sources_dir,
            )

    asyncio.run(run())
    assert construct_count["n"] == 1


def test_prepare_manifests_without_sources_dir_is_unaffected(tmp_path):
    # sources_dir defaults to None: no sources/ directory is ever touched,
    # and behaviour is identical to before task 7 (regression guard).
    archive = build_archive(metadata={"vector_layers": []})
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter=set(),
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
            )

    result = asyncio.run(run())
    assert result.full["tilesets"] == {}
    assert result.full["catalogs"] == {}


# --- per-record budgets (review fix round 5, ruling 3) --------------------
#
# Every list in a record is bounded on its own, but nothing bounded the
# record as a whole, and manifest/full.json bypasses documents.py's net
# entirely: the reviewer measured a 201MB full.json from 200 hostile
# tilesets. A record that does not fit is shrunk deterministically.


def _huge_layers(count: int, *, fields: int = 20, id_length: int = 200) -> list[dict]:
    return [
        {
            "id": f"{i:05d}" + "L" * id_length,
            "description": "D" * 500,
            "fields": {f"{j:04d}" + "k" * 60: "v" * 60 for j in range(fields)},
        }
        for i in range(count)
    ]


def test_bound_tileset_record_leaves_a_well_behaved_record_untouched():
    record = make_previous_record()
    bounded, note = manifest.bound_tileset_record("cat/col", record)
    assert bounded == record
    assert note is None


def test_bound_tileset_record_shrinks_an_oversized_record_to_the_budget():
    record = make_previous_record()
    record["vector_layers"] = _huge_layers(600)
    assert len(json.dumps(record)) > manifest.MAX_TILESET_RECORD_BYTES
    bounded, note = manifest.bound_tileset_record("cat/col", record)
    assert len(json.dumps(bounded)) <= manifest.MAX_TILESET_RECORD_BYTES
    assert note is not None
    assert "cat/col" in note


def test_bound_tileset_record_drops_fields_before_descriptions_and_layers():
    record = make_previous_record()
    record["vector_layers"] = _huge_layers(300)
    bounded, _note = manifest.bound_tileset_record("cat/col", record)
    layers = bounded["vector_layers"]
    # nothing was dropped from the end before fields were given up: the
    # first layer keeps its fields, the last has lost them, and every id
    # is still there.
    assert len(layers) == 300
    assert "fields" in layers[0]
    assert "fields" not in layers[-1]
    assert [layer["id"] for layer in layers] == [
        layer["id"] for layer in record["vector_layers"]
    ]


def test_bound_tileset_record_drops_layers_only_as_a_last_resort():
    record = make_previous_record()
    record["vector_layers"] = _huge_layers(3000, fields=0, id_length=200)
    bounded, _note = manifest.bound_tileset_record("cat/col", record)
    layers = bounded["vector_layers"]
    assert 0 < len(layers) < 3000
    assert all("fields" not in layer for layer in layers)
    assert all("description" not in layer for layer in layers)
    assert len(json.dumps(bounded)) <= manifest.MAX_TILESET_RECORD_BYTES


def test_bound_tileset_record_is_deterministic():
    first_record = make_previous_record()
    first_record["vector_layers"] = _huge_layers(600)
    second_record = make_previous_record()
    second_record["vector_layers"] = _huge_layers(600)
    first, first_note = manifest.bound_tileset_record("cat/col", first_record)
    second, second_note = manifest.bound_tileset_record("cat/col", second_record)
    assert first == second
    assert first_note == second_note


def test_bound_style_record_cuts_notes_to_its_budget():
    record = {
        "tileset_ids": ["cat/col"],
        "source_href": "https://example.com/style.json",
        "title": "A style",
        "is_default": True,
        "result": "ok_with_notes",
        "notes": ["n" * 1000 for _ in range(200)],
    }
    bounded, note = manifest.bound_style_record("cat/col/default", record)
    assert len(json.dumps(bounded)) <= manifest.MAX_STYLE_RECORD_BYTES
    assert note is not None and "cat/col/default" in note
    assert 0 < len(bounded["notes"]) < 200
    # the fields a client needs are untouched.
    assert bounded["result"] == "ok_with_notes"
    assert bounded["tileset_ids"] == ["cat/col"]


def test_bound_catalog_record_shrinks_to_its_budget():
    record = {
        "title": "T" * 5000,
        "source": "registry",
        "catalog_url": "https://example.org/catalog.json",
        "stac_valid": True,
        "tileset_count": 3,
        "warnings": ["w" * 2000 for _ in range(50)],
    }
    bounded, note = manifest.bound_catalog_record("cat", record)
    assert len(json.dumps(bounded)) <= manifest.MAX_CATALOG_RECORD_BYTES
    assert note is not None and "cat" in note
    assert bounded["tileset_count"] == 3
    assert bounded["catalog_url"] == "https://example.org/catalog.json"


def test_assemble_manifests_bounds_every_record_and_warns_once_per_tileset():
    candidate = make_candidate()
    probe = make_probe(vector_layers=_huge_layers(600))
    result = manifest.assemble_manifests(
        all_catalogs=[
            Catalog(
                id="cat",
                title="Cat",
                href=None,
                status="valid",
                deprecated=False,
                stac_valid=True,
            )
        ],
        candidates=[candidate],
        previous_full=None,
        outcomes={candidate.href: probe},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_ISO,
        crawl_warnings=[],
        registry_generated=None,
    )
    record = next(iter(result.full["tilesets"].values()))
    assert len(json.dumps(record)) <= manifest.MAX_TILESET_RECORD_BYTES
    shrink_warnings = [w for w in result.warnings if "record" in w and "shrunk" in w]
    assert len(shrink_warnings) == 1


def test_oversized_manifest_warning():
    # review fix round 5, ruling 7: the manifests are the authorities and are
    # never truncated, but an outsized one is reported.
    assert manifest.oversized_manifest_warning("manifest/full.json", 1000) is None
    warning = manifest.oversized_manifest_warning(
        "manifest/full.json", manifest.MANIFEST_ADVISORY_BYTES + 1
    )
    assert warning is not None
    assert "manifest/full.json" in warning
    assert str(manifest.MANIFEST_ADVISORY_BYTES + 1) in warning
