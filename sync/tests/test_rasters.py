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

from portolan_tiles_sync import documents, ids, probe, rasters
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


def test_a_cog_asset_on_a_denied_host_is_skipped_with_a_warning():
    # fix round 1, I2: wire deny.yaml's host-level denial into
    # candidates(), the one gap apply_deny left for raster/Zarr assets.
    asset = AssetRef(
        key="data", href="https://denied.example.com/data.tif", type=rasters.COG_TYPE_PREFIX
    )
    collection = _collection(raster_assets=(asset,))
    found, warnings = rasters.candidates(collection, denied_hosts={"denied.example.com"})
    assert found == []
    assert "denied" in warnings[0]


def test_a_zarr_asset_on_a_denied_host_is_skipped_with_a_warning():
    asset = AssetRef(
        key="data", href="https://denied.example.com/store", type=rasters.ZARR_TYPE_PREFIX
    )
    collection = _collection(zarr_assets=(asset,))
    found, warnings = rasters.candidates(collection, denied_hosts={"denied.example.com"})
    assert found == []
    assert "denied" in warnings[0]


def test_denied_hosts_defaults_to_empty_and_denies_nothing():
    asset = AssetRef(key="data", href="https://example.com/data.tif", type=rasters.COG_TYPE_PREFIX)
    collection = _collection(raster_assets=(asset,))
    found, warnings = rasters.candidates(collection)
    assert warnings == []
    assert len(found) == 1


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


# Real first 64 bytes of the jrc COG (epoch/jrc-global-forest-cover-2020,
# https://data.source.coop/epoch/jrc-global-forest-cover-2020/v3/
# JRC_GFC2020_V3_COG.tif), fetched read-only 2026-12-07 via a plain
# Range: bytes=0-63 GET (fix round 1, C2): confirms the live file is
# BigTIFF (magic 43), not classic TIFF -- the original ``_parse_tiff_header``
# rejected it outright. IFD0 offset 200 (0xC8); the ghost marker starts
# right at byte 16 (BigTIFF's header length) and declares 140 bytes.
_JRC_REAL_HEADER_BYTES = bytes.fromhex(
    "49492b0008000000c800000000000000"
    "4744414c5f53545255435455524"
    "14c5f4d455441444154415f53495a453d303030313430"
    "2062797465730a4c41594f55"
)


def test_parse_tiff_header_recognises_the_real_jrc_cogs_bigtiff_header():
    # fix round 1, C2: real bytes, not a synthetic fixture.
    fmt, ifd0_offset = probe._parse_tiff_header(_JRC_REAL_HEADER_BYTES)
    assert fmt.big is True
    assert ifd0_offset == 200


def test_directory_end_offset_finds_the_real_jrcs_ghost_marker():
    directory_end = probe._directory_end_offset(_JRC_REAL_HEADER_BYTES, header_length=16)
    assert directory_end == 16 + 43 + 140


def test_probe_cog_reads_a_synthetic_bigtiff_end_to_end():
    # fix round 1, C2: the real jrc COG is BigTIFF; this proves
    # probe_cog's whole two-read path (not just header parsing) works
    # for one, using the same builder as every classic-TIFF test above.
    blob = build_cog_bytes(band_count=1, nodata=None, epsg=4326, overview_count=2, big=True)
    result = _run_probe_cog(blob)
    assert isinstance(result, CogProbe)
    assert result.band_count == 1
    assert result.dtype == "uint8"
    assert result.crs == "EPSG:4326"
    assert result.overview_count == 2


def test_probe_cog_maxzoom_from_the_jrc_cogs_real_ground_resolution():
    # fix round 1, I1: maxzoom from a real ModelPixelScaleTag, not a
    # fixed constant. Ground truth from the jrc COG's real measured
    # properties (Task 1 spike): width 4,320,000 px over 360 degrees of
    # longitude (EPSG:4326, geographic), 13 overview levels.
    gsd_degrees = 360.0 / 4_320_000.0
    blob = build_cog_bytes(
        band_count=1,
        nodata=None,
        epsg=4326,
        geographic=True,
        pixel_scale=(gsd_degrees, gsd_degrees, 0.0),
        overview_count=13,
        big=True,
    )
    result = _run_probe_cog(blob)
    assert isinstance(result, CogProbe)
    assert result.maxzoom == 14
    assert result.overview_count == 13


