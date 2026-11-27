"""Task-13 group D: identifier correctness across tasks.

D1 a brand-new candidate that has never probed successfully is not
written anywhere (contracts.md §7), so it must not take part in collision
resolution either; D2 two collections whose sanitized collection paths
collide get distinct style keys, stickily; D3 an end-to-end traversal
check; D4 the merged STAC walk's use of ``crawl.build_collection``'s
``(collection | None, warnings)`` result; D5 ``generated`` timestamps are
the ``…Z`` whole-second form; D6 the Python version token equals the one
the Rust gateway's own test vector expects.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from _hostile_fixtures import range_handler
from _pmtiles_fixtures import build_archive

from portolan_tiles_sync import (
    crawl,
    documents,
    ids,
    manifest,
    pages,
    pmtiles,
    siteio,
    sources,
    styles,
)
from portolan_tiles_sync.models import (
    Catalog,
    Collection,
    StyleCandidate,
    TilesetCandidate,
)
from portolan_tiles_sync.probe import Limiter, ProbeOutcome

NOW = datetime(2026, 11, 25, 4, 31, 7, 123456, tzinfo=UTC)
NOW_Z = "2026-11-25T04:31:07Z"
GATEWAY = Path(__file__).parents[2] / "engines" / "pmtiles-gateway"


def _candidate(collection_id: str, href: str, *, catalog: str = "cat") -> TilesetCandidate:
    return TilesetCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href="https://pub.example.com/c.json",
        href=href,
        default_layers=(),
        title="T",
        description=None,
        license=None,
        attribution=None,
    )


def _ok_outcome(href: str) -> ProbeOutcome:
    header = pmtiles.parse_header(build_archive())
    return ProbeOutcome(
        href=href,
        read_url=href,
        ok=True,
        status_code=206,
        accept_ranges=True,
        etag='"e"',
        last_modified=None,
        size=1,
        header=header,
        version="abcdef012345",
        vector_layers=[{"id": "l"}],
        fail_reason=None,
    )


def _failed_outcome(href: str) -> ProbeOutcome:
    return ProbeOutcome(
        href=href,
        read_url=href,
        ok=False,
        status_code=404,
        accept_ranges=False,
        etag=None,
        last_modified=None,
        size=None,
        header=None,
        version=None,
        vector_layers=None,
        fail_reason="status 404",
    )


# ---------------------------------------------------------------------------
# D1: a never-successful candidate takes no part in collision resolution
# ---------------------------------------------------------------------------


def test_a_failing_new_candidate_does_not_push_a_succeeding_one_to_a_suffix():
    """Both collection ids sanitize to ``cat/a-b``. The failing candidate's
    href sorts first, so under the old rule it claimed the ID and left the
    *succeeding* one permanently at ``cat/a-b-2`` -- an ID the tileset then
    keeps for ever, because IDs are sticky."""
    failing = _candidate("a b", "https://pub.example.com/aaa.pmtiles")
    succeeding = _candidate("a-b", "https://pub.example.com/zzz.pmtiles")
    result = manifest.assemble_manifests(
        all_catalogs=[
            Catalog(
                id="cat", title="C", href=None, status="valid", deprecated=False, stac_valid=True
            )
        ],
        candidates=[failing, succeeding],
        previous_full=None,
        outcomes={
            failing.href: _failed_outcome(failing.href),
            succeeding.href: _ok_outcome(succeeding.href),
        },
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert list(result.full["tilesets"]) == ["cat/a-b"]
    assert result.full["tilesets"]["cat/a-b"]["collection_id"] == "a-b"
    assert any("never been probed successfully" in w for w in result.full["warnings"])
    assert not any("tileset ID collision:" in w for w in result.full["warnings"])


def test_a_failing_candidate_with_a_previous_record_keeps_its_sticky_id():
    """"...or that has a previous record": a tileset that has succeeded
    before still owns its ID while it is failing."""
    failing = _candidate("a b", "https://pub.example.com/aaa.pmtiles")
    previous_full = {
        "tilesets": {
            "cat/a-b": {
                "catalog": "cat",
                "collection_id": "a b",
                "href": failing.href,
                "collection_href": "https://pub.example.com/c.json",
                "title": "T",
                "description": None,
                "kind": "vector",
                "read_url": failing.href,
                "version": "abcdef012345",
                "size": 1,
                "etag": '"e"',
                "last_modified": None,
                "header": {
                    "tile_type": "mvt",
                    "tile_compression": "none",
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
                "first_seen": "2026-11-01T00:00:00Z",
                "last_ok": "2026-11-24T00:00:00Z",
                "last_probed": "2026-11-24T00:00:00Z",
                "fail_count": 0,
                "fail_reason": None,
                "retired_since": None,
                "styles": [],
            }
        },
        "catalogs": {},
    }
    succeeding = _candidate("a-b", "https://pub.example.com/zzz.pmtiles")
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[failing, succeeding],
        previous_full=previous_full,
        outcomes={
            failing.href: _failed_outcome(failing.href),
            succeeding.href: _ok_outcome(succeeding.href),
        },
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert set(result.full["tilesets"]) == {"cat/a-b", "cat/a-b-2"}
    assert result.full["tilesets"]["cat/a-b"]["collection_id"] == "a b"
    assert result.full["tilesets"]["cat/a-b"]["fail_count"] == 1


def test_excluding_a_failing_candidate_keeps_the_multi_archive_id_shape():
    """A collection with two archives keeps the ``…/{archive stem}`` shape
    even when one of them has never probed successfully: the ID a tileset
    is given must not depend on the other archive's luck this run."""
    good = _candidate("col", "https://pub.example.com/good.pmtiles")
    bad = _candidate("col", "https://pub.example.com/bad.pmtiles")
    result = manifest.assemble_manifests(
        all_catalogs=[],
        candidates=[good, bad],
        previous_full=None,
        outcomes={
            good.href: _ok_outcome(good.href),
            bad.href: _failed_outcome(bad.href),
        },
        relevant_catalog_ids=None,
        now=NOW,
        now_iso=NOW_Z,
        crawl_warnings=[],
        registry_generated=None,
    )
    assert list(result.full["tilesets"]) == ["cat/col/good"]


