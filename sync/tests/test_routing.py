"""Unit tests for ``routing.py`` (docs/contracts.md §6/§11, spec D4).

Pure logic, no network, no AWS. The grouping and measurement test data
below are the hosts and numbers from
``.superpowers/sdd/2026-12-02-multi-region-gateway/multiregion-measurements.md``.
"""

from __future__ import annotations

import hashlib

import pytest

from portolan_tiles_sync import guard, routing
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
        (
            # Source Cooperative mirror-lookup brief, item 5: a path-style
            # S3 URL in an arbitrary (non-us-west-2) region, with a dotted
            # bucket name, groups by that bucket just like the us-west-2 one
            # above -- ``_PATH_STYLE_S3_RE`` matches any region already.
            "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/"
            "fieldmaps/international/file.pmtiles",
            "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop",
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
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result == GroupAssignment(
        region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
    )


def test_a_new_group_below_margin_stays_in_the_home_region() -> None:
    result = assign_group(
        medians={"us-west-2": 24.0, "eu-central-1": 17.0},
        previous=None,
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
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
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.region == HOME_REGION
    assert result.reason == HOME_REGION_FALLBACK_REASON


def test_first_of_two_runs_keeps_the_current_region_and_records_pending() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "us-west-2"},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.region == "us-west-2"
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1


def test_second_consecutive_run_switches() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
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
        # ap-southeast-1 stays configured so this exercises the "a different
        # region was pending" restart branch, not the F2 decommissioning one.
        configured_regions=[HOME_REGION, "eu-central-1", "ap-southeast-1"],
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
        result = assign_group(
            medians=medians,
            previous=previous,
            home_region="eu-central-1",
            configured_regions=["eu-central-1", "eu-west-3"],
        )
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
        configured_regions=["A", "B"],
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
        configured_regions=["A", "B"],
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
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.region == "us-west-2"
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1
    assert "us-west-2" in result.reason


def test_a_group_whose_current_region_median_is_nan_this_run_keeps_its_assignment() -> None:
    # Task 9 hardening (2): the CURRENT region is still configured, but its
    # own median this run is NaN -- treated as "did not report" (F1), so
    # the group keeps its current assignment untouched, same as an absent
    # measurement.
    result = assign_group(
        medians={"us-west-2": float("nan"), "eu-central-1": 10.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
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
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.region == "eu-central-1"
    assert result.pending_region is None
    assert result.pending_runs == 0


def test_the_best_region_already_current_clears_pending() -> None:
    result = assign_group(
        medians={"us-west-2": 41.0, "eu-central-1": 398.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": 1},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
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
        configured_regions=["zz-region", "aa-region"],
    )
    result_b = assign_group(
        medians={"aa-region": 10.0, "zz-region": 10.0},
        previous=None,
        home_region="zz-region",
        configured_regions=["zz-region", "aa-region"],
    )
    assert result_a == result_b


def test_margin_constants_match_the_spec() -> None:
    assert MARGIN_FRACTION == 0.25
    assert MARGIN_MS == 20.0
    assert CONSECUTIVE_RUNS == 2


# ---------------------------------------------------------------------------
# fix round 1, F1: non-numeric / non-finite / negative medians
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), -10.0, None, "17", [1, 2], True],
    ids=["nan", "inf", "-inf", "negative", "none", "string", "list", "bool"],
)
def test_a_non_numeric_or_non_finite_median_is_treated_as_not_reported(bad_value: object) -> None:
    # In both dict orders: the result must not depend on iteration order.
    for medians in (
        {"us-west-2": 50.0, "eu-central-1": bad_value},
        {"eu-central-1": bad_value, "us-west-2": 50.0},
    ):
        result = assign_group(
            medians=medians,
            previous=None,
            home_region=HOME_REGION,
            configured_regions=[HOME_REGION, "eu-central-1"],
        )
        assert result.region == HOME_REGION
        assert result.reason == HOME_REGION_FALLBACK_REASON


def test_the_reviewers_nan_example_does_not_pick_an_arbitrary_region() -> None:
    # {'us-west-2': nan, 'eu-central-1': 10.0}, in both dict orders.
    for medians in (
        {"us-west-2": float("nan"), "eu-central-1": 10.0},
        {"eu-central-1": 10.0, "us-west-2": float("nan")},
    ):
        result = assign_group(
            medians=medians,
            previous=None,
            home_region=HOME_REGION,
            configured_regions=[HOME_REGION, "eu-central-1"],
        )
        # us-west-2 (home) did not report a usable median -> stays home.
        assert result.region == HOME_REGION
        assert result.reason == HOME_REGION_FALLBACK_REASON


def test_a_negative_median_never_wins_an_existing_groups_comparison() -> None:
    for medians in (
        {"us-west-2": 50.0, "eu-central-1": -5.0},
        {"eu-central-1": -5.0, "us-west-2": 50.0},
    ):
        result = assign_group(
            medians=medians,
            previous={"region": "us-west-2"},
            home_region=HOME_REGION,
            configured_regions=[HOME_REGION, "eu-central-1"],
        )
        assert result.region == "us-west-2"
        assert result.pending_region is None
        assert result.pending_runs == 0


# ---------------------------------------------------------------------------
# fix round 1, F2: configured_regions
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Task 9 hardening (3): a non-numeric previous pending_runs must not raise.
# A caller that builds ``previous`` by hand (bypassing
# ``previous_routing_groups``'s own shape check) could otherwise crash
# ``assign_group`` via ``int("not a number" or 0)``.
# ---------------------------------------------------------------------------


def test_a_non_numeric_previous_pending_runs_does_not_raise_when_region_absent() -> None:
    result = assign_group(
        medians={"eu-central-1": 100.0},
        previous={
            "region": "us-west-2",
            "pending_region": "eu-central-1",
            "pending_runs": "not a number",
        },
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.region == "us-west-2"
    assert result.pending_runs == 0


def test_a_non_numeric_previous_pending_runs_does_not_raise_when_margin_met() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={
            "region": "us-west-2",
            "pending_region": "eu-central-1",
            "pending_runs": "not a number",
        },
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    # Treated as 0 -> this run's win starts a fresh count at 1, not a crash.
    assert result.region == "us-west-2"
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1


def test_a_negative_previous_pending_runs_is_treated_as_zero() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "us-west-2", "pending_region": "eu-central-1", "pending_runs": -5},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.pending_runs == 1


def test_assign_group_requires_home_region_to_be_configured_first() -> None:
    with pytest.raises(ValueError):
        assign_group(
            medians={},
            previous=None,
            home_region="eu-central-1",
            configured_regions=["us-west-2", "eu-central-1"],
        )


def test_assign_group_rejects_empty_configured_regions() -> None:
    with pytest.raises(ValueError):
        assign_group(medians={}, previous=None, home_region=HOME_REGION, configured_regions=[])


def test_a_decommissioned_current_region_is_treated_as_no_history() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": "sa-east-1", "pending_region": None, "pending_runs": 0},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    assert result.region == "eu-central-1"
    assert result.reason == "new group"


def test_a_decommissioned_pending_region_is_cleared_not_kept() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": HOME_REGION, "pending_region": "sa-east-1", "pending_runs": 1},
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION, "eu-central-1"],
    )
    # The old, decommissioned pending region is cleared, so this run's real
    # candidate (eu-central-1) restarts its own count at 1, not 2.
    assert result.region == HOME_REGION
    assert result.pending_region == "eu-central-1"
    assert result.pending_runs == 1