def test_zoom_from_gsd_without_a_latitude_is_unchanged_by_the_g3_work():
    # #36 G3 added an optional ``latitude`` to this one formula. Every
    # pre-existing caller (a COG probe's own ModelPixelScaleTag, a Zarr
    # level's spatial:transform) passes none and must keep its exact
    # previous value -- the equatorial one.
    from portolan_tiles_sync.probe import zoom_from_gsd

    assert zoom_from_gsd(30.0, None) == 12
    assert zoom_from_gsd(360.0 / 4_320_000.0, "EPSG:4326") == 14
    assert zoom_from_gsd(0.0, None) == 22


def test_zoom_from_gsd_with_a_latitude_follows_web_mercators_own_scale_factor():
    # A WebMercator pixel covers cos(latitude) as much ground at
    # latitude as at the equator, so the same raster is fully resolved
    # earlier the further from it you are -- and a pole is clamped, never
    # a cos of zero.
    from portolan_tiles_sync.probe import zoom_from_gsd

    assert zoom_from_gsd(30.0, None, latitude=0.0) == 12
    assert zoom_from_gsd(30.0, None, latitude=60.0) == 11
    assert zoom_from_gsd(30.0, None, latitude=-60.0) == 11
    assert zoom_from_gsd(30.0, None, latitude=90.0) == zoom_from_gsd(30.0, None, latitude=85.05)
    # ... and a GEOGRAPHIC gsd does not move, because the latitude
    # enters its degrees->metres conversion too and the two cosines
    # cancel (review of #40): one zoom everywhere, from the definition
    # round(log2(360 / (256 * degrees))).
    import math

    degrees = 0.0002694945852358564
    assert round(math.log2(360.0 / (256.0 * degrees))) == 12
    for latitude in (0.0, 38.5, 66.5, 85.05, 90.0):
        assert zoom_from_gsd(degrees, "EPSG:4326", latitude=latitude) == 12


def test_probe_cog_without_a_pixel_scale_tag_has_no_maxzoom():
    blob = build_cog_bytes(pixel_scale=None)
    result = _run_probe_cog(blob)
    assert isinstance(result, CogProbe)
    assert result.maxzoom is None


def test_probe_cog_without_ghost_metadata_still_succeeds_via_a_blind_capped_read():
    # fix round 1, I5 ruling: no ghost marker -> one additional capped,
    # blind read attempting to walk the IFD chain anyway, rather than
    # failing immediately. A chain small enough to fit in that blind
    # read (every chain this test builds is) still succeeds.
    blob = build_cog_bytes()
    corrupted = blob[:8] + b"X" * 10 + blob[18:]
    result = _run_probe_cog(corrupted)
    assert isinstance(result, CogProbe)
    assert result.band_count == 3


def test_probe_cog_without_ghost_metadata_beyond_the_blind_read_cap_fails_distinctly():
    # fix round 1, I5 ruling: beyond the blind-read cap, the failure
    # reason must say the marker was missing, not just "invalid chain"
    # -- distinct from an ordinary corrupt-chain failure.
    blob = build_cog_bytes()
    corrupted = blob[:8] + b"X" * 10 + blob[18:]
    import unittest.mock as mock

    with mock.patch.object(probe, "MAX_COG_IFD_CHAIN_LENGTH", 32):
        result = _run_probe_cog(corrupted)
    assert isinstance(result, ProbeFailure)
    assert "structural-metadata marker found" in result.fail_reason
    assert "blind-read cap" in result.fail_reason


