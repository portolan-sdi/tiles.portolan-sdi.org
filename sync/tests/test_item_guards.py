"""No single item may abort the run (docs/contracts.md §8: "a registry
row, collection, archive or style that cannot be parsed, and any
site-bucket key the writer refuses, is skipped with a warning and the run
continues").

Each test poisons ONE item among good ones and asserts the good ones are
all still produced, a warning names the poisoned one, and nothing raised.
The guards sit at the per-item loops, so a failure costs one row, one
collection, one tileset, one catalog or one file -- never the run.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from _pmtiles_fixtures import build_archive

from portolan_tiles_sync import cli, crawl, documents, manifest, pages, siteio, styles
from portolan_tiles_sync.models import Catalog, Collection, StyleCandidate, TilesetCandidate
from portolan_tiles_sync.probe import Limiter, ProbeOutcome

NOW = datetime(2026, 11, 25, 4, 31, 7, tzinfo=UTC)
NOW_Z = "2026-11-25T04:31:07Z"

GOOD_ORIGINAL = {
    "type": "Collection",
    "title": "Good",
    "links": [{"rel": "pmtiles", "href": "https://pub.example.com/a.pmtiles"}],
}

#: Every shape of a malformed ``original`` the reviewer drove through
#: ``build_collection``: each one used to abort the whole crawl.
POISONED_ORIGINALS = [
    pytest.param(None, id="none"),
    pytest.param([1, 2], id="list"),
    pytest.param(7, id="integer"),
    pytest.param("{not json", id="unparseable"),
    pytest.param("[" * 10_000 + "]" * 10_000, id="recursion"),
    pytest.param('"a string"', id="json-string"),
    pytest.param("[1,2]", id="json-list"),
    pytest.param(True, id="bool"),
]


def _row(catalog: str, collection_id: str, original: object) -> dict:
    return {
        "catalog": catalog,
        "id": collection_id,
        "href": "https://pub.example.com/c.json",
        "original": original,
    }


def _link(catalog_id: str) -> dict:
    return {
        "rel": "child",
        "portolan_registry:id": catalog_id,
        "href": "https://registry.example.com/c.json",
        "title": catalog_id,
        "portolan_registry:status": "valid",
        "portolan_registry:stac_valid": True,
    }


# ---------------------------------------------------------------------------
# one registry row / one collection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("original", POISONED_ORIGINALS)
def test_one_malformed_collection_row_costs_only_that_row(monkeypatch, original):
    rows = [
        _row("good", "before", json.dumps(GOOD_ORIGINAL)),
        _row("good", "poisoned", original),
        _row("good", "after", json.dumps(GOOD_ORIGINAL)),
    ]
    monkeypatch.setattr(crawl, "load_collection_rows", lambda _s: rows)
    monkeypatch.setattr(crawl, "fetch_catalogs_document", lambda _s: {})
    monkeypatch.setattr(crawl, "load_catalog_links", lambda _d: [_link("good")])
    catalogs, collections, warnings = crawl.crawl("x.parquet", "x.json")
    assert [catalog.id for catalog in catalogs] == ["good"]
    assert [collection.id for collection in collections] == ["before", "after"]
    assert len(warnings) == 1
    assert "poisoned" in warnings[0]


@pytest.mark.parametrize("original", POISONED_ORIGINALS)
def test_build_collection_itself_never_raises(original):
    collection, warnings = crawl.build_collection("good", _row("good", "c", original))
    assert collection is None
    assert len(warnings) == 1


def test_a_poisoned_row_missing_a_key_entirely_costs_only_that_row(monkeypatch):
    rows = [
        _row("good", "before", json.dumps(GOOD_ORIGINAL)),
        {"catalog": "good"},  # no id, no href, no original
        _row("good", "after", json.dumps(GOOD_ORIGINAL)),
    ]
    monkeypatch.setattr(crawl, "load_collection_rows", lambda _s: rows)
    monkeypatch.setattr(crawl, "fetch_catalogs_document", lambda _s: {})
    monkeypatch.setattr(crawl, "load_catalog_links", lambda _d: [_link("good")])
    _catalogs, collections, warnings = crawl.crawl("x.parquet", "x.json")
    assert [collection.id for collection in collections] == ["before", "after"]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# one archive probe result
# ---------------------------------------------------------------------------


def _candidate(collection_id: str, href: str, **overrides) -> TilesetCandidate:
    fields = {
        "catalog": "cat",
        "collection_id": collection_id,
        "collection_href": "https://pub.example.com/c.json",
        "href": href,
        "default_layers": (),
        "title": "T",
        "description": None,
        "license": None,
        "attribution": None,
    }
    fields.update(overrides)
    return TilesetCandidate(**fields)


def _ok_outcome(href: str) -> ProbeOutcome:
    from portolan_tiles_sync import pmtiles

    return ProbeOutcome(
        href=href,
        read_url=href,
        ok=True,
        status_code=206,
        accept_ranges=True,
        etag='"e"',
        last_modified=None,
        size=1,
        header=pmtiles.parse_header(build_archive()),
        version="abcdef012345",
        vector_layers=[{"id": "l"}],
        fail_reason=None,
    )


def test_one_unserializable_tileset_record_costs_only_that_tileset():
    """A candidate carrying a value ``json.dumps`` cannot encode makes the
    per-record budget check raise. The other tilesets must survive."""
    good = _candidate("good", "https://pub.example.com/good.pmtiles")
    poisoned = _candidate(
        "poisoned", "https://pub.example.com/bad.pmtiles", license=object()
    )
    result = manifest.assemble_manifests(
        all_catalogs=[
            Catalog(
                id="cat", title="C", href=None, status="valid", deprecated=False, stac_valid=True
            )
        ],
        candidates=[good, poisoned],
        previous_full=None,
        outcomes={
            good.href: _ok_outcome(good.href),
            poisoned.href: _ok_outcome(poisoned.href),
        },
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert list(result.full["tilesets"]) == ["cat/good"]
    assert any("poisoned" in warning for warning in result.full["warnings"])
    # The manifests are still serializable, which is the whole point.
    json.dumps(result.full)
    json.dumps(result.gateway)


# ---------------------------------------------------------------------------
# one style
# ---------------------------------------------------------------------------


def test_one_exploding_style_costs_only_that_style(monkeypatch):
    collections = []
    for name in ("before", "poisoned", "after"):
        collections.append(
            Collection(
                catalog="cat",
                id=name,
                href="https://pub.example.com/c.json",
                title=None,
                description=None,
                license=None,
                tilesets=(),
                styles=(
                    StyleCandidate(
                        catalog="cat",
                        collection_id=name,
                        collection_href="https://pub.example.com/c.json",
                        asset_key="styles/default.json",
                        href=f"https://pub.example.com/{name}.json",
                        title=None,
                        is_default=True,
                    ),
                ),
                raster_assets=(),
                zarr_assets=(),
            )
        )

    real = styles.parse_and_rewrite

    def exploding(body, *, style_url, **kwargs):
        if "poisoned" in style_url:
            raise RuntimeError("boom")
        return real(body, style_url=style_url, **kwargs)

    monkeypatch.setattr(styles, "parse_and_rewrite", exploding)
    full = {"schema": 1, "generated": NOW_Z, "tilesets": {}, "styles": {}, "warnings": []}

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"version": 8, "sources": {}, "layers": []}')

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await styles.build_styles(
                collections=collections,
                full=full,
                previous_full=None,
                client=client,
                limiter=Limiter(),
            )

    asyncio.run(run())
    assert sorted(full["styles"]) == [
        "cat/after/default.json",
        "cat/before/default.json",
        "cat/poisoned/default.json",
    ]
    poisoned = full["styles"]["cat/poisoned/default.json"]
    assert poisoned["result"] == "rejected"
    assert any("internal error" in note for note in poisoned["notes"])


# ---------------------------------------------------------------------------
# one tileset's TileJSON / one catalog's index / one catalog's page
# ---------------------------------------------------------------------------


def _record(catalog: str, collection_id: str, *, poisoned: bool = False) -> dict:
    record = {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://pub.example.com/c.json",
        "title": "T",
        "description": "D",
        "kind": "vector",
        "href": f"https://pub.example.com/{collection_id}.pmtiles",
        "read_url": f"https://pub.example.com/{collection_id}.pmtiles",
        "version": "abcdef012345",
        "size": 1,
        "etag": '"e"',
        "last_modified": None,
        "header": {
            "tile_type": "mvt",
            "tile_compression": "gzip",
            "minzoom": 0,
            "maxzoom": 5,
            "bounds": [-1.0, -1.0, 1.0, 1.0],
            "center": [0.0, 0.0, 2],
        },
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
    if poisoned:
        # The one field every document builder reads unguarded.
        del record["header"]
    return record


def _catalog_entry(catalog_id: str) -> dict:
    return {
        "title": catalog_id,
        "source": "registry",
        "catalog_url": "https://registry.example.com/c.json",
        "stac_valid": True,
        "tileset_count": 1,
        "warnings": [],
    }


def _full_with_one_poisoned_tileset() -> tuple[dict, dict]:
    tilesets = {
        "good/one": _record("good", "one"),
        "poisoned/two": _record("poisoned", "two", poisoned=True),
        "later/three": _record("later", "three"),
    }
    full = {
        "schema": 1,
        "generated": NOW_Z,
        "registry_generated": NOW_Z,
        "catalogs": {
            "good": _catalog_entry("good"),
            "poisoned": _catalog_entry("poisoned"),
            "later": _catalog_entry("later"),
        },
        "tilesets": tilesets,
        "styles": {},
        "basemaps": {},
        "partial": False,
        "warnings": [],
    }
    gateway = {
        "schema": 1,
        "generated": NOW_Z,
        "vector": {
            "good/one": manifest.gateway_entry(tilesets["good/one"]),
            "poisoned/two": {"u": "https://x", "v": "abcdef012345", "t": "mvt", "z": [0, 5]},
            "later/three": manifest.gateway_entry(tilesets["later/three"]),
        },
        "basemaps": {},
    }
    return full, gateway


def test_one_poisoned_tileset_costs_only_its_tilejson_and_its_catalog(tmp_path):
    full, gateway = _full_with_one_poisoned_tileset()
    written = documents.write_documents(out_dir=tmp_path, full=full, gateway=gateway)
    assert "vector/good/one/tilejson.json" in written.keys
    assert "vector/later/three/tilejson.json" in written.keys
    assert "vector/poisoned/two/tilejson.json" not in written.keys
    # The documents a client needs are still there.
    assert "lookup.json" in written.keys
    assert "index.json" in written.keys
    assert "catalogs/good/index.json" in written.keys
    assert "catalogs/later/index.json" in written.keys
    assert any("poisoned/two" in warning for warning in written.warnings)
    assert any("catalogs/poisoned" in warning for warning in written.warnings)


def test_one_poisoned_catalog_costs_only_its_page(tmp_path):
    full, _gateway = _full_with_one_poisoned_tileset()
    rendered = pages.write_pages(out_dir=tmp_path, full=full)
    assert "index.html" in rendered.keys
    assert "catalogs/good/index.html" in rendered.keys
    assert "catalogs/later/index.html" in rendered.keys
    assert "catalogs/poisoned/index.html" not in rendered.keys
    assert any("catalogs/poisoned" in warning for warning in rendered.warnings)


def test_a_poisoned_catalog_does_not_stop_lookup_or_index(tmp_path):
    """``lookup.json`` and ``index.json`` must survive a poisoned item --
    they are what ``publish`` requires and what a client needs."""
    full, gateway = _full_with_one_poisoned_tileset()
    documents.write_documents(out_dir=tmp_path, full=full, gateway=gateway)
    lookup = json.loads((tmp_path / "lookup.json").read_text())
    assert "good|one" in lookup["by_collection"]


# ---------------------------------------------------------------------------
# one site-bucket key the writer refuses
# ---------------------------------------------------------------------------


def test_a_style_file_whose_key_siteio_refuses_is_skipped(monkeypatch, tmp_path, capsys):
    """A ``siteio`` refusal of one key costs that one file (contracts §8).
    Driven through the real ``build`` command.

    Fix round 2, M2: ``build`` now fails the run (exit 5) when more than
    1% of the keys it set out to write are skipped, so this fixture needs
    enough GOOD style files that two refused keys stay comfortably under
    that fraction -- the point of this test is single-item tolerance, not
    the new threshold (that has its own tests)."""
    result = manifest.PrepareResult(
        full={
            "schema": 1,
            "generated": NOW_Z,
            "registry_generated": NOW_Z,
            "catalogs": {},
            "tilesets": {},
            "styles": {},
            "basemaps": {},
            "partial": False,
            "warnings": [],
        },
        gateway={"schema": 1, "generated": NOW_Z, "vector": {}, "basemaps": {}},
        breaker=manifest.BreakerResult(
            tripped=False, changed_or_removed=0, removed=0, threshold=0
        ),
        status_counts={},
        warnings=[],
    )

    async def fake_prepare(**_kwargs):
        return result

    monkeypatch.setattr(manifest, "prepare_manifests", fake_prepare)

    async def fake_build_styles(**_kwargs):
        files = {
            f"styles/cat/good-{i}/default.json": b"{}\n" for i in range(300)
        }
        files["styles/cat/../escape.json"] = b"{}\n"
        files["styles/cat/bad\x00key.json"] = b"{}\n"
        files["styles/cat/later/default.json"] = b"{}\n"
        return files

    monkeypatch.setattr(styles, "build_styles", fake_build_styles)
    out = tmp_path / "site"
    exit_code = cli.main(["build", "--out", str(out), "--skip-basemaps", "--skip-pages"])
    assert exit_code == 0
    assert (out / "styles/cat/good-0/default.json").is_file()
    assert (out / "styles/cat/later/default.json").is_file()
    assert not (tmp_path / "escape.json").exists()
    printed = capsys.readouterr().out
    assert "Warnings (2)" in printed
    assert "style file 'styles/cat/escape.json'" in printed or "escape.json" in printed
    assert printed.count("skipped: unexpected ValueError") == 2
    # And the run still finished its job.
    assert (out / "manifest/full.json").is_file()
    assert (out / "manifest/gateway.json").is_file()
    written_full = json.loads((out / "manifest/full.json").read_text())
    assert written_full["skipped_count"] == 2
    assert sorted(written_full["skipped"]) == sorted(
        ["styles/cat/../escape.json", "styles/cat/bad\x00key.json"]
    )


def test_site_path_still_refuses_those_keys(tmp_path):
    """The guard must not have been bought by weakening the writer."""
    for key in ("styles/cat/../escape.json", "styles/cat/bad\x00key.json"):
        with pytest.raises(ValueError):
            siteio.site_path(tmp_path, key)