def test_a_stray_median_for_an_unconfigured_region_is_ignored() -> None:
    result = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous=None,
        home_region=HOME_REGION,
        configured_regions=[HOME_REGION],
    )
    assert result.region == HOME_REGION
    assert result.reason == HOME_REGION_FALLBACK_REASON


# ---------------------------------------------------------------------------
# margin boundary (minors)
# ---------------------------------------------------------------------------


def test_margin_boundary_exactly_met_switches_immediately() -> None:
    # 80 -> 60: exactly 25% improvement and exactly 20 ms.
    result = assign_group(
        medians={"A": 80.0, "B": 60.0},
        previous=None,
        home_region="A",
        configured_regions=["A", "B"],
    )
    assert result.region == "B"
    assert result.reason == "new group"


def test_margin_boundary_just_under_in_ms_does_not_move() -> None:
    # 80 -> 60.1: 19.9 ms improvement, just under the 20 ms floor.
    result = assign_group(
        medians={"A": 80.0, "B": 60.1},
        previous=None,
        home_region="A",
        configured_regions=["A", "B"],
    )
    assert result.region == "A"
    assert result.reason == HOME_REGION_FALLBACK_REASON


def test_margin_boundary_exactly_25_percent_but_under_20ms_does_not_move() -> None:
    # 70 -> 52.5: exactly 25% improvement but only 17.5 ms.
    result = assign_group(
        medians={"A": 70.0, "B": 52.5},
        previous=None,
        home_region="A",
        configured_regions=["A", "B"],
    )
    assert result.region == "A"
    assert result.reason == HOME_REGION_FALLBACK_REASON


def test_a_pending_win_must_be_consecutive_not_merely_twice() -> None:
    configured = [HOME_REGION, "eu-central-1"]
    run1 = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={"region": HOME_REGION},
        home_region=HOME_REGION,
        configured_regions=configured,
    )
    assert run1.pending_region == "eu-central-1"
    assert run1.pending_runs == 1

    # The margin fails on the very next run -- the first win does not survive.
    run2 = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 380.0},
        previous={
            "region": run1.region,
            "pending_region": run1.pending_region,
            "pending_runs": run1.pending_runs,
        },
        home_region=HOME_REGION,
        configured_regions=configured,
    )
    assert run2.pending_region is None
    assert run2.pending_runs == 0

    # Meeting the margin again starts a fresh count, not a continuation.
    run3 = assign_group(
        medians={"us-west-2": 398.0, "eu-central-1": 41.0},
        previous={
            "region": run2.region,
            "pending_region": run2.pending_region,
            "pending_runs": run2.pending_runs,
        },
        home_region=HOME_REGION,
        configured_regions=configured,
    )
    assert run3.region == HOME_REGION  # did not switch -- the wins were not consecutive
    assert run3.pending_region == "eu-central-1"
    assert run3.pending_runs == 1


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
    desired, warnings = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired == {routing_key("carto/boundaries"): "eu-central-1"}
    assert warnings == []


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
    desired, warnings = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired[routing_key("protomaps/abc123")] == "eu-central-1"
    assert desired[routing_key("carto/boundaries")] == "eu-central-1"
    assert warnings == []


