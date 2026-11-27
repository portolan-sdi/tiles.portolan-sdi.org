"""The smaller fix-round-1 items.

* The 20-style cut keeps the default style.
* A page that renders zero sections because none FITS does not claim the
  catalog has no tilesets.
* ``manifest/full.json`` has no hard size limit, only the 64 MiB advisory
  (contracts.md §6, amended) -- I10.
* The C7 catalog-page measurement covers the case where rejected styles
  survive the catalog-styles cap -- I12.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from portolan_tiles_sync import documents, manifest, pages, styles
from portolan_tiles_sync.models import Collection, StyleCandidate, TilesetCandidate
from portolan_tiles_sync.probe import Limiter

NOW_Z = "2026-11-25T04:31:07Z"


# ---------------------------------------------------------------------------
# the 20-style cut keeps the default style
# ---------------------------------------------------------------------------


def _collection_with(count: int, *, default_index: int) -> Collection:
    return Collection(
        catalog="cat",
        id="col",
        href="https://pub.example.com/c.json",
        title=None,
        description=None,
        license=None,
        tilesets=(
            TilesetCandidate(
                catalog="cat",
                collection_id="col",
                collection_href="https://pub.example.com/c.json",
                href="https://pub.example.com/a.pmtiles",
                default_layers=(),
                title=None,
                description=None,
                license=None,
                attribution=None,
            ),
        ),
        styles=tuple(
            StyleCandidate(
                catalog="cat",
                collection_id="col",
                collection_href="https://pub.example.com/c.json",
                asset_key=f"styles/{index:04d}.json",
                href=f"https://pub.example.com/s{index:04d}.json",
                title=None,
                is_default=index == default_index,
            )
            for index in range(count)
        ),
        raster_assets=(),
        zarr_assets=(),
    )


def _build_styles(collection: Collection) -> dict:
    full = {
        "schema": 1,
        "generated": NOW_Z,
        "tilesets": {},
        "styles": {},
        "warnings": [],
    }

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(404))
        ) as client:
            await styles.build_styles(
                collections=[collection],
                full=full,
                previous_full=None,
                client=client,
                limiter=Limiter(),
            )

    asyncio.run(run())
    return full


def test_the_twenty_style_cut_keeps_the_default_style():
    """A collection's default style is the one a client asks for first, so
    it must survive the cut even when its asset key sorts last."""
    full = _build_styles(_collection_with(600, default_index=599))
    assert len(full["styles"]) == 20
    assert "cat/col/0599.json" in full["styles"]
    assert full["styles"]["cat/col/0599.json"]["is_default"] is True


def test_the_rest_of_the_cut_is_still_by_asset_key():
    full = _build_styles(_collection_with(600, default_index=599))
    kept = sorted(full["styles"])
    assert kept[0] == "cat/col/0000.json"
    assert "cat/col/0018.json" in full["styles"]
    assert "cat/col/0019.json" not in full["styles"]


def test_a_collection_with_no_default_style_cuts_purely_by_asset_key():
    full = _build_styles(_collection_with(600, default_index=-1))
    assert sorted(full["styles"]) == [f"cat/col/{index:04d}.json" for index in range(20)]


def test_more_than_twenty_default_styles_still_cuts_to_twenty():
    collection = _collection_with(600, default_index=-1)
    collection = Collection(
        **{
            **{field: getattr(collection, field) for field in collection.__slots__},
            "styles": tuple(
                StyleCandidate(
                    catalog=candidate.catalog,
                    collection_id=candidate.collection_id,
                    collection_href=candidate.collection_href,
                    asset_key=candidate.asset_key,
                    href=candidate.href,
                    title=None,
                    is_default=True,
                )
                for candidate in collection.styles
            ),
        }
    )
    full = _build_styles(collection)
    assert len(full["styles"]) == 20


# ---------------------------------------------------------------------------
# a page with tilesets that do not fit says so
# ---------------------------------------------------------------------------


def _render(full: dict) -> str:
    env = pages._environment()
    context = pages._catalog_detail_context("c", full, env=env)
    return env.get_template("catalog_detail.html").render(**context)


def test_a_catalog_whose_sections_do_not_fit_does_not_claim_to_be_empty():
    from _worst_case import NON_BMP, worst_full

    full = worst_full(NON_BMP, tilesets=3, styles_per_tileset=500)
    env = pages._environment()
    context = pages._catalog_detail_context("c", full, env=env)
    assert context["sections"] == []
    assert context["total"] == 3
    html = env.get_template("catalog_detail.html").render(**context)
    assert "No published tilesets" not in html
    assert "3" in html
    # The browser is told to fetch them.
    assert "load-more-tilesets" in html


def test_a_genuinely_empty_catalog_still_says_so():
    full = {
        "schema": 1,
        "generated": NOW_Z,
        "catalogs": {
            "c": {
                "title": "C",
                "source": "registry",
                "catalog_url": None,
                "stac_valid": True,
                "tileset_count": 0,
                "warnings": [],
            }
        },
        "tilesets": {},
        "styles": {},
        "basemaps": {},
        "partial": False,
        "warnings": [],
    }
    html = _render(full)
    assert "No published tilesets" in html


# ---------------------------------------------------------------------------
# I10: the manifests have no hard limit, only the advisory
# ---------------------------------------------------------------------------


def test_the_advisory_warning_fires_above_sixty_four_mib():
    limit = manifest.MANIFEST_ADVISORY_BYTES
    assert manifest.oversized_manifest_warning("manifest/full.json", limit) is None
    warning = manifest.oversized_manifest_warning("manifest/full.json", limit + 1)
    assert warning is not None
    assert "never truncated" in warning


def test_there_is_no_hard_manifest_size_limit():
    """contracts.md §6 (amended): "The manifests themselves are never
    truncated and have no hard size limit". The only bound is the advisory
    warning above, so there is nothing that could refuse to write one."""
    assert not hasattr(manifest, "MAX_MANIFEST_BYTES")
    assert manifest.MANIFEST_ADVISORY_BYTES == 64 * 1024 * 1024


def test_the_style_record_budget_matches_the_contract_text():
    """I10 offered lowering it to 16,000 B; contracts.md §6 says 64,000 B,
    and the contract text wins."""
    assert manifest.MAX_STYLE_RECORD_BYTES == 64_000


# ---------------------------------------------------------------------------
# I12: rejected styles that survive the catalog-styles cap are rendered
# ---------------------------------------------------------------------------


def test_rejected_styles_that_survive_the_cap_are_rendered_on_the_page():
    """The C7 page measurement was an artifact: the 500-entry
    catalog-styles cap evicted all 50 rejected entries, so the page
    rendered none of them and the measurement said nothing about their
    cost. Here they sort first and survive."""
    from _worst_case import ASCII, worst_full

    full = worst_full(ASCII, tilesets=0, catalog_styles=50, rejected_styles=50)
    doc = documents.build_catalog_index("c", full)
    assert doc["style_count"] == 50
    assert [entry["result"] for entry in doc["styles"]] == ["rejected"] * 50

    env = pages._environment()
    context = pages._catalog_detail_context("c", full, env=env)
    assert len(context["rejected_styles"]) > 0
    html = env.get_template("catalog_detail.html").render(**context)
    assert "Styles we could not use" in html
    assert len(html.encode("utf-8")) <= pages.MAX_PAGE_BYTES


def test_the_rendered_rejected_styles_stay_inside_the_section_budget():
    from _worst_case import ASCII, worst_full

    full = worst_full(ASCII, tilesets=0, catalog_styles=50, rejected_styles=50)
    env = pages._environment()
    context = pages._catalog_detail_context("c", full, env=env)
    template = env.get_template("_rejected_style.html")
    rendered = sum(
        len(template.render(style=style).encode("utf-8"))
        for style in context["rejected_styles"]
    )
    assert rendered <= pages.MAX_INLINE_SECTION_BYTES


@pytest.mark.parametrize("tilesets", [0, 1])
def test_the_page_names_how_many_rejected_styles_it_left_out(tilesets):
    from _worst_case import ASCII, worst_full

    full = worst_full(ASCII, tilesets=tilesets, catalog_styles=50, rejected_styles=50)
    env = pages._environment()
    context = pages._catalog_detail_context("c", full, env=env)
    shown = len(context["rejected_styles"])
    assert context["rejected_styles_remaining"] == 50 - shown
    html = env.get_template("catalog_detail.html").render(**context)
    if context["rejected_styles_remaining"]:
        assert str(context["rejected_styles_remaining"]) in html


# ---------------------------------------------------------------------------
# the suite's own output stays pristine
# ---------------------------------------------------------------------------


def test_the_c7_table_is_only_printed_when_asked(capsys):
    """Measurement lines belong in the report, not in every test run."""
    import test_bounds_ceilings

    source = (
        __import__("pathlib").Path(test_bounds_ceilings.__file__).read_text(encoding="utf-8")
    )
    assert "PORTOLAN_PRINT_MEASUREMENTS" in source
    del capsys


def test_the_manifest_keeps_a_retired_ids_section_in_its_schema():
    """``retired_ids`` is part of the written manifest, so the schema must
    tolerate it (contracts.md §6)."""
    import pathlib

    schema_path = (
        pathlib.Path(manifest.__file__).parents[3] / "schema" / "manifest-full.schema.json"
    )
    schema = json.loads(schema_path.read_text())
    assert schema.get("additionalProperties") is not False
