"""Unit tests for styles.py: resolution, rebuild-from-allowlist, the URL
backstop, and the fetch/fallback orchestration (task brief; contracts.md §1,
§2, §6, §8; fix round 1 after the security review).

Real style fixtures are read from ``fixtures/styles/`` (see its README for
provenance); the one case absent from the real sample (a ``sprite``) is a
small synthetic document built inline. Network tests use ``httpx.MockTransport``
only -- no real network access (global-constraints.md).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from portolan_tiles_sync import styles
from portolan_tiles_sync.models import Collection, StyleCandidate, TilesetCandidate
from portolan_tiles_sync.styles import (
    FetchResult,
    TooDeepError,
    assign_style_ids,
    build_styles,
    fetch_capped,
    find_disallowed_urls,
    match_archive,
    parse_and_rewrite,
    pmtiles_sources,
    resolve_one_style,
    rewrite_style,
    safe_json_loads,
)

FIXTURES = Path(__file__).parent / "fixtures" / "styles"
PUBLIC_BASE = styles.PUBLIC_BASE

#: A clearly-fake marker URL used by the hostile-input tests below. It must
#: never survive into a published document's serialized JSON.
MARKER = "https://marker.evil.example/pwned"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def load_fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def serialized(document) -> str:
    return "" if document is None else json.dumps(document)


# ---------------------------------------------------------------------------
# test helpers
# ---------------------------------------------------------------------------


def make_tileset_record(
    tileset_id: str = "cat/col",
    *,
    catalog: str = "cat",
    collection_id: str = "col",
    href: str = "https://example.com/a.pmtiles",
    status: str = "ok",
    kind: str = "vector",
    tile_type: str = "mvt",
    minzoom: int = 0,
    maxzoom: int = 14,
    attribution: str | None = "Someone",
    vector_layers: list[dict] | None = None,
) -> dict:
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "href": href,
        "status": status,
        "kind": kind,
        "attribution": attribution,
        "vector_layers": vector_layers if vector_layers is not None else [],
        "header": {
            "tile_type": tile_type,
            "tile_compression": "none",
            "minzoom": minzoom,
            "maxzoom": maxzoom,
            "bounds": [-1.0, -1.0, 1.0, 1.0],
            "center": [0.0, 0.0, 0],
        },
        "styles": [],
    }


def make_candidate(
    *,
    catalog: str = "cat",
    collection_id: str = "col",
    collection_href: str = "https://example.com/collection.json",
    asset_key: str = "styles/default",
    href: str = "https://example.com/styles/default.json",
    title: str | None = "Default",
    is_default: bool = True,
) -> StyleCandidate:
    return StyleCandidate(
        catalog=catalog,
        collection_id=collection_id,
        collection_href=collection_href,
        asset_key=asset_key,
        href=href,
        title=title,
        is_default=is_default,
    )


def make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


async def _fetch(client: httpx.AsyncClient, url: str = "https://example.com/x.json") -> FetchResult:
    return await fetch_capped(client, url, limiter=styles.Limiter())


def make_vector_layers(*ids: str) -> list[dict]:
    """A minimal ``vector_layers`` list, one entry per id (test helper)."""
    return [{"id": layer_id, "fields": {}, "minzoom": 0, "maxzoom": 14} for layer_id in ids]


def single_vector_tileset(href: str = "https://example.com/x.pmtiles") -> dict[str, dict]:
    """``tilesets`` for a ``minimal_vector_style()`` matched against one
    ``cat/col`` vector tileset with a ``vector_layers`` entry for "x"."""
    record = make_tileset_record("cat/col", href=href, vector_layers=make_vector_layers("x"))
    return {"cat/col": record}


def minimal_vector_style(source_url: str = "pmtiles://../x.pmtiles") -> dict:
    """A tiny, valid MapLibre v8 style with one vector source and one layer."""
    return {
        "version": 8,
        "sources": {"data": {"type": "vector", "url": source_url}},
        "layers": [{"id": "a", "type": "fill", "source": "data", "source-layer": "x"}],
    }


# ===========================================================================
# pure resolution: pmtiles_sources (ported logic, unchanged by fix round 1)
# ===========================================================================


def test_pmtiles_sources_bare_relative_form():
    style = load_fixture("bare-relative.json")
    style_url = (
        "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/styles/default.json"
    )
    resolved = pmtiles_sources(style, style_url)
    assert resolved == {
        "data": (
            "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
            "ingurumena/korridore-ekologikoak/CORREDORES_CAPV.pmtiles"
        )
    }


def test_pmtiles_sources_pmtiles_scheme_relative_form():
    style = load_fixture("pmtiles-scheme-relative-glyphs-mismatch.json")
    style_url = (
        "https://data.source.coop/nlebovits/pergamino-ide/seguridad/zonas_seguridad/styles/default.json"
    )
    resolved = pmtiles_sources(style, style_url)
    assert resolved == {
        "data": "https://data.source.coop/nlebovits/pergamino-ide/seguridad/zonas_seguridad/zonas_seguridad.pmtiles"
    }


def test_pmtiles_sources_pmtiles_scheme_absolute_form():
    style = load_fixture("pmtiles-scheme-absolute.json")
    style_url = "https://data.source.coop/wri-data-lab/trazofields/trazo3-fields/styles/default.json"
    resolved = pmtiles_sources(style, style_url)
    assert resolved == {
        "data": "https://data.source.coop/wri-data-lab/trazofields/trazo3-fields/trazo3.pmtiles"
    }


def test_pmtiles_sources_tiles_array_form():
    style = load_fixture("tiles-array-pmtiles.json")
    style_url = "https://nlebovits.github.io/overture-portolan/base/land/styles/by_class.json"
    resolved = pmtiles_sources(style, style_url)
    assert resolved == {
        "overture": (
            "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/"
            "2026-11-18.0/base.pmtiles"
        )
    }


def test_pmtiles_sources_neither_url_nor_tiles_uses_fallback():
    style = load_fixture("neither-url-nor-tiles-single-archive.json")
    resolved = pmtiles_sources(
        style, "https://example.com/styles/x.json", fallback="https://example.com/the-only.pmtiles"
    )
    assert resolved == {"data": "https://example.com/the-only.pmtiles"}


def test_pmtiles_sources_neither_url_nor_tiles_without_fallback_is_unresolved():
    style = load_fixture("neither-url-nor-tiles-single-archive.json")
    resolved = pmtiles_sources(style, "https://example.com/styles/x.json", fallback=None)
    assert resolved == {}


def test_pmtiles_sources_foreign_raster_and_cog_resolve_to_nothing():
    style = load_fixture("foreign-raster-and-cog-only.json")
    url = "https://data.source.coop/portolan-mirrors/global-surface-water/seasonality/style.json"
    resolved = pmtiles_sources(style, url)
    assert resolved == {}


# ===========================================================================
# match_archive: exact match, same-host basename fallback, cross-host rejection
# ===========================================================================


def test_match_archive_exact_url_wins():
    archives = ["https://a/x.pmtiles", "https://b/y.pmtiles"]
    style_url = "https://a/styles/s.json"
    assert match_archive("https://a/x.pmtiles", archives, style_url=style_url) == "https://a/x.pmtiles"


def test_match_archive_unique_basename_match_when_same_host_as_style():
    # The resolved URL ("https://a/sub/x.pmtiles") is on the same host as the
    # style itself: the basename fallback may apply.
    archives = ["https://a/x.pmtiles", "https://b/y.pmtiles"]
    style_url = "https://a/styles/s.json"
    resolved = "https://a/sub/x.pmtiles"
    assert match_archive(resolved, archives, style_url=style_url) == "https://a/x.pmtiles"


def test_match_archive_basename_fallback_refused_across_hosts():
    # Fix round 1, item 11: an absolute, cross-host reference that happens to
    # share a file name with one of this catalog's archives is not a match --
    # the resolved URL's host ("attacker.example") differs from the style's
    # own host ("real-catalog.example"), so there is no relative-reference
    # ambiguity to resolve.
    archives = ["https://a/x.pmtiles"]
    style_url = "https://real-catalog.example/styles/s.json"
    resolved = "https://attacker.example/x.pmtiles"
    assert match_archive(resolved, archives, style_url=style_url) is None


def test_match_archive_ambiguous_basename_returns_none():
    archives = ["https://a/x.pmtiles", "https://a/sub/x.pmtiles"]
    style_url = "https://a/styles/s.json"
    assert match_archive("https://a/other/x.pmtiles", archives, style_url=style_url) is None


def test_match_archive_no_match_returns_none():
    style_url = "https://a/styles/s.json"
    archives = ["https://a/x.pmtiles"]
    assert match_archive("https://a/z.pmtiles", archives, style_url=style_url) is None


# ===========================================================================
# rewrite_style: one fixture per source form, end to end
# ===========================================================================


def test_rewrite_style_bare_relative_resolves_and_rewrites():
    style = load_fixture("bare-relative.json")
    style_url = (
        "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/styles/default.json"
    )
    archive_href = (
        "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/CORREDORES_CAPV.pmtiles"
    )
    tilesets = {
        "euskadi/korridoreak": make_tileset_record(
            "euskadi/korridoreak",
            href=archive_href,
            vector_layers=make_vector_layers("CORREDORES_CAPV"),
        )
    }
    result = rewrite_style(
        style,
        style_url=style_url,
        fallback_archive=None,
        catalog_archives={archive_href: "euskadi/korridoreak"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.tileset_ids == ["euskadi/korridoreak"]
    assert result.document["sources"] == {
        "data": {
            "type": "vector",
            "tiles": [f"{PUBLIC_BASE}/vector/euskadi/korridoreak/{{z}}/{{x}}/{{y}}.mvt"],
            "minzoom": 0,
            "maxzoom": 14,
            "attribution": "Someone",
        }
    }
    assert len(result.document["layers"]) == 3
    assert result.document["glyphs"] == PUBLIC_BASE + "/basemaps/fonts/{fontstack}/{range}.pbf"
    assert result.notes == []
    assert result.document["metadata"] == {
        "portolan:source": style_url,
        "portolan:tilesets": ["euskadi/korridoreak"],
        "portolan:notes": [],
    }


def test_rewrite_style_pmtiles_scheme_relative_notes_glyphs_replaced_generically():
    style = load_fixture("pmtiles-scheme-relative-glyphs-mismatch.json")
    style_url = (
        "https://data.source.coop/nlebovits/pergamino-ide/seguridad/zonas_seguridad/styles/default.json"
    )
    archive_href = (
        "https://data.source.coop/nlebovits/pergamino-ide/seguridad/zonas_seguridad/"
        "zonas_seguridad.pmtiles"
    )
    tilesets = {
        "pergamino/zonas": make_tileset_record(
            "pergamino/zonas",
            href=archive_href,
            vector_layers=make_vector_layers("zonas_seguridad"),
        )
    }
    result = rewrite_style(
        style,
        style_url=style_url,
        fallback_archive=None,
        catalog_archives={archive_href: "pergamino/zonas"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.document["glyphs"] == PUBLIC_BASE + "/basemaps/fonts/{fontstack}/{range}.pbf"
    # Fix round 1, item 9: the note never quotes the publisher's glyphs URL.
    assert result.notes == ["glyphs endpoint replaced"]
    assert "fonts.openmaptiles.org" not in " ".join(result.notes)


def test_rewrite_style_pmtiles_scheme_absolute_form():
    style = load_fixture("pmtiles-scheme-absolute.json")
    style_url = "https://data.source.coop/wri-data-lab/trazofields/trazo3-fields/styles/default.json"
    archive_href = "https://data.source.coop/wri-data-lab/trazofields/trazo3-fields/trazo3.pmtiles"
    tilesets = {"trazofields/fields": make_tileset_record("trazofields/fields", href=archive_href)}
    result = rewrite_style(
        style,
        style_url=style_url,
        fallback_archive=None,
        catalog_archives={archive_href: "trazofields/fields"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.tileset_ids == ["trazofields/fields"]
    assert len(result.document["layers"]) == 3
    # The publisher's own "metadata.portolan:description" is NOT copied --
    # only the three allowlisted metadata keys exist (contracts.md §8).
    expected_keys = {"portolan:source", "portolan:tilesets", "portolan:notes"}
    assert set(result.document["metadata"]) == expected_keys


def test_rewrite_style_tiles_array_form():
    style = load_fixture("tiles-array-pmtiles.json")
    style_url = "https://nlebovits.github.io/overture-portolan/base/land/styles/by_class.json"
    archive_href = (
        "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/2026-11-18.0/base.pmtiles"
    )
    tilesets = {"overture/land": make_tileset_record("overture/land", href=archive_href)}
    result = rewrite_style(
        style,
        style_url=style_url,
        fallback_archive=None,
        catalog_archives={archive_href: "overture/land"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.document["sources"]["overture"]["tiles"] == [
        f"{PUBLIC_BASE}/vector/overture/land/{{z}}/{{x}}/{{y}}.mvt"
    ]
    assert len(result.document["layers"]) == 4
    # The publisher's source-level "attribution" (an HTML link) never
    # reaches the output: it is rebuilt from the tileset record instead.
    assert "overturemaps.org" not in json.dumps(result.document)


def test_rewrite_style_neither_url_nor_tiles_resolves_via_single_archive_fallback():
    style = load_fixture("neither-url-nor-tiles-single-archive.json")
    archive_href = (
        "https://data.source.coop/jbants/summerland-open-data/base-layers/"
        "building-footprints-2018/footprint-size.pmtiles"
    )
    tilesets = {
        "summerland/footprints": make_tileset_record(
            "summerland/footprints",
            href=archive_href,
            vector_layers=make_vector_layers("building-footprints-2018"),
        )
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/footprint-size.json",
        fallback_archive=archive_href,
        catalog_archives={archive_href: "summerland/footprints"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.tileset_ids == ["summerland/footprints"]
    assert not any("source-layer" in note for note in result.notes)


def test_rewrite_style_neither_url_nor_tiles_ambiguous_multi_archive_is_rejected():
    style = load_fixture("neither-url-nor-tiles-single-archive.json")
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/footprint-size.json",
        fallback_archive=None,
        catalog_archives={"https://example.com/a.pmtiles": "cat/col"},
        tilesets={"cat/col": make_tileset_record("cat/col")},
    )
    assert result.rejected is True
    assert result.reject_reason == "no layers left"


def test_rewrite_style_foreign_raster_and_cog_only_is_rejected():
    style = load_fixture("foreign-raster-and-cog-only.json")
    url = "https://data.source.coop/portolan-mirrors/global-surface-water/seasonality/style.json"
    result = rewrite_style(
        style, style_url=url, fallback_archive=None, catalog_archives={}, tilesets={}
    )
    assert result.rejected is True
    assert result.reject_reason == "no layers left"
    assert any("basemap" in note and "dropped (foreign host)" in note for note in result.notes)
    assert any("seasonality" in note and "dropped (foreign host)" in note for note in result.notes)


def test_rewrite_style_multi_archive_collection_matches_the_right_one_of_many():
    style = load_fixture("multi-archive-explicit-url.json")
    style_url = "https://storage.googleapis.com/hydroatlas-mirror/hydroatlas/basinatlas/styles/default.json"
    base = "https://storage.googleapis.com/hydroatlas-mirror/hydroatlas/basinatlas"
    target_href = f"{base}/BasinATLAS_v10_cleaned_BasinATLAS_v10_lev01.pmtiles"
    catalog_archives = {
        f"{base}/BasinATLAS_v10_cleaned_BasinATLAS_v10_lev{level:02d}.pmtiles": (
            f"hydroatlas/lev{level:02d}"
        )
        for level in range(2, 13)
    }
    catalog_archives[target_href] = "hydroatlas/lev01"
    tilesets = {
        tileset_id: make_tileset_record(tileset_id, href=href)
        for href, tileset_id in catalog_archives.items()
    }
    result = rewrite_style(
        style,
        style_url=style_url,
        fallback_archive=None,
        catalog_archives=catalog_archives,
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.tileset_ids == ["hydroatlas/lev01"]
    assert result.document["sources"]["data"]["tiles"] == [
        f"{PUBLIC_BASE}/vector/hydroatlas/lev01/{{z}}/{{x}}/{{y}}.mvt"
    ]


# ===========================================================================
# source-layer drift, sprite/terrain/sky/projection drop, raster rewriting
# ===========================================================================


def test_rewrite_style_notes_source_layer_absent_from_vector_layers():
    style = load_fixture("bare-relative.json")
    style_url = (
        "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/styles/default.json"
    )
    archive_href = (
        "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/CORREDORES_CAPV.pmtiles"
    )
    tilesets = {
        "euskadi/korridoreak": make_tileset_record(
            "euskadi/korridoreak",
            href=archive_href,
            vector_layers=make_vector_layers("some-other-layer"),
        )
    }
    result = rewrite_style(
        style,
        style_url=style_url,
        fallback_archive=None,
        catalog_archives={archive_href: "euskadi/korridoreak"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    drift_notes = [note for note in result.notes if "source-layer" in note]
    assert len(drift_notes) == 3
    for note in drift_notes:
        assert "CORREDORES_CAPV" in note
    assert len(result.document["layers"]) == 3


def test_rewrite_style_drops_sprite_terrain_sky_projection_with_notes():
    style = minimal_vector_style()
    style["sprite"] = "https://example.com/sprites/v4/light"
    style["terrain"] = {"source": "data", "exaggeration": 1.5}
    style["sky"] = {"sky-color": "#ccc"}
    style["projection"] = {"name": "globe"}
    style["layers"][0]["layout"] = {"icon-image": "restaurant-15"}
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {
        "cat/col": make_tileset_record(
            "cat/col", href=archive_href, vector_layers=make_vector_layers("x")
        )
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    for key in ("sprite", "terrain", "sky", "projection"):
        assert key not in result.document
    assert "sprite dropped" in result.notes
    assert "terrain dropped" in result.notes
    assert "sky dropped" in result.notes
    assert "projection dropped" in result.notes
    # icon-image survives untouched (sprite mirroring is a later task).
    assert result.document["layers"][0]["layout"]["icon-image"] == "restaurant-15"


def test_rewrite_style_drops_an_unknown_top_level_key_without_a_note():
    style = minimal_vector_style()
    style["some_unknown_field"] = "whatever"
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {
        "cat/col": make_tileset_record(
            "cat/col", href=archive_href, vector_layers=make_vector_layers("x")
        )
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert "some_unknown_field" not in result.document
    assert result.notes == []


def test_rewrite_style_rewrites_raster_pmtiles_source_preserving_tile_size():
    # A pure-raster style is accepted (contracts.md §8 ruling), mixed here
    # with a vector base source just to exercise both kinds in one style.
    style = {
        "version": 8,
        "sources": {
            "vectors": {"type": "vector", "url": "pmtiles://../vectors.pmtiles"},
            "imagery": {"type": "raster", "url": "pmtiles://../imagery.pmtiles", "tileSize": 256},
        },
        "layers": [
            {"id": "base", "type": "fill", "source": "vectors", "source-layer": "x"},
            {"id": "imagery", "type": "raster", "source": "imagery"},
        ],
    }
    vector_href = "https://example.com/vectors.pmtiles"
    raster_href = "https://example.com/imagery.pmtiles"
    tilesets = {
        "cat/vectors": make_tileset_record(
            "cat/vectors", href=vector_href, vector_layers=make_vector_layers("x")
        ),
        "cat/imagery": make_tileset_record(
            "cat/imagery", href=raster_href, kind="raster", tile_type="webp"
        ),
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={vector_href: "cat/vectors", raster_href: "cat/imagery"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    rewritten = result.document["sources"]["imagery"]
    assert rewritten["type"] == "raster"
    assert rewritten["tiles"] == [f"{PUBLIC_BASE}/vector/cat/imagery/{{z}}/{{x}}/{{y}}.webp"]
    assert rewritten["tileSize"] == 256


def test_rewrite_style_raster_only_style_is_accepted():
    # contracts.md §8 ruling (fix round 1, item 12): raster-only is allowed.
    style = {
        "version": 8,
        "sources": {"imagery": {"type": "raster", "url": "pmtiles://../imagery.pmtiles"}},
        "layers": [{"id": "imagery", "type": "raster", "source": "imagery"}],
    }
    raster_href = "https://example.com/imagery.pmtiles"
    tilesets = {
        "cat/imagery": make_tileset_record(
            "cat/imagery", href=raster_href, kind="raster", tile_type="png"
        )
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={raster_href: "cat/imagery"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.tileset_ids == ["cat/imagery"]


def test_rewrite_style_attribution_omitted_when_empty():
    style = minimal_vector_style()
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href, attribution=None)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert "attribution" not in result.document["sources"]["data"]


def test_rewrite_style_mismatched_kind_is_removed():
    style = minimal_vector_style()
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {
        "cat/col": make_tileset_record("cat/col", href=archive_href, kind="raster", tile_type="png")
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is True


def test_rewrite_style_malformed_tileset_record_yields_rejected_not_an_exception():
    # Fix round 1, item 11: a malformed previous-manifest record (no
    # "header", or "kind" of the wrong type) must drop the source cleanly.
    style = minimal_vector_style()
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": {"catalog": "cat", "kind": "vector"}}  # no "header" at all
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is True
    assert result.reject_reason == "no layers left"


# ===========================================================================
# top-level field types: center/zoom/bearing/pitch/name, light/transition
# ===========================================================================


def test_rewrite_style_copies_well_typed_top_level_fields():
    style = minimal_vector_style()
    style.update(
        name="x" * 250,
        center=[1.5, -2.5],
        zoom=3,
        bearing=45.0,
        pitch=10,
        light={"anchor": "viewport", "color": "white", "position": [1.5, 90, 80]},
        transition={"duration": 300, "delay": 0},
    )
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    document = result.document
    assert document["name"] == "x" * 200
    assert document["center"] == [1.5, -2.5]
    assert document["zoom"] == 3
    assert document["bearing"] == 45.0
    assert document["pitch"] == 10
    assert document["light"] == {"anchor": "viewport", "color": "white", "position": [1.5, 90, 80]}
    assert document["transition"] == {"duration": 300, "delay": 0}


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("center", ["a", "b"]),
        ("center", [1.0]),
        ("center", float("nan")),
        ("zoom", "not a number"),
        ("zoom", float("inf")),
        ("bearing", None),
        ("pitch", [1, 2]),
        ("name", 12345),
        ("light", "not an object"),
        ("light", {"nested": {"too": "deep"}}),
        ("transition", ["not", "an", "object"]),
    ],
)
def test_rewrite_style_drops_wrong_typed_top_level_fields_without_crashing(field, bad_value):
    style = minimal_vector_style()
    style[field] = bad_value
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert field not in result.document


def test_rewrite_style_layer_is_reduced_to_the_nine_allowed_keys():
    style = minimal_vector_style()
    style["layers"][0]["metadata"] = {"mapbox:group": "whatever"}
    style["layers"][0]["paint-transition"] = {"fill-opacity": {"duration": 500}}
    style["layers"][0]["minzoom"] = 2
    style["layers"][0]["maxzoom"] = 10
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    layer = result.document["layers"][0]
    assert set(layer) <= {
        "id", "type", "source", "source-layer", "minzoom", "maxzoom", "filter", "layout", "paint",
    }
    assert "metadata" not in layer
    assert "paint-transition" not in layer
    assert layer["minzoom"] == 2
    assert layer["maxzoom"] == 10


def test_rewrite_style_background_layer_has_no_source_and_is_kept():
    style = minimal_vector_style()
    background_layer = {"id": "bg", "type": "background", "paint": {"background-color": "#fff"}}
    style["layers"].insert(0, background_layer)
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    ids_present = [layer["id"] for layer in result.document["layers"]]
    assert "bg" in ids_present


# ===========================================================================
# the attribution/backstop interaction (fix round 1, item 4)
# ===========================================================================


def test_rewrite_style_bare_url_attribution_does_not_fail_the_assertion():
    # A tileset whose attribution IS a bare URL must not make the whole
    # style fail the backstop: sources.*.attribution is exempt by position.
    style = minimal_vector_style()
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {
        "cat/col": make_tileset_record(
            "cat/col", href=archive_href, attribution="https://example.org/data-source"
        )
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.document["sources"]["data"]["attribution"] == "https://example.org/data-source"
    assert find_disallowed_urls(result.document) == []


def test_rewrite_style_attribution_html_is_reduced_to_plain_text():
    style = minimal_vector_style()
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {
        "cat/col": make_tileset_record(
            "cat/col", href=archive_href, attribution='<img src=x onerror=alert(1)>Credit'
        )
    }
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert result.document["sources"]["data"]["attribution"] == "Credit"


# ===========================================================================
# rejection: not JSON / not v8 / NaN / recursion depth
# ===========================================================================


def test_parse_and_rewrite_rejects_invalid_json():
    result = parse_and_rewrite(
        b"{not valid json",
        style_url="https://example.com/x.json",
        fallback_archive=None,
        catalog_archives={},
        tilesets={},
    )
    assert result.rejected is True
    assert "JSON" in result.reject_reason


def test_parse_and_rewrite_rejects_wrong_version():
    result = parse_and_rewrite(
        json.dumps({"version": 7, "sources": {}, "layers": []}).encode(),
        style_url="https://example.com/x.json",
        fallback_archive=None,
        catalog_archives={},
        tilesets={},
    )
    assert result.rejected is True
    assert "version" in result.reject_reason.lower()


def test_parse_and_rewrite_rejects_non_object_json():
    result = parse_and_rewrite(
        b"[1, 2, 3]",
        style_url="https://example.com/x.json",
        fallback_archive=None,
        catalog_archives={},
        tilesets={},
    )
    assert result.rejected is True


def test_safe_json_loads_rejects_nan_and_infinity():
    for literal in (b'{"zoom": NaN}', b'{"zoom": Infinity}', b'{"zoom": -Infinity}'):
        value, error = safe_json_loads(literal)
        assert value is None
        assert error is not None


def test_parse_and_rewrite_rejects_a_style_with_a_non_finite_number():
    body = b'{"version": 8, "sources": {}, "layers": [], "zoom": NaN}'
    result = parse_and_rewrite(
        body,
        style_url="https://example.com/x.json",
        fallback_archive=None,
        catalog_archives={},
        tilesets={},
    )
    assert result.rejected is True


def test_safe_json_loads_survives_a_deeply_nested_body_without_recursion_error():
    depth = 5000
    body = (b"[" * depth) + (b"]" * depth)
    value, error = safe_json_loads(body)
    # Whichever way Python's own json module responds to this (a clean
    # RecursionError, or successfully parsing it), this must never raise
    # all the way out, and if it fails it must say so cleanly.
    assert value is not None or error is not None


def test_find_disallowed_urls_depth_limited_walk_does_not_crash():
    # Built directly (not via JSON) to exercise *our* walker's own depth
    # limit, independent of json.loads's.
    node: Any = "https://evil.example/leaf"
    for _ in range(10_000):
        node = [node]
    found = find_disallowed_urls({"layers": [{"paint": {"x": node}}]})
    assert found == ["<document nesting exceeds the depth limit>"]


def test_is_plain_jsonish_raises_too_deep_for_light_shape_check():
    node: Any = "x"
    for _ in range(10_000):
        node = [node]
    with pytest.raises(TooDeepError):
        styles._is_plain_jsonish(node, 0)


# ===========================================================================
# expressions that must NOT be mistaken for URLs
# ===========================================================================


def test_concat_expression_with_colon_like_text_is_not_rejected():
    style = minimal_vector_style()
    style["layers"][0]["layout"] = {"text-field": ["concat", "Name: ", ["get", "name"]]}
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert find_disallowed_urls(result.document) == []


def test_match_expression_with_a_colon_b_is_not_rejected():
    style = minimal_vector_style()
    style["layers"][0]["paint"] = {
        "fill-color": ["match", ["get", "code"], "a:b", "#fff", "#000"]
    }
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    result = rewrite_style(
        style,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is False
    assert find_disallowed_urls(result.document) == []


# ===========================================================================
# find_disallowed_urls: service-URL recognition (finding 1) and the
# normalization backstop (finding 2), each verified against the SERIALIZED
# JSON text, not just the walker's verdict.
# ===========================================================================


@pytest.mark.parametrize(
    "fake_service_url",
    [
        "https://tiles.portolan-sdi.org.evil.example/pwn.json",
        "https://tiles.portolan-sdi.org@evil.example/x.pbf",
        "https://tiles.portolan-sdi.org:8443/x.pbf",
        "https://tiles.portolan-sdi.orgevil/x",
    ],
)
def test_find_disallowed_urls_catches_service_host_lookalikes(fake_service_url):
    document = {"layers": [{"paint": {"icon-image": fake_service_url}}]}
    assert find_disallowed_urls(document) == [fake_service_url]


def test_find_disallowed_urls_accepts_a_genuine_service_url():
    genuine = f"{PUBLIC_BASE}/vector/cat/col/{{z}}/{{x}}/{{y}}.mvt"
    document = {"sources": {"data": {"tiles": [genuine]}}}
    assert find_disallowed_urls(document) == []


@pytest.mark.parametrize(
    "hostile",
    [
        " https://evil.example/x.png",
        "\thttps://evil.example/x.png",
        "\nhttps://evil.example/x.png",
        "https:\\\\evil.example/x.png",
        "http:/evil.example/x",
        "javascript:alert(1)",
        "blob:https://evil.example/x",
        "ftp://evil.example/x",
        "ws://evil.example/x",
        "wss://evil.example/x",
    ],
)
def test_find_disallowed_urls_catches_backstop_evasion_variants(hostile):
    document = {"layers": [{"paint": {"icon-image": hostile}}]}
    found = find_disallowed_urls(document)
    assert found == [hostile]


@pytest.mark.parametrize(
    "fake_service_url",
    [
        "https://tiles.portolan-sdi.org.evil.example/pwn.json",
        "https://tiles.portolan-sdi.org@evil.example/x.pbf",
        "https://tiles.portolan-sdi.org:8443/x.pbf",
        "https://tiles.portolan-sdi.orgevil/x",
    ],
)
def test_hostile_service_lookalike_never_in_published_json_text(fake_service_url):
    style = minimal_vector_style()
    style["layers"][0]["layout"] = {"text-field": fake_service_url}
    tilesets = single_vector_tileset()
    archive_href = "https://example.com/x.pmtiles"
    result = parse_and_rewrite(
        json.dumps(style).encode(),
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    # The backstop's job is exactly to catch this: it must reject, never
    # publish it believing the lookalike host is the real service.
    assert result.rejected is True
    assert fake_service_url not in serialized(result.document)


@pytest.mark.parametrize(
    "hostile",
    [
        " https://evil.example/x.png",
        "\thttps://evil.example/x.png",
        "https:\\\\evil.example/x.png",
        "http:/evil.example/x",
        "javascript:alert(1)",
    ],
)
def test_hostile_backstop_evasion_never_in_published_json_text(hostile):
    style = minimal_vector_style()
    style["layers"][0]["layout"] = {"text-field": hostile}
    archive_href = "https://example.com/x.pmtiles"
    tilesets = {"cat/col": make_tileset_record("cat/col", href=archive_href)}
    parsed_result = parse_and_rewrite(
        json.dumps(style).encode(),
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert parsed_result.rejected is True
    assert hostile not in serialized(parsed_result.document)


# ===========================================================================
# property-style test: a hostile marker in every representative injection
# point of a valid fixture style never survives into the published JSON text.
# ===========================================================================


def _inject_unknown_top_level(style: dict) -> dict:
    style["xx_backdoor"] = MARKER
    return style


def _inject_name(style: dict) -> dict:
    style["name"] = MARKER
    return style


def _inject_sprite(style: dict) -> dict:
    style["sprite"] = MARKER
    return style


def _inject_terrain(style: dict) -> dict:
    style["terrain"] = {"source": MARKER}
    return style


def _inject_light_string_value(style: dict) -> dict:
    style["light"] = {"anchor": MARKER}
    return style


def _inject_light_bad_shape(style: dict) -> dict:
    style["light"] = {"x": {"nested": MARKER}}
    return style


def _inject_source_attribution(style: dict) -> dict:
    style["sources"]["data"]["attribution"] = MARKER
    return style


def _inject_source_unknown_field(style: dict) -> dict:
    style["sources"]["data"]["backdoor"] = MARKER
    return style


def _inject_layer_filter(style: dict) -> dict:
    style["layers"][0]["filter"] = ["==", ["get", MARKER], 1]
    return style


def _inject_layer_layout(style: dict) -> dict:
    style["layers"][0]["layout"] = {"text-field": MARKER}
    return style


def _inject_layer_paint(style: dict) -> dict:
    style["layers"][0]["paint"] = {"fill-color": MARKER}
    return style


def _inject_layer_unknown_key(style: dict) -> dict:
    style["layers"][0]["metadata"] = {"x": MARKER}
    return style


def _inject_layer_id(style: dict) -> dict:
    style["layers"][0]["id"] = MARKER
    return style


def _inject_layer_source_layer(style: dict) -> dict:
    style["layers"][0]["source-layer"] = MARKER
    return style


INJECTION_POINTS = [
    ("unknown_top_level_key", _inject_unknown_top_level),
    ("name", _inject_name),
    ("sprite", _inject_sprite),
    ("terrain", _inject_terrain),
    ("light_string_value", _inject_light_string_value),
    ("light_bad_shape", _inject_light_bad_shape),
    ("source_attribution", _inject_source_attribution),
    ("source_unknown_field", _inject_source_unknown_field),
    ("layer_filter", _inject_layer_filter),
    ("layer_layout", _inject_layer_layout),
    ("layer_paint", _inject_layer_paint),
    ("layer_unknown_key", _inject_layer_unknown_key),
    ("layer_id", _inject_layer_id),
    ("layer_source_layer", _inject_layer_source_layer),
]


@pytest.mark.parametrize("name,inject", INJECTION_POINTS, ids=[p[0] for p in INJECTION_POINTS])
def test_hostile_marker_never_survives_any_injection_point(name, inject):
    style = minimal_vector_style()
    style = inject(style)
    archive_href = "https://example.com/x.pmtiles"
    tilesets = single_vector_tileset()
    result = parse_and_rewrite(
        json.dumps(style).encode(),
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert MARKER not in serialized(result.document)


# ===========================================================================
# fetch_capped: the streaming cap (task brief, unchanged by fix round 1)
# ===========================================================================


def test_fetch_capped_success():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"version": 8}')

    client = make_client(handler)

    async def run():
        async with client:
            return await _fetch(client)

    result = asyncio.run(run())
    assert result.body == b'{"version": 8}'
    assert result.error is None


def test_fetch_capped_fails_on_non_200():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    client = make_client(handler)

    async def run():
        async with client:
            return await _fetch(client)

    result = asyncio.run(run())
    assert result.body is None
    assert "404" in result.error


def test_fetch_capped_fails_on_redirect_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.com/elsewhere"})

    client = make_client(handler)

    async def run():
        async with client:
            return await _fetch(client)

    result = asyncio.run(run())
    assert result.body is None
    assert "302" in result.error


def test_fetch_capped_aborts_past_the_2mb_cap():
    chunk = b"x" * (256 * 1024)
    chunk_count = 10  # 2.5 MB, over the 2 MB cap

    class _Stream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.iterations = 0

        async def __aiter__(self):
            for _ in range(chunk_count):
                self.iterations += 1
                yield chunk

        async def aclose(self) -> None:
            pass

    stream = _Stream()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    client = make_client(handler)

    async def run():
        async with client:
            return await _fetch(client)

    result = asyncio.run(run())
    assert result.body is None
    assert "2097152" in result.error or "bytes" in result.error
    assert stream.iterations < chunk_count


# ===========================================================================
# resolve_one_style: the three fetch-failure branches, note de-dup
# ===========================================================================


def test_resolve_one_style_success_sets_result_ok():
    body = load_fixture_bytes("bare-relative.json")
    candidate = make_candidate(
        href="https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/styles/default.json",
        asset_key="styles/default",
    )
    archive_href = (
        "https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/"
        "ingurumena/korridore-ekologikoak/CORREDORES_CAPV.pmtiles"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={archive_href: "euskadi/korridoreak"},
                tilesets={
                    "euskadi/korridoreak": make_tileset_record(
                        "euskadi/korridoreak",
                        href=archive_href,
                        vector_layers=make_vector_layers("CORREDORES_CAPV"),
                    )
                },
                previous_styles={},
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "ok"
    assert outcome.style_id == "default"
    assert outcome.style_key == "cat/col/default"
    assert outcome.document is not None


def test_resolve_one_style_fetch_fails_no_previous_record_is_rejected():
    candidate = make_candidate()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets={},
                previous_styles={},
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert "fetch failed" in outcome.notes[0]
    assert outcome.document is None


def test_resolve_one_style_fetch_fails_previous_copy_reemitted():
    candidate = make_candidate()
    previous_document = {"version": 8, "sources": {}, "layers": [], "metadata": {}}
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok_with_notes",
            "notes": ["an old note"],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="ok")}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == candidate.href:
            return httpx.Response(503)
        assert str(request.url) == f"{PUBLIC_BASE}/styles/cat/col/default.json"
        return httpx.Response(200, content=json.dumps(previous_document).encode())

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "ok_with_notes"
    assert outcome.tileset_ids == ["cat/col"]
    assert outcome.document == previous_document
    assert "an old note" in outcome.notes
    assert "fetch failed this run; previous version kept" in outcome.notes
    assert len(calls) == 2


def test_resolve_one_style_fallback_note_is_not_duplicated_across_runs():
    # Fix round 1, item 7: if the previous record's notes already end with
    # the "kept" note (because the previous run also fell back), a further
    # run must not append it again.
    candidate = make_candidate()
    previous_document = {"version": 8, "sources": {}, "layers": [], "metadata": {}}
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": ["fetch failed this run; previous version kept"],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="ok")}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == candidate.href:
            return httpx.Response(503)
        return httpx.Response(200, content=json.dumps(previous_document).encode())

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.notes == ["fetch failed this run; previous version kept"]


def test_resolve_one_style_tileset_no_longer_available_rejected_without_refetch():
    candidate = make_candidate()
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": [],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="unavailable")}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(503)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert outcome.notes == ["tileset no longer available"]
    assert len(calls) == 1


def test_resolve_one_style_both_fetches_fail_is_rejected():
    candidate = make_candidate()
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": [],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="ok")}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert "both fetches failed" in outcome.notes[0]
    assert outcome.document is None


def test_resolve_one_style_previous_copy_failing_the_assertion_is_rejected():
    candidate = make_candidate()
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": [],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="ok")}
    tampered = {"version": 8, "sources": {}, "layers": [], "bad": "https://evil.example/"}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == candidate.href:
            return httpx.Response(503)
        return httpx.Response(200, content=json.dumps(tampered).encode())

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert "both fetches failed" in outcome.notes[0]


def test_resolve_one_style_no_usable_previous_record_when_it_was_itself_rejected():
    candidate = make_candidate()
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": [],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "rejected",
            "notes": ["some old reason"],
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets={},
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert "fetch failed" in outcome.notes[0]


# ===========================================================================
# style ID collisions within one collection (contracts.md §1)
# ===========================================================================


def test_assign_style_ids_no_collision():
    a = make_candidate(asset_key="styles/a")
    b = make_candidate(asset_key="styles/b")
    assigned, notes = assign_style_ids([a, b])
    assert assigned == {"styles/a": "a", "styles/b": "b"}
    assert notes == {}


def test_assign_style_ids_collision_first_by_asset_key_keeps_the_id():
    # "styles/a-b" and "styles/a/b" both sanitize to "a-b"; ordered by asset
    # key, "styles/a-b" sorts first ('-' < '/').
    first = make_candidate(asset_key="styles/a-b")
    second = make_candidate(asset_key="styles/a/b")
    assigned, notes = assign_style_ids([second, first])  # input order shouldn't matter
    assert assigned["styles/a-b"] == "a-b"
    assert assigned["styles/a/b"] == "a-b-2"
    assert "styles/a-b" not in notes
    assert "styles/a/b" in notes
    assert "collision" in notes["styles/a/b"]


def test_assign_style_ids_derives_from_the_asset_key():
    candidate = make_candidate(asset_key="styles/by-type")
    assigned, _ = assign_style_ids([candidate])
    assert assigned["styles/by-type"] == "by-type"


# ===========================================================================
# build_styles: orchestration, concurrency, full.json wiring
# ===========================================================================


async def _build(
    client: httpx.AsyncClient, collections, full: dict, limiter=None
) -> dict[str, bytes]:
    return await build_styles(
        collections=collections, full=full, previous_full=None, client=client, limiter=limiter
    )


def _make_collection(catalog, collection_id, *, tilesets, style_candidates) -> Collection:
    return Collection(
        catalog=catalog,
        id=collection_id,
        href=f"https://example.com/{catalog}/{collection_id}/collection.json",
        title="T",
        description="D",
        license="CC-BY-4.0",
        tilesets=tuple(tilesets),
        styles=tuple(style_candidates),
        raster_assets=(),
        zarr_assets=(),
    )


def test_build_styles_fills_full_styles_and_tileset_styles_list():
    archive_href = "https://example.com/CORREDORES_CAPV.pmtiles"
    tileset_candidate = TilesetCandidate(
        catalog="cat",
        collection_id="col",
        collection_href="https://example.com/col/collection.json",
        href=archive_href,
        default_layers=(),
        title="T",
        description="D",
        license="CC-BY-4.0",
        attribution="Someone",
    )
    style_candidate = make_candidate(href="https://example.com/styles/default.json")
    collection = _make_collection(
        "cat", "col", tilesets=[tileset_candidate], style_candidates=[style_candidate]
    )

    full = {
        "tilesets": {
            "cat/col": make_tileset_record(
                "cat/col",
                href=archive_href,
                status="ok",
                vector_layers=make_vector_layers("CORREDORES_CAPV"),
            ),
        }
    }
    body = load_fixture_bytes("bare-relative.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    client = make_client(handler)

    async def run():
        async with client:
            return await _build(client, [collection], full)

    files = asyncio.run(run())

    assert full["styles"]["cat/col/default"]["result"] in ("ok", "ok_with_notes")
    assert full["tilesets"]["cat/col"]["styles"] == ["default"]
    assert "styles/cat/col/default.json" in files


def test_build_styles_leaves_an_uncrawled_tileset_untouched():
    other_record = make_tileset_record("other/col", catalog="other", collection_id="col")
    other_record["styles"] = ["kept"]
    full = {"tilesets": {"other/col": other_record}}

    async def run():
        transport = httpx.MockTransport(lambda r: httpx.Response(404))
        async with httpx.AsyncClient(transport=transport) as client:
            return await _build(client, [], full)

    asyncio.run(run())
    assert full["tilesets"]["other/col"]["styles"] == ["kept"]


def test_build_styles_two_styles_on_the_same_tileset_both_listed():
    archive_href = "https://example.com/CORREDORES_CAPV.pmtiles"
    tileset_candidate = TilesetCandidate(
        catalog="cat",
        collection_id="col",
        collection_href="https://example.com/col/collection.json",
        href=archive_href,
        default_layers=(),
        title="T",
        description="D",
        license="CC-BY-4.0",
        attribution="Someone",
    )
    style_a = make_candidate(asset_key="styles/a", href="https://example.com/styles/a.json")
    style_b = make_candidate(asset_key="styles/b", href="https://example.com/styles/b.json")
    collection = _make_collection(
        "cat", "col", tilesets=[tileset_candidate], style_candidates=[style_a, style_b]
    )

    tileset_record = make_tileset_record(
        "cat/col",
        href=archive_href,
        status="ok",
        vector_layers=make_vector_layers("CORREDORES_CAPV"),
    )
    full = {"tilesets": {"cat/col": tileset_record}}
    body = load_fixture_bytes("bare-relative.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    client = make_client(handler)

    async def run():
        async with client:
            return await _build(client, [collection], full)

    asyncio.run(run())
    assert full["tilesets"]["cat/col"]["styles"] == ["a", "b"]


def test_build_styles_resolves_candidates_concurrently_under_the_limiter():
    # Mirrors test_probe.py's per-host concurrency test: a slow handler
    # proves more than one style is in flight at once, and that the per-host
    # limit (set low here for test speed) is respected.
    max_seen = {"value": 0}
    current = {"value": 0}
    lock = asyncio.Lock()
    per_host_limit = 2

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        async with lock:
            current["value"] += 1
            max_seen["value"] = max(max_seen["value"], current["value"])
        await asyncio.sleep(0.02)
        async with lock:
            current["value"] -= 1
        return httpx.Response(404)  # every fetch fails; only concurrency matters here

    style_candidates = [
        make_candidate(asset_key=f"styles/{i}", href=f"https://example.com/styles/{i}.json")
        for i in range(6)
    ]
    collection = _make_collection("cat", "col", tilesets=[], style_candidates=style_candidates)
    full = {"tilesets": {}}

    async def run():
        transport = httpx.MockTransport(slow_handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            limiter = styles.Limiter(per_host=per_host_limit, overall=64)
            return await _build(client, [collection], full, limiter=limiter)

    asyncio.run(run())
    assert 1 < max_seen["value"] <= per_host_limit


def test_build_styles_result_order_is_independent_of_completion_order():
    # Fix round 1, item 8: results are collected in a fixed order even
    # though handlers finish out of order (first request answered last).
    order: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "0.json":
            await asyncio.sleep(0.05)
        order.append(name)
        return httpx.Response(404)

    style_candidates = [
        make_candidate(asset_key=f"styles/{i}", href=f"https://example.com/styles/{i}.json")
        for i in range(3)
    ]
    collection = _make_collection("cat", "col", tilesets=[], style_candidates=style_candidates)
    full = {"tilesets": {}}

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            return await _build(client, [collection], full)

    asyncio.run(run())
    # The slow one (0.json) finishes last on the wire...
    assert order[-1] == "0.json"
    # ...but full["styles"] still has an entry for every candidate, keyed by
    # style key, regardless of completion order.
    assert set(full["styles"]) == {"cat/col/0", "cat/col/1", "cat/col/2"}


# ===========================================================================
# Fix round 2 (re-review): float overflow, object-key backstop, URL/exception
# safety.
# ===========================================================================


# --- finding 1: non-finite numbers (NaN/Infinity, and overflow literals) ---


@pytest.mark.parametrize("literal", [b"1e999", b"-1e999", b"1E400"])
def test_safe_json_loads_rejects_float_overflow_literals(literal):
    value, error = safe_json_loads(b'{"zoom": %s}' % literal)
    assert value is None
    assert error is not None
    assert "non-finite" in error.lower()


def _style_bytes_with_literal(position: str, literal: bytes) -> bytes:
    base_source = b'"data":{"type":"vector","url":"pmtiles://../x.pmtiles"}'
    base_layer_open = b'{"id":"a","type":"fill","source":"data","source-layer":"x"'
    if position == "paint":
        layer = base_layer_open + b',"paint":{"fill-opacity":' + literal + b"}}"
    elif position == "layout":
        layer = base_layer_open + b',"layout":{"text-size":' + literal + b"}}"
    elif position == "filter":
        layer = base_layer_open + b',"filter":["==",["get","v"],' + literal + b"]}"
    elif position == "minzoom":
        layer = base_layer_open + b',"minzoom":' + literal + b"}"
    else:
        raise ValueError(position)
    return b'{"version":8,"sources":{' + base_source + b'},"layers":[' + layer + b"]}"


@pytest.mark.parametrize("literal", [b"1e999", b"-1e999", b"1E400"])
@pytest.mark.parametrize("position", ["paint", "layout", "filter", "minzoom"])
def test_parse_and_rewrite_rejects_overflow_literal_anywhere(position, literal):
    body = _style_bytes_with_literal(position, literal)
    archive_href = "https://example.com/x.pmtiles"
    tilesets = single_vector_tileset()
    result = parse_and_rewrite(
        body,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is True


@pytest.mark.parametrize("literal", [b"1e999", b"-1e999", b"1E400"])
def test_parse_and_rewrite_rejects_overflow_literal_in_center(literal):
    body = (
        b'{"version":8,"center":[' + literal + b',0],'
        b'"sources":{"data":{"type":"vector","url":"pmtiles://../x.pmtiles"}},'
        b'"layers":[{"id":"a","type":"fill","source":"data","source-layer":"x"}]}'
    )
    archive_href = "https://example.com/x.pmtiles"
    tilesets = single_vector_tileset()
    result = parse_and_rewrite(
        body,
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    # The overflow is caught at JSON-parse time (safe_json_loads's
    # parse_float hook), before the document even exists as a Python
    # object, so the whole style is rejected -- inf/-inf never reaches
    # _copy_top_level's type check, let alone the published document.
    assert result.rejected is True


@pytest.mark.parametrize("literal", [b"1e999", b"-1e999", b"1E400"])
def test_resolve_one_style_previous_copy_overflow_literal_rejected(literal):
    candidate = make_candidate()
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": [],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="ok")}
    tampered = b'{"version":8,"sources":{},"layers":[],"metadata":{},"zoom":' + literal + b"}"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == candidate.href:
            return httpx.Response(503)
        return httpx.Response(200, content=tampered)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"


def test_build_styles_continues_after_one_style_has_an_overflow_literal():
    archive_href = "https://example.com/CORREDORES_CAPV.pmtiles"
    tileset_candidate = TilesetCandidate(
        catalog="cat",
        collection_id="col",
        collection_href="https://example.com/col/collection.json",
        href=archive_href,
        default_layers=(),
        title="T",
        description="D",
        license="CC-BY-4.0",
        attribution="Someone",
    )
    good_candidate = make_candidate(asset_key="styles/good", href="https://example.com/styles/good.json")
    bad_candidate = make_candidate(asset_key="styles/bad", href="https://example.com/styles/bad.json")
    collection = _make_collection(
        "cat", "col", tilesets=[tileset_candidate], style_candidates=[good_candidate, bad_candidate]
    )
    good_body = load_fixture_bytes("bare-relative.json")
    bad_body = (
        b'{"version":8,"sources":{"data":{"type":"vector","url":"pmtiles://../x.pmtiles"}},'
        b'"layers":[{"id":"a","type":"fill","source":"data","source-layer":"x",'
        b'"paint":{"fill-opacity":1e999}}]}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/good.json"):
            return httpx.Response(200, content=good_body)
        return httpx.Response(200, content=bad_body)

    full = {
        "tilesets": {
            "cat/col": make_tileset_record(
                "cat/col",
                href=archive_href,
                status="ok",
                vector_layers=make_vector_layers("CORREDORES_CAPV"),
            )
        }
    }
    client = make_client(handler)

    async def run():
        async with client:
            return await _build(client, [collection], full)

    files = asyncio.run(run())
    assert full["styles"]["cat/col/good"]["result"] in ("ok", "ok_with_notes")
    assert full["styles"]["cat/col/bad"]["result"] == "rejected"
    assert any("non-finite" in note.lower() for note in full["styles"]["cat/col/bad"]["notes"])
    assert "styles/cat/col/good.json" in files
    assert "styles/cat/col/bad.json" not in files


def test_serialize_style_rejects_non_finite_as_an_independent_second_guard():
    # Fix round 2, item 1: even if a non-finite float somehow reached this
    # point (bypassing the parse-time guard above), the final json.dumps
    # step must reject it, not crash the whole run.
    document = {"version": 8, "sources": {}, "layers": [], "zoom": float("inf")}
    body, error = styles._serialize_style(document)
    assert body is None
    assert error is not None


def test_serialize_style_rejects_a_document_over_2mb():
    huge_filter = ["in", "x", *(["pad"] * 400_000)]
    document = {
        "version": 8,
        "sources": {},
        "layers": [{"id": "a", "type": "fill", "filter": huge_filter}],
    }
    body, error = styles._serialize_style(document)
    assert body is None
    assert error is not None


def test_serialize_style_accepts_a_normal_document():
    document = {"version": 8, "sources": {}, "layers": [], "metadata": {}}
    body, error = styles._serialize_style(document)
    assert error is None
    assert body is not None
    assert json.loads(body) == document


# --- finding 2: the backstop walks object keys too --------------------------


def test_find_disallowed_urls_catches_disallowed_source_key():
    document = {"sources": {"https://evil.example/pwn.json": {"type": "vector"}}}
    assert find_disallowed_urls(document) == ["https://evil.example/pwn.json"]


def test_find_disallowed_urls_catches_disallowed_light_key():
    document = {"light": {"https://evil.example/l": "white"}}
    assert find_disallowed_urls(document) == ["https://evil.example/l"]


def test_find_disallowed_urls_catches_disallowed_paint_key():
    document = {"layers": [{"paint": {"javascript:alert(1)": "x"}}]}
    assert find_disallowed_urls(document) == ["javascript:alert(1)"]


def test_find_disallowed_urls_catches_disallowed_nested_paint_key():
    document = {"layers": [{"paint": {"fill-color": {"//evil.example/n": "red"}}}]}
    assert find_disallowed_urls(document) == ["//evil.example/n"]


def test_find_disallowed_urls_catches_disallowed_filter_object_key():
    document = {"layers": [{"filter": {"https://evil.example/f": True}}]}
    assert find_disallowed_urls(document) == ["https://evil.example/f"]


def test_find_disallowed_urls_rejects_a_key_longer_than_200_characters():
    document = {"light": {"x" * 201: "white"}}
    assert find_disallowed_urls(document) == ["<object key longer than 200 characters>"]


def test_find_disallowed_urls_accepts_a_key_of_exactly_200_characters():
    document = {"light": {"x" * 200: "white"}}
    assert find_disallowed_urls(document) == []


def test_find_disallowed_urls_a_huge_key_is_rejected_cheaply_and_boundedly():
    document = {"layers": [{"paint": {"k" * (500 * 1024): "red"}}]}
    found = find_disallowed_urls(document)
    assert found == ["<object key longer than 200 characters>"]


def test_find_disallowed_urls_attribution_exemption_is_values_only_not_keys():
    # The exemption is for the VALUE at sources.*.attribution; a key that
    # happens to be the literal string "attribution" somewhere else (not a
    # source dict) is not exempt, though here it isn't disallowed either --
    # what IS disallowed is the sibling VALUE, which must still be caught.
    document = {"layers": [{"paint": {"attribution": "https://evil.example/not-really-exempt"}}]}
    assert find_disallowed_urls(document) == ["https://evil.example/not-really-exempt"]


def test_find_disallowed_urls_exempted_source_attribution_value_still_checks_its_key():
    # The source's own "attribution" key is the literal word "attribution"
    # (never disallowed) -- the exemption is about not walking the VALUE.
    document = {"sources": {"data": {"attribution": "https://ok.example/exempt-value"}}}
    assert find_disallowed_urls(document) == []


def test_hostile_250_char_key_rejects_the_whole_style():
    style = minimal_vector_style()
    style["layers"][0]["paint"] = {"x" * 250: "red"}
    tilesets = single_vector_tileset()
    archive_href = "https://example.com/x.pmtiles"
    result = parse_and_rewrite(
        json.dumps(style).encode(),
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert result.rejected is True


def _inject_source_key(style: dict) -> dict:
    style["sources"] = {MARKER: style["sources"].pop("data")}
    style["layers"][0]["source"] = MARKER
    return style


def _inject_light_key(style: dict) -> dict:
    style["light"] = {MARKER: "white"}
    return style


def _inject_paint_key(style: dict) -> dict:
    style["layers"][0]["paint"] = {MARKER: "red"}
    return style


def _inject_nested_paint_key(style: dict) -> dict:
    style["layers"][0]["paint"] = {"fill-color": {MARKER: "red"}}
    return style


def _inject_filter_key(style: dict) -> dict:
    style["layers"][0]["filter"] = {MARKER: True}
    return style


KEY_INJECTION_POINTS = [
    ("source_key", _inject_source_key),
    ("light_key", _inject_light_key),
    ("paint_key", _inject_paint_key),
    ("nested_paint_key", _inject_nested_paint_key),
    ("filter_key", _inject_filter_key),
]


_KEY_INJECTION_IDS = [point[0] for point in KEY_INJECTION_POINTS]


@pytest.mark.parametrize("name,inject", KEY_INJECTION_POINTS, ids=_KEY_INJECTION_IDS)
def test_hostile_marker_as_object_key_never_survives(name, inject):
    style = minimal_vector_style()
    style = inject(style)
    tilesets = single_vector_tileset()
    archive_href = "https://example.com/x.pmtiles"
    result = parse_and_rewrite(
        json.dumps(style).encode(),
        style_url="https://example.com/styles/x.json",
        fallback_archive=None,
        catalog_archives={archive_href: "cat/col"},
        tilesets=tilesets,
    )
    assert MARKER not in serialized(result.document)
    assert result.rejected is True


# --- finding 3: the style's own URL, and exception safety -------------------


@pytest.mark.parametrize(
    "bad_url,expected_phrase",
    [
        ("http://example.com/styles/x.json", "not https"),
        ("ftp://example.com/styles/x.json", "not https"),
        ("http://[bad", "malformed"),
        ("https://", "malformed"),
    ],
)
def test_resolve_one_style_rejects_a_non_https_or_malformed_style_url(bad_url, expected_phrase):
    candidate = make_candidate(href=bad_url)

    async def run():
        # A real client, never a mock: if this tried to connect at all, it
        # would fail very differently (or hang) -- proving rejection
        # happens before any fetch is attempted.
        async with httpx.AsyncClient(follow_redirects=False) as client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets={},
                previous_styles={},
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert expected_phrase in outcome.notes[0].lower()


@pytest.mark.parametrize("bad_href", ["http://xn--/x.json", "http://[bad"])
def test_resolve_one_style_malformed_href_rejected_before_any_network_attempt(bad_href):
    candidate = make_candidate(href=bad_href)

    async def run():
        async with httpx.AsyncClient(follow_redirects=False) as client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets={},
                previous_styles={},
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert outcome.document is None


def test_fetch_capped_converts_any_exception_not_just_httpx_errors():
    class _BrokenClient:
        def stream(self, *args, **kwargs):
            raise ValueError("boom, not an httpx.HTTPError")

    async def run():
        broken = _BrokenClient()
        return await fetch_capped(broken, "https://example.com/x.json", limiter=styles.Limiter())

    result = asyncio.run(run())
    assert result.body is None
    assert result.error is not None


def test_resolve_one_style_internal_error_is_caught_without_the_message(monkeypatch):
    candidate = make_candidate()

    def _boom(*args, **kwargs):
        raise RuntimeError("secret publisher text")

    monkeypatch.setattr(styles, "parse_and_rewrite", _boom)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"version": 8}')

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets={},
                previous_styles={},
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert outcome.notes == ["internal error: RuntimeError"]
    assert "secret" not in " ".join(outcome.notes)


def test_resolve_one_style_lets_cancelled_error_propagate(monkeypatch):
    candidate = make_candidate()

    def _boom(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(styles, "parse_and_rewrite", _boom)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"version": 8}')

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets={},
                previous_styles={},
                client=client,
                limiter=styles.Limiter(),
            )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())


def test_build_styles_converts_a_stray_exception_from_resolve_one_style(monkeypatch):
    archive_href = "https://example.com/x.pmtiles"
    tileset_candidate = TilesetCandidate(
        catalog="cat",
        collection_id="col",
        collection_href="https://example.com/col/collection.json",
        href=archive_href,
        default_layers=(),
        title="T",
        description="D",
        license="CC-BY-4.0",
        attribution="Someone",
    )
    style_candidate = make_candidate()
    collection = _make_collection(
        "cat", "col", tilesets=[tileset_candidate], style_candidates=[style_candidate]
    )
    full = {"tilesets": {"cat/col": make_tileset_record("cat/col", href=archive_href, status="ok")}}

    async def _boom(*args, **kwargs):
        raise RuntimeError("should never reach the published record")

    monkeypatch.setattr(styles, "resolve_one_style", _boom)

    async def run():
        transport = httpx.MockTransport(lambda r: httpx.Response(404))
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            return await _build(client, [collection], full)

    files = asyncio.run(run())
    assert files == {}
    record = full["styles"]["cat/col/default"]
    assert record["result"] == "rejected"
    assert record["notes"] == ["internal error: RuntimeError"]


# --- finding 5: the previous-copy fallback must be a real style object -----


@pytest.mark.parametrize(
    "tampered",
    [
        b"[1, 2, 3]",
        b'{"version": 7, "sources": {}, "layers": []}',
        b'{"version": 8, "layers": []}',
        b'{"version": 8, "sources": {}}',
        b'{"version": 8, "sources": "not-a-dict", "layers": []}',
        b'{"version": 8, "sources": {}, "layers": "not-a-list"}',
    ],
)
def test_resolve_one_style_previous_copy_must_be_a_valid_style_object(tampered):
    candidate = make_candidate()
    previous_styles = {
        "cat/col/default": {
            "tileset_ids": ["cat/col"],
            "source_href": candidate.href,
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": [],
        }
    }
    tilesets = {"cat/col": make_tileset_record("cat/col", status="ok")}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == candidate.href:
            return httpx.Response(503)
        return httpx.Response(200, content=tampered)

    client = make_client(handler)

    async def run():
        async with client:
            return await resolve_one_style(
                candidate,
                style_id="default",
                fallback_archive=None,
                catalog_archives={},
                tilesets=tilesets,
                previous_styles=previous_styles,
                client=client,
                limiter=styles.Limiter(),
            )

    outcome = asyncio.run(run())
    assert outcome.result == "rejected"
    assert "both fetches failed" in outcome.notes[0]


# --- finding 4: notes are de-duplicated as a whole --------------------------


def test_dedupe_notes_removes_duplicates_preserving_order():
    assert styles._dedupe_notes(["a", "b", "a", "c", "b"]) == ["a", "b", "c"]


def test_build_styles_dedupes_a_collision_note_already_present_in_outcome_notes(monkeypatch):
    archive_href = "https://example.com/x.pmtiles"
    tileset_candidate = TilesetCandidate(
        catalog="cat",
        collection_id="col",
        collection_href="https://example.com/col/collection.json",
        href=archive_href,
        default_layers=(),
        title="T",
        description="D",
        license="CC-BY-4.0",
        attribution="Someone",
    )
    first = make_candidate(asset_key="styles/a-b", href="https://example.com/styles/a-b.json")
    second = make_candidate(asset_key="styles/a/b", href="https://example.com/styles/a-slash-b.json")
    collection = _make_collection(
        "cat", "col", tilesets=[tileset_candidate], style_candidates=[first, second]
    )
    full = {"tilesets": {"cat/col": make_tileset_record("cat/col", href=archive_href, status="ok")}}

    collision_note = "style ID collision: wanted 'a-b', assigned 'a-b-2'"

    async def fake_resolve(candidate, *, style_id, **kwargs):
        notes = ["fetch failed: boom"]
        if style_id == "a-b-2":
            # As if a prior run already combined and stored this.
            notes = [collision_note, "fetch failed: boom"]
        return styles.StyleOutcome(
            style_id=style_id,
            style_key=f"cat/col/{style_id}",
            result="rejected",
            notes=notes,
            tileset_ids=[],
            document=None,
        )

    monkeypatch.setattr(styles, "resolve_one_style", fake_resolve)

    async def run():
        transport = httpx.MockTransport(lambda r: httpx.Response(404))
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            return await _build(client, [collection], full)

    asyncio.run(run())
    notes = full["styles"]["cat/col/a-b-2"]["notes"]
    assert notes.count(collision_note) == 1


# --- shared tile-extension map (review fix round 1, item 5) -----------------


def test_tile_extensions_is_the_one_shared_map_from_pmtiles():
    from portolan_tiles_sync import pmtiles

    assert styles._TILE_EXTENSIONS is pmtiles.TILE_EXTENSIONS
