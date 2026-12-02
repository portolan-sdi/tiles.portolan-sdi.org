"""Unit tests for ``routing_table.py`` (docs/contracts.md §11, §12; spec
D2, D5; multi-region gateway plan Task 10; fix round 1).

Every AWS-facing test builds a REAL ``boto3.client("cloudfront-keyvaluestore",
region_name="us-east-1")`` and drives it with ``botocore.stub.Stubber`` --
never a hand-rolled fake -- so every test that exercises the client also
proves the SigV4A signing path works offline (``botocore[crt]``), per the
spike's finding that ``cloudfront-keyvaluestore`` needs the CRT extra to
sign anything at all, even against a stub (see ``test_the_client_can_be_built_and_signed_offline``).
No network: ``Stubber`` intercepts before any socket is opened.

Fix round 1, C1: ``kvs_client`` is now passed as a zero-arg FACTORY
(``kvs_client_factory``), called inside ``publish_routing_table``'s own
guard -- tests pass ``lambda: client``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from portolan_tiles_sync.routing import routing_key
from portolan_tiles_sync.routing_table import (
    DELETE_THRESHOLD_FRACTION,
    DELETE_THRESHOLD_MINIMUM,
    KVS_BATCH_LIMIT,
    RoutingDiff,
    load_routing_document,
    plan_routing_diff,
    publish_routing_table,
    read_existing_keys,
)

KVS_ARN = "arn:aws:cloudfront::111111111111:key-value-store/abc123"
# A real-looking ARN and a 12-digit account id, embedded in a fake
# ClientError's own MESSAGE text (fix round 1, C1) -- never reused as a
# literal KVS_ARN's own shape elsewhere in these tests, so a match on
# either string in a test's output can only come from a leaked message.
LEAKY_ACCOUNT_ID = "246332569805"
LEAKY_ARN = f"arn:aws:iam::{LEAKY_ACCOUNT_ID}:role/gha-sync"

KEY_A = "a" * 32
KEY_B = "b" * 32
KEY_C = "c" * 32

HOME_REGION = "us-west-2"


def _now() -> datetime:
    return datetime.now(UTC)


def _client():
    return boto3.client("cloudfront-keyvaluestore", region_name="us-east-1")


def _describe_response(etag: str, *, item_count: int = 0) -> dict:
    return {
        "ItemCount": item_count,
        "TotalSizeInBytes": 0,
        "KvsARN": KVS_ARN,
        "Created": _now(),
        "ETag": etag,
    }


def _list_response(items: dict[str, str]) -> dict:
    return {"Items": [{"Key": k, "Value": v} for k, v in items.items()]}


def _write_routing_doc(site_dir: Path, keys: dict[str, str] | None, *, schema: object = 1) -> None:
    (site_dir / "manifest").mkdir(parents=True, exist_ok=True)
    body: dict = {"schema": schema, "generated": "2026-12-02T00:00:00Z"}
    if keys is not None:
        body["keys"] = keys
    (site_dir / "manifest" / "routing.json").write_text(json.dumps(body))


def _write_full_manifest(
    site_dir: Path,
    *,
    regions: list[str] | None = (HOME_REGION, "eu-west-1", "ap-south-1"),
    partial: Any = False,
) -> None:
    """``manifest/full.json`` with a usable ``gateway_routing.regions``
    list (fix round 1, M1) -- home region first, then whichever non-home
    regions a test's routing.json values use. Pass ``regions=None`` to
    simulate a build whose routing state is absent (the dangerous case
    ``publish_routing_table`` must never guess around). ``partial``
    defaults to the real ``False`` every complete build writes
    (``manifest.py``'s own default) -- fix round 1 (final fix wave), M3."""
    (site_dir / "manifest").mkdir(parents=True, exist_ok=True)
    body: dict = {"schema": 1, "partial": partial}
    if regions is not None:
        body["gateway_routing"] = {
            "schema": 1,
            "measured": "2026-12-02T00:00:00Z",
            "regions": list(regions),
            "groups": {},
        }
    (site_dir / "manifest" / "full.json").write_text(json.dumps(body))


_DEFAULT_TEST_REGIONS = (HOME_REGION, "eu-west-1", "ap-south-1")


def _ready_site(
    tmp_path: Path, keys: dict[str, str] | None, *, regions=_DEFAULT_TEST_REGIONS
) -> Path:
    """A site directory with both manifest/routing.json and a usable
    manifest/full.json -- the common case most tests want."""
    _write_routing_doc(tmp_path, keys)
    _write_full_manifest(tmp_path, regions=regions)
    return tmp_path


# ---------------------------------------------------------------------------
# signing offline
# ---------------------------------------------------------------------------


def test_the_client_can_be_built_and_signed_offline():
    """Spike A3 / brief step 2: without ``botocore[crt]`` this raises
    ``botocore.exceptions.MissingDependencyException`` -- the KeyValueStore
    data-plane endpoint signs with SigV4A, which plain botocore refuses.
    After ``botocore[crt]`` is installed (step 3), this passes."""
    client = _client()
    stubber = Stubber(client)
    stubber.add_response(
        "describe_key_value_store",
        _describe_response("etag-0"),
        {"KvsARN": KVS_ARN},
    )
    with stubber:
        response = client.describe_key_value_store(KvsARN=KVS_ARN)
    assert response["ETag"] == "etag-0"


# ---------------------------------------------------------------------------
# plan_routing_diff (pure)
# ---------------------------------------------------------------------------


def test_only_changed_keys_are_put_and_removed_keys_deleted():
    desired = {KEY_A: "eu-west-1", KEY_B: "us-west-2"}
    existing = {KEY_A: "eu-west-1", KEY_C: "us-west-2"}
    diff = plan_routing_diff(desired, existing)
    assert diff == RoutingDiff(puts={KEY_B: "us-west-2"}, deletes=[KEY_C])


# ---------------------------------------------------------------------------
# publish_routing_table: end to end against a stubbed real client
# ---------------------------------------------------------------------------


def test_an_unchanged_table_sends_no_update_keys_call(tmp_path):
    _ready_site(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=1))
    stubber.add_response("list_keys", _list_response({KEY_A: "eu-west-1"}))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert result.applied_deletes == 0
    assert result.batches == 0
    assert result.errors == []