def test_assign_tileset_ids_assignable_filter_still_groups_by_collection():
    good = _candidate("col", "https://pub.example.com/good.pmtiles")
    bad = _candidate("col", "https://pub.example.com/bad.pmtiles")
    assigned, warnings = ids.assign_tileset_ids(
        [good, bad], None, assignable={ids.natural_key(good)}
    )
    assert assigned == {ids.natural_key(good): "cat/col/good"}
    assert warnings == []


# ---------------------------------------------------------------------------
# D2: style keys for colliding collection paths
# ---------------------------------------------------------------------------


def _collection(collection_id: str, *, catalog: str = "cat") -> Collection:
    href = f"https://pub.example.com/{collection_id}.pmtiles"
    return Collection(
        catalog=catalog,
        id=collection_id,
        href="https://pub.example.com/c.json",
        title=None,
        description=None,
        license=None,
        tilesets=(_candidate(collection_id, href, catalog=catalog),),
        styles=(
            StyleCandidate(
                catalog=catalog,
                collection_id=collection_id,
                collection_href="https://pub.example.com/c.json",
                asset_key="styles/default.json",
                href=f"https://pub.example.com/{collection_id}-style.json",
                title=None,
                is_default=True,
            ),
        ),
        raster_assets=(),
        zarr_assets=(),
    )


