"""The thumbnails stage: candidate selection, PNG validation, key shape.

Network tests use ``httpx.MockTransport`` like ``test_styles.py``; the
``_fake_public_dns`` conftest fixture keeps ``ensure_safe_to_fetch``
offline-friendly.
"""

from __future__ import annotations

import asyncio

import httpx

from portolan_tiles_sync.models import Collection
from portolan_tiles_sync.thumbnails import (
    PNG_MAGIC,
    build_thumbnails,
    thumbnail_candidate,
    thumbnail_output_path,
)

#: A minimal but genuine PNG prefix: magic bytes plus a few junk bytes --
#: the stage validates the magic, not the full decode.
PNG_BODY = PNG_MAGIC + b"\x00" * 16


def make_collection(
    catalog: str = "cat",
    collection_id: str = "roads",
    *,
    assets: dict | None = None,
    href_slug: str | None = None,
) -> Collection:
    original = {"assets": assets} if assets is not None else {}
    slug = href_slug if href_slug is not None else collection_id
    return Collection(
        catalog=catalog,
        id=collection_id,
        href=f"https://example.com/{catalog}/{slug}/collection.json",
        title="T",
        description="D",
        license="CC-BY-4.0",
        tilesets=(),
        styles=(),
        raster_assets=(),
        zarr_assets=(),
        original=original,
    )


class TestThumbnailCandidate:
    def test_declared_thumbnail_asset_is_resolved_against_the_collection_href(self):
        collection = make_collection(
            assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}}
        )
        candidate = thumbnail_candidate(collection)
        assert candidate is not None
        assert candidate.url == "https://example.com/cat/roads/thumbnail.png"
        assert candidate.catalog == "cat"
        assert candidate.collection_id == "roads"

    def test_no_assets_section_means_no_candidate(self):
        assert thumbnail_candidate(make_collection()) is None

    def test_thumbnail_role_without_png_href_is_skipped(self):
        collection = make_collection(
            assets={"thumbnail": {"href": "./thumb.jpg", "roles": ["thumbnail"]}}
        )
        assert thumbnail_candidate(collection) is None

    def test_png_without_thumbnail_role_is_skipped(self):
        collection = make_collection(
            assets={"overview": {"href": "./overview.png", "roles": ["overview"]}}
        )
        assert thumbnail_candidate(collection) is None

    def test_the_thumbnail_asset_key_wins_over_other_qualifying_assets(self):
        collection = make_collection(
            assets={
                "alt": {"href": "./alt.png", "roles": ["thumbnail"]},
                "thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]},
            }
        )
        candidate = thumbnail_candidate(collection)
        assert candidate is not None
        assert candidate.url.endswith("/thumbnail.png")

    def test_without_the_canonical_key_the_sorted_first_qualifier_wins(self):
        collection = make_collection(
            assets={
                "b-preview": {"href": "./b.png", "roles": ["thumbnail"]},
                "a-preview": {"href": "./a.png", "roles": ["thumbnail"]},
            }
        )
        candidate = thumbnail_candidate(collection)
        assert candidate is not None
        assert candidate.url.endswith("/a.png")

    def test_hostile_asset_shapes_are_skipped_not_fatal(self):
        collection = make_collection(
            assets={
                "a": "not a mapping",
                "b": {"href": 7, "roles": ["thumbnail"]},
                "c": {"href": "./x.png", "roles": "thumbnail"},
                "d": {"href": "", "roles": ["thumbnail"]},
            }
        )
        assert thumbnail_candidate(collection) is None


def test_discovery_document_is_self_describing_json():
    """The /thumbnails discovery document (contracts.md §2): a client or
    agent pointed at the bare path must learn the template, how to fill
    it, and what a 404 means, from the body alone -- and publish must
    know how to serve the suffixless key."""
    import json as json_mod

    from portolan_tiles_sync.publish import headers_for_key
    from portolan_tiles_sync.thumbnails import DISCOVERY_KEY, discovery_document

    doc = discovery_document()
    # Round-trips as JSON and carries the load-bearing fields.
    body = json_mod.dumps(doc)
    assert json_mod.loads(body) == doc
    assert doc["endpoint"].endswith("/thumbnails/{catalog}/{collection_path}/thumbnail.png")
    assert "index.json" in doc["how_to_fill_the_template"]["catalog"]
    assert doc["example"].startswith("https://tiles.portolan-sdi.org/thumbnails/")
    assert "a_404_means" in doc

    # The suffixless key is the one exact-match carve-out in headers_for_key.
    assert headers_for_key(DISCOVERY_KEY) == (
        "application/json",
        "public, max-age=300, s-maxage=3600, stale-while-revalidate=86400",
    )
    # Everything else suffixless still refuses to publish -- including the
    # bare key "thumbnails", which must never come back: as a FILE in the
    # sync job's local tree it blocks every thumbnails/* write under it.
    try:
        headers_for_key("thumbnails")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("suffixless key other than the discovery key must refuse")


