"""Unit tests for ``routing_table.py`` (docs/contracts.md §11, §12; spec
D2, D5; multi-region gateway plan Task 10).

Every AWS-facing test builds a REAL ``boto3.client("cloudfront-keyvaluestore",
region_name="us-east-1")`` and drives it with ``botocore.stub.Stubber`` --
never a hand-rolled fake -- so every test that exercises the client also
proves the SigV4A signing path works offline (``botocore[crt]``), per the
spike's finding that ``cloudfront-keyvaluestore`` needs the CRT extra to
sign anything at all, even against a stub (see ``test_the_client_can_be_built_and_signed_offline``).
No network: ``Stubber`` intercepts before any socket is opened.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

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

KEY_A = "a" * 32
KEY_B = "b" * 32
KEY_C = "c" * 32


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
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=1))
    stubber.add_response("list_keys", _list_response({KEY_A: "eu-west-1"}))
    with stubber:
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert result.applied_deletes == 0
    assert result.batches == 0
    assert result.errors == []


def test_fiftyone_changes_go_out_in_two_batches_threading_the_etag(tmp_path):
    keys = sorted(routing_key(f"tileset-{i}") for i in range(51))
    desired = {key: "eu-central-1" for key in keys}
    _write_routing_doc(tmp_path, desired)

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
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.batches == 2
    assert result.applied_puts == 51
    assert result.applied_deletes == 0
    assert KVS_BATCH_LIMIT == 50
    assert result.errors == []


def test_a_conflict_rereads_and_retries_once(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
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
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert result.batches == 1
    assert result.errors == []


def test_a_conflict_on_the_retry_reports_an_error_and_stops(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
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
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert result.batches == 0
    assert len(result.errors) == 1
    assert "conflict" in result.errors[0].lower()


def test_an_api_failure_returns_errors_and_never_raises(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0"))
    stubber.add_response("list_keys", _list_response({}))
    stubber.add_client_error(
        "update_keys", service_error_code="AccessDeniedException", http_status_code=403
    )
    with stubber:
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 0
    assert len(result.errors) == 1


def test_a_missing_routing_document_is_a_warning_not_an_error(tmp_path):
    # No manifest/routing.json at all -- must never touch kvs_client.
    result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=object())
    assert result.errors == []
    assert any("routing.json" in w for w in result.warnings)
    assert result.applied_puts == 0
    assert result.applied_deletes == 0


def test_dry_run_reads_but_writes_nothing(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "eu-west-1", KEY_B: "ap-south-1"})
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=1))
    stubber.add_response("list_keys", _list_response({KEY_C: "us-west-2"}))
    with stubber:
        result = publish_routing_table(
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client, dry_run=True
        )
    stubber.assert_no_pending_responses()
    assert result.dry_run is True
    assert result.applied_puts == 2
    assert result.applied_deletes == 1
    assert result.batches == 0
    assert result.errors == []


def test_a_value_naming_a_region_is_written_verbatim(tmp_path):
    _write_routing_doc(tmp_path, {KEY_A: "ap-southeast-2"})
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
            "Puts": [{"Key": KEY_A, "Value": "ap-southeast-2"}],
        },
    )
    with stubber:
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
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
    result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=object())
    assert result.errors == []
    assert result.applied_puts == 0
    assert result.applied_deletes == 0
    assert any("routing.json" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# untrusted entries: shape validation
# ---------------------------------------------------------------------------


def test_malformed_entries_are_dropped_with_a_warning_not_written(tmp_path):
    _write_routing_doc(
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
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.applied_puts == 1
    assert len(result.warnings) >= 3


# ---------------------------------------------------------------------------
# blast-radius circuit breaker
# ---------------------------------------------------------------------------


def test_a_large_delete_is_refused_without_force(tmp_path):
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(40)}
    _write_routing_doc(tmp_path, {})  # desired: nothing routed away -> deletes all 40
    client = _client()
    stubber = Stubber(client)
    stubber.add_response("describe_key_value_store", _describe_response("etag-0", item_count=40))
    stubber.add_response("list_keys", _list_response(existing))
    with stubber:
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
    stubber.assert_no_pending_responses()
    assert result.applied_deletes == 0
    assert result.applied_puts == 0
    assert len(result.errors) == 1
    assert "force" in result.errors[0].lower()
    # Document the exact numbers this test pins.
    assert DELETE_THRESHOLD_FRACTION == 0.5
    assert DELETE_THRESHOLD_MINIMUM == 20


def test_a_large_delete_applies_with_force(tmp_path):
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(40)}
    _write_routing_doc(tmp_path, {})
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
            site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client, force=True
        )
    stubber.assert_no_pending_responses()
    assert result.applied_deletes == 40
    assert result.errors == []


def test_a_small_delete_under_the_floor_is_never_blocked(tmp_path):
    # 10 existing keys, all deleted: 10 > 10*0.5 is false, and well under
    # the 20-key floor either way -- never refused, no --force needed.
    existing = {routing_key(f"g-{i}"): "eu-west-1" for i in range(10)}
    _write_routing_doc(tmp_path, {})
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
        result = publish_routing_table(site_dir=tmp_path, kvs_arn=KVS_ARN, kvs_client=client)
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
