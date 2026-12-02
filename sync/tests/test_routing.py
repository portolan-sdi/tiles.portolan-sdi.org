"""Unit tests for ``routing.py`` (docs/contracts.md §6/§11, spec D4).

Pure logic, no network, no AWS. The grouping and measurement test data
below are the hosts and numbers from
``.superpowers/sdd/2026-12-02-multi-region-gateway/multiregion-measurements.md``.
"""

from __future__ import annotations

import hashlib

import pytest

from portolan_tiles_sync.routing import (
    CONSECUTIVE_RUNS,
    HOME_REGION_FALLBACK_REASON,
    KVS_SIZE_WARN_BYTES,
    MARGIN_FRACTION,
    MARGIN_MS,
    MAX_ROUTING_KEYS,
    GroupAssignment,
    assign_group,
    desired_routing_keys,
    gateway_keys_by_group,
    group_members,
    median_ms,
    previous_routing_groups,
    routing_document,
    routing_key,
    routing_size_warnings,
    routing_state,
    sample_urls,
    storage_group_key,
)

HOME_REGION = "us-west-2"


# ---------------------------------------------------------------------------
# storage_group_key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://storage.googleapis.com/carto-open-catalogs/a/b.pmtiles",
            "https://storage.googleapis.com/carto-open-catalogs",
        ),
        (
            "https://example.blob.core.windows.net/utrecht/x.pmtiles",
            "https://example.blob.core.windows.net/utrecht",
        ),
        (
            "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/p/v4.pmtiles",
            "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop",
        ),
        (
            "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/x/base.pmtiles",
            "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com",
        ),
        ("https://parquetry.geomermaids.com/a/b.pmtiles", "https://parquetry.geomermaids.com"),
        ("https://pub-abc.r2.dev/x.pmtiles", "https://pub-abc.r2.dev"),
        ("http://insecure/x.pmtiles", ""),
        ("not a url", ""),
    ],
)
def test_storage_group_key(url: str, expected: str) -> None:
    assert storage_group_key(url) == expected


def test_storage_group_key_is_case_insensitive_on_scheme_and_host() -> None:
    assert storage_group_key("HTTPS://Storage.GoogleAPIs.com/Bucket/x.pmtiles") == (
        "https://storage.googleapis.com/Bucket"
    )


def test_storage_group_key_never_raises_on_a_hostile_url() -> None:
    hostile = "https://" + "a" * 5000 + ".example.com/x.pmtiles"
    assert storage_group_key(hostile) == ""
    assert storage_group_key("https://[::1]/x.pmtiles") == ""
    assert storage_group_key("") == ""


def test_path_style_s3_legacy_global_endpoint_is_multi_tenant() -> None:
    assert storage_group_key("https://s3.amazonaws.com/some-bucket/key.pmtiles") == (
        "https://s3.amazonaws.com/some-bucket"
    )


def test_r2_cloudflarestorage_host_is_multi_tenant() -> None:
    assert storage_group_key("https://account123.r2.cloudflarestorage.com/bucket/x.pmtiles") == (
        "https://account123.r2.cloudflarestorage.com/bucket"
    )


# ---------------------------------------------------------------------------
# group_members / gateway_keys_by_group
# ---------------------------------------------------------------------------

_GATEWAY = {
    "vector": {
        "carto/boundaries": {
            "u": "https://storage.googleapis.com/carto-open-catalogs/a.pmtiles",
            "v": "abc",
            "t": "mvt",
            "z": [0, 10],
        },
        "carto/roads": {
            "u": "https://storage.googleapis.com/carto-open-catalogs/b.pmtiles",
            "v": "def",
            "t": "mvt",
            "z": [0, 10],
        },
        "geomermaids/parcels": {
            "u": "https://parquetry.geomermaids.com/p.pmtiles",
            "v": "ghi",
            "t": "mvt",
            "z": [0, 10],
        },
    },
    "basemaps": {
        "protomaps/abc123": {
            "u": "https://storage.googleapis.com/carto-open-catalogs/base.pmtiles",
            "v": "jkl",
            "t": "mvt",
            "z": [0, 15],
        }
    },
}


def test_group_members_groups_vector_and_basemap_urls_together() -> None:
    members = group_members(_GATEWAY)
    gcs_group = "https://storage.googleapis.com/carto-open-catalogs"
    assert members[gcs_group] == [
        "https://storage.googleapis.com/carto-open-catalogs/a.pmtiles",
        "https://storage.googleapis.com/carto-open-catalogs/b.pmtiles",
        "https://storage.googleapis.com/carto-open-catalogs/base.pmtiles",
    ]
    assert members["https://parquetry.geomermaids.com"] == [
        "https://parquetry.geomermaids.com/p.pmtiles"
    ]