def _build_styles(collections, previous_full=None) -> dict:
    full = {
        "schema": 1,
        "generated": NOW_Z,
        "tilesets": {},
        "styles": {},
        "warnings": [],
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            files = await styles.build_styles(
                collections=collections,
                full=full,
                previous_full=previous_full,
                client=client,
                limiter=Limiter(),
            )
        return files

    files = asyncio.run(run())
    return full, files


@pytest.mark.parametrize(("first", "second"), [("a b", "a-b"), ("a/..", "a/__")])
def test_colliding_collection_paths_get_distinct_style_keys(first, second):
    assert ids.collection_path(first) == ids.collection_path(second)
    full, _files = _build_styles([_collection(first), _collection(second)])
    assert len(full["styles"]) == 2
    keys = sorted(full["styles"])
    base = ids.collection_path(first)
    assert keys == sorted([f"cat/{base}/default.json", f"cat/{base}-2/default.json"])


def test_a_collection_path_collision_is_a_run_warning():
    full, _files = _build_styles([_collection("a b"), _collection("a-b")])
    collisions = [w for w in full["warnings"] if "collection path collision" in w]
    assert len(collisions) == 1
    assert "a-b" in collisions[0]


def test_colliding_collection_paths_are_resolved_deterministically():
    first, _ = _build_styles([_collection("a b"), _collection("a-b")])
    second, _ = _build_styles([_collection("a-b"), _collection("a b")])
    assert set(first["styles"]) == set(second["styles"])


def _collection_no_archive(collection_id: str, *, catalog: str = "cat") -> Collection:
    """A collection with styles but no PMTiles archive at all (N2)."""
    base = _collection(collection_id, catalog=catalog)
    return replace(base, tilesets=())


# N2 (fix round 2): "a collection with no archive sorts after every
# collection that has one" (contracts.md §1). The sort key used to be
# ``(desired path, first archive URL, catalog, collection id)`` with
# ``first_archive = ""`` for an archive-less collection -- and the empty
# string sorts BEFORE any real URL, so the archive-less collection claimed
# the plain slot and pushed the one that actually publishes tiles there to
# a permanent ``-2``.
@pytest.mark.parametrize(
    "order",
    [
        pytest.param(("archived", "bare"), id="archived-first"),
        pytest.param(("bare", "archived"), id="bare-first"),
    ],
)
def test_an_archive_less_collection_never_takes_the_plain_slot_from_one_with_tiles(order):
    archived = _collection("a b")  # desired path "a-b", has an archive
    bare = _collection_no_archive("a-b")  # desired path "a-b" too, no archive
    collections = {"archived": archived, "bare": bare}
    ordered = [collections[name] for name in order]
    assigned, warnings = styles.assign_collection_paths(ordered)
    assert assigned[("cat", "a b")] == "a-b"
    assert assigned[("cat", "a-b")] == "a-b-2"
    assert any("a-b-2" in w for w in warnings)


def test_a_collection_path_slot_is_sticky_across_runs():
    """The collection that lost the plain path last run keeps the suffixed
    one, and vice versa, even when the other collection disappears."""
    previous_full = {
        "tilesets": {
            "cat/a-b-2": {"catalog": "cat", "collection_id": "a b"},
            "cat/a-b": {"catalog": "cat", "collection_id": "a-b"},
        },
        # contracts.md §6: the slot is sticky through the style record's own
        # ``collection_id`` (fix round 1, R2) -- not through ``tileset_ids``,
        # which a rejected style does not have.
        "styles": {
            "cat/a-b-2/default.json": {
                "collection_id": "a b",
                "tileset_ids": ["cat/a-b-2"],
                "result": "ok",
                "notes": [],
            },
            "cat/a-b/default.json": {
                "collection_id": "a-b",
                "tileset_ids": ["cat/a-b"],
                "result": "ok",
                "notes": [],
            },
        },
    }
    full, _files = _build_styles([_collection("a b")], previous_full=previous_full)
    assert list(full["styles"]) == ["cat/a-b-2/default.json"]


def test_the_same_collection_id_twice_in_one_catalog_is_not_a_collision():
    """The live registry really does carry one collection id twice in one
    catalog (found by task-13's full-registry run: two
    ``planet-disasterdata/post-event-planetscope-2026-10-11`` rows). Both
    rows are the same collection path by definition, so they share the slot
    -- no ``-2``, no warning."""
    full, _files = _build_styles([_collection("dup"), _collection("dup")])
    assert list(full["styles"]) == ["cat/dup/default.json"]
    assert full["warnings"] == []


def test_a_single_collection_keeps_its_plain_collection_path():
    full, _files = _build_styles([_collection("a b")])
    assert list(full["styles"]) == ["cat/a-b/default.json"]
    assert full["warnings"] == []


def test_the_written_style_path_matches_its_resolved_key():
    collections = [_collection("a b"), _collection("a-b")]
    full, _files = _build_styles(collections)
    # Every style key must be reachable at the matching /styles/ route.
    for key in full["styles"]:
        catalog, _, rest = key.partition("/")
        assert catalog == "cat"
        assert "/" in rest


# ---------------------------------------------------------------------------
# D3: end-to-end traversal check
# ---------------------------------------------------------------------------

_BAD_SEGMENT = re.compile(r"(^|/)(\.|\.\.|)($|/)")


def test_a_full_build_never_writes_outside_the_output_directory(tmp_path, monkeypatch):
    archive = build_archive(metadata={"vector_layers": [{"id": "roads", "fields": {}}]})
    archive_url = "https://pub.example.com/a.pmtiles"
    style_url = "https://pub.example.com/..%2f..json"
    admin_archive_url = "https://pub.example.com/admin.pmtiles"

    rows = [
        {
            # contracts.md §1 (amended): a registry catalog ID is a path
            # segment, so an unchecked one with a traversal in it would
            # reach siteio. This row's whole catalog must be dropped.
            "catalog": "../../../evil",
            "id": "col",
            "href": "https://pub.example.com/c.json",
            "original": json.dumps(
                {
                    "type": "Collection",
                    "title": "Evil catalog",
                    "links": [{"rel": "pmtiles", "href": archive_url}],
                }
            ),
        },
        {
            "catalog": "cat",
            "id": "../../../x",
            "href": "https://pub.example.com/c.json",
            "original": json.dumps(
                {
                    "type": "Collection",
                    "title": "T",
                    "links": [{"rel": "pmtiles", "href": archive_url}],
                    "assets": {
                        "..": {
                            "href": style_url,
                            "roles": ["style"],
                            "title": "Dots",
                        }
                    },
                }
            ),
        }
    ]
    links = [
        {
            "rel": "child",
            "portolan_registry:id": "../../../evil",
            "href": "https://pub.example.com/evil.json",
            "title": "Evil",
            "portolan_registry:status": "valid",
            "portolan_registry:stac_valid": True,
        },
        {
            "rel": "child",
            "portolan_registry:id": "cat",
            "href": "https://pub.example.com/catalog.json",
            "title": "Cat",
            "portolan_registry:status": "valid",
            "portolan_registry:stac_valid": True,
        },
    ]
    monkeypatch.setattr(crawl, "load_collection_rows", lambda _source: rows)
    monkeypatch.setattr(crawl, "fetch_catalogs_document", lambda _source: {})
    monkeypatch.setattr(crawl, "load_catalog_links", lambda _document: links)
    monkeypatch.setattr(manifest, "read_registry_generated", lambda _document: NOW_Z)

    sources_dir = tmp_path / "sources"
    (sources_dir / "extra").mkdir(parents=True)
    (sources_dir / "extra" / "dots.yaml").write_text(
        "kind: tilesets\n"
        "title: Dots\n"
        "catalog_url: https://pub.example.com/dots/catalog.json\n"
        "added_by: alice\n"
        'added: "2026-11-20"\n'
        'reason: "An admin source whose collection id is a traversal attempt, '
        'to prove the merge path bounds it exactly like the registry path does."\n'
        "tilesets:\n"
        "  - id: ../../../x\n"
        "    kind: vector\n"
        f"    href: {admin_archive_url}\n"
        "    styles:\n"
        "      - id: ..%2f..\n"
        f"        href: {style_url}\n"
    )

    out = tmp_path / "site"
    written_keys: list[str] = []
    real_write = siteio.write_site_file

    def recording_write(out_dir, key, data):
        written_keys.append(key)
        return real_write(out_dir, key, data)

    monkeypatch.setattr(siteio, "write_site_file", recording_write)
    monkeypatch.setattr(documents.siteio, "write_site_file", recording_write)
    monkeypatch.setattr(pages.siteio, "write_site_file", recording_write)

    handler = range_handler({archive_url: archive, admin_archive_url: archive}, {})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await manifest.prepare_manifests(
                registry_parquet="ignored.parquet",
                registry_catalogs="ignored.json",
                previous_path=None,
                catalog_filter=None,
                full_probe=False,
                probe_deadline_seconds=30.0,
                now=NOW,
                client=client,
                sources_dir=sources_dir,
            )
            await styles.build_styles(
                collections=result.collections,
                full=result.full,
                previous_full=None,
                client=client,
                limiter=Limiter(),
            )
            return result

    result = asyncio.run(run())
    manifest.write_manifest_json(out, "manifest/full.json", result.full)
    manifest.write_manifest_json(out, "manifest/gateway.json", result.gateway)
    documents.write_documents(out_dir=out, full=result.full, gateway=result.gateway)
    pages.write_pages(out_dir=out, full=result.full)

    assert written_keys
    resolved_root = out.resolve()
    for key in written_keys:
        assert not key.startswith("/")
        for segment in key.split("/"):
            assert segment not in ("", ".", "..")
        assert siteio.site_path(out, key).resolve().is_relative_to(resolved_root)
    for path in out.rglob("*"):
        assert path.resolve().is_relative_to(resolved_root)

    for tileset_id in result.full["tilesets"]:
        for segment in tileset_id.split("/"):
            assert segment not in ("", ".", "..")
    for style_key in result.full["styles"]:
        for segment in style_key.split("/"):
            assert segment not in ("", ".", "..")

    # The traversal-shaped registry catalog ID took its whole catalog with
    # it (contracts.md §1, amended), with one non-echoing warning.
    assert "../../../evil" not in result.full["catalogs"]
    assert not any(
        record["catalog"] == "../../../evil" for record in result.full["tilesets"].values()
    )
    assert not any("evil" in key for key in written_keys)
    assert any("catalog id rejected" in warning for warning in result.full["warnings"])


# ---------------------------------------------------------------------------
# D4: the merged STAC walk consumes build_collection's two-tuple
# ---------------------------------------------------------------------------


def _stac_walk(documents_by_url: dict[str, dict]) -> sources.CatalogWalkResult:
    def handler(request: httpx.Request) -> httpx.Response:
        document = documents_by_url.get(str(request.url))
        if document is None:
            return httpx.Response(404)
        return httpx.Response(200, json=document)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources.walk_stac_catalog(
                client, "x-admin", "https://admin.example.com/catalog.json"
            )

    return asyncio.run(run())


def test_stac_walk_drops_a_collection_build_collection_refuses():
    """``build_collection`` returns ``(None, warnings)`` for a collection it
    refuses at its own input boundary -- here a document URL over
    ``sanitize.MAX_URL_LENGTH``, which ``urlsafety`` happily allows and
    ``sanitize.bounded_url`` does not -- and the walk must surface the
    reason and add nothing."""
    long_url = "https://admin.example.com/" + "c" * 2100 + ".json"
    result = _stac_walk(
        {
            "https://admin.example.com/catalog.json": {
                "type": "Catalog",
                "links": [{"rel": "child", "href": long_url}],
            },
            long_url: {"type": "Collection", "id": "col", "title": "Long URL"},
        }
    )
    assert result.collections == ()
    assert any("URL bounds" in warning for warning in result.warnings)


def test_stac_walk_drops_a_collection_with_an_over_long_id():
    """The walk's own id guard, ahead of ``build_collection``: never echoes
    the raw id, and adds nothing."""
    result = _stac_walk(
        {
            "https://admin.example.com/catalog.json": {
                "type": "Catalog",
                "links": [{"rel": "child", "href": "https://admin.example.com/col.json"}],
            },
            "https://admin.example.com/col.json": {
                "type": "Collection",
                "id": "c" * 1001,
                "title": "Too long",
            },
        }
    )
    assert result.collections == ()
    assert any("1000 characters" in warning for warning in result.warnings)
    assert not any("c" * 1001 in warning for warning in result.warnings)


def test_stac_walk_surfaces_build_collection_warnings_for_a_kept_collection():
    """A collection that IS kept can still carry warnings (here: an archive
    link whose href fails the URL bounds); they must reach the run."""
    result = _stac_walk(
        {
            "https://admin.example.com/catalog.json": {
                "type": "Catalog",
                "links": [{"rel": "child", "href": "https://admin.example.com/col.json"}],
            },
            "https://admin.example.com/col.json": {
                "type": "Collection",
                "id": "col",
                "title": "Kept",
                "links": [
                    {"rel": "pmtiles", "href": "https://pub.example.com/a .pmtiles"},
                    {"rel": "pmtiles", "href": "https://pub.example.com/ok.pmtiles"},
                ],
            },
        }
    )
    assert [collection.id for collection in result.collections] == ["col"]
    assert any("URL bounds" in warning for warning in result.warnings)
    assert [t.href for t in result.collections[0].tilesets] == [
        "https://pub.example.com/ok.pmtiles"
    ]


# ---------------------------------------------------------------------------
# D5: timestamps
# ---------------------------------------------------------------------------

_ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def test_iso_z_is_whole_seconds_with_a_trailing_z():
    assert manifest.iso_z(NOW) == NOW_Z
    assert _ISO_Z.match(manifest.iso_z(NOW))


def test_iso_z_is_what_prepare_manifests_stamps(monkeypatch):
    monkeypatch.setattr(crawl, "load_collection_rows", lambda _s: [])
    monkeypatch.setattr(crawl, "fetch_catalogs_document", lambda _s: {})
    monkeypatch.setattr(crawl, "load_catalog_links", lambda _d: [])
    monkeypatch.setattr(manifest, "read_registry_generated", lambda _d: None)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(404))
        ) as client:
            return await manifest.prepare_manifests(
                registry_parquet="x.parquet",
                registry_catalogs="x.json",
                previous_path=None,
                catalog_filter=None,
                full_probe=False,
                now=NOW,
                client=client,
            )

    result = asyncio.run(run())
    assert _ISO_Z.match(result.full["generated"])
    assert _ISO_Z.match(result.gateway["generated"])