def test_probe_cog_falls_back_when_the_real_ghost_marker_doesnt_reach_ifd0():
    # task 15b fix: a real GDAL COG's ghost comment declares the size of
    # its OWN text, which lands at (or one byte before) IFD0's offset --
    # never past it. A live World Bank FWI COG hit this exactly: the
    # "exact span" read came back zero bytes into IFD0 and probe_cog
    # failed with "an IFD's entry count is outside the read buffer".
    # Reproduced here by zeroing the synthetic ghost line's declared
    # size (normally written to cover the whole synthetic chain) down
    # to 0 bytes, so ``_directory_end_offset`` lands exactly on
    # ``ifd0_offset`` -- probe_cog must fall back to the blind, capped
    # read (fix round 1, I5) instead of trusting the now-useless marker.
    blob = build_cog_bytes(band_count=3, overview_count=1)
    header_length = 8  # classic TIFF
    digits_start = header_length + len(b"GDAL_STRUCTURAL_METADATA_SIZE=")
    zeroed = blob[:digits_start] + b"00000000" + blob[digits_start + 8 :]
    result = _run_probe_cog(zeroed)
    assert isinstance(result, CogProbe)
    assert result.band_count == 3
    assert result.overview_count == 1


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
    # Issue #112: the store's own ``spatial:bbox`` is in EPSG:3857 METRES
    # (732113.86, 4227273.41, 2072513.59, 5959030.72); a record's bounds
    # are always WGS84 degrees, so the probe converts.
    # The expected values are pyproj's own EPSG:3857 -> EPSG:4326
    # transform of that bbox, which this module's closed-form inverse
    # reproduces to 1e-11.
    assert result.bounds == pytest.approx(
        (6.576690699429908, 35.46514406990912, 18.617706326080857, 47.10378385917487)
    )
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


def test_italy_zarr_record_and_tilejson_carry_degrees_not_metres():
    """Issue #112, end to end: the real Italy store's record, its catalog
    index entry and its TileJSON all frame Italy in WGS84 degrees. Before
    the fix every one of them carried EPSG:3857 metres, which put
    ``center`` at (1402313.72, 5093152.07) and made every client that
    frames a layer from bounds show nothing."""
    asset = AssetRef(
        key="data", href="https://example.com/italy.zarr", type=rasters.ZARR_TYPE_PREFIX
    )
    collection = _collection(
        catalog="agea-it-aerial-ortho", id="orthophoto-mosaic", zarr_assets=(asset,)
    )
    found, _ = rasters.candidates(collection)
    probes = {asset.href: _run_probe_zarr((FIXTURES / "italy_zarr.json").read_bytes())}
    built, warnings = rasters.records(found, probes, previous={}, now="2026-01-01T00:00:00Z")
    assert warnings == []
    record = built["agea-it-aerial-ortho/orthophoto-mosaic"]
    record["presets"] = {"natural": {"title": "Natural colour", "source": "rgb"}}

    west, south, east, north = record["bounds"]
    assert (6.0, 35.0) < (west, south) and (east, north) < (19.0, 48.0)

    tilejson = documents.build_raster_tilejson(
        "agea-it-aerial-ortho/orthophoto-mosaic", "natural", record
    )
    assert tilejson["bounds"] == record["bounds"]
    lon, lat, _zoom = tilejson["center"]
    assert 6.0 < lon < 19.0 and 35.0 < lat < 48.0

    entry = documents._catalog_raster_entry("agea-it-aerial-ortho/orthophoto-mosaic", record)
    assert entry["bounds"] == record["bounds"]


@pytest.mark.parametrize(
    ("crs", "bounds", "expected"),
    [
        ("EPSG:4326", (6.5, 35.4, 18.6, 47.0), (6.5, 35.4, 18.6, 47.0)),
        ("EPSG:32633", (300000.0, 3900000.0, 700000.0, 5200000.0), None),
        (None, (1.0, 2.0, 3.0, 4.0), None),
        # An Esri ``spatial_reference`` object carrying neither a
        # ``wkid`` nor a ``latestWkid`` is no more usable than a missing
        # CRS, and must not be read as some default.
        ({"wkt": "PROJCS[…]"}, (1.0, 2.0, 3.0, 4.0), None),
    ],
)
def test_wgs84_bounds_passes_through_degrees_and_refuses_what_it_cannot_invert(
    crs, bounds, expected
):
    """A geographic CRS is already degrees; a CRS this module cannot
    invert without a projection library yields no bounds at all rather
    than wrong ones (the same ``None`` every COG record carries)."""
    assert probe.wgs84_bounds(bounds, crs) == expected


