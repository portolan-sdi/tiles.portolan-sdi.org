"""Unit tests for the ``publish`` CLI subcommand (``cli.py``).

Exercises argument parsing and the CLI's wiring to ``publish.run_publish``
by monkeypatching it with a canned result -- network-free, per
global-constraints.md. ``boto3.client()`` objects are constructed (cheap,
no network call) but never used, since ``run_publish`` itself is replaced.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from portolan_tiles_sync import cli, publish, routing_table
from portolan_tiles_sync.publish import PublishResult
from portolan_tiles_sync.routing_table import RoutingPublishResult


@pytest.fixture(autouse=True)
def _complete_tree(tmp_path):
    """``publish`` checks the tree for completeness before it builds an AWS
    client (contracts.md §6 / fix round 1, I7), so every test here needs a
    tree that passes -- the flag pass-through they assert is only reached
    afterwards. The refusals themselves are covered in
    ``test_build_output_discipline.py``."""
    (tmp_path / "manifest").mkdir(parents=True, exist_ok=True)
    (tmp_path / "manifest/full.json").write_text('{"schema": 1, "partial": false}')
    (tmp_path / "manifest/gateway.json").write_text('{"schema": 1}')
    (tmp_path / "index.json").write_text('{"schema": 1}')
    (tmp_path / "lookup.json").write_text('{"schema": 1}')


@pytest.fixture(autouse=True)
def _aws_region(monkeypatch):
    # boto3.client() needs a region to resolve an endpoint even though no
    # call is ever made (run_publish is monkeypatched in every test here).
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")


def test_publish_parser_defaults():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["publish", "--site", "build/site", "--bucket", "my-bucket"])
    assert args.site == Path("build/site")
    assert args.bucket == "my-bucket"
    assert args.distribution is None
    assert args.dry_run is False
    assert args.delete is False
    assert args.force is False


def test_publish_parser_accepts_all_flags():
    parser = cli._build_arg_parser()
    args = parser.parse_args(
        [
            "publish",
            "--site",
            "build/site",
            "--bucket",
            "my-bucket",
            "--distribution",
            "E12345",
            "--dry-run",
            "--delete",
            "--force",
        ]
    )
    assert args.distribution == "E12345"
    assert args.dry_run is True
    assert args.delete is True
    assert args.force is True


def test_main_publish_success_returns_zero(monkeypatch, tmp_path, capsys):
    result = PublishResult(dry_run=False, fallback_index=False, uploaded=["index.html"])
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (result, 0))
    code = cli.main(["publish", "--site", str(tmp_path), "--bucket", "my-bucket"])
    assert code == 0
    assert "index.html" in capsys.readouterr().out


def test_main_publish_delete_guard_refused_returns_three(monkeypatch, tmp_path):
    result = PublishResult(dry_run=False, fallback_index=False, delete_guard_refused=True)
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (result, 3))
    code = cli.main(["publish", "--site", str(tmp_path), "--bucket", "my-bucket", "--delete"])
    assert code == 3


def test_main_publish_failure_returns_one(monkeypatch, tmp_path):
    result = PublishResult(dry_run=False, fallback_index=False, errors=["boom"])
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (result, 1))
    code = cli.main(["publish", "--site", str(tmp_path), "--bucket", "my-bucket"])
    assert code == 1


def test_main_publish_passes_distribution_and_flags_through(monkeypatch, tmp_path):
    captured = {}

    def fake_run_publish(**kwargs):
        captured.update(kwargs)
        return PublishResult(dry_run=True, fallback_index=False), 0

    monkeypatch.setattr(publish, "run_publish", fake_run_publish)
    cli.main(
        [
            "publish",
            "--site",
            str(tmp_path),
            "--bucket",
            "my-bucket",
            "--distribution",
            "E12345",
            "--dry-run",
            "--delete",
            "--force",
        ]
    )
    assert captured["site_dir"] == tmp_path
    assert captured["bucket"] == "my-bucket"
    assert captured["distribution_id"] == "E12345"
    assert captured["dry_run"] is True
    assert captured["delete"] is True
    assert captured["force"] is True
    assert isinstance(captured["now"], datetime)
    assert captured["now"].tzinfo is not None


def test_main_publish_without_distribution_does_not_create_cloudfront_client(monkeypatch, tmp_path):
    captured = {}

    def fake_run_publish(**kwargs):
        captured.update(kwargs)
        return PublishResult(dry_run=False, fallback_index=False), 0

    monkeypatch.setattr(publish, "run_publish", fake_run_publish)
    cli.main(["publish", "--site", str(tmp_path), "--bucket", "my-bucket"])
    assert captured["cloudfront_client"] is None
    assert captured["distribution_id"] is None


def test_publish_parser_accepts_kvs_arn():
    parser = cli._build_arg_parser()
    args = parser.parse_args(
        [
            "publish",
            "--site",
            "build/site",
            "--bucket",
            "my-bucket",
            "--kvs-arn",
            "arn:aws:cloudfront::111111111111:key-value-store/abc",
        ]
    )
    assert args.kvs_arn == "arn:aws:cloudfront::111111111111:key-value-store/abc"


def test_publish_parser_kvs_arn_defaults_to_none():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["publish", "--site", "build/site", "--bucket", "my-bucket"])
    assert args.kvs_arn is None


def test_publish_parser_force_routing_defaults_to_false_and_is_independent_of_force():
    # Fix round 1, I1: --force-routing is a separate flag from --force.
    parser = cli._build_arg_parser()
    args = parser.parse_args(["publish", "--site", "build/site", "--bucket", "my-bucket"])
    assert args.force_routing is False
    assert args.force is False

    args = parser.parse_args(
        ["publish", "--site", "build/site", "--bucket", "my-bucket", "--force-routing"]
    )
    assert args.force_routing is True
    assert args.force is False  # unaffected by --force-routing

    args = parser.parse_args(
        ["publish", "--site", "build/site", "--bucket", "my-bucket", "--force"]
    )
    assert args.force is True
    assert args.force_routing is False  # unaffected by --force


def test_main_publish_without_kvs_arn_never_calls_routing_publish(monkeypatch, tmp_path):
    ok_result = PublishResult(dry_run=False, fallback_index=False)
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (ok_result, 0))

    def fail_if_called(**kwargs):
        raise AssertionError("publish_routing_table must not be called without --kvs-arn")

    monkeypatch.setattr(routing_table, "publish_routing_table", fail_if_called)
    code = cli.main(["publish", "--site", str(tmp_path), "--bucket", "my-bucket"])
    assert code == 0


def test_main_publish_with_kvs_arn_calls_routing_publish_after_success(
    monkeypatch, tmp_path, capsys
):
    ok_result = PublishResult(dry_run=False, fallback_index=False)
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (ok_result, 0))
    monkeypatch.setattr(cli, "_kvs_client_factory", lambda: "fake-kvs-client")
    captured = {}

    def fake_publish_routing_table(**kwargs):
        captured.update(kwargs)
        return RoutingPublishResult(3, 1, 1, False, ["a warning"], [])

    monkeypatch.setattr(routing_table, "publish_routing_table", fake_publish_routing_table)
    code = cli.main(
        [
            "publish",
            "--site",
            str(tmp_path),
            "--bucket",
            "my-bucket",
            "--kvs-arn",
            "arn:aws:cloudfront::111111111111:key-value-store/abc",
            "--force-routing",
        ]
    )
    assert code == 0
    assert captured["site_dir"] == tmp_path
    assert captured["kvs_arn"] == "arn:aws:cloudfront::111111111111:key-value-store/abc"
    # fix round 1, C1: the FACTORY is passed, never called here -- a
    # failure building the client must be handled inside
    # publish_routing_table's own guard, not by this call site.
    assert captured["kvs_client_factory"] is cli._kvs_client_factory
    assert captured["dry_run"] is False
    # fix round 1, I1: force_routing, never force (which --force-routing
    # was not passed as, and which was not passed at all here).
    assert captured["force_routing"] is True
    assert "force" not in captured
    assert "a warning" in capsys.readouterr().out


def test_main_publish_routing_step_not_run_when_site_publish_failed(monkeypatch, tmp_path):
    failed_result = PublishResult(dry_run=False, fallback_index=False, errors=["boom"])
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (failed_result, 1))

    def fail_if_called(**kwargs):
        raise AssertionError("publish_routing_table must not run after a failed site publish")

    monkeypatch.setattr(routing_table, "publish_routing_table", fail_if_called)
    code = cli.main(
        [
            "publish",
            "--site",
            str(tmp_path),
            "--bucket",
            "my-bucket",
            "--kvs-arn",
            "arn:aws:cloudfront::111111111111:key-value-store/abc",
        ]
    )
    assert code == 1


def test_main_publish_routing_errors_never_change_exit_code(monkeypatch, tmp_path, capsys):
    ok_result = PublishResult(dry_run=False, fallback_index=False)
    monkeypatch.setattr(publish, "run_publish", lambda **kwargs: (ok_result, 0))
    monkeypatch.setattr(cli, "_kvs_client_factory", lambda: "fake-kvs-client")
    monkeypatch.setattr(
        routing_table,
        "publish_routing_table",
        lambda **kwargs: RoutingPublishResult(0, 0, 0, False, [], ["routing exploded"]),
    )
    code = cli.main(
        [
            "publish",
            "--site",
            str(tmp_path),
            "--bucket",
            "my-bucket",
            "--kvs-arn",
            "arn:aws:cloudfront::111111111111:key-value-store/abc",
        ]
    )
    assert code == 0
    assert "routing exploded" in capsys.readouterr().out