def test_desired_keys_skip_a_group_with_no_assignment() -> None:
    desired, warnings = desired_routing_keys(
        keys_by_group={"g": ["x"]}, assignments={}, home_region=HOME_REGION
    )
    assert desired == {}
    assert warnings == []


def test_desired_keys_collision_with_different_regions_falls_back_to_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routing, "routing_key", lambda gateway_key: "collide")
    keys_by_group = {"group-a": ["key1"], "group-b": ["key2"]}
    assignments = {
        "group-a": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="x"
        ),
        "group-b": GroupAssignment(
            region="eu-west-3", pending_region=None, pending_runs=0, reason="y"
        ),
    }
    desired, warnings = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired == {}
    assert len(warnings) == 1
    assert "key1" in warnings[0]
    assert "key2" in warnings[0]


def test_desired_keys_collision_warning_truncates_long_gateway_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Task 9 hardening (1): the colliding gateway keys are publisher-
    # controlled tileset IDs with no length bound of their own; the
    # collision warning must echo them through the package's existing
    # bounded-echo helper (``guard.item_hint``), not raw.
    monkeypatch.setattr(routing, "routing_key", lambda gateway_key: "collide")
    long_key1 = "a" * 5000
    long_key2 = "b" * 5000
    keys_by_group = {"group-a": [long_key1], "group-b": [long_key2]}
    assignments = {
        "group-a": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="x"
        ),
        "group-b": GroupAssignment(
            region="eu-west-3", pending_region=None, pending_runs=0, reason="y"
        ),
    }
    desired, warnings = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired == {}
    assert len(warnings) == 1
    assert long_key1 not in warnings[0]
    assert long_key2 not in warnings[0]
    assert guard.item_hint(long_key1) in warnings[0]
    assert guard.item_hint(long_key2) in warnings[0]


def test_desired_keys_collision_with_the_same_region_writes_one_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routing, "routing_key", lambda gateway_key: "collide")
    keys_by_group = {"group-a": ["key1"], "group-b": ["key2"]}
    assignments = {
        "group-a": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="x"
        ),
        "group-b": GroupAssignment(
            region="eu-central-1", pending_region=None, pending_runs=0, reason="y"
        ),
    }
    desired, warnings = desired_routing_keys(
        keys_by_group=keys_by_group, assignments=assignments, home_region=HOME_REGION
    )
    assert desired == {"collide": "eu-central-1"}
    assert warnings == []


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
        samples_by_group={"group-a": 4},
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
    # samples (fix round 1, F4) is the sampled-URL count supplied by the
    # caller, NOT the number of regions that reported a median.
    assert group_a["samples"] == 4
    assert group_a["tilesets"] == 2
    assert group_a["reason"] == "new group"
    group_b = state["groups"]["group-b"]
    assert group_b["pending_region"] == "eu-west-3"
    assert group_b["pending_runs"] == 1
    assert group_b["tilesets"] == 1
    # group-b is missing from samples_by_group -> recorded as 0.
    assert group_b["samples"] == 0


def test_routing_state_filters_medians_to_configured_regions_and_sane_values() -> None:
    assignments = {
        "group-a": GroupAssignment(
            region=HOME_REGION, pending_region=None, pending_runs=0, reason="x"
        )
    }
    medians_by_group = {
        "group-a": {
            "us-west-2": 50.0,
            "sa-east-1": 10.0,  # not in `regions` below -- dropped
            "eu-central-1": float("nan"),  # not sane -- dropped
        }
    }
    state = routing_state(
        assignments=assignments,
        medians_by_group=medians_by_group,
        keys_by_group={"group-a": ["x"]},
        samples_by_group={"group-a": 2},
        regions=["us-west-2", "eu-central-1"],
        measured_iso="2026-12-02T00:00:00Z",
    )
    assert state["groups"]["group-a"]["medians_ms"] == {"us-west-2": 50.0}


def test_previous_routing_groups_round_trips_a_well_formed_state() -> None:
    state = routing_state(
        assignments={
            "group-a": GroupAssignment(
                region="eu-central-1", pending_region=None, pending_runs=0, reason="new group"
            )
        },
        medians_by_group={"group-a": {"eu-central-1": 41.0}},
        keys_by_group={"group-a": ["carto/boundaries"]},
        samples_by_group={"group-a": 1},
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