def test_wgs84_bounds_clamps_a_bbox_past_the_projection_limit():
    converted = probe.wgs84_bounds((-3e7, -3e7, 3e7, 3e7), "EPSG:3857")
    assert converted == pytest.approx((-180.0, -85.0511, 180.0, 85.0511), abs=1e-3)


def test_a_store_declaring_web_mercator_only_as_an_esri_spatial_reference_converts():
    """Review follow-up to #112: ``proj:code`` is the spelling the real
    Italy store happens to carry, but a store that declares its CRS ONLY
    as an Esri ``spatial_reference`` object (the second key
    ``_ZARR_CRS_ATTRIBUTE_KEYS`` looks up, ``{"wkid": 102100,
    "latestWkid": 3857}``) states exactly the same projection, and its
    metre bbox must convert the same way rather than silently yielding
    no bounds at all."""
    document = json.loads((FIXTURES / "italy_zarr.json").read_text())
    attributes = document["attributes"]
    expected = probe.wgs84_bounds(tuple(attributes["spatial:bbox"]), "EPSG:3857")
    del attributes["proj:code"]
    assert attributes["spatial_reference"] == {"wkid": 102100, "latestWkid": 3857}

    result = _run_probe_zarr(json.dumps(document).encode())
    assert isinstance(result, ZarrProbe)
    assert result.bounds == pytest.approx(expected)


def test_an_esri_spatial_reference_store_records_a_crs_a_reader_can_open():
    """The companion to the bounds conversion above, and the half of it
    the first round missed: ``record["crs"]`` is what the engine hands
    ``rioxarray``'s ``write_crs`` to open the store at all
    (``app.py``'s ``_zarr_opener``), and contracts.md §18 states it as a
    clean ``"EPSG:3857"``. Stringifying the Esri object instead writes
    ``"{'wkid': 102100, 'latestWkid': 3857}"``, which rasterio refuses
    outright ("CRS appears to be JSON but is not valid") -- so the store
    whose bounds this fix repairs would 502 on every tile. Esri's
    ``102100`` is its own legacy alias for 3857 and names nothing in the
    EPSG database, so the alias resolves to the code it aliases."""
    document = json.loads((FIXTURES / "italy_zarr.json").read_text())
    attributes = document["attributes"]
    del attributes["proj:code"]

    result = _run_probe_zarr(json.dumps(document).encode())
    assert isinstance(result, ZarrProbe)
    assert result.crs == "EPSG:3857"


def test_a_geographic_esri_spatial_reference_keeps_its_degrees():
    """The same asymmetry in the other direction: the Web Mercator code
    set learned the bare-digit spellings ``_crs_code`` produces out of a
    numeric ``wkid``, but the geographic set did not -- so an ArcGIS
    store declaring plain ``{"wkid": 4326}`` lost its already-correct
    degree bounds to ``None`` instead of passing them through."""
    bounds = (-100.0, 30.0, -90.0, 40.0)
    assert probe.wgs84_bounds(bounds, {"wkid": 4326}) == bounds
    assert probe.wgs84_bounds(bounds, {"wkid": 4269}) == bounds


def test_latest_wkid_wins_when_it_genuinely_disagrees_with_wkid():
    """``_crs_code`` documents a preference for ``latestWkid``, but the
    only fixture exercising it pairs 102100 with 3857 -- both of which
    this module already reads as Web Mercator, so the test cannot tell
    which key won. Pair a UTM ``wkid`` (uninvertible, ``None``) with a
    Web Mercator ``latestWkid`` and the preference becomes observable."""
    metres = (-3e5, 4e6, 3e5, 5e6)
    assert probe.wgs84_bounds(metres, {"wkid": 32633, "latestWkid": 3857}) is not None
    assert probe.wgs84_bounds(metres, {"wkid": 32633}) is None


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


