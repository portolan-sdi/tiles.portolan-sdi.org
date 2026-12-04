"""Unit tests for the ``stats`` CLI subcommand (``cli.py``, usage-stats
spec). Exercises argument parsing and the CLI's wiring to
``usagestats.run_stats``/``usagestats.publish_stats_documents`` by
monkeypatching them with canned results -- network-free, per
global-constraints.md. ``boto3.client()`` objects are constructed (cheap,
no network call) but never used, since both functions are replaced.
"""

from __future__ import annotations

import json
import logging

import pytest
from botocore.exceptions import ClientError

from portolan_tiles_sync import cli, usagestats
from portolan_tiles_sync.usagestats import StatsPublishResult


@pytest.fixture(autouse=True)
def _aws_region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")


def test_stats_parser_defaults():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["stats", "--log-bucket", "logs-bucket", "--bucket", "site-bucket"])
    assert args.log_bucket == "logs-bucket"
    assert args.bucket == "site-bucket"
    assert args.distribution is None
    assert args.log_prefix == usagestats.DEFAULT_LOG_PREFIX
    assert args.retention_days == usagestats.RETENTION_DAYS
    assert args.manifest is None


def test_stats_parser_accepts_all_flags():
    parser = cli._build_arg_parser()
    args = parser.parse_args(
        [
            "stats",
            "--log-bucket",
            "logs-bucket",
            "--bucket",
            "site-bucket",
            "--distribution",
            "EDIST123",
            "--log-prefix",
            "custom-prefix/",
            "--retention-days",
            "30",
            "--manifest",
            "build/site/manifest/full.json",
        ]
    )
    assert args.distribution == "EDIST123"
    assert args.log_prefix == "custom-prefix/"
    assert args.retention_days == 30
    assert str(args.manifest) == "build/site/manifest/full.json"


def test_run_stats_calls_run_stats_and_publish_and_returns_0_on_success(monkeypatch):
    captured = {}

    def fake_run_stats(
        s3_client, log_bucket, *, now, prefix, retention_days, known_tileset_ids=None
    ):
        captured["log_bucket"] = log_bucket
        captured["prefix"] = prefix
        captured["retention_days"] = retention_days
        return {"stats/summary.json": {"schema": 1}}

    def fake_publish_stats_documents(
        s3_client, bucket, documents, *, cloudfront_client=None, distribution_id=None, now
    ):
        captured["bucket"] = bucket
        captured["documents"] = documents
        captured["distribution_id"] = distribution_id
        return StatsPublishResult(uploaded=["stats/summary.json"], invalidation_paths=["/stats/*"])

    monkeypatch.setattr(usagestats, "run_stats", fake_run_stats)
    monkeypatch.setattr(usagestats, "publish_stats_documents", fake_publish_stats_documents)

    exit_code = cli.main(["stats", "--log-bucket", "logs-bucket", "--bucket", "site-bucket"])

    assert exit_code == 0
    assert captured["log_bucket"] == "logs-bucket"
    assert captured["bucket"] == "site-bucket"
    assert captured["distribution_id"] is None


def test_run_stats_passes_distribution_through(monkeypatch):
    captured = {}

    def fake_run_stats(
        s3_client, log_bucket, *, now, prefix, retention_days, known_tileset_ids=None
    ):
        return {}

    def fake_publish_stats_documents(
        s3_client, bucket, documents, *, cloudfront_client=None, distribution_id=None, now
    ):
        captured["distribution_id"] = distribution_id
        captured["cloudfront_client"] = cloudfront_client
        return StatsPublishResult()

    monkeypatch.setattr(usagestats, "run_stats", fake_run_stats)
    monkeypatch.setattr(usagestats, "publish_stats_documents", fake_publish_stats_documents)

    exit_code = cli.main(
        [
            "stats",
            "--log-bucket",
            "logs-bucket",
            "--bucket",
            "site-bucket",
            "--distribution",
            "EDIST123",
        ]
    )

    assert captured["distribution_id"] == "EDIST123"
    assert captured["cloudfront_client"] is not None
    # Nothing was uploaded (empty documents) -- a real failure signal.
    assert exit_code == 1


