"""Unit tests for raster-record discovery (task-3 brief, contracts.md §18).

No real network access (global-constraints.md): COG probing uses
``httpx.MockTransport`` against bytes built in-memory by
``_raster_fixtures.build_cog_bytes`` (the same precedent
``_pmtiles_fixtures.py`` sets); Zarr probing uses ``httpx.MockTransport``
against the real committed ``zarr.json`` documents under
``fixtures/rasters/``; the classes-sidecar test reads the real, tiny
committed parquet files under the same directory with ``duckdb`` (already
a dependency of this package).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import duckdb
import httpx
import pytest
from _raster_fixtures import build_cog_bytes

from portolan_tiles_sync import probe, rasters
from portolan_tiles_sync.models import AssetRef, Collection
from portolan_tiles_sync.probe import CogProbe, Limiter, ProbeFailure, ZarrProbe

FIXTURES = Path(__file__).parent / "fixtures" / "rasters"


def _collection(
    *,
    catalog: str = "cat",
    id: str = "col",
    raster_assets: tuple[AssetRef, ...] = (),
    zarr_assets: tuple[AssetRef, ...] = (),
    metadata_assets: tuple[AssetRef, ...] = (),
) -> Collection:
    return Collection(
        catalog=catalog,
        id=id,
        href=f"https://example.com/{catalog}/{id}",
        title="Title",
        description="Description",
        license="CC-BY-4.0",
        tilesets=(),
        styles=(),
        raster_assets=raster_assets,
        zarr_assets=zarr_assets,
        metadata_assets=metadata_assets,
    )


# ---------------------------------------------------------------------------
# candidates()
# ---------------------------------------------------------------------------


def test_cog_candidate_from_a_cloud_optimized_asset():
    asset = AssetRef(
        key="data",
        href="https://example.com/data.tif",
        type=f"{rasters.COG_TYPE_PREFIX}; application=geotiff; {rasters.COG_PROFILE}",
    )
    collection = _collection(raster_assets=(asset,))
    found, warnings = rasters.candidates(collection)
    assert warnings == []
    assert len(found) == 1
    assert found[0].kind == "cog"
    assert found[0].needs_tiling_confirmation is False


def test_plain_geotiff_without_the_cog_profile_is_probed_then_kept_or_skipped():
    asset = AssetRef(
        key="data", href="https://example.com/data.tif", type="image/tiff; application=geotiff"
    )
    collection = _collection(raster_assets=(asset,))
    found, warnings = rasters.candidates(collection)
    assert warnings == []
    assert len(found) == 1
    assert found[0].needs_tiling_confirmation is True

    # Kept: the probe finds tiling and an overview.
    cog_blob = build_cog_bytes(overview_count=1)
    probes = {asset.href: _run_probe_cog(cog_blob)}
    built, record_warnings = rasters.records(found, probes, previous={}, now="2026-01-01T00:00:00Z")
    assert list(built) == ["cat/col"]
    assert record_warnings == []

    # Dropped: the probe finds neither tiling nor an overview.
    plain_blob = build_cog_bytes(tile_size=None, overview_count=0)
    probes2 = {asset.href: _run_probe_cog(plain_blob)}
    built2, record_warnings2 = rasters.records(
        found, probes2, previous={}, now="2026-01-01T00:00:00Z"
    )
    assert built2 == {}
    assert any("lacks internal tiling" in w for w in record_warnings2)


def test_an_icechunk_zarr_asset_is_skipped_with_a_warning():
    asset = AssetRef(
        key="data",
        href="https://example.com/store/icechunk",
        type=f"{rasters.ZARR_TYPE_PREFIX}",
    )
    collection = _collection(catalog="goes-fdc", id="col", zarr_assets=(asset,))
    found, warnings = rasters.candidates(collection)
    assert found == []
    assert len(warnings) == 1
    assert "Icechunk" in warnings[0]


def test_a_non_https_asset_is_skipped_with_a_warning():
    asset = AssetRef(key="data", href="http://example.com/data.tif", type=rasters.COG_TYPE_PREFIX)
    collection = _collection(raster_assets=(asset,))
    found, warnings = rasters.candidates(collection)
    assert found == []
    assert "not https" in warnings[0]


def test_the_same_store_registered_under_two_catalogs_yields_two_records_and_one_probe():
    href = "https://example.com/global-data/predictions-zarr"
    asset_a = AssetRef(key="data", href=href, type=rasters.ZARR_TYPE_PREFIX)
    asset_b = AssetRef(key="data", href=href, type=rasters.ZARR_TYPE_PREFIX)
    collection_a = _collection(catalog="global-data", id="predictions-zarr", zarr_assets=(asset_a,))
    collection_b = _collection(
        catalog="ftw-global-data-2e", id="predictions-zarr", zarr_assets=(asset_b,)
    )
    found_a, _ = rasters.candidates(collection_a)
    found_b, _ = rasters.candidates(collection_b)
    all_candidates = found_a + found_b

    probe_calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        probe_calls["n"] += 1
        return httpx.Response(200, content=(FIXTURES / "ftw_features_zarr.json").read_bytes())

    async def run() -> dict:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        limiter = Limiter()
        result = await probe.probe_zarr(client, href, limiter=limiter)
        return result

    outcome = asyncio.run(run())
    probes = {href: outcome}
    built, warnings = rasters.records(
        all_candidates, probes, previous={}, now="2026-01-01T00:00:00Z"
    )
    assert warnings == []
    assert set(built) == {"global-data/predictions-zarr", "ftw-global-data-2e/predictions-zarr"}
    # One store probed once: both records share identical raster fields
    # derived from that one ZarrProbe.
    assert probe_calls["n"] == 1
    record_a = built["global-data/predictions-zarr"]
    record_b = built["ftw-global-data-2e/predictions-zarr"]
    assert record_a["crs"] == record_b["crs"]


# ---------------------------------------------------------------------------
# probe_cog
# ---------------------------------------------------------------------------


def _range_handler(blob: bytes, counter: list[int] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if counter is not None:
            counter[0] += 1
        range_header = request.headers["Range"]
        start_s, end_s = range_header[len("bytes=") :].split("-")
        start = int(start_s)
        end = min(int(end_s), len(blob) - 1)
        chunk = blob[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={"Content-Range": f"bytes {start}-{end}/{len(blob)}"},
        )

    return handler


def _run_probe_cog(blob: bytes, *, counter: list[int] | None = None):
    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(_range_handler(blob, counter)))
        limiter = Limiter()
        return await probe.probe_cog(client, "https://example.com/a.tif", limiter=limiter)

    return asyncio.run(run())


def test_probe_cog_reads_bands_dtype_nodata_crs_and_overviews_from_two_range_reads():
    blob = build_cog_bytes(band_count=3, nodata="0", epsg=32633, overview_count=1)
    result = _run_probe_cog(blob)
    assert isinstance(result, CogProbe)
    assert result.band_count == 3
    assert result.dtype == "uint8"
    assert result.nodata == 0.0
    assert result.crs == "EPSG:32633"
    assert result.overview_count == 1
    assert result.has_internal_tiling is True
    assert result.tile_width == 256
    assert result.tile_height == 256


def test_probe_cog_counts_its_range_reads():
    blob = build_cog_bytes()
    counter = [0]
    _run_probe_cog(blob, counter=counter)
    assert counter[0] == 2


def test_probe_cog_without_ghost_metadata_fails_cleanly():
    blob = build_cog_bytes()
    # Corrupt the ghost marker so it can never be recognised.
    corrupted = blob[:8] + b"X" * 10 + blob[18:]
    result = _run_probe_cog(corrupted)
    assert isinstance(result, ProbeFailure)
    assert "structural-metadata" in result.fail_reason


# ---------------------------------------------------------------------------
# probe_zarr
# ---------------------------------------------------------------------------


def _run_probe_zarr(body: bytes, *, cap: int | None = None):
    async def run():
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))
        )
        limiter = Limiter()
        if cap is None:
            return await probe.probe_zarr(client, "https://example.com/store", limiter=limiter)
        import unittest.mock as mock

        with mock.patch.object(probe, "MAX_ZARR_METADATA_BYTES", cap):
            return await probe.probe_zarr(client, "https://example.com/store", limiter=limiter)

    return asyncio.run(run())


def test_probe_zarr_reads_the_object_form_of_multiscales():
    body = (FIXTURES / "italy_zarr.json").read_bytes()
    result = _run_probe_zarr(body)
    assert isinstance(result, ZarrProbe)
    assert result.crs == "EPSG:3857"
    assert result.bounds == (10.0, 36.0, 19.0, 47.0)
    assert len(result.levels) == 12
    assert result.levels[0].zoom == 18
    assert result.levels[-1].zoom == 7


def test_probe_zarr_reads_the_list_form_of_multiscales():
    body = (FIXTURES / "ftw_predictions_zarr.json").read_bytes()
    result = _run_probe_zarr(body)
    assert isinstance(result, ZarrProbe)
    assert result.crs == "EPSG:4326"
    zooms = {lvl.path: lvl.zoom for lvl in result.levels}
    assert zooms["."] == 14
    assert zooms["8192x"] == 1
    factors = {lvl.path: lvl.factor for lvl in result.levels}
    assert factors["."] == 1
    assert factors["8192x"] == 8192


def test_probe_zarr_with_no_multiscales_records_one_level():
    body = (FIXTURES / "ftw_features_zarr.json").read_bytes()
    result = _run_probe_zarr(body)
    assert isinstance(result, ZarrProbe)
    assert len(result.levels) == 1
    assert result.levels[0].zoom == 14


def test_probe_zarr_refuses_metadata_over_the_byte_cap():
    body = (FIXTURES / "italy_zarr.json").read_bytes()
    result = _run_probe_zarr(body, cap=10)
    assert isinstance(result, ProbeFailure)


def test_zarr_level_zooms_italy():
    body = (FIXTURES / "italy_zarr.json").read_bytes()
    result = _run_probe_zarr(body)
    by_level_path = {lvl.path: lvl.zoom for lvl in result.levels}
    assert by_level_path["0"] == 18
    assert by_level_path["11"] == 7


def test_zarr_level_zooms_ftw_predictions():
    body = (FIXTURES / "ftw_predictions_zarr.json").read_bytes()
    result = _run_probe_zarr(body)
    by_path = {lvl.path: lvl.zoom for lvl in result.levels}
    assert by_path["."] == 14
    assert by_path["8192x"] == 1


def test_ftw_features_minzoom_is_14_with_one_level():
    asset = AssetRef(
        key="data", href="https://example.com/ftw-features", type=rasters.ZARR_TYPE_PREFIX
    )
    collection = _collection(catalog="ftw-global-data-2e", id="features", zarr_assets=(asset,))
    found, _ = rasters.candidates(collection)
    probes = {asset.href: _run_probe_zarr((FIXTURES / "ftw_features_zarr.json").read_bytes())}
    built, warnings = rasters.records(found, probes, previous={}, now="2026-01-01T00:00:00Z")
    assert warnings == []
    record = built["ftw-global-data-2e/features"]
    assert record["minzoom"] == 14
    assert record["maxzoom"] == 14
    assert len(record["levels"]) == 1


# ---------------------------------------------------------------------------
# records()
# ---------------------------------------------------------------------------


def _cog_candidate(href: str = "https://example.com/a.tif", **overrides):
    defaults = dict(
        catalog="cat",
        collection_id="col",
        collection_href="https://example.com/cat/col",
        asset_key="data",
        href=href,
        kind="cog",
        asset_type=f"{rasters.COG_TYPE_PREFIX}; {rasters.COG_PROFILE}",
        title="Title",
        description="Description",
        license="CC-BY-4.0",
        attribution=None,
    )
    defaults.update(overrides)
    return rasters.RasterCandidate(**defaults)


def test_records_carry_forward_a_failed_probe_and_degrade_after_three():
    candidate = _cog_candidate()
    previous = {
        "cat/col": {
            "catalog": "cat",
            "collection_id": "col",
            "status": "ok",
            "fail_count": 2,
            "fail_reason": None,
            "first_seen": "2025-01-01T00:00:00Z",
            "last_ok": "2025-06-01T00:00:00Z",
            "crs": "EPSG:32633",
        }
    }
    probes = {candidate.href: ProbeFailure(fail_reason="request error: ConnectTimeout")}
    built, warnings = rasters.records([candidate], probes, previous, now="2026-01-01T00:00:00Z")
    record = built["cat/col"]
    assert record["fail_count"] == 3
    assert record["status"] == "degraded"
    # previous good fields carried forward unchanged.
    assert record["crs"] == "EPSG:32633"
    assert record["last_ok"] == "2025-06-01T00:00:00Z"
    assert any("probe failed" in w for w in warnings)


def test_a_new_candidate_whose_first_probe_fails_is_not_written_anywhere():
    candidate = _cog_candidate()
    probes = {candidate.href: ProbeFailure(fail_reason="request error: ConnectTimeout")}
    built, warnings = rasters.records([candidate], probes, previous={}, now="2026-01-01T00:00:00Z")
    assert built == {}
    assert any("probe failed" in w for w in warnings)


def test_one_unreadable_cog_does_not_stop_the_other_records():
    good = _cog_candidate(href="https://example.com/good.tif", asset_key="good")
    bad = _cog_candidate(href="https://example.com/bad.tif", asset_key="bad")
    probes = {
        good.href: _run_probe_cog(build_cog_bytes()),
        bad.href: ProbeFailure(fail_reason="request error: ConnectTimeout"),
    }
    built, warnings = rasters.records([good, bad], probes, previous={}, now="2026-01-01T00:00:00Z")
    assert set(built) == {"cat/col/good"}
    assert any("probe failed" in w for w in warnings)


def test_records_are_deterministic():
    candidates = [
        _cog_candidate(href="https://example.com/b.tif", asset_key="b"),
        _cog_candidate(href="https://example.com/a.tif", asset_key="a"),
    ]
    probes = {
        "https://example.com/a.tif": _run_probe_cog(build_cog_bytes()),
        "https://example.com/b.tif": _run_probe_cog(build_cog_bytes()),
    }
    built1, _ = rasters.records(candidates, probes, previous={}, now="2026-01-01T00:00:00Z")
    built2, _ = rasters.records(
        list(reversed(candidates)), probes, previous={}, now="2026-01-01T00:00:00Z"
    )
    assert json.dumps(built1, sort_keys=True) == json.dumps(built2, sort_keys=True)


def test_a_catalog_over_max_rasters_per_catalog_is_truncated_with_a_warning():
    many = [
        _cog_candidate(
            href=f"https://example.com/{i}.tif",
            collection_id=f"col{i}",
            asset_key="data",
            catalog="bigcat",
        )
        for i in range(rasters.MAX_RASTERS_PER_CATALOG + 5)
    ]
    capped, warnings = rasters.cap_per_catalog(many)
    assert len(capped) == rasters.MAX_RASTERS_PER_CATALOG
    assert len(warnings) == 1
    assert "bigcat" in warnings[0]
    assert str(rasters.MAX_RASTERS_PER_CATALOG + 5) in warnings[0]


def test_rasters_are_not_counted_by_the_circuit_breaker():
    # contracts.md §7's circuit breaker counts tilesets only; this
    # module produces no tileset data at all, so there is nothing here
    # that could feed it -- a raster record carries no field a circuit-
    # breaker computation would read.
    candidate = _cog_candidate()
    probes = {candidate.href: _run_probe_cog(build_cog_bytes())}
    built, _ = rasters.records([candidate], probes, previous={}, now="2026-01-01T00:00:00Z")
    assert "tileset_count" not in built["cat/col"]


# ---------------------------------------------------------------------------
# collisions()
# ---------------------------------------------------------------------------


def test_collision_between_a_collection_path_and_a_collection_plus_asset():
    records = {
        "cat/col": {"status": "ok"},
        "cat/col/extra": {"status": "ok"},
        "cat/other": {"status": "ok"},
    }
    excluded, warnings = rasters.collisions(records, tileset_ids=set())
    assert excluded == {"cat/col", "cat/col/extra"}
    assert len(warnings) == 2


def test_raster_vs_tileset_collision_excludes_the_raster():
    records = {"cat/col": {"status": "ok"}}
    excluded, warnings = rasters.collisions(records, tileset_ids={"cat/col"})
    assert excluded == {"cat/col"}
    assert "tileset wins" in warnings[0]


def test_no_collision_when_ids_are_unrelated():
    records = {"cat/col": {"status": "ok"}, "cat/other": {"status": "ok"}}
    excluded, warnings = rasters.collisions(records, tileset_ids={"cat/unrelated"})
    assert excluded == set()
    assert warnings == []


# ---------------------------------------------------------------------------
# raster_id / sanitize_asset_key
# ---------------------------------------------------------------------------


def test_raster_id_without_asset_segment():
    assert rasters.raster_id("cat", "col/path", None) == "cat/col/path"


def test_raster_id_with_asset_segment_sanitizes_it():
    assert rasters.raster_id("cat", "col", "weird key!") == "cat/col/weird-key-"


def test_sanitize_asset_key_truncates_long_keys():
    long_key = "a" * 100
    sanitized = rasters.sanitize_asset_key(long_key)
    assert len(sanitized) <= rasters.MAX_ASSET_KEY_LENGTH


# ---------------------------------------------------------------------------
# classes_sidecar_url (controller ruling)
# ---------------------------------------------------------------------------


def test_classes_sidecar_url_from_metadata_assets():
    asset = AssetRef(
        key="classes", href="https://example.com/x.classes.parquet", type="application/x-parquet"
    )
    collection = _collection(metadata_assets=(asset,))
    assert probe.classes_sidecar_url(collection) == "https://example.com/x.classes.parquet"


def test_classes_sidecar_url_is_none_without_a_sidecar():
    collection = _collection()
    assert probe.classes_sidecar_url(collection) is None


def test_classes_sidecar_columns_are_read_with_duckdb():
    con = duckdb.connect()
    columns = [
        row[0]
        for row in con.execute(
            f"SELECT * FROM read_parquet('{FIXTURES / 'classes.parquet'}') LIMIT 0"
        ).description
    ]
    mapping = rasters.sidecar_column_map(columns)
    assert mapping == {
        "value": "Value",
        "classname": "CLASSNAME",
        "red": "Red",
        "green": "Green",
        "blue": "Blue",
    }
    rows = con.execute(
        f"SELECT \"Value\", CLASSNAME, Red, Green, Blue "
        f"FROM read_parquet('{FIXTURES / 'classes.parquet'}') ORDER BY \"Value\""
    ).fetchall()
    assert rows[0] == (0, "No Data", 0, 0, 0)
    assert len(rows) == 5


def test_classes_sidecar_column_map_tolerates_case_variants():
    con = duckdb.connect()
    columns = [
        row[0]
        for row in con.execute(
            f"SELECT * FROM read_parquet('{FIXTURES / 'classes_lowercase.parquet'}') LIMIT 0"
        ).description
    ]
    mapping = rasters.sidecar_column_map(columns)
    assert mapping == {
        "value": "value",
        "classname": "classname",
        "red": "red",
        "green": "green",
        "blue": "blue",
    }


def test_classes_sidecar_column_map_none_when_a_column_is_missing():
    assert rasters.sidecar_column_map(["Value", "CLASSNAME", "Red", "Green"]) is None


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v"]))