def test_fiftyone_changes_go_out_in_two_batches_threading_the_etag(tmp_path):
    keys = sorted(routing_key(f"tileset-{i}") for i in range(51))
    desired = {key: "eu-central-1" for key in keys}
    _ready_site(tmp_path, desired, regions=(HOME_REGION, "eu-central-1"))

    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 50, "TotalSizeInBytes": 10, "ETag": "etag-1"},
        {
            "KvsARN": KVS_ARN,
            "IfMatch": "etag-0",
            "Puts": [{"Key": key, "Value": "eu-central-1"} for key in keys[:50]],
        },
    )
    stubber.add_response(
        "update_keys",
        {"ItemCount": 51, "TotalSizeInBytes": 11, "ETag": "etag-2"},
        {
            "KvsARN": KVS_ARN,
            "IfMatch": "etag-1",
            "Puts": [{"Key": keys[50], "Value": "eu-central-1"}],
        },
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.batches == 2
    assert result.applied_puts == 51
    assert result.applied_deletes == 0
    assert KVS_BATCH_LIMIT == 50
    assert result.errors == []


def test_a_conflict_rereads_and_retries_once(tmp_path):
    _ready_site(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_client_error(
        "update_keys",
        service_error_code="InvalidIfMatchVersion",
        service_message="stale etag",
        http_status_code=409,
    )
    stubber.add_response("describe_key_value_store", _describe_response("etag-fresh"))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 1, "TotalSizeInBytes": 10, "ETag": "etag-2"},
        {
            "KvsARN": KVS_ARN,
            "IfMatch": "etag-fresh",
            "Puts": [{"Key": KEY_A, "Value": "eu-west-1"}],
        },
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert result.batches == 1
    assert result.errors == []


def test_a_conflict_on_the_retry_reports_an_error_and_stops(tmp_path):
    _ready_site(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_client_error(
        "update_keys", service_error_code="InvalidIfMatchVersion", http_status_code=409
    )
    stubber.add_response("describe_key_value_store", _describe_response("etag-fresh"))
    stubber.add_client_error(
        "update_keys", service_error_code="InvalidIfMatchVersion", http_status_code=409
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert result.batches == 0
    assert len(result.errors) == 1
    assert "conflict" in result.errors[0].lower()


def test_an_api_failure_returns_errors_and_never_raises(tmp_path):
    _ready_site(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_client_error(
        "update_keys", service_error_code="AccessDeniedException", http_status_code=403
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert len(result.errors) == 1


def test_a_missing_routing_document_is_a_warning_not_an_error(tmp_path):
    # No manifest/routing.json at all -- must never touch kvs_client_factory.
    def fail_if_called():
        raise AssertionError("kvs_client_factory must not be called")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert any("routing.json" in w for w in result.warnings)
    assert result.applied_puts == 0
    assert result.applied_deletes == 0


def test_dry_run_reads_but_writes_nothing(tmp_path):
    _ready_site(tmp_path, {KEY_A: "eu-west-1", KEY_B: "ap-south-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=1))
    stubber.add_response("list_keys", _list_response({KEY_C: "us-west-2"}))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client, dry_run=True
        )
    stubber.assert_no_pending_responses()
    assert result.dry_run is True
    assert result.applied_puts == 2
    assert result.applied_deletes == 1
    assert result.batches == 0
    assert result.errors == []


def test_a_value_naming_a_region_is_written_verbatim(tmp_path):
    _ready_site(tmp_path, {KEY_A: "ap-south-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 1, "TotalSizeInBytes": 10, "ETag": "etag-1"},
        {
            "KvsARN": KVS_ARN,
            "IfMatch": "etag-0",
            "Puts": [{"Key": KEY_A, "Value": "ap-south-1"}],
        },
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert result.errors == []


# ---------------------------------------------------------------------------
# load_routing_document: guard against the dangerous direction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "setup",
    [
        "missing_file",
        "not_json",
        "root_not_object",
        "wrong_schema",
        "missing_schema",
        "keys_missing",
        "keys_not_object",
    ],
)
def test_malformed_routing_document_is_none_never_empty_table(tmp_path, setup):
    if setup == "missing_file":
        pass
    elif setup == "not_json":
        (tmp_path / "manifest").mkdir()
        (tmp_path / "manifest" / "routing.json").write_text("not json{{{")
    elif setup == "root_not_object":
        (tmp_path / "manifest").mkdir()
        (tmp_path / "manifest" / "routing.json").write_text("[1, 2, 3]")
    elif setup == "wrong_schema":
        _write_routing_doc(tmp_path, {}, schema=2)
    elif setup == "missing_schema":
        (tmp_path / "manifest").mkdir()
        (tmp_path / "manifest" / "routing.json").write_text(json.dumps({"keys": {}}))
    elif setup == "keys_missing":
        (tmp_path / "manifest").mkdir()
        (tmp_path / "manifest" / "routing.json").write_text(json.dumps({"schema": 1}))
    elif setup == "keys_not_object":
        (tmp_path / "manifest").mkdir()
        (tmp_path / "manifest" / "routing.json").write_text(
            json.dumps({"schema": 1, "keys": ["not", "an", "object"]})
        )
    assert load_routing_document(tmp_path) is None


def test_well_formed_empty_keys_object_is_a_real_empty_table(tmp_path):
    # Distinguishes "well-formed document that legitimately says nothing is
    # routed away from home" from every malformed case above, which must
    # return None instead -- the one case {} is allowed to mean "delete
    # every KVS entry" is an explicit, well-formed keys object.
    _write_routing_doc(tmp_path, {})
    assert load_routing_document(tmp_path) == {}


def test_malformed_document_leaves_the_kvs_untouched_end_to_end(tmp_path):
    (tmp_path / "manifest").mkdir()
    (tmp_path / "manifest" / "routing.json").write_text("not json{{{")

    def fail_if_called():
        raise AssertionError("kvs_client_factory must not be called")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert result.applied_puts == 0
    assert result.applied_deletes == 0
    assert any("routing.json" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# fix round 1, M1: values must be CONFIGURED gateway regions
# ---------------------------------------------------------------------------


def test_an_unconfigured_region_shaped_value_is_skipped_with_a_warning(tmp_path):
    # "ap-southeast-2" is region-SHAPED but not in manifest/full.json's
    # gateway_routing.regions (only eu-west-1/ap-south-1 are configured
    # non-home regions here) -- must be dropped, never written.
    _ready_site(
        tmp_path,
        {KEY_A: "eu-west-1", KEY_B: "ap-southeast-2"},
        regions=(HOME_REGION, "eu-west-1", "ap-south-1"),
    )
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 1, "TotalSizeInBytes": 10, "ETag": "etag-1"},
        {"KvsARN": KVS_ARN, "IfMatch": "etag-0", "Puts": [{"Key": KEY_A, "Value": "eu-west-1"}]},
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert any("configured" in w for w in result.warnings)


def test_a_home_region_value_is_rejected_too(tmp_path):
    # The home region itself is never a valid non-home VALUE to write --
    # desired_routing_keys (Task 9) never produces one, but this is
    # untrusted input, so it must be rejected here too, not merely
    # region-shaped-checked.
    _ready_site(tmp_path, {KEY_A: HOME_REGION}, regions=(HOME_REGION, "eu-west-1"))

    def fail_if_called():
        raise AssertionError("must not reach the KVS: nothing survives validation")

    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert any("configured" in w for w in result.warnings)


def test_no_gateway_routing_state_means_no_api_calls_at_all(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
    _write_full_manifest(tmp_path, regions=None)  # no gateway_routing section at all

    def fail_if_called():
        raise AssertionError("no gateway_routing state -> no KVS calls of any kind")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert result.applied_puts == 0
    assert result.applied_deletes == 0
    assert any("routing state absent" in w for w in result.warnings)


def test_missing_full_manifest_also_means_no_api_calls(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
    # no manifest/full.json at all

    def fail_if_called():
        raise AssertionError("no full.json -> no KVS calls of any kind")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert any("routing state absent" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# Final fix wave, M3: a partial build's routing table must never be
# applied.
# ---------------------------------------------------------------------------


def test_a_partial_build_is_never_applied(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
    _write_full_manifest(tmp_path, partial=True)

    def fail_if_called():
        raise AssertionError("a partial build must never touch the KVS")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert result.applied_puts == 0
    assert result.applied_deletes == 0
    assert any("partial" in w for w in result.warnings)


def test_a_non_boolean_partial_flag_is_never_applied(tmp_path):
    # "partial" present but not a real boolean (e.g. a string) -- M3's
    # "or the flag cannot be read as a boolean" branch.
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
    _write_full_manifest(tmp_path, partial="no")

    def fail_if_called():
        raise AssertionError("an unreadable partial flag must never touch the KVS")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert result.applied_puts == 0
    assert any("partial" in w for w in result.warnings)


def test_a_missing_partial_key_is_never_applied(tmp_path):
    # manifest/full.json has gateway_routing.regions but no "partial" key
    # at all -- still "cannot be read as a boolean", per M3.
    (tmp_path / "manifest").mkdir(parents=True, exist_ok=True)
    (tmp_path / "manifest" / "full.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "gateway_routing": {
                    "schema": 1,
                    "measured": "2026-12-02T00:00:00Z",
                    "regions": list(_DEFAULT_TEST_REGIONS),
                    "groups": {},
                },
            }
        )
    )
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})

    def fail_if_called():
        raise AssertionError("a missing partial key must never touch the KVS")

    result = publish_routing_table(
        site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=fail_if_called
    )
    assert result.errors == []
    assert any("partial" in w for w in result.warnings)


def test_an_explicit_false_partial_flag_proceeds_normally(tmp_path):
    # Control: the common real case (partial: false, written by every
    # complete build) must proceed exactly as before M3.
    _ready_site(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 1, "TotalSizeInBytes": 10, "ETag": "etag-1"},
        {"KvsARN": KVS_ARN, "IfMatch": "etag-0", "Puts": [{"Key": KEY_A, "Value": "eu-west-1"}]},
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert result.errors == []


# ---------------------------------------------------------------------------
# fix round 1, M2: existing non-shaped keys are an operator's manual entry
# ---------------------------------------------------------------------------


def test_manually_entered_keys_are_left_alone_and_reported(tmp_path):
    _ready_site(tmp_path, {KEY_A: "eu-west-1"}, regions=(HOME_REGION, "eu-west-1"))
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=2))
    # "manual-key" does not have the 32-lowercase-hex shape -- an
    # operator's own entry, never written by this job.
    stubber.add_response(
        "list_keys", _list_response({"manual-key": "us-east-1", KEY_B: "eu-west-1"})
    )
    stubber.add_response(
        "update_keys",
        {"ItemCount": 2, "TotalSizeInBytes": 10, "ETag": "etag-1"},
        {
            "KvsARN": KVS_ARN,
            "IfMatch": "etag-0",
            "Puts": [{"Key": KEY_A, "Value": "eu-west-1"}],
            "Deletes": [{"Key": KEY_B}],
        },
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    # KEY_B has our shape and is not desired -> deleted, as before.
    assert result.applied_deletes == 1
    assert result.applied_puts == 1
    # "manual-key" was never touched (no Deletes entry for it above, and
    # Stubber's expected_params would have failed this test if it had
    # been) -- and its presence is reported.
    assert any("1" in w and "left alone" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# untrusted entries: shape validation
# ---------------------------------------------------------------------------


def test_malformed_entries_are_dropped_with_a_warning_not_written(tmp_path):
    _ready_site(
        tmp_path,
        {
            KEY_A: "eu-west-1",  # valid
            "not-32-hex": "eu-west-1",  # bad key shape
            KEY_B: "not-a-region",  # bad value shape
            KEY_C: "DROP TABLE;",  # hostile value
        },
    )
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 1, "TotalSizeInBytes": 10, "ETag": "etag-1"},
        {"KvsARN": KVS_ARN, "IfMatch": "etag-0", "Puts": [{"Key": KEY_A, "Value": "eu-west-1"}]},
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert len(result.warnings) >= 3
    # Fix round 1, C1: the hostile value is never echoed raw.
    assert not any("DROP TABLE" in w for w in result.warnings)
    assert any("invalid" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# blast-radius circuit breaker (fix round 1, I1: --force-routing)
# ---------------------------------------------------------------------------


def test_a_large_delete_is_refused_without_force_routing(tmp_path):
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(40)}
    _ready_site(tmp_path, {})  # desired: nothing routed away -> deletes all 40
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=40))
    stubber.add_response("list_keys", _list_response(existing))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_deletes == 0
    assert result.applied_puts == 0
    assert len(result.errors) == 1
    assert "force-routing" in result.errors[0].lower()
    # Document the exact numbers this test pins.
    assert DELETE_THRESHOLD_FRACTION == 0.5
    assert DELETE_THRESHOLD_MINIMUM == 20


def test_a_large_delete_applies_with_force_routing(tmp_path):
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(40)}
    _ready_site(tmp_path, {})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=40))
    stubber.add_response("list_keys", _list_response(existing))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 0, "TotalSizeInBytes": 0, "ETag": "etag-1"},
        {"KvsARN": KVS_ARN, "IfMatch": "etag-0", "Deletes": [{"Key": k} for k in sorted(existing)]},
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path,
            kvs_arn=KVS_ARN,
            kvs_client_factory=lambda: client,
            force_routing=True,
        )
    stubber.assert_no_pending_responses()
    assert result.applied_deletes == 40
    assert result.errors == []