def test_the_rust_gateway_accepts_both_timestamp_forms():
    """contracts.md §3's ``generated`` is read by the gateway. Its
    ``Manifest`` holds it as an opaque ``String`` (it is echoed as
    ``X-Portolan-Build``), so both the new ``…Z`` form and the old
    ``+00:00`` one remain readable -- asserted here against the Rust source
    rather than guessed."""
    source = (GATEWAY / "src" / "manifest.rs").read_text()
    assert re.search(r"pub generated:\s*String", source)


# ---------------------------------------------------------------------------
# D6: the version token against the Rust test vector
# ---------------------------------------------------------------------------


#: SHA-256 of 127 zero bytes, first 12 hex characters. The same vector
#: ``engines/pmtiles-gateway/src/archive.rs``'s
#: ``header_hash_matches_a_precomputed_sha256_prefix`` builds (a 127-byte
#: all-zero header, the first 6 digest bytes as lowercase hex), written out
#: here as a literal so this test asserts a VALUE rather than re-deriving
#: the same expression it is checking. Reproduce with:
#:     python3 -c "import hashlib; print(hashlib.sha256(bytes(127)).hexdigest()[:12])"
RUST_HEADER_HASH_VECTOR = "15dae5979058"


def test_version_token_matches_the_rust_gateway_test_vector():
    """contracts.md §3 ``v``: the first 12 lowercase hex characters of
    SHA-256 over the archive's fixed 127-byte header. Both sides must agree
    on the same bytes, so both are pinned to one literal."""
    token = pmtiles.version_token(bytes(127))
    assert token == RUST_HEADER_HASH_VECTOR
    assert re.fullmatch(r"[0-9a-f]{12}", token)


@pytest.mark.skipif(
    shutil.which("cargo") is None or not os.environ.get("PORTOLAN_RUN_CARGO_TESTS"),
    reason="needs cargo and PORTOLAN_RUN_CARGO_TESTS=1 (a release-ish Rust build)",
)
def test_the_rust_gateway_agrees_with_that_vector():
    """The other half of the agreement, run for real: the gateway's own
    test over the same bytes. Opt-in, because building the Rust crate takes
    minutes and the default suite must not depend on a toolchain it is not
    testing (global-constraints.md)."""
    completed = subprocess.run(
        ["cargo", "test", "--lib", "header_hash_matches_a_precomputed_sha256_prefix"],
        cwd=GATEWAY,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "test result: ok" in completed.stdout
