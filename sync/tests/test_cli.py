"""Unit tests for the ``build`` CLI command (``cli.py``).

Exercises argument parsing and the CLI's wiring (writes files, exit codes)
by substituting ``manifest.prepare_manifests`` with a canned result --
network-free, per global-constraints.md. Every test below that is not itself
about basemap wiring passes ``--skip-basemaps``: without it, ``_run_build``
also calls ``basemaps.load_basemaps_config``/``resolve_basemaps``, which is
covered separately in ``test_cli_basemaps.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

from portolan_tiles_sync import cli, manifest, probe
from portolan_tiles_sync import documents as documents_mod
from portolan_tiles_sync import pages as pages_mod
from portolan_tiles_sync import sources as sources_mod
from portolan_tiles_sync import styles as styles_mod
from portolan_tiles_sync.cli import DEFAULT_BASEMAPS_CONFIG
from portolan_tiles_sync.manifest import BreakerResult, PrepareResult
from portolan_tiles_sync.sources import SourcesDir


def make_result(
    *,
    tripped: bool = False,
    status_counts: dict | None = None,
    warnings: list | None = None,
    previous_full: dict | None = None,
    freshness: probe.FreshnessSummary | None = None,
    source_coop: probe.SourceCoopSummary | None = None,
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
        freshness=freshness or probe.FreshnessSummary(),
        source_coop=source_coop or probe.SourceCoopSummary(),
        previous_full=previous_full,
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
    assert args.no_freshness_check is False
    assert args.force is False
    assert args.skip_styles is False
    assert args.skip_pages is False
    assert args.probe_deadline_seconds == probe.DEFAULT_PROBE_DEADLINE_SECONDS
    assert args.basemaps_config == DEFAULT_BASEMAPS_CONFIG
    assert args.skip_basemaps is False
    assert args.skip_compat is False
    assert args.skip_raster is False
    assert args.sources == Path("sources")


def test_build_parser_accepts_a_sources_override():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "x", "--sources", "other-sources"])
    assert args.sources == Path("other-sources")


def test_build_parser_accepts_skip_styles_flag():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "x", "--skip-styles"])
    assert args.skip_styles is True


def test_build_parser_accepts_skip_pages_flag():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "x", "--skip-pages"])
    assert args.skip_pages is True


def test_build_parser_accepts_skip_compat_flag():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "x", "--skip-compat"])
    assert args.skip_compat is True


def test_build_parser_accepts_skip_raster_flag():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["build", "--out", "x", "--skip-raster"])
    assert args.skip_raster is True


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
            "--no-freshness-check",
            "--force",
            "--probe-deadline",
            "30",
            "--basemaps-config",
            "other/basemaps.yaml",
            "--skip-basemaps",
        ]
    )
    assert args.registry_parquet == "local.parquet"
    assert args.registry_catalogs == "local.json"
    assert args.previous == Path("prev/full.json")
    assert args.full_probe is True
    assert args.no_freshness_check is True
    assert args.force is True
    assert args.probe_deadline_seconds == 30.0
    assert args.basemaps_config == Path("other/basemaps.yaml")
    assert args.skip_basemaps is True


# --- main(): wiring, writes, exit codes --------------------------------------


async def _fake_prepare(**kwargs):
    return _fake_prepare.result  # set by each test


def test_main_build_writes_manifests_and_exits_0(tmp_path, monkeypatch, capsys):
    result = make_result(tripped=False)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    assert exit_code == 0
    full_path = tmp_path / "manifest" / "full.json"
    gateway_path = tmp_path / "manifest" / "gateway.json"
    assert json.loads(full_path.read_text()) == result.full
    assert json.loads(gateway_path.read_text()) == result.gateway
    assert full_path.read_text().endswith("\n")
    out = capsys.readouterr().out
    assert "ok: 10" in out
    assert "degraded: 1" in out


def test_main_build_prints_the_freshness_check_summary_line(tmp_path, monkeypatch, capsys):
    result = make_result(
        freshness=probe.FreshnessSummary(
            unchanged=40, changed=2, inconclusive_or_failed=1, not_completed=3
        )
    )
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    out = capsys.readouterr().out
    assert "Freshness checks:" in out
    assert "unchanged=40" in out
    assert "changed=2" in out
    assert "inconclusive_or_failed=1" in out
    assert "not_completed_before_deadline=3" in out


def test_main_build_prints_the_source_coop_summary_line(tmp_path, monkeypatch, capsys):
    result = make_result(
        source_coop=probe.SourceCoopSummary(api=3, legacy_guess=2, proxy=1, lookup_failures=4)
    )
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    out = capsys.readouterr().out
    assert "Source Cooperative direct reads:" in out
    assert "api=3" in out
    assert "legacy_guess=2" in out
    assert "proxy=1" in out
    assert "lookup_failures=4" in out


def test_main_build_breaker_tripped_writes_nothing_and_exits_2(tmp_path, monkeypatch, capsys):
    result = make_result(tripped=True)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    assert exit_code == 2
    assert not (tmp_path / "manifest" / "full.json").exists()
    out = capsys.readouterr().out
    assert "tripped" in out.lower()


def test_main_build_force_writes_despite_tripped_breaker_and_exits_0(tmp_path, monkeypatch):
    result = make_result(tripped=True)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--force", "--skip-basemaps"])

    assert exit_code == 0
    assert (tmp_path / "manifest" / "full.json").exists()


def test_main_build_registry_unreadable_exits_1_with_one_line_not_a_traceback(
    tmp_path, monkeypatch, capsys
):
    # review I2: textio.read_text's https-only/timeout/size-cap/redirect
    # checks, or malformed catalogs.json, surface as
    # manifest.RegistryUnreadableError. cli.py must map it to one clear
    # line and exit 1, never an unhandled traceback, and must write
    # nothing to --out.
    async def failing_prepare(**_kwargs):
        raise manifest.RegistryUnreadableError(
            "refusing to fetch a non-HTTPS URL: http://registry.example.com/catalogs.json"
        )

    monkeypatch.setattr(manifest, "prepare_manifests", failing_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    assert exit_code == 1
    assert not (tmp_path / "manifest" / "full.json").exists()
    out = capsys.readouterr().out
    assert "Registry could not be read" in out
    assert "http://registry.example.com/catalogs.json" in out
    assert "Traceback" not in out


def test_main_build_prints_warnings(tmp_path, monkeypatch, capsys):
    result = make_result(warnings=["tileset ID collision: ..."])
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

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
            "--no-freshness-check",
            "--skip-basemaps",
        ]
    )

    assert captured["catalog_filter"] == {"trimet"}
    assert captured["full_probe"] is True
    assert captured["no_freshness_check"] is True
    assert captured["previous_path"] is None


# --- style resolution wiring (task 5) ----------------------------------------


async def _fake_build_styles(**kwargs):
    _fake_build_styles.calls.append(kwargs)
    return _fake_build_styles.files


def test_main_build_writes_style_files_returned_by_build_styles(tmp_path, monkeypatch):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {"styles/cat/col/default.json": b'{"version": 8}\n'}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 0
    assert len(_fake_build_styles.calls) == 1
    written = tmp_path / "styles" / "cat" / "col" / "default.json"
    assert written.read_bytes() == b'{"version": 8}\n'


def test_main_build_threads_previous_full_without_rereading(tmp_path, monkeypatch):
    # Fix round 1, item 11: the previous manifest this run already loaded
    # (PrepareResult.previous_full) is passed straight to build_styles;
    # cli.py must never read it from disk a second time.
    sentinel_previous = {"schema": 1, "styles": {"marker": "sentinel"}}
    result = make_result(previous_full=sentinel_previous)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    def _boom(*args, **kwargs):
        raise AssertionError("load_previous_full must not be called a second time")

    monkeypatch.setattr(manifest, "load_previous_full", _boom)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 0
    assert _fake_build_styles.calls[0]["previous_full"] is sentinel_previous


def test_main_build_prints_no_style_summary_when_there_are_no_styles(tmp_path, monkeypatch, capsys):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    out = capsys.readouterr().out
    assert "Style status counts" not in out


# --- document/page generation wiring (task 6) --------------------------------


def _fake_write_documents(**kwargs):
    _fake_write_documents.calls.append(kwargs)
    return documents_mod.DocumentsWritten(
        keys=[], warnings=list(_fake_write_documents.warnings)
    )


_fake_write_documents.warnings = []


def _fake_write_pages(**kwargs):
    _fake_write_pages.calls.append(kwargs)
    return pages_mod.PagesWritten(keys=[], warnings=list(_fake_write_pages.warnings))


_fake_write_pages.warnings = []


def test_main_build_calls_write_documents_and_write_pages(tmp_path, monkeypatch):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)
    _fake_write_pages.calls = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 0
    assert len(_fake_write_documents.calls) == 1
    assert _fake_write_documents.calls[0]["out_dir"] == tmp_path
    assert _fake_write_documents.calls[0]["full"] is result.full
    assert _fake_write_documents.calls[0]["gateway"] is result.gateway
    assert len(_fake_write_pages.calls) == 1
    assert _fake_write_pages.calls[0]["out_dir"] == tmp_path
    assert _fake_write_pages.calls[0]["full"] is result.full
    assert _fake_write_documents.calls[0]["skip_compat"] is False
    # review fix round 1, item 5: write_pages dropped its unused gateway arg.
    assert "gateway" not in _fake_write_pages.calls[0]


# --- M2 (fix round 2): too many skipped keys -> exit 5, no manifest ---------


def test_main_build_too_many_skipped_keys_exits_5_and_writes_no_manifest(
    tmp_path, monkeypatch, capsys
):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    def fake_write_documents(**kwargs):
        return documents_mod.DocumentsWritten(
            keys=["index.json", "lookup.json"],
            warnings=[
                "tileset TileJSON 'cat/x' skipped: unexpected KeyError while processing it"
            ]
            * 60,
            skipped=[f"vector/cat/{i}/tilejson.json" for i in range(60)],
        )

    monkeypatch.setattr(documents_mod, "write_documents", fake_write_documents)
    _fake_write_pages.calls = []
    _fake_write_pages.warnings = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 5
    assert not (tmp_path / "manifest" / "full.json").exists()
    assert not (tmp_path / "manifest" / "gateway.json").exists()
    out = capsys.readouterr().out
    assert "Too many keys skipped" in out
    assert "manifests were not written" in out


# --- PR #19 review, finding 2: a version-shaped tileset id fails the build -


def test_main_build_a_version_shaped_tileset_id_fails_the_build(tmp_path, monkeypatch, capsys):
    # Structural safety net for the gateway's versioned-route disambiguation
    # (contracts.md §2): ids.py's own guard keeps assign_tileset_ids from
    # ever producing one of these, but a manifest reaching this check with
    # one anyway (e.g. a sticky ID assigned before that guard existed) must
    # stop the build outright, before anything is written.
    result = make_result()
    result.gateway["vector"]["cat/coll/aaaaaaaaaaaa"] = {
        "u": "https://host/x.pmtiles",
        "v": "aaaaaaaaaaaa",
        "t": "mvt",
        "z": [0, 3],
    }
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 7
    assert not (tmp_path / "manifest" / "full.json").exists()
    assert not (tmp_path / "manifest" / "gateway.json").exists()
    out = capsys.readouterr().out
    assert "cat/coll/aaaaaaaaaaaa" in out
    assert "version-shaped" in out


def test_main_build_a_few_skipped_keys_still_succeeds_and_records_them(
    tmp_path, monkeypatch, capsys
):
    """Under both thresholds: the run succeeds and the written manifest
    carries ``skipped``/``skipped_count`` (contracts.md §6)."""
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    def fake_write_documents(**kwargs):
        return documents_mod.DocumentsWritten(
            keys=[f"index-{i}.json" for i in range(500)],
            warnings=["x"],
            skipped=["vector/cat/one/tilejson.json"],
        )

    monkeypatch.setattr(documents_mod, "write_documents", fake_write_documents)
    _fake_write_pages.calls = []
    _fake_write_pages.warnings = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 0
    written = json.loads((tmp_path / "manifest" / "full.json").read_text())
    assert written["skipped"] == ["vector/cat/one/tilejson.json"]
    assert written["skipped_count"] == 1


def test_main_build_basemap_style_keys_count_toward_the_skipped_denominator(
    tmp_path, monkeypatch
):
    # Review D3: _copy_basemap_styles copies the real, committed
    # basemaps/styles/*.json files unconditionally (even with
    # --skip-basemaps), but its written keys used to never reach
    # write_written, so intended_total (contracts.md §6's 1% denominator)
    # silently undercounted them. Crafted so the difference changes the
    # outcome: 1 skipped key against 98 other written keys is just over
    # 1% (too many, exit 5) -- but against 98 + the real style count it
    # drops back under 1% (succeeds, exit 0).
    from portolan_tiles_sync import basemaps as basemaps_mod

    style_count = len(list(basemaps_mod.DEFAULT_STYLES_DIR.glob("*.json")))
    assert style_count > 0, "fixture assumption: basemaps/styles/*.json is non-empty"
    assert 1 / 98 > 0.01  # without the fix: too many
    assert 1 / (98 + style_count) <= 0.01  # with the fix: fine

    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    def fake_write_documents(**kwargs):
        return documents_mod.DocumentsWritten(
            keys=[f"index-{i}.json" for i in range(98)],
            warnings=["x"],
            skipped=["vector/cat/one/tilejson.json"],
        )

    monkeypatch.setattr(documents_mod, "write_documents", fake_write_documents)
    _fake_write_pages.calls = []
    _fake_write_pages.warnings = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 0
    written = json.loads((tmp_path / "manifest" / "full.json").read_text())
    assert written["skipped"] == ["vector/cat/one/tilejson.json"]


def test_main_build_skip_pages_skips_only_pages(tmp_path, monkeypatch):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)
    _fake_write_pages.calls = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path), "--skip-pages"])

    assert exit_code == 0
    assert len(_fake_write_documents.calls) == 1
    assert _fake_write_pages.calls == []


def test_main_build_skip_compat_passes_skip_compat_to_write_documents(tmp_path, monkeypatch):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path), "--skip-compat"])

    assert exit_code == 0
    assert len(_fake_write_documents.calls) == 1
    assert _fake_write_documents.calls[0]["skip_compat"] is True


def test_main_build_skip_raster_passes_skip_raster_to_write_documents(tmp_path, monkeypatch):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path), "--skip-raster"])

    assert exit_code == 0
    assert len(_fake_write_documents.calls) == 1
    assert _fake_write_documents.calls[0]["skip_raster"] is True


def test_main_build_breaker_tripped_never_calls_write_documents_or_pages(tmp_path, monkeypatch):
    result = make_result(tripped=True)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)
    _fake_write_pages.calls = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 2
    assert _fake_write_documents.calls == []
    assert _fake_write_pages.calls == []


def test_main_build_skip_styles_never_calls_build_styles(tmp_path, monkeypatch):
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path), "--skip-styles"])

    assert exit_code == 0
    assert _fake_build_styles.calls == []
    assert not (tmp_path / "styles").exists()


def test_main_build_breaker_tripped_never_calls_build_styles(tmp_path, monkeypatch):
    result = make_result(tripped=True)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    assert exit_code == 2
    assert _fake_build_styles.calls == []


def test_main_build_passes_sources_dir_through_to_prepare_manifests(tmp_path, monkeypatch):
    captured = {}

    async def capturing_prepare(**kwargs):
        captured.update(kwargs)
        return make_result()

    monkeypatch.setattr(manifest, "prepare_manifests", capturing_prepare)

    cli.main(["build", "--skip-basemaps", "--out", str(tmp_path), "--sources", "my-sources"])

    assert captured["sources_dir"] == Path("my-sources")


# --- validate-sources: argument parsing ---------------------------------------


def test_validate_sources_parser_defaults():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["validate-sources"])
    assert args.sources == Path("sources")
    assert args.probe is False


def test_validate_sources_parser_accepts_overrides():
    parser = cli._build_arg_parser()
    args = parser.parse_args(["validate-sources", "--sources", "x", "--probe"])
    assert args.sources == Path("x")
    assert args.probe is True


# --- validate-sources: wiring, exit codes -------------------------------------


def _empty_sources_dir() -> SourcesDir:
    return SourcesDir(
        extra_catalogs=(),
        extra_tilesets_sources=(),
        deny=sources_mod.EMPTY_DENY_RULES,
        overrides=sources_mod.EMPTY_OVERRIDES,
        schema_errors=(),
        id_errors=(),
    )


def test_validate_sources_exits_0_with_no_errors(monkeypatch, capsys):
    monkeypatch.setattr(sources_mod, "load_sources_dir", lambda _path: _empty_sources_dir())

    exit_code = cli.main(["validate-sources"])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "no schema or id errors" in out.lower()


def test_validate_sources_exits_nonzero_with_schema_or_id_errors(monkeypatch, capsys):
    def fake_load(_path):
        result = _empty_sources_dir()
        return sources_mod.SourcesDir(
            extra_catalogs=result.extra_catalogs,
            extra_tilesets_sources=result.extra_tilesets_sources,
            deny=result.deny,
            overrides=result.overrides,
            schema_errors=("coolmaps.yaml: bad schema",),
            id_errors=("deny.yaml: bad id",),
        )

    monkeypatch.setattr(sources_mod, "load_sources_dir", fake_load)

    exit_code = cli.main(["validate-sources"])

    assert exit_code != 0
    out = capsys.readouterr().out
    assert "coolmaps.yaml: bad schema" in out
    assert "deny.yaml: bad id" in out


def test_validate_sources_probe_prints_a_markdown_report_and_still_exits_0(monkeypatch, capsys):
    monkeypatch.setattr(sources_mod, "load_sources_dir", lambda _path: _empty_sources_dir())
    monkeypatch.setattr(sources_mod, "collect_probe_urls", lambda _loaded: ["https://x/a.pmtiles"])

    async def fake_probe(_client, url):
        return sources_mod.ProbeReportRow(
            url=url,
            status=206,
            accept_ranges="bytes",
            pmtiles_readable=True,
            access_control_allow_origin="*",
        )

    monkeypatch.setattr(sources_mod, "probe_url_for_report", fake_probe)

    exit_code = cli.main(["validate-sources", "--probe"])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "| URL |" in out
    assert "https://x/a.pmtiles" in out


def test_validate_sources_probe_failures_never_affect_the_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(sources_mod, "load_sources_dir", lambda _path: _empty_sources_dir())
    monkeypatch.setattr(sources_mod, "collect_probe_urls", lambda _loaded: ["https://x/a.pmtiles"])

    async def fake_probe(_client, url):
        return sources_mod.ProbeReportRow(
            url=url,
            status="error: ConnectError",
            accept_ranges="",
            pmtiles_readable=False,
            access_control_allow_origin="",
        )

    monkeypatch.setattr(sources_mod, "probe_url_for_report", fake_probe)

    exit_code = cli.main(["validate-sources", "--probe"])

    assert exit_code == 0


def test_main_build_prints_document_warnings(tmp_path, monkeypatch, capsys):
    # review fix round 4: a public document refused for its size (or
    # truncated) is reported with the run's other warnings, and the run
    # still succeeds.
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)
    _fake_write_documents.calls = []
    _fake_write_documents.warnings = ["vector/a/b/tilejson.json not written: 9000000 bytes"]
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)
    _fake_write_pages.calls = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    try:
        exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])
    finally:
        _fake_write_documents.warnings = []

    out = capsys.readouterr().out
    assert exit_code == 0
    # Fix round 2, M2: document/write/page warnings are merged into
    # full.json["warnings"] before the manifest is written, and
    # ``_summarize`` prints that same merged list as one "Warnings (N):"
    # block instead of a separate "Document warnings" section.
    assert "Warnings (1):" in out
    assert "vector/a/b/tilejson.json not written: 9000000 bytes" in out


def test_main_build_warns_when_a_manifest_is_over_the_advisory_limit(
    tmp_path, monkeypatch, capsys
):
    # review fix round 5, ruling 7: the manifests are the authorities and are
    # never truncated, but an outsized one is reported with the run's other
    # warnings and the run still succeeds.
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)
    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)
    _fake_write_pages.calls = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    written: list[str] = []

    def fake_write_manifest_json(out_dir, key, data):
        written.append(key)
        path = tmp_path / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
        return path

    monkeypatch.setattr(manifest, "write_manifest_json", fake_write_manifest_json)
    monkeypatch.setattr(
        manifest, "manifest_json_bytes", lambda data: manifest.MANIFEST_ADVISORY_BYTES + 7
    )

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    out = capsys.readouterr().out
    assert exit_code == 0
    assert written == ["manifest/full.json", "manifest/gateway.json"]
    assert "manifest/full.json is" in out
    assert "manifest/gateway.json is" in out
    assert "advisory limit" in out


def _raising_write_documents(**kwargs):
    raise documents_mod.DocumentTooLargeError(
        "lookup.json is 99999999 bytes, over the 67108864-byte hard limit"
    )


def test_main_build_exits_non_zero_when_a_critical_document_is_too_large(
    tmp_path, monkeypatch, capsys
):
    # review fix round 5, ruling 6: rather than publish a site without its
    # index, the build stops -- non-zero, with the reason, and pages are
    # never rendered for a tree the documents step abandoned.
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)
    monkeypatch.setattr(documents_mod, "write_documents", _raising_write_documents)
    _fake_write_pages.calls = []
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])

    out = capsys.readouterr().out
    assert exit_code != 0
    assert "lookup.json" in out
    assert "hard limit" in out
    assert _fake_write_pages.calls == []


def test_main_build_prints_page_warnings(tmp_path, monkeypatch, capsys):
    # review fix round 5, ruling 4: a page replaced for its size is a
    # run-level warning, and the run still succeeds.
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    _fake_build_styles.calls = []
    _fake_build_styles.files = {}
    monkeypatch.setattr(styles_mod, "build_styles", _fake_build_styles)
    _fake_write_documents.calls = []
    monkeypatch.setattr(documents_mod, "write_documents", _fake_write_documents)
    _fake_write_pages.calls = []
    _fake_write_pages.warnings = ["catalogs/x/index.html rendered to 9999999 bytes"]
    monkeypatch.setattr(pages_mod, "write_pages", _fake_write_pages)

    try:
        exit_code = cli.main(["build", "--skip-basemaps", "--out", str(tmp_path)])
    finally:
        _fake_write_pages.warnings = []

    out = capsys.readouterr().out
    assert exit_code == 0
    # Fix round 2, M2: see the equivalent comment in
    # test_main_build_prints_document_warnings above.
    assert "Warnings (1):" in out
    assert "catalogs/x/index.html rendered to 9999999 bytes" in out