def test_force_does_not_override_the_routing_breaker(tmp_path):
    # Fix round 1, I1: the site publish's --force (here passed as nothing
    # at all to this function, which has no "force" parameter any more)
    # must have no bearing on this breaker -- only force_routing does.
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(40)}
    _ready_site(tmp_path, {})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=40))
    stubber.add_response("list_keys", _list_response(existing))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path,
            kvs_arn=KVS_ARN,
            kvs_client_factory=lambda: client,
            force_routing=False,
        )
    stubber.assert_no_pending_responses()
    assert result.applied_deletes == 0
    assert len(result.errors) == 1


def test_a_small_delete_under_the_floor_is_never_blocked(tmp_path):
    # 10 existing keys, all deleted: 10 > 10*0.5 is false, and well under
    # the 20-key floor either way -- never refused, no --force-routing needed.
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(10)}
    _ready_site(tmp_path, {})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=10))
    stubber.add_response("list_keys", _list_response(existing))
    stubber.add_response(
        "update_keys",
        {"ItemCount": 0, "TotalSizeInBytes": 0, "ETag": "etag-1"},
        {"KvsARN": KVS_ARN, "IfMatch": "etag-0", "Deletes": [{"Key": k} for k in sorted(existing)]},
    )
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert result.applied_deletes == 10
    assert result.errors == []