def test_build_thumbnails_always_includes_the_discovery_document():
    files, warnings = _run(
        [make_collection()], lambda request: httpx.Response(200, content=PNG_BODY)
    )
    assert warnings == []
    assert set(files) == {"thumbnails/index"}
    import json as json_mod

    assert json_mod.loads(files["thumbnails/index"].decode("utf-8"))["schema"] == 1


def test_output_path_shape():
    assert (
        thumbnail_output_path("x-314maps", "urban-development-and-planning/parcels")
        == "thumbnails/x-314maps/urban-development-and-planning/parcels/thumbnail.png"
    )


def _run(collections, handler):
    """asyncio.run wrapper (the house pattern -- test_styles.py uses no
    pytest-asyncio): build thumbnails against a MockTransport client."""

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as client:
            return await build_thumbnails(
                collections=collections, previous_full=None, client=client
            )

    return asyncio.run(go())


def test_build_thumbnails_publishes_a_valid_png_under_the_collection_slot():
    collection = make_collection(
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}}
    )

    files, warnings = _run([collection], lambda request: httpx.Response(200, content=PNG_BODY))

    assert warnings == []
    assert files["thumbnails/cat/roads/thumbnail.png"] == PNG_BODY
    assert set(files) == {"thumbnails/index", "thumbnails/cat/roads/thumbnail.png"}


def test_build_thumbnails_rejects_a_body_without_png_magic():
    collection = make_collection(
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}}
    )

    files, warnings = _run(
        [collection], lambda request: httpx.Response(200, content=b"<html>not a png</html>")
    )

    assert set(files) == {"thumbnails/index"}
    assert any("magic bytes missing" in warning for warning in warnings)


def test_build_thumbnails_soft_fails_a_fetch_error_and_continues():
    good = make_collection(
        collection_id="good",
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}},
    )
    bad = make_collection(
        collection_id="bad",
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "/bad/" in str(request.url):
            return httpx.Response(500)
        return httpx.Response(200, content=PNG_BODY)

    files, warnings = _run([bad, good], handler)

    assert set(files) == {"thumbnails/index", "thumbnails/cat/good/thumbnail.png"}
    assert files["thumbnails/cat/good/thumbnail.png"] == PNG_BODY
    assert any("cat/bad" in warning for warning in warnings)


def test_build_thumbnails_costs_no_request_for_an_undeclared_thumbnail():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=PNG_BODY)

    files, warnings = _run([make_collection()], handler)

    assert requested == []
    assert set(files) == {"thumbnails/index"}
    assert warnings == []


def test_collection_path_slots_match_the_styles_stage():
    """Two collections of one catalog that sanitize to the same path must
    get distinct slots, the same way styles.assign_collection_paths
    resolves them -- their thumbnails must not overwrite each other."""
    first = make_collection(
        collection_id="a b",
        href_slug="a-space-b",
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}},
    )
    second = make_collection(
        collection_id="a-b",
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}},
    )

    files, _warnings = _run([first, second], lambda request: httpx.Response(200, content=PNG_BODY))

    assert set(files) == {
        "thumbnails/index",
        "thumbnails/cat/a-b/thumbnail.png",
        "thumbnails/cat/a-b-2/thumbnail.png",
    }


def test_every_build_output_key_writes_into_one_local_tree(tmp_path):
    """Regression for the 2026-12-16 sync failure: the discovery document
    was keyed bare ``thumbnails``, which siteio wrote as a FILE -- and then
    every ``thumbnails/…/thumbnail.png`` write failed with NotADirectory,
    3,302 keys were skipped, and the too-many-skipped guard refused the
    manifests. Every key build_thumbnails returns must co-exist in one
    local tree, whatever order they are written in."""
    from portolan_tiles_sync import siteio

    collection = make_collection(
        assets={"thumbnail": {"href": "./thumbnail.png", "roles": ["thumbnail"]}}
    )
    files, warnings = _run(
        [collection], lambda request: httpx.Response(200, content=PNG_BODY)
    )
    assert warnings == []
    assert len(files) == 2
    for order in (sorted(files), sorted(files, reverse=True)):
        out = tmp_path / ("fwd" if order == sorted(files) else "rev")
        for key in order:
            siteio.write_site_file(out, key, files[key])
        for key in order:
            assert siteio.site_path(out, key).read_bytes() == files[key]
