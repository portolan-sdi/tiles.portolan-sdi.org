"""Tests for the S3/CloudFront-touching parts of ``publish.py``: the small
I/O helpers and the ``run_publish`` orchestrator. Uses ``moto`` to mock AWS
(no network, per global-constraints.md).

Every ``run_publish`` call here passes ``allow_partial=True``: these tests
build deliberately tiny trees to assert exact upload/delete/invalidation
sets, which is the opposite of the complete tree the completeness gate
(task-13 brief B3) requires. That gate has its own tests in
``test_partial_builds.py``, including one that publishes a complete tree
with no override at all.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from portolan_tiles_sync import publish

BUCKET = "test-site-bucket"
REGION = "us-west-2"
NOW = datetime(2026, 11, 25, 4, 0, 0, tzinfo=UTC)


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION}
        )
        yield client


@pytest.fixture
def cloudfront():
    with mock_aws():
        client = boto3.client("cloudfront", region_name="us-east-1")
        yield client


def _make_distribution(cloudfront_client) -> str:
    resp = cloudfront_client.create_distribution(
        DistributionConfig={
            "CallerReference": "test-ref",
            "Comment": "test",
            "Enabled": True,
            "DefaultCacheBehavior": {
                "TargetOriginId": "origin1",
                "ViewerProtocolPolicy": "allow-all",
                "TrustedSigners": {"Enabled": False, "Quantity": 0},
            },
            "Origins": {
                "Quantity": 1,
                "Items": [
                    {
                        "Id": "origin1",
                        "DomainName": f"{BUCKET}.s3.amazonaws.com",
                        "S3OriginConfig": {"OriginAccessIdentity": ""},
                    }
                ],
            },
        }
    )
    return resp["Distribution"]["Id"]


def _write_site_tree(root: Path, files: dict[str, str]) -> None:
    for key, content in files.items():
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _put_published_index(s3_client, objects: dict[str, str]) -> None:
    body = json.dumps({"schema": 1, "objects": objects})
    s3_client.put_object(
        Bucket=BUCKET,
        Key=publish.PUBLISHED_INDEX_KEY,
        Body=body.encode(),
        ContentType="application/json",
        CacheControl="no-store",
    )


# ---------------------------------------------------------------------------
# small I/O helpers
# ---------------------------------------------------------------------------


def test_load_published_index_missing_returns_none(s3):
    assert publish.load_published_index(s3, BUCKET) is None


def test_load_published_index_malformed_returns_none(s3):
    s3.put_object(Bucket=BUCKET, Key=publish.PUBLISHED_INDEX_KEY, Body=b"not json")
    assert publish.load_published_index(s3, BUCKET) is None


def test_load_published_index_returns_objects(s3):
    _put_published_index(s3, {"a.json": "hash-a"})
    assert publish.load_published_index(s3, BUCKET) == {"a.json": "hash-a"}


def test_list_all_keys_lists_bucket(s3):
    for key in ("a.json", "b/c.json", "manifest/full.json"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")
    assert publish.list_all_keys(s3, BUCKET) == {"a.json", "b/c.json", "manifest/full.json"}


def test_upload_object_sets_content_type_cache_control_and_hash_metadata(s3):
    data = b'{"hello":true}'
    digest = publish.sha256_of_bytes(data)
    publish.upload_object(s3, BUCKET, "index.json", data, digest)
    head = s3.head_object(Bucket=BUCKET, Key="index.json")
    assert head["ContentType"] == "application/json"
    assert head["CacheControl"] == publish.JSON_CACHE_CONTROL
    assert head["Metadata"]["sha256"] == digest


def test_delete_many_removes_objects(s3):
    for key in ("stale1.json", "stale2.json", "keep.json"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")
    publish.delete_many(s3, BUCKET, ["stale1.json", "stale2.json"])
    remaining = publish.list_all_keys(s3, BUCKET)
    assert remaining == {"keep.json"}


def test_delete_many_raises_publish_error_when_delete_objects_reports_errors(s3):
    s3.put_object(Bucket=BUCKET, Key="bad.json", Body=b"{}")
    real_delete_objects = s3.delete_objects

    def failing_delete_objects(**kwargs):
        return {"Errors": [{"Key": "bad.json", "Code": "AccessDenied", "Message": "nope"}]}

    s3.delete_objects = failing_delete_objects
    with pytest.raises(publish.PublishError, match="AccessDenied"):
        publish.delete_many(s3, BUCKET, ["bad.json"])
    s3.delete_objects = real_delete_objects
    # The object is untouched -- delete_objects never actually ran the delete.
    assert "bad.json" in publish.list_all_keys(s3, BUCKET)


def test_read_invalidation_counter_missing_returns_none(s3):
    assert publish.read_invalidation_counter(s3, BUCKET) is None


def test_read_invalidation_counter_malformed_treated_as_empty_and_logs_warning(s3, caplog):
    s3.put_object(Bucket=BUCKET, Key=publish.INVALIDATIONS_KEY, Body=b"not json")
    with caplog.at_level("WARNING", logger="portolan_tiles_sync.publish"):
        counter = publish.read_invalidation_counter(s3, BUCKET)
    assert counter is None
    assert any("invalidations.json" in record.message for record in caplog.records)


def test_create_invalidation_calls_cloudfront(cloudfront):
    dist_id = _make_distribution(cloudfront)
    invalidation_id = publish.create_invalidation(cloudfront, dist_id, ["/a.json", "/b.json"])
    invalidations = cloudfront.list_invalidations(DistributionId=dist_id)["InvalidationList"][
        "Items"
    ]
    assert len(invalidations) == 1
    assert invalidations[0]["Id"] == invalidation_id


# ---------------------------------------------------------------------------
# run_publish orchestration
# ---------------------------------------------------------------------------


def test_run_publish_unchanged_tree_uploads_nothing(s3, tmp_path):
    files = {
        "index.html": "<html></html>",
        "manifest/full.json": "{}",
        "manifest/gateway.json": "{}",
    }
    _write_site_tree(tmp_path, files)
    local_hashes = publish.compute_local_hashes(tmp_path)
    _put_published_index(s3, local_hashes)
    for key, content in files.items():
        publish.upload_object(s3, BUCKET, key, content.encode(), local_hashes[key])

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 0
    assert result.uploaded == []
    assert result.deleted == []


def test_run_publish_changed_file_uploads_once_with_right_headers(s3, tmp_path):
    files = {
        "index.html": "<html>old</html>",
        "manifest/full.json": "{}",
        "manifest/gateway.json": "{}",
    }
    _write_site_tree(tmp_path, files)
    old_hashes = publish.compute_local_hashes(tmp_path)
    _put_published_index(s3, old_hashes)
    for key, content in files.items():
        publish.upload_object(s3, BUCKET, key, content.encode(), old_hashes[key])

    (tmp_path / "index.html").write_text("<html>new</html>")

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 0
    # index.html changed, so the published-hash index changes too.
    assert result.uploaded == sorted(["index.html", publish.PUBLISHED_INDEX_KEY])
    head = s3.head_object(Bucket=BUCKET, Key="index.html")
    assert head["ContentType"] == "text/html; charset=utf-8"
    assert head["CacheControl"] == publish.JSON_CACHE_CONTROL
    new_hashes = publish.compute_local_hashes(tmp_path)
    assert head["Metadata"]["sha256"] == new_hashes["index.html"]

    # manifest/published.json now reflects the full new tree.
    published = publish.load_published_index(s3, BUCKET)
    assert published == new_hashes


def test_run_publish_skips_an_unrecognized_basemap_asset_with_a_warning_not_a_failure(
    s3, tmp_path
):
    # Review I3: a file under basemaps/fonts/ or basemaps/sprites/ whose
    # suffix headers_for_key does not know must not fail the whole
    # publish -- it is skipped with a warning and never uploaded.
    files = {
        "index.html": "<html></html>",
        "manifest/full.json": "{}",
        "manifest/gateway.json": "{}",
        "basemaps/fonts/Noto Sans Regular/0-255.pbf": "glyph-bytes",
        "basemaps/fonts/Noto Sans Regular/README.md": "not a glyph",
    }
    _write_site_tree(tmp_path, files)

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 0
    assert "basemaps/fonts/Noto Sans Regular/0-255.pbf" in result.uploaded
    assert "basemaps/fonts/Noto Sans Regular/README.md" not in result.uploaded
    assert any(
        "basemaps/fonts/Noto Sans Regular/README.md" in w and "skipped" in w
        for w in result.warnings
    )
    with pytest.raises(s3.exceptions.ClientError):
        s3.head_object(Bucket=BUCKET, Key="basemaps/fonts/Noto Sans Regular/README.md")
    # The recognized sibling file still uploaded fine.
    head = s3.head_object(Bucket=BUCKET, Key="basemaps/fonts/Noto Sans Regular/0-255.pbf")
    assert head["ContentType"] == "application/protobuf"


def test_run_publish_uploads_manifest_objects_after_ordinary_and_in_order(s3, tmp_path):
    files = {
        "index.html": "<html></html>",
        "assets/app.css": "body{}",
        "manifest/full.json": '{"v":1}',
        "manifest/gateway.json": '{"v":1}',
    }
    _write_site_tree(tmp_path, files)

    put_order: list[str] = []
    real_put_object = s3.put_object

    def recording_put_object(**kwargs):
        put_order.append(kwargs["Key"])
        return real_put_object(**kwargs)

    s3.put_object = recording_put_object

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 0
    ordinary = {"index.html", "assets/app.css"}
    manifest_order = [key for key in put_order if key not in ordinary]
    assert manifest_order == [
        publish.FULL_MANIFEST_KEY,
        publish.PUBLISHED_INDEX_KEY,
        publish.GATEWAY_MANIFEST_KEY,
    ]
    first_manifest_index = put_order.index(publish.FULL_MANIFEST_KEY)
    assert set(put_order[:first_manifest_index]) == ordinary


def test_run_publish_uploads_the_raster_manifest_in_the_late_phase(s3, cloudfront, tmp_path):
    """Adversarial review finding P3-e: ``manifest/raster.json`` references
    the raster documents (mosaic shards, per-step roots, per-preset TileJSON),
    so -- exactly like ``manifest/gateway.json`` -- it must never be visible
    before them. It belongs in the late manifest phase, not the ordinary
    concurrent batch."""
    documents = {
        "raster/demo/mosaic.json": '{"v":1}',
        "raster/demo/mosaic/03.json": '{"v":1}',
        "raster/demo/2025.Q4/mosaic.json": '{"v":1}',
        "raster/demo/natural/tilejson.json": '{"v":1}',
    }
    files = {
        **documents,
        "manifest/raster.json": '{"v":1}',
        "manifest/full.json": '{"v":1}',
        "manifest/gateway.json": '{"v":1}',
    }
    _write_site_tree(tmp_path, files)
    dist_id = _make_distribution(cloudfront)

    put_order: list[str] = []
    real_put_object = s3.put_object

    def recording_put_object(**kwargs):
        put_order.append(kwargs["Key"])
        return real_put_object(**kwargs)

    s3.put_object = recording_put_object

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        distribution_id=dist_id,
        cloudfront_client=cloudfront,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    manifest_keys = [
        publish.FULL_MANIFEST_KEY,
        publish.RASTER_MANIFEST_KEY,
        publish.PUBLISHED_INDEX_KEY,
        publish.GATEWAY_MANIFEST_KEY,
    ]
    assert [key for key in put_order if key in manifest_keys] == manifest_keys
    # the ordinary batch is exactly the documents, manifests excluded
    assert set(put_order[: put_order.index(publish.FULL_MANIFEST_KEY)]) == set(documents)
    # and every document raster.json references landed before it
    assert put_order.index(publish.RASTER_MANIFEST_KEY) > max(
        put_order.index(key) for key in documents
    )
    # invalidation behavior unchanged: its own exact path, documents collapsed
    assert result.invalidation_paths == [
        "/manifest/full.json",
        "/manifest/gateway.json",
        "/manifest/raster.json",
        "/raster/*",
    ]
    assert result.invalidation_created is True


def test_run_publish_delete_guard_refuses_when_over_ten_percent(s3, tmp_path):
    files = {"keep.json": "{}"}
    _write_site_tree(tmp_path, files)
    local_hashes = publish.compute_local_hashes(tmp_path)
    previous_objects = dict(local_hashes)
    for i in range(10):
        previous_objects[f"stale-{i}.json"] = "deadbeef"
        s3.put_object(Bucket=BUCKET, Key=f"stale-{i}.json", Body=b"{}")
    _put_published_index(s3, previous_objects)
    s3.put_object(Bucket=BUCKET, Key="keep.json", Body=b"{}")

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        now=NOW,
        allow_partial=True,
    )

    assert code == 3
    assert result.delete_guard_refused is True
    remaining = publish.list_all_keys(s3, BUCKET)
    assert all(f"stale-{i}.json" in remaining for i in range(10))


def _refusing_tree(s3_client, root: Path) -> None:
    """A tree whose publish trips the delete guard: three changed local files
    (two of them the late manifests) against a published index that also holds
    ten keys the tree no longer has -- 10 candidates against 13 known objects,
    well over ``DELETE_GUARD_FRACTION``."""
    _write_site_tree(
        root,
        {
            "index.html": "<html>new</html>",
            "manifest/full.json": '{"v":2}',
            "manifest/gateway.json": '{"v":2}',
        },
    )
    previous_objects = {key: "deadbeef" for key in publish.compute_local_hashes(root)}
    for i in range(10):
        previous_objects[f"stale-{i}.json"] = "deadbeef"
        s3_client.put_object(Bucket=BUCKET, Key=f"stale-{i}.json", Body=b"{}")
    _put_published_index(s3_client, previous_objects)


def test_run_publish_delete_guard_refusal_withholds_only_the_deletions(s3, cloudfront, tmp_path):
    """Adversarial review finding 3: a refused run must leave the same state a
    run without ``--delete`` would -- every ordinary object AND the three late
    manifests published, the invalidation created for them -- and withhold
    nothing but the deletions, loudly (exit 3 plus a warning naming
    ``--force``)."""
    _refusing_tree(s3, tmp_path)
    dist_id = _make_distribution(cloudfront)

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        distribution_id=dist_id,
        cloudfront_client=cloudfront,
        delete=True,
        force=False,
        now=NOW,
        allow_partial=True,
    )

    assert code == 3
    assert result.delete_guard_refused is True
    assert result.deleted == []
    remaining = publish.list_all_keys(s3, BUCKET)
    # the deletions, and only the deletions, were withheld
    assert all(f"stale-{i}.json" in remaining for i in range(10))
    assert {
        "index.html",
        publish.FULL_MANIFEST_KEY,
        publish.PUBLISHED_INDEX_KEY,
        publish.GATEWAY_MANIFEST_KEY,
    } <= remaining
    assert result.invalidation_created is True
    assert result.invalidation_paths == [
        "/",
        "/index.html",
        "/manifest/full.json",
        "/manifest/gateway.json",
    ]
    assert len(cloudfront.list_invalidations(DistributionId=dist_id)["InvalidationList"]["Items"])
    guard_warnings = [w for w in result.warnings if w.startswith("delete guard refused")]
    assert len(guard_warnings) == 1
    assert "were withheld and everything else was published" in guard_warnings[0]
    assert "--force" in guard_warnings[0]


def test_run_publish_delete_guard_refusal_warning_is_conditional_under_dry_run(s3, tmp_path):
    """Review round 2, IMPORTANT 1: a ``--dry-run --delete`` refusal publishes
    nothing at all, so its warning must not claim anything was published."""
    _refusing_tree(s3, tmp_path)

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        dry_run=True,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.delete_guard_refused is True
    guard_warnings = [w for w in result.warnings if w.startswith("delete guard refused")]
    assert len(guard_warnings) == 1
    assert "would be withheld" in guard_warnings[0]
    assert "--force" in guard_warnings[0]
    assert "was published" not in guard_warnings[0]
    assert "were withheld" not in guard_warnings[0]


def test_run_publish_delete_guard_refusal_leaves_the_same_candidates_next_run(s3, tmp_path):
    """The refusal must not converge by data loss: publishing
    ``manifest/published.json`` after a refusal still has to leave every
    withheld key in the index, so the next run sees exactly the same
    candidate set (and re-uploads nothing)."""
    _refusing_tree(s3, tmp_path)
    expected = [f"stale-{i}.json" for i in range(10)]

    _, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        now=NOW,
        allow_partial=True,
    )
    assert code == 3

    second, second_code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        dry_run=True,
        now=NOW,
        allow_partial=True,
    )

    assert second.fallback_index is False
    assert second.deleted == expected
    assert second.delete_guard_refused is True
    # published.json advanced, so the second run has nothing left to re-upload
    assert second.uploaded == []
    assert second_code == 0


def test_run_publish_delete_removes_stale_objects_within_guard(s3, tmp_path):
    # 20 previously-known objects, only 1 gone -> 5%, within the 10% guard.
    files = {"keep.json": "{}"}
    for i in range(18):
        files[f"other-{i}.json"] = "{}"
    _write_site_tree(tmp_path, files)
    local_hashes = publish.compute_local_hashes(tmp_path)
    previous_objects = {**local_hashes, "stale.json": "deadbeef"}
    _put_published_index(s3, previous_objects)
    for key in files:
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="stale.json", Body=b"{}")

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.deleted == ["stale.json"]
    remaining = publish.list_all_keys(s3, BUCKET)
    assert "stale.json" not in remaining


def test_run_publish_delete_removes_a_catalog_index_only_once_its_catalog_is_gone(s3, tmp_path):
    # Review D4: documents.py always writes catalogs/{c}/index.json for
    # every catalog the current run's full.json has (contracts.md §8), so
    # --delete can never remove one for a catalog this build still
    # processes -- it is always present in the local tree, same as
    # keep.json here. Once a catalog's own registry entry is gone
    # entirely (simulated here by it simply never being in the local
    # tree, like any other file this run no longer produces), its stale
    # index.json is an ordinary deletion candidate: contracts.md §8's
    # "always written" is a promise about catalogs the run HAS, not a
    # retirement grace period (which only tilesets get, contracts.md §7)
    # -- this is this system's one cleanup path for a retired catalog's
    # page, not a violation of that promise.
    files = {"keep.json": "{}", "catalogs/current/index.json": "{}"}
    for i in range(18):  # padding: 1 deletion out of 20 keys stays within the 10% guard.
        files[f"other-{i}.json"] = "{}"
    _write_site_tree(tmp_path, files)
    local_hashes = publish.compute_local_hashes(tmp_path)
    previous_objects = {**local_hashes, "catalogs/retired/index.json": "deadbeef"}
    _put_published_index(s3, previous_objects)
    for key in files:
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="catalogs/retired/index.json", Body=b"{}")

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.deleted == ["catalogs/retired/index.json"]
    remaining = publish.list_all_keys(s3, BUCKET)
    assert "catalogs/retired/index.json" not in remaining
    # The current catalog's own index, still in the local tree, is
    # untouched and never a deletion candidate.
    assert "catalogs/current/index.json" in remaining


def test_run_publish_delete_failure_stops_before_manifest_objects(s3, tmp_path):
    old_files = {
        "kept.json": "{}",
        "manifest/full.json": "v1",
        "manifest/gateway.json": "v1",
    }
    for i in range(18):
        old_files[f"other-{i}.json"] = "{}"
    old_hashes = {
        key: publish.sha256_of_bytes(content.encode()) for key, content in old_files.items()
    }
    previous_objects = {**old_hashes, "stale.json": "deadbeef"}
    _put_published_index(s3, previous_objects)
    for key, content in old_files.items():
        s3.put_object(Bucket=BUCKET, Key=key, Body=content.encode())
    s3.put_object(Bucket=BUCKET, Key="stale.json", Body=b"{}")

    # The local tree changes full.json/gateway.json -- without the failure,
    # this run would upload new versions of both.
    new_files = {**old_files, "manifest/full.json": "v2", "manifest/gateway.json": "v2"}
    _write_site_tree(tmp_path, new_files)

    def failing_delete_objects(**kwargs):
        return {"Errors": [{"Key": "stale.json", "Code": "AccessDenied", "Message": "nope"}]}

    s3.delete_objects = failing_delete_objects

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=False,
        now=NOW,
        allow_partial=True,
    )

    assert code == 1
    assert result.errors
    # Neither manifest object was rewritten, and the stale key -- whose
    # delete failed -- is still both in the bucket and in the old index.
    assert s3.get_object(Bucket=BUCKET, Key="manifest/full.json")["Body"].read() == b"v1"
    assert s3.get_object(Bucket=BUCKET, Key="manifest/gateway.json")["Body"].read() == b"v1"
    assert "stale.json" in publish.list_all_keys(s3, BUCKET)
    published = publish.load_published_index(s3, BUCKET)
    assert published == previous_objects


def test_run_publish_fallback_uploads_everything_when_index_missing(s3, tmp_path):
    files = {"index.html": "<html></html>", "assets/app.css": "body{}"}
    _write_site_tree(tmp_path, files)
    # Bucket already has a matching object, but there is no published index,
    # so every local file is treated as changed (decisions doc).
    local_hashes = publish.compute_local_hashes(tmp_path)
    publish.upload_object(s3, BUCKET, "index.html", b"<html></html>", local_hashes["index.html"])

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 0
    assert set(result.uploaded) >= {"index.html", "assets/app.css"}


def test_run_publish_fallback_deletions_use_list_objects_v2(s3, tmp_path):
    files = {"keep.json": "{}"}
    _write_site_tree(tmp_path, files)
    s3.put_object(Bucket=BUCKET, Key="keep.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="stale.json", Body=b"{}")
    # No published.json: fallback must list the bucket to find "stale.json".

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=True,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.deleted == ["stale.json"]


def test_run_publish_fallback_never_deletes_stats_documents(s3, tmp_path):
    # Review ruling (usage-stats, follow-up fix): stats/*.json are written
    # by the separate `stats` subcommand straight to S3, never into the
    # local build tree -- so they never appear in `local_hashes` and, in
    # FALLBACK mode (published.json missing/unreadable), a full
    # ListObjectsV2 listing would otherwise mark them as stale and delete
    # them on the very next ordinary Publish run. stats/ must be in
    # NEVER_DELETE_PREFIXES so this can't happen, with or without --force.
    files = {"keep.json": "{}"}
    _write_site_tree(tmp_path, files)
    s3.put_object(Bucket=BUCKET, Key="keep.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="stats/summary.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="stats/datasets.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="stats/map.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="stats/edges.json", Body=b"{}")
    # No published.json: fallback must list the bucket.

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=True,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.deleted == []
    for key in (
        "stats/summary.json",
        "stats/datasets.json",
        "stats/map.json",
        "stats/edges.json",
    ):
        s3.head_object(Bucket=BUCKET, Key=key)  # still present; raises if not


def test_run_publish_rejects_symlink_in_site_tree(s3, tmp_path):
    real = tmp_path / "real.json"
    real.write_text("{}")
    (tmp_path / "link.json").symlink_to(real)

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 1
    assert any("symlink" in error for error in result.errors)
    assert publish.list_all_keys(s3, BUCKET) == set()


def test_run_publish_rejects_stray_filesystem_artifact(s3, tmp_path):
    """An unknown-suffix file such as a stray ``.DS_Store`` aborts the whole
    run: the ordinary-upload batch runs concurrently, so a sibling key may
    still land (acceptable -- the next run simply re-uploads it, same as any
    other partial-upload failure), but no manifest object is ever written."""
    _write_site_tree(tmp_path, {"index.html": "<html></html>"})
    (tmp_path / ".DS_Store").write_bytes(b"\x00\x01")

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 1
    assert result.errors
    remaining = publish.list_all_keys(s3, BUCKET)
    assert publish.FULL_MANIFEST_KEY not in remaining
    assert publish.GATEWAY_MANIFEST_KEY not in remaining
    assert publish.PUBLISHED_INDEX_KEY not in remaining


def test_run_publish_dry_run_makes_no_writes(s3, tmp_path):
    files = {"index.html": "<html>new</html>"}
    _write_site_tree(tmp_path, files)
    old_hashes = {"index.html": "deadbeef"}
    _put_published_index(s3, old_hashes)
    s3.put_object(Bucket=BUCKET, Key="index.html", Body=b"<html>old</html>")
    before = publish.list_all_keys(s3, BUCKET)

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, dry_run=True, now=NOW, allow_partial=True
    )

    assert code == 0
    assert result.dry_run is True
    assert result.uploaded == sorted(["index.html", publish.PUBLISHED_INDEX_KEY])
    after = publish.list_all_keys(s3, BUCKET)
    assert before == after
    body = s3.get_object(Bucket=BUCKET, Key="index.html")["Body"].read()
    assert body == b"<html>old</html>"


def test_run_publish_upload_failure_stops_before_manifest_objects(s3, tmp_path):
    files = {
        "index.html": "<html></html>",
        "manifest/full.json": "{}",
        "manifest/gateway.json": "{}",
    }
    _write_site_tree(tmp_path, files)

    def failing_put_object(**kwargs):
        if kwargs["Key"] == "index.html":
            raise RuntimeError("simulated upload failure")
        return s3.__class__.put_object(s3, **kwargs)

    s3.put_object = failing_put_object

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert code == 1
    assert result.errors
    remaining = publish.list_all_keys(s3, BUCKET)
    assert publish.FULL_MANIFEST_KEY not in remaining
    assert publish.PUBLISHED_INDEX_KEY not in remaining
    assert publish.GATEWAY_MANIFEST_KEY not in remaining


def test_run_publish_creates_invalidation_and_records_counter(s3, cloudfront, tmp_path):
    files = {"index.html": "<html>new</html>"}
    _write_site_tree(tmp_path, files)
    _put_published_index(s3, {"index.html": "deadbeef"})
    s3.put_object(Bucket=BUCKET, Key="index.html", Body=b"<html>old</html>")
    dist_id = _make_distribution(cloudfront)

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        distribution_id=dist_id,
        cloudfront_client=cloudfront,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.invalidation_created is True
    assert result.invalidation_paths == ["/", "/index.html"]
    invalidations = cloudfront.list_invalidations(DistributionId=dist_id)["InvalidationList"][
        "Items"
    ]
    assert len(invalidations) == 1
    counter = publish.read_invalidation_counter(s3, BUCKET)
    assert counter == {"schema": 1, "month": "2026-11", "count": 2}


def test_run_publish_index_retains_untouched_remote_keys_without_delete(s3, tmp_path):
    """Review finding 1 reproduction: a key this run doesn't touch (not in the
    local tree, not deleted because --delete wasn't passed) must stay in the
    new index -- otherwise it can never become a deletion candidate again."""
    files = {"kept.json": "{}"}
    _write_site_tree(tmp_path, files)
    local_hashes = publish.compute_local_hashes(tmp_path)
    previous_objects = {**local_hashes, "retired/old.json": "old-hash"}
    _put_published_index(s3, previous_objects)
    s3.put_object(Bucket=BUCKET, Key="kept.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="retired/old.json", Body=b"{}")

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, delete=False, now=NOW, allow_partial=True
    )

    assert code == 0
    published = publish.load_published_index(s3, BUCKET)
    assert published["retired/old.json"] == "old-hash"
    assert "retired/old.json" in publish.list_all_keys(s3, BUCKET)


def test_run_publish_index_then_lets_a_later_delete_run_remove_the_key(s3, tmp_path):
    """Once a key survives an untouched run (previous test), a later
    ``--delete`` run can still find and remove it: it was never dropped from
    the index."""
    files = {"kept.json": "{}"}
    _write_site_tree(tmp_path, files)
    local_hashes = publish.compute_local_hashes(tmp_path)
    previous_objects = {**local_hashes, "retired/old.json": "old-hash"}
    _put_published_index(s3, previous_objects)
    s3.put_object(Bucket=BUCKET, Key="kept.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="retired/old.json", Body=b"{}")

    publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, delete=False, now=NOW, allow_partial=True
    )

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        delete=True,
        force=True,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.deleted == ["retired/old.json"]
    published = publish.load_published_index(s3, BUCKET)
    assert "retired/old.json" not in published


def test_run_publish_fallback_seeds_sentinel_for_untouched_remote_keys(s3, tmp_path):
    """When the index is missing, a remote-only key must still end up in the
    rebuilt index (with the ``unknown`` sentinel hash) so it stays a
    deletion candidate for later runs, even though this run didn't touch it."""
    files = {"kept.json": "{}"}
    _write_site_tree(tmp_path, files)
    s3.put_object(Bucket=BUCKET, Key="kept.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="remote-only.json", Body=b"{}")
    # No manifest/published.json at all -> fallback.

    result, code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, delete=False, now=NOW, allow_partial=True
    )

    assert code == 0
    published = publish.load_published_index(s3, BUCKET)
    assert published["remote-only.json"] == publish.UNKNOWN_HASH
    assert published["kept.json"] == publish.compute_local_hashes(tmp_path)["kept.json"]


