"""Task-13 group B: a limited or incomplete build can never be published
by accident.

B1 ``--catalog`` limits everything; B2 ``full.json`` carries ``partial``;
B3 ``publish`` refuses a partial or incomplete tree without
``--allow-partial`` (which never combines with ``--delete``); B4 a tripped
circuit breaker writes nothing at all; B5 the ``DocumentTooLargeError``
exit leaves a tree ``publish`` then refuses.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from _hostile_fixtures import range_handler
from _pmtiles_fixtures import build_archive

from portolan_tiles_sync import cli, documents, manifest, publish
from portolan_tiles_sync import documents as documents_mod
from portolan_tiles_sync import pages as pages_mod
from portolan_tiles_sync import styles as styles_mod

FIXTURES = Path(__file__).parent / "fixtures"
COLLECTIONS_PARQUET = str(FIXTURES / "collections-sample.parquet")
CATALOGS_JSON = str(FIXTURES / "catalogs-sample.json")
NOW = datetime(2026, 11, 25, 4, 31, 7, tzinfo=UTC)


# ---------------------------------------------------------------------------
# B1: --catalog limits EVERYTHING
# ---------------------------------------------------------------------------


def test_catalog_filter_limits_the_collections_styles_are_resolved_from():
    """``PrepareResult.collections`` is what ``styles.build_styles``
    iterates: with ``--catalog`` it must hold only the named catalogs'
    collections, not the whole registry's (whose ~9,800 styles were
    fetched, rejected, and written into ``full.json``)."""
    archive = build_archive(metadata={"vector_layers": [{"id": "l", "fields": {}}]})
    hrefs: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        hrefs.setdefault(str(request.url), archive)
        return range_handler({str(request.url): archive}, {})(request)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await manifest.prepare_manifests(
                registry_parquet=COLLECTIONS_PARQUET,
                registry_catalogs=CATALOGS_JSON,
                previous_path=None,
                catalog_filter={"global-data"},
                full_probe=False,
                probe_deadline_seconds=60.0,
                now=NOW,
                client=client,
            )

    result = asyncio.run(run())
    assert result.collections
    assert {collection.catalog for collection in result.collections} == {"global-data"}


def test_catalog_subset_narrows_documents_and_pages_inputs():
    full = {
        "schema": 1,
        "generated": "2026-11-25T04:31:07Z",
        "catalogs": {"a": {"title": "A"}, "b": {"title": "B"}},
        "tilesets": {
            "a/one": {"catalog": "a", "status": "ok"},
            "b/two": {"catalog": "b", "status": "ok"},
        },
        "styles": {"a/one/default": {"result": "ok"}, "b/two/default": {"result": "ok"}},
        "basemaps": {},
        "warnings": [],
    }
    gateway = {"schema": 1, "vector": {"a/one": {}, "b/two": {}}, "basemaps": {}}
    subset_full, subset_gateway = manifest.catalog_subset(full, gateway, {"a"})
    assert set(subset_full["catalogs"]) == {"a"}
    assert set(subset_full["tilesets"]) == {"a/one"}
    assert set(subset_full["styles"]) == {"a/one/default"}
    assert set(subset_gateway["vector"]) == {"a/one"}
    # The originals are untouched: the written manifests keep everything.
    assert set(full["tilesets"]) == {"a/one", "b/two"}


def _patch_prepare(monkeypatch, result: manifest.PrepareResult) -> None:
    async def fake_prepare(**_kwargs):
        return result

    monkeypatch.setattr(manifest, "prepare_manifests", fake_prepare)


def _result_with_two_catalogs() -> manifest.PrepareResult:
    header = {
        "tile_type": "mvt",
        "tile_compression": "gzip",
        "minzoom": 0,
        "maxzoom": 5,
        "bounds": [-1.0, -1.0, 1.0, 1.0],
        "center": [0.0, 0.0, 2],
    }

    def record(catalog: str) -> dict:
        return {
            "catalog": catalog,
            "collection_id": "col",
            "collection_href": "https://p.example.com/c.json",
            "title": "T",
            "description": "D",
            "kind": "vector",
            "href": f"https://p.example.com/{catalog}.pmtiles",
            "read_url": f"https://p.example.com/{catalog}.pmtiles",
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
            "first_seen": "2026-11-01T00:00:00Z",
            "last_ok": "2026-11-25T04:31:07Z",
            "last_probed": "2026-11-25T04:31:07Z",
            "fail_count": 0,
            "fail_reason": None,
            "retired_since": None,
            "styles": [],
        }

    full = {
        "schema": 1,
        "generated": "2026-11-25T04:31:07Z",
        "registry_generated": "2026-11-24T00:00:00Z",
        "catalogs": {
            "wanted": {
                "title": "Wanted",
                "source": "registry",
                "catalog_url": "https://p.example.com/w.json",
                "stac_valid": True,
                "tileset_count": 1,
                "warnings": [],
            },
            "other": {
                "title": "Other",
                "source": "registry",
                "catalog_url": "https://p.example.com/o.json",
                "stac_valid": True,
                "tileset_count": 1,
                "warnings": [],
            },
        },
        "tilesets": {"wanted/col": record("wanted"), "other/col": record("other")},
        "styles": {},
        "basemaps": {},
        "partial": False,
        "warnings": [],
    }
    gateway = {
        "schema": 1,
        "generated": full["generated"],
        "vector": {
            tileset_id: manifest.gateway_entry(rec) for tileset_id, rec in full["tilesets"].items()
        },
        "basemaps": {},
    }
    return manifest.PrepareResult(
        full=full,
        gateway=gateway,
        breaker=manifest.BreakerResult(
            tripped=False, changed_or_removed=0, removed=0, threshold=0
        ),
        status_counts={"ok": 2},
        warnings=full["warnings"],
    )


def test_build_with_catalog_writes_documents_and_pages_for_that_catalog_only(
    monkeypatch, tmp_path
):
    result = _result_with_two_catalogs()
    _patch_prepare(monkeypatch, result)
    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--catalog",
            "wanted",
            "--skip-styles",
            "--skip-basemaps",
        ]
    )
    assert exit_code == 0
    assert (tmp_path / "catalogs/wanted/index.json").is_file()
    assert (tmp_path / "catalogs/wanted/index.html").is_file()
    assert not (tmp_path / "catalogs/other").exists()
    assert not (tmp_path / "vector/other/col/tilejson.json").exists()
    assert (tmp_path / "vector/wanted/col/tilejson.json").is_file()
    lookup = json.loads((tmp_path / "lookup.json").read_text())
    assert list(lookup["by_collection"]) == ["wanted|col"]
    index = json.loads((tmp_path / "index.json").read_text())
    assert [entry["id"] for entry in index["catalogs"]] == ["wanted"]
    # The written manifests still describe the whole registry.
    full = json.loads((tmp_path / "manifest/full.json").read_text())
    assert set(full["tilesets"]) == {"wanted/col", "other/col"}


# ---------------------------------------------------------------------------
# B2: full.json's "partial" flag
# ---------------------------------------------------------------------------


def test_assemble_manifests_marks_a_complete_run_not_partial():
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[],
        previous_full=None,
        outcomes={},
        relevant_catalog_ids=None,
        now=NOW,
        now_iso="2026-11-25T04:31:07Z",
        crawl_warnings=[],
        registry_generated=None,
    )
    assert result.full["partial"] is False


@pytest.mark.parametrize(
    "flags",
    [
        ["--catalog", "wanted"],
        ["--skip-styles"],
        ["--skip-basemaps"],
        ["--skip-pages"],
        ["--skip-compat"],
    ],
)
def test_build_marks_the_manifest_partial_for_every_limiting_flag(monkeypatch, tmp_path, flags):
    _patch_prepare(monkeypatch, _result_with_two_catalogs())
    argv = ["build", "--out", str(tmp_path), "--skip-basemaps", *flags]
    assert cli.main(argv) == 0
    full = json.loads((tmp_path / "manifest/full.json").read_text())
    assert full["partial"] is True


def test_build_without_limiting_flags_marks_the_manifest_complete(monkeypatch, tmp_path):
    _patch_prepare(monkeypatch, _result_with_two_catalogs())
    assert cli.main(["build", "--out", str(tmp_path)]) == 0
    full = json.loads((tmp_path / "manifest/full.json").read_text())
    assert full["partial"] is False


def test_skip_compat_leaves_the_previous_documents_alone_and_sets_partial(monkeypatch, tmp_path):
    # task-15 brief: --skip-compat mirrors --skip-styles -- it writes no
    # new wmts/ogc documents this run and marks the manifest partial,
    # rather than silently publishing an incomplete compat-document tree.
    _patch_prepare(monkeypatch, _result_with_two_catalogs())
    exit_code = cli.main(
        ["build", "--out", str(tmp_path), "--skip-basemaps", "--skip-styles", "--skip-compat"]
    )
    assert exit_code == 0
    full = json.loads((tmp_path / "manifest/full.json").read_text())
    assert full["partial"] is True
    assert not (tmp_path / "wmts").exists()
    assert not (tmp_path / "ogc").exists()
    # every other document family is unaffected.
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "catalogs" / "wanted" / "index.json").exists()


def test_skip_raster_leaves_the_previous_documents_alone_and_sets_partial(monkeypatch, tmp_path):
    # task-15 brief: --skip-raster mirrors --skip-compat exactly -- it
    # writes no manifest/raster.json or raster TileJSON this run and
    # marks the manifest partial, rather than silently publishing an
    # incomplete raster-document tree.
    _patch_prepare(monkeypatch, _result_with_two_catalogs())
    exit_code = cli.main(
        ["build", "--out", str(tmp_path), "--skip-basemaps", "--skip-styles", "--skip-raster"]
    )
    assert exit_code == 0
    full = json.loads((tmp_path / "manifest/full.json").read_text())
    assert full["partial"] is True
    assert not (tmp_path / "manifest" / "raster.json").exists()
    assert not (tmp_path / "raster").exists()
    # every other document family is unaffected.
    assert (tmp_path / "index.json").exists()
    assert (tmp_path / "catalogs" / "wanted" / "index.json").exists()


# ---------------------------------------------------------------------------
# B3: publish refuses a partial or incomplete tree
# ---------------------------------------------------------------------------


def _complete_tree(root: Path, *, partial: bool = False) -> None:
    (root / "manifest").mkdir(parents=True, exist_ok=True)
    (root / "manifest/full.json").write_text(json.dumps({"schema": 1, "partial": partial}))
    (root / "manifest/gateway.json").write_text(json.dumps({"schema": 1, "vector": {}}))
    (root / "index.json").write_text(json.dumps({"schema": 1}))
    (root / "lookup.json").write_text(json.dumps({"schema": 1}))


class _RefusingS3:
    """Any call at all is a failure: the refusal must happen before I/O."""

    def __getattr__(self, name):  # pragma: no cover - only reached on a bug
        raise AssertionError(f"publish must not call s3.{name} for a refused tree")


def test_incomplete_tree_reasons_lists_every_missing_document(tmp_path):
    reasons = publish.incomplete_tree_reasons(tmp_path)
    assert len(reasons) == len(publish.REQUIRED_TREE_KEYS)
    for key in publish.REQUIRED_TREE_KEYS:
        assert any(key in reason for reason in reasons)


def test_incomplete_tree_reasons_flags_a_partial_manifest(tmp_path):
    _complete_tree(tmp_path, partial=True)
    reasons = publish.incomplete_tree_reasons(tmp_path)
    assert len(reasons) == 1
    assert "partial" in reasons[0]


def test_incomplete_tree_reasons_accepts_a_complete_tree(tmp_path):
    _complete_tree(tmp_path)
    assert publish.incomplete_tree_reasons(tmp_path) == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_publish_refuses_a_partial_tree_before_touching_s3(tmp_path, dry_run):
    _complete_tree(tmp_path, partial=True)
    result, exit_code = publish.run_publish(
        site_dir=tmp_path,
        bucket="b",
        s3_client=_RefusingS3(),
        dry_run=dry_run,
        now=NOW,
    )
    assert exit_code != 0
    assert result.uploaded == []
    assert result.deleted == []
    assert any("--allow-partial" in error for error in result.errors)


def test_publish_refuses_a_tree_missing_lookup_json(tmp_path):
    _complete_tree(tmp_path)
    (tmp_path / "lookup.json").unlink()
    _result, exit_code = publish.run_publish(
        site_dir=tmp_path, bucket="b", s3_client=_RefusingS3(), now=NOW
    )
    assert exit_code != 0


def test_publish_allow_partial_proceeds(tmp_path, monkeypatch):
    _complete_tree(tmp_path, partial=True)

    class _S3:
        def __init__(self) -> None:
            self.puts: list[str] = []

        def get_object(self, **_kwargs):
            raise publish.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        def get_paginator(self, _name):
            class _P:
                def paginate(self, **_kw):
                    return [{"Contents": []}]

            return _P()

        def put_object(self, **kwargs):
            self.puts.append(kwargs["Key"])

    s3 = _S3()
    result, exit_code = publish.run_publish(
        site_dir=tmp_path, bucket="b", s3_client=s3, now=NOW, allow_partial=True
    )
    assert exit_code == 0
    assert result.errors == []
    assert "manifest/gateway.json" in s3.puts


def test_publish_accepts_a_complete_tree_with_no_override(tmp_path):
    _complete_tree(tmp_path)

    class _S3:
        def __init__(self) -> None:
            self.puts: list[str] = []

        def get_object(self, **_kwargs):
            raise publish.ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        def get_paginator(self, _name):
            class _P:
                def paginate(self, **_kw):
                    return [{"Contents": []}]

            return _P()

        def put_object(self, **kwargs):
            self.puts.append(kwargs["Key"])

    s3 = _S3()
    result, exit_code = publish.run_publish(
        site_dir=tmp_path, bucket="b", s3_client=s3, now=NOW
    )
    assert exit_code == 0
    assert result.errors == []
    assert "lookup.json" in s3.puts


def test_publish_cli_rejects_allow_partial_with_delete():
    parser = cli._build_arg_parser()
    with pytest.raises(SystemExit) as excinfo:
        cli.main(
            [
                "publish",
                "--site",
                "x",
                "--bucket",
                "b",
                "--allow-partial",
                "--delete",
            ]
        )
    assert excinfo.value.code == 2
    assert parser.parse_args(
        ["publish", "--site", "x", "--bucket", "b", "--allow-partial"]
    ).allow_partial


# ---------------------------------------------------------------------------
# B4: a tripped circuit breaker writes NOTHING
# ---------------------------------------------------------------------------


def test_tripped_circuit_breaker_writes_nothing_at_all(monkeypatch, tmp_path):
    result = _result_with_two_catalogs()
    tripped = manifest.PrepareResult(
        full=result.full,
        gateway=result.gateway,
        breaker=manifest.BreakerResult(
            tripped=True, changed_or_removed=99, removed=0, threshold=20
        ),
        status_counts={"ok": 2},
        warnings=[],
    )
    _patch_prepare(monkeypatch, tripped)
    exit_code = cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])
    assert exit_code == 2
    assert list(tmp_path.rglob("*")) == []


# ---------------------------------------------------------------------------
# B5: the DocumentTooLargeError chain
# ---------------------------------------------------------------------------


def test_document_too_large_exits_four_and_leaves_a_tree_publish_refuses(
    monkeypatch, tmp_path, capsys
):
    _patch_prepare(monkeypatch, _result_with_two_catalogs())

    def boom(**_kwargs):
        raise documents_mod.DocumentTooLargeError("lookup.json is 70000000 bytes, over the ...")

    monkeypatch.setattr(documents_mod, "write_documents", boom)
    assert cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"]) == 4
    out = capsys.readouterr().out
    assert "must not be published" in out
    assert not (tmp_path / "lookup.json").exists()

    _result, exit_code = publish.run_publish(
        site_dir=tmp_path, bucket="b", s3_client=_RefusingS3(), now=NOW
    )
    assert exit_code != 0


def test_document_too_large_message_names_the_incomplete_tree(monkeypatch, tmp_path, capsys):
    _patch_prepare(monkeypatch, _result_with_two_catalogs())
    monkeypatch.setattr(
        documents_mod,
        "write_documents",
        lambda **_k: (_ for _ in ()).throw(documents.DocumentTooLargeError("too big")),
    )
    cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])
    out = capsys.readouterr().out
    assert "incomplete" in out.lower()
    assert "must not be published" in out


def test_pages_and_styles_are_untouched_when_the_breaker_trips(monkeypatch, tmp_path):
    """The breaker gate covers the page and style steps as well as the
    basemap styles (B4: "nothing at all is written")."""
    calls: list[str] = []

    def fake_write_pages(**_kwargs):
        calls.append("pages")
        return pages_mod.PagesWritten([], [])

    monkeypatch.setattr(pages_mod, "write_pages", fake_write_pages)

    async def fake_build_styles(**_kwargs):
        calls.append("styles")
        return {}

    monkeypatch.setattr(styles_mod, "build_styles", fake_build_styles)
    result = _result_with_two_catalogs()
    _patch_prepare(
        monkeypatch,
        manifest.PrepareResult(
            full=result.full,
            gateway=result.gateway,
            breaker=manifest.BreakerResult(
                tripped=True, changed_or_removed=99, removed=0, threshold=20
            ),
            status_counts={},
            warnings=[],
        ),
    )
    assert cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"]) == 2
    assert calls == []