# ---------------------------------------------------------------------------
# read_existing_keys: pagination
# ---------------------------------------------------------------------------


def test_read_existing_keys_paginates_list_keys():
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=2))
    stubber.add_response(
        "list_keys",
        {"Items": [{"Key": KEY_A, "Value": "eu-west-1"}], "NextToken": "page-2"},
    )
    stubber.add_response(
        "list_keys",
        {"Items": [{"Key": KEY_B, "Value": "us-west-2"}]},
    )
    with stubber:
        keys, etag = read_existing_keys(client, KVS_ARN)
    stubber.assert_no_pending_responses()
    assert keys == {KEY_A: "eu-west-1", KEY_B: "us-west-2"}
    assert etag == "etag-0"


# ---------------------------------------------------------------------------
# fix round 1, C1: no exception message, ARN, or account id ever leaks
# ---------------------------------------------------------------------------


def _assert_no_leak(result, *haystacks: str) -> None:
    all_text = [*result.warnings, *result.errors, *haystacks]
    for haystack in all_text:
        assert LEAKY_ARN not in haystack
        assert LEAKY_ACCOUNT_ID not in haystack


@pytest.mark.parametrize("failing_call", ["describe", "list", "update", "client_creation"])
def test_no_exception_message_or_arn_ever_leaks(tmp_path, failing_call, capsys):
    from botocore.exceptions import ClientError

    _ready_site(tmp_path, {KEY_A: "eu-west-1"})
    leaky_error = ClientError(
        error_response={
            "Error": {
                "Code": "AccessDeniedException",
                "Message": f"User is not authorized on {LEAKY_ARN} (account {LEAKY_ACCOUNT_ID})",
            }
        },
        operation_name="DescribeKeyValueStore",
    )

    if failing_call == "client_creation":

        def kvs_client_factory():
            raise leaky_error

        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=kvs_client_factory
        )
        _assert_no_leak(result)
        assert len(result.errors) == 1
        assert "AccessDeniedException" in result.errors[0]
        assert "code=AccessDeniedException" in result.errors[0]
        return

    client = _client()
    stubber = Stubber(client)
    if failing_call == "describe":
        stubber.add_client_error(
            "describe_key_value_store",
            service_error_code="AccessDeniedException",
            service_message=f"denied on {LEAKY_ARN} (account {LEAKY_ACCOUNT_ID})",
            http_status_code=403,
        )
    elif failing_call == "list":
        stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
        stubber.add_client_error(
            "list_keys",
            service_error_code="AccessDeniedException",
            service_message=f"denied on {LEAKY_ARN} (account {LEAKY_ACCOUNT_ID})",
            http_status_code=403,
        )
    elif failing_call == "update":
        stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
        stubber.add_response("list_keys", _list_response({}))
        stubber.add_client_error(
            "update_keys",
            service_error_code="AccessDeniedException",
            service_message=f"denied on {LEAKY_ARN} (account {LEAKY_ACCOUNT_ID})",
            http_status_code=403,
        )

    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert len(result.errors) == 1
    assert "AccessDeniedException" in result.errors[0]
    assert "code=AccessDeniedException" in result.errors[0]
    _assert_no_leak(result)

    # And through the CLI's printed summary (stdout / $GITHUB_STEP_SUMMARY source).
    from portolan_tiles_sync import cli

    print(cli._summarize_routing_publish(result))
    printed = capsys.readouterr().out
    assert LEAKY_ARN not in printed
    assert LEAKY_ACCOUNT_ID not in printed
    assert "AccessDeniedException" in printed


def test_the_stores_own_arn_is_never_printed_in_a_refusal_message(tmp_path):
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(40)}
    _ready_site(tmp_path, {})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=40))
    stubber.add_response("list_keys", _list_response(existing))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client_factory=lambda: client
        )
    stubber.assert_no_pending_responses()
    assert len(result.errors) == 1
    assert KVS_ARN not in result.errors[0]
    # The 12-digit account id embedded in KVS_ARN itself must not appear
    # either -- "refer to 'the routing table'", never the ARN or its parts.
    assert "111111111111" not in result.errors[0]