def test_run_stats_reads_manifest_and_passes_known_tileset_ids_through(monkeypatch, tmp_path):
    captured = {}
    manifest_path = tmp_path / "full.json"
    manifest_path.write_text(json.dumps({"tilesets": {"acme/roads": {}, "other/coast": {}}}))

    def fake_run_stats(s3_client, log_bucket, *, now, prefix, retention_days, known_tileset_ids):
        captured["known_tileset_ids"] = known_tileset_ids
        return {"stats/summary.json": {"schema": 1}}

    def fake_publish_stats_documents(
        s3_client, bucket, documents, *, cloudfront_client=None, distribution_id=None, now
    ):
        return StatsPublishResult(uploaded=["stats/summary.json"])

    monkeypatch.setattr(usagestats, "run_stats", fake_run_stats)
    monkeypatch.setattr(usagestats, "publish_stats_documents", fake_publish_stats_documents)

    exit_code = cli.main(
        [
            "stats",
            "--log-bucket",
            "logs-bucket",
            "--bucket",
            "site-bucket",
            "--manifest",
            str(manifest_path),
        ]
    )

    assert exit_code == 0
    assert captured["known_tileset_ids"] == {"acme/roads", "other/coast"}


def test_run_stats_without_manifest_flag_passes_none_known_tileset_ids(monkeypatch):
    captured = {}

    def fake_run_stats(s3_client, log_bucket, *, now, prefix, retention_days, known_tileset_ids):
        captured["known_tileset_ids"] = known_tileset_ids
        return {}

    monkeypatch.setattr(usagestats, "run_stats", fake_run_stats)
    monkeypatch.setattr(usagestats, "publish_stats_documents", lambda *a, **k: StatsPublishResult())

    cli.main(["stats", "--log-bucket", "logs-bucket", "--bucket", "site-bucket"])

    assert captured["known_tileset_ids"] is None


def test_run_stats_rejects_empty_log_bucket(monkeypatch, capsys):
    run_calls = []
    publish_calls = []
    monkeypatch.setattr(usagestats, "run_stats", lambda *a, **k: run_calls.append(1) or {})
    monkeypatch.setattr(
        usagestats,
        "publish_stats_documents",
        lambda *a, **k: publish_calls.append(1) or StatsPublishResult(),
    )

    exit_code = cli.main(["stats", "--log-bucket", "", "--bucket", "site-bucket"])

    assert exit_code != 0
    assert run_calls == []
    assert publish_calls == []
    captured = capsys.readouterr()
    assert "STATS_LOG_BUCKET" in captured.out


def test_run_stats_returns_1_when_nothing_was_uploaded(monkeypatch):
    monkeypatch.setattr(usagestats, "run_stats", lambda *a, **k: {})
    monkeypatch.setattr(
        usagestats, "publish_stats_documents", lambda *a, **k: StatsPublishResult(uploaded=[])
    )
    exit_code = cli.main(["stats", "--log-bucket", "logs-bucket", "--bucket", "site-bucket"])
    assert exit_code == 1


def test_run_stats_wraps_a_client_error_without_leaking_its_message(monkeypatch, capsys, caplog):
    # Review follow-up fix: an AccessDenied (e.g. IAM not yet redeployed)
    # must never surface its raw botocore message (account id, role/
    # function ARNs) into the public CI log, and a failure reading logs
    # must never still publish whatever (nothing, here) was built.
    leaky_account_id = "246332569805"
    leaky_message = f"User: arn:aws:sts::{leaky_account_id}:assumed-role/gha-sync is not authorized"
    publish_calls = []

    def fake_run_stats(*_args, **_kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": leaky_message}}, "ListObjectsV2"
        )

    def fake_publish_stats_documents(*_args, **_kwargs):
        publish_calls.append(1)
        return StatsPublishResult()

    monkeypatch.setattr(usagestats, "run_stats", fake_run_stats)
    monkeypatch.setattr(usagestats, "publish_stats_documents", fake_publish_stats_documents)

    with caplog.at_level(logging.ERROR):
        exit_code = cli.main(["stats", "--log-bucket", "logs-bucket", "--bucket", "site-bucket"])

    assert exit_code == 1
    assert publish_calls == [], "a failed run_stats must never still call publish_stats_documents"
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    assert leaky_account_id not in combined
    assert leaky_message not in combined
    assert "Traceback" not in combined