def test_group_members_ignores_an_unusable_url() -> None:
    gateway = {"vector": {"bad/one": {"u": "not a url", "v": "x", "t": "mvt", "z": [0, 1]}}}
    assert group_members(gateway) == {}


def test_gateway_keys_by_group_covers_basemap_builds() -> None:
    keys = gateway_keys_by_group(_GATEWAY)
    gcs_group = "https://storage.googleapis.com/carto-open-catalogs"
    assert keys[gcs_group] == ["carto/boundaries", "carto/roads", "protomaps/abc123"]
    assert keys["https://parquetry.geomermaids.com"] == ["geomermaids/parcels"]


# ---------------------------------------------------------------------------
# sample_urls / median_ms
# ---------------------------------------------------------------------------


def test_sample_urls_returns_everything_under_the_limit() -> None:
    assert sample_urls(["b", "a", "c"], limit=4) == ["a", "b", "c"]


def test_sample_urls_is_deterministic_and_evenly_spaced() -> None:
    urls = [f"u{i}" for i in range(10)]
    first = sample_urls(urls, limit=4)
    second = sample_urls(list(reversed(urls)), limit=4)
    assert first == second
    assert len(first) == 4
    assert first[0] == "u0"
    assert first[-1] == "u9"


def test_sample_urls_deduplicates() -> None:
    assert sample_urls(["a", "a", "b"], limit=4) == ["a", "b"]


def test_median_ms_of_empty_is_none() -> None:
    assert median_ms([]) is None


def test_median_ms_of_values() -> None:
    assert median_ms([398.0, 41.0]) == pytest.approx(219.5)
    assert median_ms([1.0, 2.0, 3.0]) == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# assign_group -- one branch per test, using the measured numbers
# ---------------------------------------------------------------------------


def test_switches_a_new_group_immediately_when_the_margin_is_met() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous=None,
        home_region=HOME_REGION,
    )
    assert result == GroupAssignment(
        region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
    )


def test_a_new_group_below_margin_stays_in_the_home_region() -> None:
    result = assign_group(
        medians={"us-west-2": 24.0, "eu-central-1": 17.0},
        previous=None,
        home_region=HOME_REGION,
    )
    assert result.region == HOME_REGION
    assert result.pending_region is None
    assert result.pending_runs == 0
    assert result.reason == HOME_REGION_FALLBACK_REASON


def test_a_new_group_whose_home_region_did_not_report_stays_home() -> None:
    result = assign_group(
        medians={"eu-central-1": 41.0},
        previous=None,
        home_region=HOME_REGION,
    )
    assert result.region == HOME_REGION
    assert result.reason == HOME_REGION_FALLBACK_REASON


def test_first_of_two_runs_keeps_the_current_region_and_records_pending() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "us-west-2"},
        home_region=HOME_REGION,
    )
    assert result.region == "us-west-2"
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1


def test_second_consecutive_run_switches() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1},
        home_region=HOME_REGION,
    )
    assert result.region == "eu-central-1"
    assert result.pending_region is None
    assert result.pending_runs == 0
    assert CONSECUTIVE_RUNS == 2


def test_a_pending_region_that_changes_restarts_the_count() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "us-west-2", "pending_region": "ap-southeast-1", "pending_runs": 1},
        home_region=HOME_REGION,
    )
    assert result.region == "us-west-2"
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1


def test_a_near_tie_never_moves_across_three_runs() -> None:
    # REVIEW FOCUS 4: eu-central-1 41.0 vs eu-west-3 38.0 -- fails both the
    # 25% and the 20 ms tests, so three runs in a row must all hold still.
    medians = {"eu-central-1": 41.0, "eu-west-3": 38.0}
    previous: dict | None = {"region": "eu-central-1"}
    for _ in range(3):
        result = assign_group(medians=medians, previous=previous, home_region="eu-central-1")
        assert result.region == "eu-central-1"
        assert result.pending_region is None
        assert result.pending_runs == 0
        previous = {
            "region": result.region,
            "pending_region": result.pending_region,
            "pending_runs": result.pending_runs,
        }