def test_run_publish_second_identical_run_is_a_no_op(s3, tmp_path):
    _write_site_tree(tmp_path, {"index.html": "<html></html>"})

    _, first_code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )
    assert first_code == 0

    put_calls: list[str] = []
    real_put_object = s3.put_object

    def recording_put_object(**kwargs):
        put_calls.append(kwargs["Key"])
        return real_put_object(**kwargs)

    s3.put_object = recording_put_object

    second_result, second_code = publish.run_publish(
        site_dir=tmp_path, bucket=BUCKET, s3_client=s3, now=NOW, allow_partial=True
    )

    assert second_code == 0
    assert second_result.uploaded == []
    assert put_calls == []


def test_run_publish_delete_feeds_invalidation_paths(s3, cloudfront, tmp_path):
    _write_site_tree(tmp_path, {"kept.json": "{}"})
    local_hashes = publish.compute_local_hashes(tmp_path)
    previous_objects = {**local_hashes, "catalogs/acme/index.json": "deadbeef"}
    _put_published_index(s3, previous_objects)
    s3.put_object(Bucket=BUCKET, Key="kept.json", Body=b"{}")
    s3.put_object(Bucket=BUCKET, Key="catalogs/acme/index.json", Body=b"{}")
    dist_id = _make_distribution(cloudfront)

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        distribution_id=dist_id,
        cloudfront_client=cloudfront,
        delete=True,
        force=True,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.deleted == ["catalogs/acme/index.json"]
    assert result.invalidation_paths == ["/catalogs/acme/*"]
    assert result.invalidation_created is True
    invalidations = cloudfront.list_invalidations(DistributionId=dist_id)["InvalidationList"][
        "Items"
    ]
    assert len(invalidations) == 1


