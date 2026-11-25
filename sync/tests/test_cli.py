"""Unit tests for the ``build`` CLI command (``cli.py``).

Exercises argument parsing and the CLI's wiring (writes files, exit codes)
by substituting ``manifest.prepare_manifests`` with a canned result --
network-free, per global-constraints.md.
"""

from __future__ import annotations

import json
from pathlib import Path

from portolan_tiles_sync import cli, manifest, probe
from portolan_tiles_sync.manifest import BreakerResult, PrepareResult


def make_result(
    *,
    tripped: bool = False,
    status_counts: dict | None = None,
    warnings: list | None = None,
) -> PrepareResult:
    full = {
        "schema": 1,
        "generated": "2026-11-25T00:00:00+00:00",
        "registry_generated": "2026-11-24T00:00:00+00:00",
        "catalogs": {},
        "tilesets": {},
        "styles": {},
        "basemaps": {},
        "warnings": warnings or [],
    }
    gateway = {"schema": 1, "generated": full["generated"], "vector": {}, "basemaps": {}}
    breaker = BreakerResult(tripped=tripped, changed_or_removed=3, removed=0, threshold=20)
    return PrepareResult(
        full=full,
        gateway=gateway,
        breaker=breaker,
        status_counts=status_counts or {"ok": 10, "degraded": 1},
        warnings=warnings or [],
    )


# --- argument parsing --------------------------------------------------------


def test_build_parser_defaults():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "build/site"])
    assert args.out == Path("build/site")
    assert args.registry_parquet.startswith("https://registry.portolan-sdi.org/")
    assert args.registry_catalogs.startswith("https://registry.portolan-sdi.org/")
    assert args.previous is None
    assert args.catalogs is None
    assert args.full_probe is False
    assert args.force is False
    assert args.probe_deadline_seconds == probe.DEFAULT_PROBE_DEADLINE_SECONDS


def test_build_parser_accepts_repeated_catalog_flag():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "x", "--catalog", "trimet", "--catalog", "unosat"])
    assert args.catalogs == ["trimet", "unosat"]


def test_build_parser_accepts_overrides():
    parser = cli._build_arg_parser()
    args = parser.parse_args(
        [
            "build",
            "--out",
            "x",
            "--registry-parquet",
            "local.parquet",
            "--registry-catalogs",
            "local.json",
            "--previous",
            "prev/full.json",
            "--full-probe",
            "--force",
            "--probe-deadline",
            "30",
        ]
    )
    assert args.registry_parquet == "local.parquet"
    assert args.registry_catalogs == "local.json"
    assert args.previous == Path("prev/full.json")
    assert args.full_probe is True
    assert args.force is True
    assert args.probe_deadline_seconds == 30.0


# --- main(): wiring, writes, exit codes --------------------------------------


async def _fake_prepare(**kwargs):
    return _fake_prepare.result  # set by each test


def test_main_build_writes_manifests_and_exits_0(tmp_path, monkeypatch, capsys):
    result = make_result(tripped=False)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path)])

    assert exit_code == 0
    full_path = tmp_path / "manifest" / "full.json"
    gateway_path = tmp_path / "manifest" / "gateway.json"
    assert json.loads(full_path.read_text()) == result.full
    assert json.loads(gateway_path.read_text()) == result.gateway
    assert full_path.read_text().endswith("\n")
    out = capsys.readouterr().out
    assert "ok: 10" in out
    assert "degraded: 1" in out


def test_main_build_breaker_tripped_writes_nothing_and_exits_2(tmp_path, monkeypatch, capsys):
    result = make_result(tripped=True)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path)])

    assert exit_code == 2
    assert not (tmp_path / "manifest" / "full.json").exists()
    out = capsys.readouterr().out
    assert "tripped" in out.lower()


def test_main_build_force_writes_despite_tripped_breaker_and_exits_0(tmp_path, monkeypatch):
    result = make_result(tripped=True)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--force"])

    assert exit_code == 0
    assert (tmp_path / "manifest" / "full.json").exists()


def test_main_build_prints_warnings(tmp_path, monkeypatch, capsys):
    result = make_result(warnings=["tileset ID collision: ..."])
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    cli.main(["build", "--out", str(tmp_path)])

    out = capsys.readouterr().out
    assert "tileset ID collision" in out


def test_main_build_passes_parsed_args_through_to_prepare_manifests(tmp_path, monkeypatch):
    captured = {}

    async def capturing_prepare(**kwargs):
        captured.update(kwargs)
        return make_result()

    monkeypatch.setattr(manifest, "prepare_manifests", capturing_prepare)

    cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--catalog",
            "trimet",
            "--full-probe",
        ]
    )

    assert captured["catalog_filter"] == {"trimet"}
    assert captured["full_probe"] is True
    assert captured["previous_path"] is None