def test_a_margin_in_percent_but_not_in_milliseconds_does_not_move() -> None:
    # (24.0 - 17.0) / 24.0 = 29% >= 25%, but only 7 ms < 20 ms.
    result = assign_group(
        medians={"A": 24.0, "B": 17.0},
        previous={"region": "A"},
        home_region="A",
    )
    assert result.region == "A"
    assert result.pending_region is None
    assert result.pending_runs == 0


def test_a_margin_in_milliseconds_but_not_in_percent_does_not_move() -> None:
    # 398.0 - 310.0 = 88 ms >= 20 ms, but only 22% < 25%.
    result = assign_group(
        medians={"A": 398.0, "B": 310.0},
        previous={"region": "A"},
        home_region="A",
    )
    assert result.region == "A"
    assert result.pending_region is None
    assert result.pending_runs == 0


def test_a_group_whose_current_region_did_not_report_keeps_it() -> None:
    # REVIEW FOCUS 5: medians lack us-west-2 -> region us-west-2, reason
    # names the missing measurement, and any pending progress survives.
    result = assign_group(
        medians={"eu-central-1": 100.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1},
        home_region=HOME_REGION,
    )
    assert result.region == "us-west-2"
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1
    assert "us-west-2" in result.reason


def test_a_group_whose_measurement_entirely_failed_keeps_its_assignment() -> None:
    result = assign_group(
        medians={},
        previous={"region": "eu-central-1", "pending_region": None, "pending_runs": 0},
        home_region=HOME_REGION,
    )
    assert result.region == "eu-central-1"
    assert result.pending_region is None
    assert result.pending_runs == 0


def test_the_best_region_already_current_clears_pending() -> None:
    result = assign_group(
        medians={"us-west-2": 41.0, "eu-central-1": 398.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1},
        home_region=HOME_REGION,
    )
    assert result.region == "us-west-2"
    assert result.pending_region is None
    assert result.pending_runs == 0


def test_assign_group_breaks_ties_deterministically() -> None:
    # Two regions tied at the minimum: the alphabetically-first one wins,
    # regardless of dict iteration order.
    result_a = assign_group(
        medians={"zz-region": 10.0, "aa-region": 10.0},
        previous=None,
        home_region="zz-region",
    )
    result_b = assign_group(
        medians={"aa-region": 10.0, "zz-region": 10.0},
        previous=None,
        home_region="zz-region",
    )
    assert result_a == result_b


def test_margin_constants_match_the_spec() -> None:
    assert MARGIN_FRACTION == 0.25
    assert MARGIN_MS == 20.0
    assert CONSECUTIVE_RUNS == 2


# ---------------------------------------------------------------------------
# routing_key / desired_routing_keys
# ---------------------------------------------------------------------------


def test_routing_key_is_the_first_32_hex_of_sha256() -> None:
    expected = hashlib.sha256(b"carto/boundaries").hexdigest()[:32]
    assert routing_key("carto/boundaries") == expected
    assert len(routing_key("carto/boundaries")) == 32


def test_desired_keys_omit_home_region_groups() -> None:
    keys_by_group = {
        "https://storage.googleapis.com/carto-open-catalogs": ["carto/boundaries"],
        "https://parquetry.geomermaids.com": ["geomermaids/parcels"],
    }
    assignments = {
        "https://storage.googleapis.com/carto-open-catalogs": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
        ),
        "https://parquetry.geomermaids.com": GroupAssignment(
            region=HOME_REGION,
            pending_region=None,
            pending_runs=0,
            reason=HOME_REGION_FALLBACK_REASON,
        ),
    }
    desired = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired == {routing_key("carto/boundaries"): "eu-central-1"}


def test_desired_keys_cover_basemap_builds() -> None:
    keys_by_group = {
        "https://storage.googleapis.com/carto-open-catalogs": [
            "carto/boundaries",
            "protomaps/abc123",
        ],
    }
    assignments = {
        "https://storage.googleapis.com/carto-open-catalogs": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
        ),
    }
    desired = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired[routing_key("protomaps/abc123")] == "eu-central-1"
    assert desired[routing_key("carto/boundaries")] == "eu-central-1"


def test_desired_keys_skip_a_group_with_no_assignment() -> None:
    desired = desired_routing_keys(
        keys_by_group={"g": ["x"]}, assignments={}, home_region=HOME_REGION
    )
    assert desired == {}


# ---------------------------------------------------------------------------
# routing_state / previous_routing_groups
# ---------------------------------------------------------------------------