def test_run_publish_skips_invalidation_over_monthly_cap(s3, cloudfront, tmp_path):
    files = {"index.html": "<html>new</html>"}
    _write_site_tree(tmp_path, files)
    _put_published_index(s3, {"index.html": "deadbeef"})
    s3.put_object(Bucket=BUCKET, Key="index.html", Body=b"<html>old</html>")
    s3.put_object(
        Bucket=BUCKET,
        Key=publish.INVALIDATIONS_KEY,
        Body=json.dumps({"schema": 1, "month": "2026-11", "count": 799}).encode(),
    )
    dist_id = _make_distribution(cloudfront)

    result, code = publish.run_publish(
        site_dir=tmp_path,
        bucket=BUCKET,
        s3_client=s3,
        distribution_id=dist_id,
        cloudfront_client=cloudfront,
        now=NOW,
        allow_partial=True,
    )

    assert code == 0
    assert result.invalidation_created is False
    assert result.invalidation_skipped_cap is True
    invalidations = cloudfront.list_invalidations(DistributionId=dist_id)["InvalidationList"].get(
        "Items", []
    )
    assert len(invalidations) == 0
    counter = publish.read_invalidation_counter(s3, BUCKET)
    assert counter == {"schema": 1, "month": "2026-11", "count": 799}