def test_a_sticky_raster_id_stays_bare_when_a_sibling_asset_appears():
    # fix round 1, I3 ruling: "the unsuffixed id stays with whichever
    # asset held it previously; new siblings get suffixed ids." Run 1:
    # one candidate alone gets the bare ID. Run 2: the SAME href gains a
    # brand-new sibling asset in the same collection -- without
    # stickiness, both would become suffixed since the collection's
    # candidate count flipped to 2; with it, only the new sibling does.
    original = _cog_candidate(
        href="https://example.com/original.tif", asset_key="data", collection_id="col"
    )
    probes_run1 = {original.href: _run_probe_cog(build_cog_bytes())}
    built1, warnings1 = rasters.records(
        [original], probes_run1, previous={}, now="2026-01-01T00:00:00Z"
    )
    assert warnings1 == []
    assert list(built1) == ["cat/col"]

    sibling = _cog_candidate(
        href="https://example.com/sibling.tif", asset_key="extra", collection_id="col"
    )
    probes_run2 = {
        original.href: _run_probe_cog(build_cog_bytes()),
        sibling.href: _run_probe_cog(build_cog_bytes()),
    }
    built2, warnings2 = rasters.records(
        [original, sibling], probes_run2, previous=built1, now="2026-01-02T00:00:00Z"
    )
    assert warnings2 == []
    assert set(built2) == {"cat/col", "cat/col/extra"}
    assert built2["cat/col"]["href"] == original.href
    assert built2["cat/col/extra"]["href"] == sibling.href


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


def test_a_raster_id_whose_last_segment_equals_one_of_its_own_preset_ids_is_kept():
    # ledger ruling 2026-12-07 (self-collision): this is NOT a collision.
    # §17's two-lookup rule always resolves "cat/col/fwi" as a full raster
    # ID on lookup 1, before "fwi" could ever be misread as an
    # asset/variable segment of a shorter "cat/col" record -- the route
    # shapes (tile vs tilejson vs info) keep the resolution unambiguous
    # regardless of the preset-id coincidence. Only the genuine two-record
    # prefix case (tested above) ever excludes. See
    # engines/raster-data/tests/test_resolve.py for the resolver-side
    # proof that this id, plus its "fwi" preset, actually resolves.
    records = {
        "cat/col/fwi": {"status": "ok", "presets": {"fwi": {}, "classes": {}}},
        "cat/other": {"status": "ok", "presets": {}},
    }
    excluded, warnings = rasters.collisions(records, tileset_ids=set())
    assert excluded == set()
    assert warnings == []


def test_raster_vs_tileset_collision_excludes_the_raster_at_an_archive_stem_suffixed_id():
    # fix round 1, minor: rule (b) is "at any segment depth" -- a tileset
    # ID that got its own extra segment from a multi-archive collection's
    # archive-stem suffix (``ids._base_tileset_id``) must still beat a
    # raster record whose ID happens to be the identical full string, not
    # just a bare ``catalog/collection`` tileset ID.
    tileset_id = "cat/col/archive-name"
    records = {tileset_id: {"status": "ok"}, "cat/other": {"status": "ok"}}
    excluded, warnings = rasters.collisions(records, tileset_ids={tileset_id})
    assert excluded == {tileset_id}
    assert "tileset wins" in warnings[0]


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


def test_sanitize_asset_key_collapses_adjacent_dots():
    # The live bug (openlandmap-ecodatacube): depth-band asset keys like
    # "b0cm..20cm" are real-world publisher naming. "." is inside the
    # asset-key grammar, so unlike a disallowed character it would
    # otherwise survive untouched -- but the substring ".." must never
    # reach a raster ID, since the edge 404s any URI containing it
    # (contracts.md §1/§2), regardless of position.
    assert rasters.sanitize_asset_key("b0cm..20cm") == "b0cm__20cm"
    assert rasters.sanitize_asset_key("..") == "__"
    assert ".." not in rasters.sanitize_asset_key("a..b..c")