def test_routing_state_records_medians_pending_and_counts() -> None:
    assignments = {
        "group-a": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
        ),
        "group-b": GroupAssignment(
            region=HOME_REGION,
            pending_region="eu-west-3",
            pending_runs=1,
            reason="pending",
        ),
    }
    medians_by_group = {
        "group-a": {"us-west-2": 398.0, "eu-central-1": 41.0},
        "group-b": {"us-west-2": 24.0, "eu-west-3": 17.0},
    }
    keys_by_group = {
        "group-a": ["carto/boundaries", "carto/roads"],
        "group-b": ["geomermaids/parcels"],
    }
    state = routing_state(
        assignments=assignments,
        medians_by_group=medians_by_group,
        keys_by_group=keys_by_group,
        regions=["us-west-2", "eu-central-1", "eu-west-3"],
        measured_iso="2026-12-02T00:00:00Z",
    )
    assert state["schema"] == 1
    assert state["measured"] == "2026-12-02T00:00:00Z"
    assert state["regions"] == ["us-west-2", "eu-central-1", "eu-west-3"]
    group_a = state["groups"]["group-a"]
    assert group_a["region"] == "eu-central-1"
    assert group_a["pending_region"] is None
    assert group_a["pending_runs"] == 0
    assert group_a["medians_ms"] == {"us-west-2": 398.0, "eu-central-1": 41.0}
    assert group_a["samples"] == 2
    assert group_a["tilesets"] == 2
    assert group_a["reason"] == "new group"
    group_b = state["groups"]["group-b"]
    assert group_b["pending_region"] == "eu-west-3"
    assert group_b["pending_runs"] == 1
    assert group_b["tilesets"] == 1


def test_previous_routing_groups_round_trips_a_well_formed_state() -> None:
    state = routing_state(
        assignments={
            "group-a": GroupAssignment(
                region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
            )
        },
        medians_by_group={"group-a": {"eu-central-1": 41.0}},
        keys_by_group={"group-a": ["carto/boundaries"]},
        regions=["eu-central-1"],
        measured_iso="2026-12-02T00:00:00Z",
    )
    previous_full = {"gateway_routing": state}
    groups, warnings = previous_routing_groups(previous_full)
    assert warnings == []
    assert groups["group-a"]["region"] == "eu-central-1"


def test_previous_routing_groups_drops_a_malformed_entry_with_a_warning() -> None:
    previous_full = {
        "gateway_routing": {
            "schema": 1,
            "measured": "…",
            "regions": [],
            "groups": {
                "good": {
                    "region": "eu-central-1",
                    "pending_region": None,
                    "pending_runs": 0,
                    "medians_ms": {"eu-central-1": 41.0},
                    "samples": 1,
                    "tilesets": 1,
                    "reason": "new group",
                },
                "bad": {"region": "eu-central-1"},  # missing required members
                "worse": "not even an object",
            },
        }
    }
    groups, warnings = previous_routing_groups(previous_full)
    assert set(groups) == {"good"}
    assert len(warnings) == 2


def test_previous_routing_groups_handles_no_previous_manifest() -> None:
    assert previous_routing_groups(None) == ({}, [])


def test_previous_routing_groups_handles_a_missing_section() -> None:
    assert previous_routing_groups({"tilesets": {}}) == ({}, [])


# ---------------------------------------------------------------------------
# routing_document
# ---------------------------------------------------------------------------


def test_routing_document_shape() -> None:
    document = routing_document({"abc": "eu-central-1"}, generated_iso="2026-12-02T00:00:00Z")
    assert document == {
        "schema": 1,
        "generated": "2026-12-02T00:00:00Z",
        "keys": {"abc": "eu-central-1"},
    }


# ---------------------------------------------------------------------------
# routing_size_warnings
# ---------------------------------------------------------------------------


def test_routing_size_warnings_is_empty_for_a_small_table() -> None:
    assert routing_size_warnings({"abc": "eu-central-1"}) == []


def test_routing_size_warnings_fire_above_four_megabytes() -> None:
    # Each entry is far smaller than this, so pad a single value to push
    # the serialized table's size over KVS_SIZE_WARN_BYTES without needing
    # anywhere near MAX_ROUTING_KEYS entries.
    keys = {"only-key": "x" * (KVS_SIZE_WARN_BYTES + 1024)}
    warnings = routing_size_warnings(keys)
    assert any("byte" in warning for warning in warnings)


def test_more_than_fifty_thousand_keys_is_a_warning_not_a_crash() -> None:
    keys = {f"{i:032x}": "eu-central-1" for i in range(MAX_ROUTING_KEYS + 1)}
    warnings = routing_size_warnings(keys)
    assert any("key" in warning for warning in warnings)
