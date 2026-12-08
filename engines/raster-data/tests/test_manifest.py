"""manifest.py: ManifestStore -- get()/refresh()/loaded, "last good copy
wins" on a failed refresh (task 6 brief; docs/contracts.md §3/§18).
fetch_s3 (final review, C1) is tested with a REAL
boto3.client("s3", ...) driven by botocore.stub.Stubber -- never a
hand-rolled fake -- same pattern as sync/tests/test_routing_table.py."""

from __future__ import annotations

import io
import json

import boto3
import pytest
from botocore.stub import Stubber

from portolan_raster_data.manifest import SUPPORTED_SCHEMA, ManifestStore, fetch_s3, fetch_url

GOOD = json.dumps({"schema": 1, "generated": "a", "rasters": {"x": {"u": "https://e/a"}}}).encode()
GOOD_V2 = json.dumps(
    {"schema": 1, "generated": "b", "rasters": {"x": {"u": "https://e/b"}}}
).encode()


def _fetch(sequence):
    """A fake ``fetch`` returning each item of ``sequence`` in turn,
    raising if the item itself is an ``Exception``."""
    it = iter(sequence)

    def fetch():
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    return fetch


def test_unloaded_store_has_no_manifest_and_is_not_loaded():
    store = ManifestStore(fetch=_fetch([GOOD]))
    assert store.loaded is False
    assert store.get() is None


def test_refresh_loads_the_manifest():
    store = ManifestStore(fetch=_fetch([GOOD]))
    store.refresh()
    assert store.loaded is True
    assert store.get()["generated"] == "a"


def test_a_refresh_failure_keeps_the_last_good_copy():
    store = ManifestStore(fetch=_fetch([GOOD, RuntimeError("boom")]))
    store.refresh()
    good = store.get()
    store.refresh()
    assert store.get() is good
    assert store.get()["generated"] == "a"
    assert store.loaded is True


def test_invalid_json_keeps_the_last_good_copy():
    store = ManifestStore(fetch=_fetch([GOOD, b"not json"]))
    store.refresh()
    store.refresh()
    assert store.get()["generated"] == "a"


def test_non_object_json_keeps_the_last_good_copy():
    store = ManifestStore(fetch=_fetch([GOOD, b"[1, 2, 3]"]))
    store.refresh()
    store.refresh()
    assert store.get()["generated"] == "a"


def test_schema_too_new_keeps_the_last_good_copy():
    too_new = json.dumps({"schema": SUPPORTED_SCHEMA + 1, "rasters": {}}).encode()
    store = ManifestStore(fetch=_fetch([GOOD, too_new]))
    store.refresh()
    store.refresh()
    assert store.get()["generated"] == "a"


def test_never_loaded_and_fetch_fails_stays_unloaded():
    store = ManifestStore(fetch=_fetch([RuntimeError("boom")]))
    store.refresh()
    assert store.loaded is False
    assert store.get() is None


def test_a_later_good_refresh_replaces_the_previous_manifest():
    store = ManifestStore(fetch=_fetch([GOOD, GOOD_V2]))
    store.refresh()
    store.refresh()
    assert store.get()["generated"] == "b"


def test_fetch_url_reads_a_file_uri(tmp_path):
    path = tmp_path / "raster.json"
    path.write_bytes(GOOD)
    assert fetch_url(f"file://{path}") == GOOD


def test_fetch_url_raises_for_a_missing_file(tmp_path):
    with pytest.raises(OSError):
        fetch_url(f"file://{tmp_path / 'missing.json'}")


# ---------------------------------------------------------------------------
# Final review, C1: fetch_s3, production's own fetch.
# ---------------------------------------------------------------------------


def test_fetch_s3_reads_the_named_bucket_and_key():
    client = boto3.client("s3", region_name="us-east-1")
    stubber = Stubber(client)
    stubber.add_response(
        "get_object",
        {"Body": io.BytesIO(GOOD)},
        {"Bucket": "portolan-site", "Key": "manifest/raster.json"},
    )
    with stubber:
        assert fetch_s3("portolan-site", "manifest/raster.json", client=client) == GOOD
    stubber.assert_no_pending_responses()


def test_fetch_s3_propagates_a_client_error():
    client = boto3.client("s3", region_name="us-east-1")
    stubber = Stubber(client)
    stubber.add_client_error("get_object", service_error_code="NoSuchKey")
    with stubber, pytest.raises(Exception, match="NoSuchKey"):
        fetch_s3("portolan-site", "manifest/raster.json", client=client)


def test_manifest_store_s3_fetch_integrates_with_refresh():
    # The same shape ManifestStore(fetch=lambda: fetch_s3(...)) wires in
    # app.py's create_app -- proves fetch_s3's own return value (raw
    # bytes) is exactly what ManifestStore.refresh expects, no adapter
    # needed between the two.
    client = boto3.client("s3", region_name="us-east-1")
    stubber = Stubber(client)
    stubber.add_response(
        "get_object",
        {"Body": io.BytesIO(GOOD)},
        {"Bucket": "portolan-site", "Key": "manifest/raster.json"},
    )
    store = ManifestStore(
        fetch=lambda: fetch_s3("portolan-site", "manifest/raster.json", client=client)
    )
    with stubber:
        store.refresh()
    assert store.loaded is True
    assert store.get()["generated"] == "a"