def test_raster_id_with_a_dotted_asset_segment_never_contains_a_double_dot():
    raw_asset_key = "bd.core_iso.11272.2017.g.cm3_m_30m_b0cm..20cm"
    raster_id = rasters.raster_id("openlandmap-ecodatacube", "col/mosaic", raw_asset_key)
    assert ".." not in raster_id
    # The fixed ID is a legal segment by the single rule every other
    # identifier in this codebase is checked against (ids.is_valid_segment
    # is a fixed point of ids.sanitize_segment) -- so it is exactly the ID
    # that would ever be advertised AND exactly the ID documents are
    # written under, never two different strings.
    assert ids.is_valid_segment(raster_id.rsplit("/", 1)[-1])


def test_assign_raster_ids_resolves_a_collision_created_by_dot_collapsing():
    """Collision-safety check (ruling in the task brief): if collapsing
    ".." ever makes two distinct asset keys sanitize to the same segment
    -- "b0cm..20cm" and a sibling literally spelled "b0cm__20cm" -- the
    existing bump machinery (``-2``, ``-3``, ...) resolves it exactly like
    any other raster-ID collision, naming both sides in a warning. Neither
    candidate is silently dropped or silently served under the other's
    id."""
    collection_href = "https://example.com/cat/col"
    candidates = [
        rasters.RasterCandidate(
            catalog="cat",
            collection_id="col",
            collection_href=collection_href,
            asset_key="b0cm..20cm",
            href="https://example.com/a.tif",
            kind="cog",
            asset_type=None,
            title=None,
            description=None,
            license=None,
            attribution=None,
        ),
        rasters.RasterCandidate(
            catalog="cat",
            collection_id="col",
            collection_href=collection_href,
            asset_key="b0cm__20cm",
            href="https://example.com/b.tif",
            kind="cog",
            asset_type=None,
            title=None,
            description=None,
            license=None,
            attribution=None,
        ),
    ]

    assigned, warnings = rasters.assign_raster_ids(candidates)

    assigned_ids = set(assigned.values())
    assert len(assigned_ids) == 2  # neither candidate silently lost its record
    assert all(".." not in rid for rid in assigned_ids)
    assert any("collision" in warning for warning in warnings)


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


def test_mosaic_record_starts_with_no_items_url_and_no_href():
    # issue #41 / contracts.md §6: the item-mirror URL is a mosaic's only
    # client-holdable href, but this function does no I/O and has not
    # resolved it -- ``manifest._attach_raster_mosaics`` fills it in. The
    # key exists from the start so the record's shape never varies.
    record = rasters.mosaic_record(
        catalog="synthcat",
        collection_id="grid",
        collection_href="https://example.com/grid/collection.json",
        asset_keys=("dem",),
        title="Grid",
        description=None,
        license="CC0-1.0",
        attribution=None,
        previous_record=None,
        now="2026-12-07T12:00:00Z",
    )
    assert record["items_url"] is None
    assert record["href"] is None
    assert record["kind"] == "cog-mosaic"


def test_a_single_asset_mosaic_record_keeps_a_bare_string():
    # Task-7 brief: byte-for-byte what every one of the 101 live mosaics
    # already has -- a group of one band is not a band group.
    record = rasters.mosaic_record(
        catalog="synthcat",
        collection_id="grid",
        collection_href="https://example.com/grid/collection.json",
        asset_keys=("dem",),
        title="Grid",
        description=None,
        license="CC0-1.0",
        attribution=None,
        previous_record=None,
        now="2026-12-07T12:00:00Z",
    )
    assert record["asset_key"] == "dem"


def test_a_band_group_record_carries_the_ordered_key_list():
    # Task-7 brief: ``asset_keys`` is the band order a group composites
    # in (task-4 brief), and the record's own ``asset_key`` carries that
    # order verbatim -- never re-sorted, never re-derived.
    record = rasters.mosaic_record(
        catalog="s2",
        collection_id="mosaics",
        collection_href="https://example.com/s2/collection.json",
        asset_keys=("B04", "B03", "B02"),
        title=None,
        description=None,
        license=None,
        attribution=None,
        previous_record=None,
        now="2026-12-07T12:00:00Z",
    )
    assert record["asset_key"] == ["B04", "B03", "B02"]


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v"]))
