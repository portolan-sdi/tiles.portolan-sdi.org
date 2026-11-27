"""A built tree is complete or it is not publishable (docs/contracts.md §6:
"``build`` refuses an output directory that is not empty (``--overwrite``
empties it first, and only when it holds a previous build), and writes the
two ``manifest/`` files last, after every style, document and page has
been written. A run that stops early therefore leaves no manifest and
cannot be published").

Before this, ``manifest/full.json`` was written BEFORE the documents it
promises, and a reused ``--out`` left last run's files mixed in with this
run's -- so a crash in between produced a tree with a manifest, which
``publish`` accepts, describing documents that were never written.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from portolan_tiles_sync import cli, manifest, publish, siteio
from portolan_tiles_sync import documents as documents_mod
from portolan_tiles_sync import pages as pages_mod
from portolan_tiles_sync import styles as styles_mod

NOW = datetime(2026, 11, 25, 4, 31, 7, tzinfo=UTC)
NOW_Z = "2026-11-25T04:31:07Z"


def _result() -> manifest.PrepareResult:
    header = {
        "tile_type": "mvt",
        "tile_compression": "gzip",
        "minzoom": 0,
        "maxzoom": 5,
        "bounds": [-1.0, -1.0, 1.0, 1.0],
        "center": [0.0, 0.0, 2],
    }
    record = {
        "catalog": "cat",
        "collection_id": "col",
        "collection_href": "https://pub.example.com/c.json",
        "title": "T",
        "description": "D",
        "kind": "vector",
        "href": "https://pub.example.com/a.pmtiles",
        "read_url": "https://pub.example.com/a.pmtiles",
        "version": "abcdef012345",
        "size": 1,
        "etag": '"e"',
        "last_modified": None,
        "header": header,
        "vector_layers": [{"id": "l"}],
        "default_layers": [],
        "attribution": None,
        "license": None,
        "status": "ok",
        "first_seen": NOW_Z,
        "last_ok": NOW_Z,
        "last_probed": NOW_Z,
        "fail_count": 0,
        "fail_reason": None,
        "retired_since": None,
        "styles": [],
    }
    full = {
        "schema": 1,
        "generated": NOW_Z,
        "registry_generated": NOW_Z,
        "catalogs": {
            "cat": {
                "title": "Cat",
                "source": "registry",
                "catalog_url": "https://registry.example.com/c.json",
                "stac_valid": True,
                "tileset_count": 1,
                "warnings": [],
            }
        },
        "tilesets": {"cat/col": record},
        "styles": {},
        "basemaps": {},
        "partial": False,
        "warnings": [],
    }
    gateway = {
        "schema": 1,
        "generated": NOW_Z,
        "vector": {"cat/col": manifest.gateway_entry(record)},
        "basemaps": {},
    }
    return manifest.PrepareResult(
        full=full,
        gateway=gateway,
        breaker=manifest.BreakerResult(
            tripped=False, changed_or_removed=0, removed=0, threshold=0
        ),
        status_counts={"ok": 1},
        warnings=full["warnings"],
    )


@pytest.fixture
def patched(monkeypatch):
    async def fake_prepare(**_kwargs):
        return _result()

    monkeypatch.setattr(manifest, "prepare_manifests", fake_prepare)
    return monkeypatch


# ---------------------------------------------------------------------------
# I6: --out must be empty, or --overwrite over a previous build
# ---------------------------------------------------------------------------


def test_a_missing_out_directory_is_fine(patched, tmp_path):
    out = tmp_path / "site"
    assert cli.main(["build", "--out", str(out), "--skip-basemaps"]) == 0
    assert (out / "manifest/full.json").is_file()


def test_an_empty_out_directory_is_fine(patched, tmp_path):
    out = tmp_path / "site"
    out.mkdir()
    assert cli.main(["build", "--out", str(out), "--skip-basemaps"]) == 0
    assert (out / "manifest/full.json").is_file()


def test_a_non_empty_out_directory_is_refused(patched, tmp_path, capsys):
    out = tmp_path / "site"
    out.mkdir()
    (out / "stale.json").write_text("{}")
    # contracts.md §6 / fix round 2, M4: "output directory not empty" is
    # exit 6, distinct from the circuit breaker's exit 2.
    assert cli.main(["build", "--out", str(out), "--skip-basemaps"]) == 6
    captured = capsys.readouterr()
    assert "not empty" in captured.out + captured.err
    assert (out / "stale.json").is_file()
    assert not (out / "manifest").exists()


def test_the_refusal_names_overwrite(patched, tmp_path, capsys):
    out = tmp_path / "site"
    out.mkdir()
    (out / "stale.json").write_text("{}")
    cli.main(["build", "--out", str(out), "--skip-basemaps"])
    captured = capsys.readouterr()
    assert "--overwrite" in captured.out + captured.err


def test_overwrite_empties_a_previous_build(patched, tmp_path):
    out = tmp_path / "site"
    (out / "manifest").mkdir(parents=True)
    (out / "manifest/full.json").write_text('{"schema": 1}')
    (out / "stale.json").write_text("{}")
    (out / "catalogs/gone").mkdir(parents=True)
    (out / "catalogs/gone/index.json").write_text("{}")
    assert cli.main(["build", "--out", str(out), "--skip-basemaps", "--overwrite"]) == 0
    assert not (out / "stale.json").exists()
    assert not (out / "catalogs/gone").exists()
    assert (out / "manifest/full.json").is_file()
    assert json.loads((out / "manifest/full.json").read_text())["generated"] == NOW_Z


def test_overwrite_refuses_a_directory_that_is_not_a_previous_build(patched, tmp_path, capsys):
    out = tmp_path / "home"
    out.mkdir()
    (out / "important.txt").write_text("do not delete me")
    assert cli.main(["build", "--out", str(out), "--skip-basemaps", "--overwrite"]) == 6
    assert (out / "important.txt").read_text() == "do not delete me"
    captured = capsys.readouterr()
    assert "previous build" in captured.out + captured.err


def test_overwrite_on_an_empty_directory_is_fine(patched, tmp_path):
    out = tmp_path / "site"
    out.mkdir()
    assert cli.main(["build", "--out", str(out), "--skip-basemaps", "--overwrite"]) == 0
    assert (out / "manifest/full.json").is_file()


def test_the_build_parser_has_overwrite():
    parser = cli._build_arg_parser()
    assert parser.parse_args(["build", "--out", "x"]).overwrite is False
    assert parser.parse_args(["build", "--out", "x", "--overwrite"]).overwrite is True


# ---------------------------------------------------------------------------
# I6: the manifests are written last, so a kill-point leaves none
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["styles", "documents", "pages"])
def test_a_failure_at_any_stage_leaves_no_manifest(patched, tmp_path, stage):
    out = tmp_path / "site"

    if stage == "styles":
        async def boom(**_kwargs):
            raise RuntimeError("boom")

        patched.setattr(styles_mod, "build_styles", boom)
    elif stage == "documents":
        patched.setattr(
            documents_mod,
            "write_documents",
            lambda **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        )
    else:
        patched.setattr(
            pages_mod,
            "write_pages",
            lambda **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        )

    with pytest.raises(RuntimeError):
        cli.main(["build", "--out", str(out), "--skip-basemaps"])
    assert not (out / "manifest/full.json").exists()
    assert not (out / "manifest/gateway.json").exists()
    # And publish refuses whatever is there.
    if out.exists():
        assert publish.incomplete_tree_reasons(out)


def test_the_document_too_large_exit_leaves_no_manifest(patched, tmp_path):
    out = tmp_path / "site"
    patched.setattr(
        documents_mod,
        "write_documents",
        lambda **_k: (_ for _ in ()).throw(documents_mod.DocumentTooLargeError("too big")),
    )
    assert cli.main(["build", "--out", str(out), "--skip-basemaps"]) == 4
    assert not (out / "manifest/full.json").exists()
    assert publish.incomplete_tree_reasons(out)


def test_a_complete_run_writes_the_manifests_after_everything_else(patched, tmp_path):
    out = tmp_path / "site"
    assert cli.main(["build", "--out", str(out), "--skip-basemaps"]) == 0
    manifest_mtime = (out / "manifest/gateway.json").stat().st_mtime_ns
    for key in ("lookup.json", "index.json", "catalogs/cat/index.json", "index.html"):
        assert (out / key).stat().st_mtime_ns <= manifest_mtime, key
    # Every document publish requires is present. (This run used
    # --skip-basemaps, so the manifest honestly says partial: true, which
    # is the ONLY reason left -- nothing is missing.)
    reasons = publish.incomplete_tree_reasons(out)
    assert len(reasons) == 1
    assert "partial" in reasons[0]
    for key in publish.REQUIRED_TREE_KEYS:
        assert (out / key).is_file(), key


# ---------------------------------------------------------------------------
# I7: partial must be the boolean false
# ---------------------------------------------------------------------------


def _tree(root: Path, partial: object, *, omit: bool = False) -> None:
    (root / "manifest").mkdir(parents=True, exist_ok=True)
    document: dict = {"schema": 1}
    if not omit:
        document["partial"] = partial
    (root / "manifest/full.json").write_text(json.dumps(document))
    (root / "manifest/gateway.json").write_text('{"schema": 1}')
    (root / "index.json").write_text('{"schema": 1}')
    (root / "lookup.json").write_text('{"schema": 1}')


@pytest.mark.parametrize(
    "partial",
    [True, None, 0, 1, [], {}, "false", "", "no", 0.0],
)
def test_anything_but_the_boolean_false_is_refused(tmp_path, partial):
    _tree(tmp_path, partial)
    reasons = publish.incomplete_tree_reasons(tmp_path)
    assert len(reasons) == 1
    assert "partial" in reasons[0]


def test_an_absent_partial_is_refused(tmp_path):
    _tree(tmp_path, None, omit=True)
    reasons = publish.incomplete_tree_reasons(tmp_path)
    assert len(reasons) == 1
    assert "partial" in reasons[0]


def test_the_boolean_false_is_accepted(tmp_path):
    _tree(tmp_path, False)
    assert publish.incomplete_tree_reasons(tmp_path) == []


# ---------------------------------------------------------------------------
# publish: --allow-partial warns, and no client is built for a refusal
# ---------------------------------------------------------------------------


class _RefusingS3:
    def __getattr__(self, name):  # pragma: no cover - only reached on a bug
        raise AssertionError(f"publish must not call s3.{name} for a refused tree")


def test_allow_partial_reports_the_reasons_as_warnings(tmp_path):
    _tree(tmp_path, True)

    class _S3:
        def get_object(self, **_kwargs):
            raise publish.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        def get_paginator(self, _name):
            class _P:
                def paginate(self, **_kw):
                    return [{"Contents": []}]

            return _P()

        def put_object(self, **_kwargs):
            return None

    result, exit_code = publish.run_publish(
        site_dir=tmp_path, bucket="b", s3_client=_S3(), now=NOW, allow_partial=True
    )
    assert exit_code == 0
    assert result.errors == []
    assert any("partial" in warning for warning in result.warnings)


def test_a_complete_tree_has_no_publish_warnings(tmp_path):
    _tree(tmp_path, False)

    class _S3:
        def get_object(self, **_kwargs):
            raise publish.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        def get_paginator(self, _name):
            class _P:
                def paginate(self, **_kw):
                    return [{"Contents": []}]

            return _P()

        def put_object(self, **_kwargs):
            return None

    result, exit_code = publish.run_publish(
        site_dir=tmp_path, bucket="b", s3_client=_S3(), now=NOW
    )
    assert exit_code == 0
    assert result.warnings == []


def test_no_aws_client_is_constructed_for_a_refused_tree(monkeypatch, tmp_path, capsys):
    _tree(tmp_path, True)

    def exploding_client(*_args, **_kwargs):
        raise AssertionError("no AWS client may be constructed for a refused tree")

    monkeypatch.setattr(cli.boto3, "client", exploding_client)
    exit_code = cli.main(
        ["publish", "--site", str(tmp_path), "--bucket", "b", "--distribution", "E1"]
    )
    assert exit_code == 1
    assert "--allow-partial" in capsys.readouterr().out


def test_the_summary_prints_publish_warnings(tmp_path, capsys):
    result = publish.PublishResult(
        dry_run=True, fallback_index=False, warnings=["published anyway: partial"]
    )
    print(cli._summarize_publish(result))
    assert "published anyway: partial" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# siteio owns emptying the tree
# ---------------------------------------------------------------------------


def test_empty_site_dir_removes_everything_inside_and_nothing_outside(tmp_path):
    out = tmp_path / "site"
    (out / "a/b").mkdir(parents=True)
    (out / "a/b/c.json").write_text("{}")
    (out / "top.json").write_text("{}")
    sibling = tmp_path / "keep.txt"
    sibling.write_text("keep")
    siteio.empty_site_dir(out)
    assert out.is_dir()
    assert list(out.iterdir()) == []
    assert sibling.read_text() == "keep"


def test_empty_site_dir_refuses_a_suspicious_target(tmp_path):
    with pytest.raises(ValueError):
        siteio.empty_site_dir(Path(tmp_path.anchor))


def test_empty_site_dir_on_a_missing_directory_is_a_no_op(tmp_path):
    siteio.empty_site_dir(tmp_path / "nope")


def test_looks_like_a_previous_build(tmp_path):
    assert siteio.looks_like_a_previous_build(tmp_path) is False
    (tmp_path / "manifest").mkdir()
    assert siteio.looks_like_a_previous_build(tmp_path) is False
    (tmp_path / "manifest/full.json").write_text("{}")
    assert siteio.looks_like_a_previous_build(tmp_path) is True
