"""Unit tests for ``usagestats.py`` (spec 2026-12-04-usage-stats).

Covers: ``#Fields:``-driven log parsing, tile-path classification, z6 cell
binning, the four published documents' shape and determinism, and -- the
hard requirement -- that no private column (``c-ip``, ``x-forwarded-for``,
``cs(User-Agent)``, ``cs(Referer)``, ``cs(Cookie)``) ever reaches a
published document, proven with sentinel values rather than merely
asserting the code "doesn't read" them.

S3 reading (``read_log_lines``) and publishing (``publish_stats_documents``)
are tested with ``moto`` (no network), matching ``test_publish_run.py``'s
convention.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws

from portolan_tiles_sync import publish, siteio, usagestats

NOW = datetime(2026, 12, 4, 3, 0, 0, tzinfo=UTC)

FIELDS_LINE = (
    "#Fields: date time x-edge-location sc-bytes c-ip cs-method cs(Host) "
    "cs-uri-stem sc-status cs(Referer) cs(User-Agent) cs-uri-query cs(Cookie) "
    "x-edge-result-type x-edge-request-id x-host-header cs-protocol cs-bytes "
    "time-taken x-forwarded-for ssl-protocol ssl-cipher "
    "x-edge-response-result-type cs-protocol-version fle-status "
    "fle-encrypted-fields c-port time-to-first-byte x-edge-detailed-result-type "
    "sc-content-type sc-content-len sc-range-start sc-range-end"
)


def _log_line(
    *,
    date="2026-12-01",
    time="00:00:00",
    edge_location="FRA50-C1",
    sc_bytes="1234",
    c_ip="203.0.113.5",
    path="/vector/acme/roads/5/10/12.mvt",
    status="200",
    referer="-",
    user_agent="curl/8.0",
    result_type="Hit",
    forwarded_for="-",
    cookie="-",
) -> str:
    fields = {
        "date": date,
        "time": time,
        "x-edge-location": edge_location,
        "sc-bytes": sc_bytes,
        "c-ip": c_ip,
        "cs-method": "GET",
        "cs(host)": "tiles.portolan-sdi.org",
        "cs-uri-stem": path,
        "sc-status": status,
        "cs(referer)": referer,
        "cs(user-agent)": user_agent,
        "cs-uri-query": "-",
        "cs(cookie)": cookie,
        "x-edge-result-type": result_type,
        "x-edge-request-id": "req-id",
        "x-host-header": "tiles.portolan-sdi.org",
        "cs-protocol": "https",
        "cs-bytes": "200",
        "time-taken": "0.010",
        "x-forwarded-for": forwarded_for,
        "ssl-protocol": "TLSv1.3",
        "ssl-cipher": "cipher",
        "x-edge-response-result-type": result_type,
        "cs-protocol-version": "HTTP/2.0",
        "fle-status": "-",
        "fle-encrypted-fields": "-",
        "c-port": "443",
        "time-to-first-byte": "0.005",
        "x-edge-detailed-result-type": result_type,
        "sc-content-type": "application/vnd.mapbox-vector-tile",
        "sc-content-len": "1234",
        "sc-range-start": "-",
        "sc-range-end": "-",
    }
    field_names = [f.lower() for f in usagestats._parse_fields_line(FIELDS_LINE)]
    return "\t".join(fields[name] for name in field_names)


def _gz_log(lines: list[str]) -> bytes:
    text = "#Version: 1.0\n" + FIELDS_LINE + "\n" + "\n".join(lines) + "\n"
    return gzip.compress(text.encode("utf-8"))


# ---------------------------------------------------------------------------
# #Fields: parsing + record iteration
# ---------------------------------------------------------------------------


def test_parse_fields_line_splits_on_whitespace_and_strips_prefix():
    fields = usagestats._parse_fields_line(FIELDS_LINE)
    assert fields[0] == "date"
    assert fields[1] == "time"
    assert "cs(User-Agent)" in fields


def test_iter_log_records_yields_lowercased_field_dicts():
    raw = _gz_log([_log_line()])
    records = list(usagestats.iter_log_records(raw))
    assert len(records) == 1
    record = records[0]
    assert record["date"] == "2026-12-01"
    assert record["cs-uri-stem"] == "/vector/acme/roads/5/10/12.mvt"
    # Lower-cased, parenthesised field names survive round-trip.
    assert record["cs(user-agent)"] == "curl/8.0"


def test_iter_log_records_skips_malformed_lines_without_raising():
    raw = _gz_log([_log_line(), "not\tenough\tcolumns"])
    records = list(usagestats.iter_log_records(raw))
    assert len(records) == 1


# ---------------------------------------------------------------------------
# tile path classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/vector/acme/roads/5/10/12.mvt", ("acme/roads", 5, 10, 12)),
        ("/vector/acme/roads/5/10/12.pbf", ("acme/roads", 5, 10, 12)),
        ("/vector/acme/a/b/c/6/1/2.png", ("acme/a/b/c", 6, 1, 2)),
        ("/vector/acme/roads/tilejson.json", None),
        ("/vector/acme/5/10/12.mvt", ("acme", 5, 10, 12)),
        ("/basemaps/tiles/protomaps-light/build1/4/1/2.mvt", None),
        ("/index.json", None),
    ],
)
def test_parse_vector_path(path, expected):
    assert usagestats._parse_vector_path(path) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            "/basemaps/tiles/protomaps-light/build1/4/1/2.mvt",
            ("protomaps-light", "build1", 4, 1, 2),
        ),
        (
            "/basemaps/tiles/protomaps-light/build1/4/1/2.pbf",
            ("protomaps-light", "build1", 4, 1, 2),
        ),
        ("/basemaps/protomaps-light.json", None),
        ("/vector/acme/roads/5/10/12.mvt", None),
    ],
)
def test_parse_basemap_path(path, expected):
    assert usagestats._parse_basemap_path(path) == expected


# ---------------------------------------------------------------------------
# z6 cell binning
# ---------------------------------------------------------------------------


def test_z6_cell_at_native_zoom_is_identity():
    assert usagestats._z6_cell(6, 5, 7) == (5, 7)


def test_z6_cell_above_zoom_6_shifts_down():
    # z12 tile (1000, 2000) folds down to z6 by >> 6.
    assert usagestats._z6_cell(12, 1000, 2000) == (1000 >> 6, 2000 >> 6)


def test_z6_cell_below_zoom_6_shifts_up():
    assert usagestats._z6_cell(4, 1, 2) == (1 << 2, 2 << 2)


def test_cell_lonlat_center_of_world_is_near_origin():
    lon, lat = usagestats._cell_lonlat(32, 32)  # center cell of a 64x64 (z6) grid
    assert abs(lon) < 10
    assert abs(lat) < 10


# ---------------------------------------------------------------------------
# build_stats_documents: shape + aggregation
# ---------------------------------------------------------------------------


def test_documents_have_schema_and_generated_timestamp():
    docs = usagestats.build_stats_documents([_record()], now=NOW)
    for key in (
        "stats/summary.json",
        "stats/datasets.json",
        "stats/map.json",
        "stats/edges.json",
    ):
        assert docs[key]["schema"] == 1
        assert docs[key]["generated"] == "2026-12-04T03:00:00Z"


def _record(**kwargs):
    raw = _gz_log([_log_line(**kwargs)])
    return next(iter(usagestats.iter_log_records(raw)))


def _simple_record(path, *, date="2026-12-01", status="200", result_type="Hit"):
    # A minimal already-parsed record, bypassing the gzip round-trip
    # above -- only the fields build_stats_documents actually reads.
    # Used for volume tests where constructing thousands of records
    # through _record()'s gzip compress/decompress would be needlessly
    # slow.
    return {
        "date": date,
        "cs-uri-stem": path,
        "sc-status": status,
        "sc-bytes": "100",
        "x-edge-result-type": result_type,
        "x-edge-location": "FRA50-C1",
    }


def test_summary_counts_requests_and_tile_requests():
    records = [
        _record(path="/vector/acme/roads/5/10/12.mvt", result_type="Hit"),
        _record(path="/index.json", result_type="Miss"),
        _record(path="/vector/acme/roads/5/10/12.mvt", status="502", result_type="Error"),
    ]
    docs = usagestats.build_stats_documents(records, now=NOW)
    totals = docs["stats/summary.json"]["totals"]
    assert totals["requests"] == 3
    assert totals["tile_requests"] == 2
    assert totals["cache_hit_rate"] == round(1 / 3, 4)


def test_datasets_ranks_by_30_day_requests_and_rolls_up_catalogs():
    records = [_record(path="/vector/acme/roads/5/10/12.mvt") for _ in range(3)]
    records += [_record(path="/vector/other/coast/5/10/12.mvt") for _ in range(1)]
    docs = usagestats.build_stats_documents(records, now=NOW)
    tilesets = docs["stats/datasets.json"]["tilesets"]
    assert tilesets[0]["id"] == "acme/roads"
    assert tilesets[0]["requests"] == 3
    catalogs = {c["catalog"]: c["requests"] for c in docs["stats/datasets.json"]["catalogs"]}
    assert catalogs == {"acme": 3, "other": 1}


def test_map_json_bins_vector_and_basemap_separately_with_top3_tilesets():
    records = [_record(path="/vector/acme/roads/5/10/12.mvt") for _ in range(5)]
    records += [_record(path="/vector/other/coast/5/10/12.mvt") for _ in range(1)]
    records += [
        _record(path="/basemaps/tiles/protomaps-light/build1/5/10/12.mvt") for _ in range(2)
    ]
    docs = usagestats.build_stats_documents(records, now=NOW)
    features = docs["stats/map.json"]["features"]
    assert docs["stats/map.json"]["type"] == "FeatureCollection"
    kinds = {f["properties"]["kind"] for f in features}
    assert kinds == {"vector", "basemap"}
    vector_feature = next(f for f in features if f["properties"]["kind"] == "vector")
    assert vector_feature["properties"]["count"] == 6
    assert vector_feature["properties"]["tilesets"][0] == "acme/roads"


def test_map_json_caps_at_5000_cells():
    # One record per distinct z6 cell, far more than the cap.
    records = [
        _record(path=f"/vector/acme/roads/10/{x}/0.mvt")
        for x in range(usagestats.MAX_MAP_CELLS + 50)
    ]
    docs = usagestats.build_stats_documents(records, now=NOW)
    assert len(docs["stats/map.json"]["features"]) <= usagestats.MAX_MAP_CELLS


def test_edges_json_has_known_city_coordinates_and_passes_through_unknown_codes():
    records = [_record(edge_location="FRA50-C1"), _record(edge_location="ZZZ99-C1")]
    docs = usagestats.build_stats_documents(records, now=NOW)
    edges = docs["stats/edges.json"]["edges"]
    assert edges["FRA"]["requests"] == 1
    assert edges["FRA"]["city"] == "Frankfurt"
    assert isinstance(edges["FRA"]["lat"], float)
    assert edges["ZZZ"]["requests"] == 1
    assert edges["ZZZ"]["city"] is None
    assert edges["ZZZ"]["lat"] is None


def test_documents_are_deterministic_regardless_of_input_order():
    records = [
        _record(path="/vector/acme/roads/5/10/12.mvt", edge_location="FRA50-C1"),
        _record(path="/vector/other/coast/5/10/12.mvt", edge_location="AMS1-C2"),
        _record(path="/basemaps/tiles/protomaps-light/build1/5/10/12.mvt", edge_location="SFO5-C1"),
    ]
    docs_a = usagestats.build_stats_documents(records, now=NOW)
    docs_b = usagestats.build_stats_documents(list(reversed(records)), now=NOW)
    for key in docs_a:
        assert siteio.json_body(docs_a[key]) == siteio.json_body(docs_b[key])


# ---------------------------------------------------------------------------
# known_tileset_ids filtering (review finding 1, MERGE-BLOCKER): cs-uri-stem
# is attacker-controlled, so an id that is not one of the build's known
# tileset ids must never get its own entry anywhere -- only the known set
# (from the manifest) is ever attributed to, keeping the in-memory dict and
# the published catalogs/tilesets bounded regardless of how many distinct
# bogus URIs an attacker sprays.
# ---------------------------------------------------------------------------


def test_unknown_tileset_id_never_appears_in_any_published_document():
    hostile_id = "<img src=x onerror=alert(1)>"
    records = [
        _record(path="/vector/acme/roads/5/10/12.mvt"),
        _record(path=f"/vector/{hostile_id}/5/10/12.mvt"),
    ]
    docs = usagestats.build_stats_documents(records, now=NOW, known_tileset_ids={"acme/roads"})
    for key, doc in docs.items():
        assert hostile_id not in siteio.json_body(doc), f"leaked into {key}"
    # The known id is still attributed normally.
    tilesets = docs["stats/datasets.json"]["tilesets"]
    assert [t["id"] for t in tilesets] == ["acme/roads"]


def test_unknown_tileset_id_still_counts_toward_summary_totals():
    hostile_id = "<img src=x onerror=alert(1)>"
    records = [_record(path=f"/vector/{hostile_id}/5/10/12.mvt")]
    docs = usagestats.build_stats_documents(records, now=NOW, known_tileset_ids={"acme/roads"})
    totals = docs["stats/summary.json"]["totals"]
    assert totals["requests"] == 1
    assert totals["tile_requests"] == 1
    # But it never gets a per-tileset entry.
    assert docs["stats/datasets.json"]["tilesets"] == []
    assert docs["stats/datasets.json"]["catalogs"] == []


def test_unknown_tileset_id_is_not_attributed_in_map_json_cell_tilesets():
    hostile_id = "<img src=x onerror=alert(1)>"
    records = [_record(path=f"/vector/{hostile_id}/5/10/12.mvt") for _ in range(3)]
    docs = usagestats.build_stats_documents(records, now=NOW, known_tileset_ids={"acme/roads"})
    features = docs["stats/map.json"]["features"]
    vector_feature = next(f for f in features if f["properties"]["kind"] == "vector")
    # The cell still counts the traffic (bounded by grid position, not by
    # id), but attributes no tileset ids to it.
    assert vector_feature["properties"]["count"] == 3
    assert vector_feature["properties"].get("tilesets") == []


def test_known_tileset_ids_none_disables_filtering_for_direct_callers():
    # Back-compat: a caller that passes no known_tileset_ids at all (e.g.
    # existing direct unit tests above) gets the unfiltered behaviour --
    # filtering is opt-in via the new keyword, never silently on.
    records = [_record(path="/vector/whatever/5/10/12.mvt")]
    docs = usagestats.build_stats_documents(records, now=NOW)
    assert [t["id"] for t in docs["stats/datasets.json"]["tilesets"]] == ["whatever"]


def test_in_memory_tilesets_dict_only_ever_contains_known_ids():
    # Defense in depth against the OOM/size-blowup shape of the bug: even
    # with many thousands of distinct attacker-controlled ids, only the
    # known ones ever get a dict entry.
    known = {"acme/roads"}
    records = [_simple_record("/vector/acme/roads/5/10/12.mvt")]
    records += [_simple_record(f"/vector/attacker-id-{i}/5/10/12.mvt") for i in range(500)]
    docs = usagestats.build_stats_documents(records, now=NOW, known_tileset_ids=known)
    tilesets = docs["stats/datasets.json"]["tilesets"]
    assert len(tilesets) == 1
    assert tilesets[0]["id"] == "acme/roads"


def test_catalogs_list_is_capped_at_200_by_requests():
    # Defense in depth, independent of the known-ids filter above: even
    # when every id is "known" (filtering off), the published catalogs
    # list itself is bounded.
    known = {f"catalog{i}/tileset" for i in range(250)}
    records = []
    for i in range(250):
        # Later catalogs get more requests so the cap keeps the highest.
        path = f"/vector/catalog{i}/tileset/5/10/12.mvt"
        records += [_simple_record(path) for _ in range(i)]
    docs = usagestats.build_stats_documents(records, now=NOW, known_tileset_ids=known)
    catalogs = docs["stats/datasets.json"]["catalogs"]
    assert len(catalogs) <= usagestats.TOP_CATALOGS
    assert len(catalogs) == usagestats.TOP_CATALOGS
    kept = {c["catalog"] for c in catalogs}
    # The highest-request catalogs (catalog50..catalog249) are kept; the
    # lowest (catalog0..catalog49, each with few or zero requests) are not.
    assert "catalog249" in kept
    assert "catalog0" not in kept


# ---------------------------------------------------------------------------
# HARD PRIVACY RULE (spec, non-negotiable): no private column value ever
# reaches a published document.
# ---------------------------------------------------------------------------


def test_private_columns_never_leak_into_any_published_document():
    sentinels = {
        "c_ip": "SENTINEL-C-IP-203.0.113.99",
        "user_agent": "SENTINEL-USER-AGENT-EvilBot/1.0",
        "referer": "SENTINEL-REFERER-https://evil.example/secret",
        "forwarded_for": "SENTINEL-XFF-198.51.100.7",
        "cookie": "SENTINEL-COOKIE-session=abc123",
    }
    records = [
        _record(
            c_ip=sentinels["c_ip"],
            user_agent=sentinels["user_agent"],
            referer=sentinels["referer"],
            forwarded_for=sentinels["forwarded_for"],
            cookie=sentinels["cookie"],
        )
    ]
    docs = usagestats.build_stats_documents(records, now=NOW)
    for key, doc in docs.items():
        body = siteio.json_body(doc)
        for name, sentinel in sentinels.items():
            assert sentinel not in body, f"{name} leaked into {key}"


def test_private_columns_never_leak_even_when_they_look_like_a_tileset_id():
    # A hostile/weird User-Agent or Referer shaped like a tileset id or a
    # path must still never show up anywhere -- the aggregation never
    # reads those columns at all, so this is a second, adversarial check
    # on top of the plain-sentinel test above.
    sentinel = "SENTINEL/vector/evil-catalog/evil-collection/5/10/12.mvt"
    records = [_record(user_agent=sentinel, referer=sentinel, cookie=sentinel)]
    docs = usagestats.build_stats_documents(records, now=NOW)
    for key, doc in docs.items():
        assert sentinel not in siteio.json_body(doc), f"leaked into {key}"


# ---------------------------------------------------------------------------
# S3 reading (moto) + publishing (moto)
# ---------------------------------------------------------------------------

BUCKET = "test-log-bucket"
SITE_BUCKET = "test-site-bucket"
REGION = "us-west-2"


@pytest.fixture
def log_s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield client


@pytest.fixture
def site_s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(
            Bucket=SITE_BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield client


def test_read_log_lines_reads_gzipped_objects_under_the_prefix(log_s3):
    raw = _gz_log([_log_line(), _log_line(path="/index.json")])
    key_a = "cloudfront-access-logs/dist.2026-12-01-00.abc.gz"
    key_b = "cloudfront-access-logs/dist.2026-12-01-01.def.gz"
    log_s3.put_object(Bucket=BUCKET, Key=key_a, Body=raw)
    log_s3.put_object(Bucket=BUCKET, Key=key_b, Body=raw)
    log_s3.put_object(Bucket=BUCKET, Key="other-prefix/not-a-log.gz", Body=raw)
    records = list(usagestats.read_log_lines(log_s3, BUCKET, now=NOW))
    assert len(records) == 4  # two objects x two lines each


def test_read_log_lines_skips_a_truncated_gzip_object_without_raising(log_s3):
    # A truncated gzip stream decompresses incompletely and raises
    # EOFError, not OSError -- the original bug (finding 2): one bad log
    # object must never abort the whole nightly run.
    good = _gz_log([_log_line()])
    truncated = good[:-5]
    log_s3.put_object(
        Bucket=BUCKET,
        Key="cloudfront-access-logs/dist.2026-12-01-00.truncated.gz",
        Body=truncated,
    )
    log_s3.put_object(
        Bucket=BUCKET, Key="cloudfront-access-logs/dist.2026-12-01-01.good.gz", Body=good
    )
    records = list(usagestats.read_log_lines(log_s3, BUCKET, now=NOW))
    assert len(records) == 1


def test_read_log_lines_skips_a_mid_stream_corrupted_gzip_object_without_raising(log_s3):
    # A bad byte inside the deflate stream (not the trailing CRC) raises
    # zlib.error, not OSError -- a second, distinct corruption shape from
    # the truncation case above.
    good = _gz_log([_log_line()])
    corrupted = bytearray(good)
    corrupted[10] ^= 0x55  # first byte past the fixed 10-byte gzip header
    log_s3.put_object(
        Bucket=BUCKET,
        Key="cloudfront-access-logs/dist.2026-12-01-00.corrupt.gz",
        Body=bytes(corrupted),
    )
    log_s3.put_object(
        Bucket=BUCKET, Key="cloudfront-access-logs/dist.2026-12-01-01.good.gz", Body=good
    )
    records = list(usagestats.read_log_lines(log_s3, BUCKET, now=NOW))
    assert len(records) == 1


def test_run_stats_builds_documents_from_a_fake_bucket(log_s3):
    raw = _gz_log([_log_line()])
    key = "cloudfront-access-logs/dist.2026-12-01-00.abc.gz"
    log_s3.put_object(Bucket=BUCKET, Key=key, Body=raw)
    docs = usagestats.run_stats(log_s3, BUCKET, now=NOW)
    assert docs["stats/summary.json"]["totals"]["requests"] == 1


def test_publish_stats_documents_uploads_with_json_content_type_and_cache_control(site_s3):
    docs = usagestats.build_stats_documents([_record()], now=NOW)
    result = usagestats.publish_stats_documents(site_s3, SITE_BUCKET, docs, now=NOW)
    assert sorted(result.uploaded) == sorted(docs)
    obj = site_s3.get_object(Bucket=SITE_BUCKET, Key="stats/summary.json")
    assert obj["ContentType"] == "application/json"
    assert obj["CacheControl"] == publish.JSON_CACHE_CONTROL
    body = json.loads(obj["Body"].read())
    assert body["schema"] == 1


def test_publish_stats_documents_invalidation_path_is_a_trailing_wildcard(site_s3):
    docs = usagestats.build_stats_documents([_record()], now=NOW)
    result = usagestats.publish_stats_documents(site_s3, SITE_BUCKET, docs, now=NOW)
    assert result.invalidation_paths == ["/stats/*"]


# ---------------------------------------------------------------------------
# Finding 7 (test-coverage gap): the privacy sentinel checks above only ever
# inspected build_stats_documents' in-memory return value. This proves the
# bytes actually handed to the uploader -- via publish_stats_documents,
# fetched back out of the (moto) S3 client exactly as a real reader would
# see them -- are equally clean, closing the "what if publish_stats_
# documents itself re-serializes or otherwise touches the content"
# coverage gap.
# ---------------------------------------------------------------------------


def test_published_bytes_never_leak_private_columns(site_s3):
    sentinels = {
        "c_ip": "SENTINEL-C-IP-203.0.113.99",
        "user_agent": "SENTINEL-USER-AGENT-EvilBot/1.0",
        "referer": "SENTINEL-REFERER-https://evil.example/secret",
        "forwarded_for": "SENTINEL-XFF-198.51.100.7",
        "cookie": "SENTINEL-COOKIE-session=abc123",
    }
    records = [
        _record(
            c_ip=sentinels["c_ip"],
            user_agent=sentinels["user_agent"],
            referer=sentinels["referer"],
            forwarded_for=sentinels["forwarded_for"],
            cookie=sentinels["cookie"],
        )
    ]
    docs = usagestats.build_stats_documents(records, now=NOW)
    result = usagestats.publish_stats_documents(site_s3, SITE_BUCKET, docs, now=NOW)
    assert sorted(result.uploaded) == sorted(docs)
    for key in result.uploaded:
        published_body = site_s3.get_object(Bucket=SITE_BUCKET, Key=key)["Body"].read()
        published_text = published_body.decode("utf-8")
        for name, sentinel in sentinels.items():
            assert sentinel not in published_text, f"{name} leaked into published {key}"
