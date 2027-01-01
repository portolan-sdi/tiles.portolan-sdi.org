"""Unit and build-level tests for task-17: opt-in item-level COG mosaics
(``docs/contracts.md`` §6/§8/§17/§18).

Offline only (global-constraints.md): every items table this module reads
is a tiny local parquet file written with ``duckdb`` directly (the real
schema shape measured live against ``copernicus-dem/glo-30-2024-1``,
``glc-fcs30d`` and ``gwl-fcs30d``'s own ``items.parquet`` tables: an
``id`` column, a ``bbox`` struct of ``xmin``/``ymin``/``xmax``/``ymax``,
and an ``assets`` struct keyed by asset name, each holding at least
``href``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin as _urljoin

import duckdb
import httpx
import jsonschema
import pytest
from _raster_fixtures import build_cog_bytes

from portolan_tiles_sync import manifest, models, mosaics
from portolan_tiles_sync.probe import _WEB_MERCATOR_CIRCUMFERENCE_M
from portolan_tiles_sync.rasters import MAX_STEPS_PER_RASTER

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _all_hrefs(document: dict) -> set[str]:
    """Every href any quadkey in ``document["tiles"]`` resolves to, via
    ``document["items"]`` (``mosaics.mosaic_for``'s own index-referencing
    shape -- see its module docstring for why ``tiles`` holds indices,
    not hrefs, directly)."""
    items = document["items"]
    return {items[index] for indices in document["tiles"].values() for index in indices}


#: The resolution columns ``mosaics.mosaic_for`` reads when a mirror
#: carries them (#36 G3), with the DuckDB type each has in a real
#: stac-geoparquet mirror (measured live against
#: ``gwl-fcs30d``/``nthh-data-publications/naip``).
_RESOLUTION_COLUMN_TYPES = {
    "gsd": "DOUBLE",
    "proj:transform": "DOUBLE[]",
    "proj:code": "VARCHAR",
}


def _sql_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_sql_literal(item) for item in value) + "]"
    return repr(value)


#: The DuckDB type a stac-geoparquet mirror's
#: ``datetime``/``start_datetime``/``end_datetime`` columns read back as:
#: stac-geoparquet writes them as ``timestamp[us, tz=UTC]``, which is a
#: TIMESTAMPTZ here -- the type whose aggregates need
#: ``temporal.classify``'s ``CAST(... AS VARCHAR)``.
_TEMPORAL_COLUMN_TYPE = "TIMESTAMP WITH TIME ZONE"


def _write_items_parquet(
    path: Path,
    rows: list[dict],
    *,
    resolution_columns: tuple[str, ...] = (),
    temporal_columns: tuple[str, ...] = (),
    extra_columns: Mapping[str, str] | None = None,
) -> None:
    """``rows`` -- each ``{"id": ..., "bbox": (xmin, ymin, xmax, ymax),
    "assets": {key: href_or_None, ...}}`` -- written as a parquet file
    shaped like a real registry items table (measured live, see module
    docstring).

    A row's ``"bbox"`` may be ``None`` for a NULL bbox struct -- the shape
    a row that no mosaic can place has, and the one
    ``mosaics.step_labels`` has to recognise as a step with nothing in it.

    ``resolution_columns`` (#36 G3) names which of
    ``gsd``/``proj:transform``/``proj:code`` the table carries at all --
    a real mirror carries some subset, never all three by default (a
    column absent from the table is exactly what ``mosaics.
    _present_columns`` has to detect, since naming it in the scan's own
    SELECT would fail the whole scan). Each row may then carry that key,
    or omit it for a NULL.

    ``temporal_columns`` names which of ``temporal.TEMPORAL_COLUMNS`` the
    table carries, on the same opt-in terms and for the same reason --
    a collection with no time axis at all has none of them, which is
    what ``temporal.classify`` has to detect. Each row may carry that key
    as an ISO 8601 string (cast to the column's timestamp type on
    insert), or omit it for a NULL.

    ``extra_columns`` is any further ``{name: DuckDB type}`` the table
    carries -- a publisher's own partition-key column
    (``{"quarter": "VARCHAR"}``), which no constant here can enumerate
    because the publisher names it."""
    asset_keys = sorted({key for row in rows for key in row["assets"]})
    asset_fields = ", ".join(f"{key} STRUCT(href VARCHAR)" for key in asset_keys)
    declared = [(name, _RESOLUTION_COLUMN_TYPES[name]) for name in resolution_columns]
    declared += [(name, _TEMPORAL_COLUMN_TYPE) for name in temporal_columns]
    declared += list((extra_columns or {}).items())
    extra_fields = "".join(f', "{name}" {type_}' for name, type_ in declared)
    connection = duckdb.connect()
    connection.execute(
        f"""
        CREATE TABLE items (
            id VARCHAR,
            bbox STRUCT(xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE),
            assets STRUCT({asset_fields}){extra_fields}
        )
        """
    )
    for row in rows:
        if row["bbox"] is None:
            bbox_value = "NULL"
        else:
            xmin, ymin, xmax, ymax = row["bbox"]
            bbox_value = f"{{xmin: {xmin}, ymin: {ymin}, xmax: {xmax}, ymax: {ymax}}}"
        asset_values = ", ".join(
            f"{key}: " + (f"{{href: '{row['assets'][key]}'}}" if row["assets"][key] else "NULL")
            for key in asset_keys
        )
        extra_values = "".join(f", {_sql_literal(row.get(name))}" for name, _ in declared)
        connection.execute(
            f"INSERT INTO items VALUES (?, {bbox_value}, {{{asset_values}}}{extra_values})",
            [row["id"]],
        )
    connection.execute(f"COPY items TO '{path.as_posix()}' (FORMAT PARQUET)")


# ---------------------------------------------------------------------------
# items_asset_href / collection_bbox
# ---------------------------------------------------------------------------


def test_items_asset_href_prefers_geoparquet_items_then_items_then_quads():
    original = {
        "assets": {
            "quads": {"href": "https://example.com/quads.parquet"},
            "items": {"href": "https://example.com/items.parquet"},
            "geoparquet-items": {"href": "https://example.com/geoparquet-items.parquet"},
        }
    }
    assert mosaics.items_asset_href(original) == "https://example.com/geoparquet-items.parquet"
    del original["assets"]["geoparquet-items"]
    assert mosaics.items_asset_href(original) == "https://example.com/items.parquet"
    del original["assets"]["items"]
    assert mosaics.items_asset_href(original) == "https://example.com/quads.parquet"


def test_items_asset_href_returns_none_when_no_known_key():
    assert mosaics.items_asset_href({"assets": {"overview": {"href": "x"}}}) is None
    assert mosaics.items_asset_href({}) is None


# ---------------------------------------------------------------------------
# items_asset_href: role first, key only as the fallback (#36 G2a)
# ---------------------------------------------------------------------------


def _mirror_asset(href: str) -> dict:
    """``portolan-spec`` formats.md's own "Item mirror" shape -- the one
    st-louis-naip's collections already carry, unchanged."""
    return {
        "href": href,
        "type": "application/vnd.apache.parquet",
        "roles": ["collection-mirror"],
    }


def test_items_asset_href_resolves_the_collection_mirror_role_first():
    # The whole point of G2a's first bullet: a conformant mirror is found
    # by its ROLE and TYPE, whatever its key -- "mirror" is in none of
    # ITEMS_ASSET_KEYS, so the pre-#39 key-only lookup found nothing here.
    original = {"assets": {"mirror": _mirror_asset("https://example.com/mirror.parquet")}}
    assert mosaics.items_asset_href(original) == "https://example.com/mirror.parquet"


def test_items_asset_href_role_beats_a_known_key_without_the_role():
    original = {
        "assets": {
            "items": {"href": "https://example.com/stale-items.parquet"},
            "mirror": _mirror_asset("https://example.com/mirror.parquet"),
        }
    }
    assert mosaics.items_asset_href(original) == "https://example.com/mirror.parquet"


def test_items_asset_href_role_match_needs_the_parquet_type():
    # Role alone is not enough: a "collection-mirror"-roled JSON or
    # ndjson mirror is not something duckdb's read_parquet can scan.
    original = {
        "assets": {
            "mirror": {
                "href": "https://example.com/mirror.ndjson",
                "type": "application/x-ndjson",
                "roles": ["collection-mirror"],
            }
        }
    }
    assert mosaics.items_asset_href(original) is None


def test_items_asset_href_role_match_ignores_media_type_parameters():
    original = {
        "assets": {
            "mirror": {
                "href": "https://example.com/mirror.parquet",
                "type": "application/vnd.apache.parquet; version=2.6",
                "roles": ["collection-mirror"],
            }
        }
    }
    assert mosaics.items_asset_href(original) == "https://example.com/mirror.parquet"


def test_items_asset_href_falls_back_to_the_key_lookup():
    # nthh-data-publications/naip's own real shape (measured for #36): the
    # mirror is keyed "quads" and carries no collection-mirror role at
    # all, so dropping the key fallback would un-mosaic it.
    original = {"assets": {"quads": {"href": "https://example.com/naip.parquet"}}}
    assert mosaics.items_asset_href(original) == "https://example.com/naip.parquet"


def test_items_asset_href_orders_several_conformant_mirrors_deterministically():
    original = {
        "assets": {
            "zzz-mirror": _mirror_asset("https://example.com/zzz.parquet"),
            "items": _mirror_asset("https://example.com/items.parquet"),
            "aaa-mirror": _mirror_asset("https://example.com/aaa.parquet"),
        }
    }
    # ITEMS_ASSET_KEYS' own priority first ("items" is in it), then the
    # key itself -- never the dict's own insertion order.
    assert mosaics.items_asset_href(original) == "https://example.com/items.parquet"
    del original["assets"]["items"]
    assert mosaics.items_asset_href(original) == "https://example.com/aaa.parquet"


# ---------------------------------------------------------------------------
# candidates_for: auto-detection from the collection's own metadata (G2a)
# ---------------------------------------------------------------------------

COG_TYPE = "image/tiff; application=geotiff; profile=cloud-optimized"


def _naip_like_original(items_href: str = "https://example.com/items.parquet") -> dict:
    """``st-louis-naip``'s own measured shape: a conformant item mirror,
    two COG ``item_assets`` (4-band ``data``, 3-band ``visual``), one
    non-COG thumbnail, and NO ``renders`` block anywhere."""
    return {
        "assets": {"geoparquet-items": _mirror_asset(items_href)},
        "item_assets": {
            "data": {"type": COG_TYPE, "roles": ["data"]},
            "visual": {"type": COG_TYPE, "roles": ["visual"]},
            "thumbnail": {"type": "image/png", "roles": ["thumbnail"]},
        },
    }


def test_candidates_for_crosses_the_mirror_with_every_cog_item_asset():
    candidates = mosaics.candidates_for(_naip_like_original())
    assert [c.asset_key for c in candidates] == ["data", "visual"]
    assert {c.items_href for c in candidates} == {"https://example.com/items.parquet"}


def test_candidates_for_is_empty_without_a_mirror():
    original = _naip_like_original()
    del original["assets"]
    assert mosaics.candidates_for(original) == []


def test_candidates_for_is_empty_without_cog_item_assets():
    original = _naip_like_original()
    original["item_assets"] = {"thumbnail": {"type": "image/png"}}
    assert mosaics.candidates_for(original) == []
    # An item_assets entry with no type at all is not guessed at either --
    # glc-fcs30d/gwl-fcs30d's own "data" entry (classification classes,
    # no media type) stays override-driven.
    original["item_assets"] = {"data": {"classification:classes": []}}
    assert mosaics.candidates_for(original) == []


def test_candidates_for_is_empty_for_an_ordinary_vector_collection():
    vector = {"assets": {"data": {"href": "https://example.com/x.parquet"}}}
    assert mosaics.candidates_for(vector) == []
    assert mosaics.candidates_for({}) == []


# ---------------------------------------------------------------------------
# band_group_segment: synthesize and guard the band-group id segment (task 2)
# ---------------------------------------------------------------------------


def test_a_band_group_segment_joins_the_keys_in_order_and_keeps_case():
    segment, warnings = mosaics.band_group_segment(
        ("B04", "B03", "B02"), {"B02", "B03", "B04", "B08"}
    )
    assert (segment, warnings) == ("B04-B03-B02", [])


def test_a_group_of_one_keeps_the_existing_single_asset_segment():
    # The 101 global-data mosaics depend on this being byte-identical.
    assert mosaics.band_group_segment(("B04",), {"B04"})[0] == "B04"


def test_a_segment_colliding_with_a_real_item_asset_key_is_dropped_never_renamed():
    segment, warnings = mosaics.band_group_segment(("B04", "B03"), {"B04", "B03", "B04-B03"})
    assert segment is None
    assert any("B04-B03" in w for w in warnings)


def test_a_group_whose_join_exceeds_sixty_four_characters_is_dropped():
    keys = tuple(f"BAND{n:02d}" for n in range(12))  # 12 * 7 - 1 = 83 chars
    segment, warnings = mosaics.band_group_segment(keys, set(keys))
    assert segment is None
    assert any("64" in w for w in warnings)


# ---------------------------------------------------------------------------
# item_host_allowlist: #36's "Host safety" paragraph
# ---------------------------------------------------------------------------


def _collection(**kwargs) -> models.Collection:
    base = {
        "catalog": "cat",
        "id": "col",
        "href": "https://collections.example.com/cat/col/collection.json",
        "title": None,
        "description": None,
        "license": None,
        "tilesets": (),
        "styles": (),
        "raster_assets": (),
        "zarr_assets": (),
    }
    return models.Collection(**{**base, **kwargs})


def _catalog(href: str | None) -> models.Catalog:
    return models.Catalog(
        id="cat", title=None, href=href, status="valid", deprecated=False, stac_valid=True
    )


def test_item_host_allowlist_collects_catalog_and_collection_hosts():
    hosts = mosaics.item_host_allowlist(
        [_catalog("https://catalog.example.com/cat/catalog.json")], [_collection()]
    )
    assert hosts == frozenset({"catalog.example.com", "collections.example.com"})


def test_item_host_allowlist_includes_the_collections_own_asset_hosts():
    # The item mirror itself lives in the collection's own "assets", and a
    # publisher whose item COGs sit next to their own mirror therefore
    # needs no override at all.
    mirror = _mirror_asset("https://data.example.org/i.parquet")
    overview = models.AssetRef(key="overview", href="https://cogs.example.org/o.tif", type=None)
    collection = _collection(
        original={"assets": {"geoparquet-items": mirror}},
        raster_assets=(overview,),
    )
    hosts = mosaics.item_host_allowlist([_catalog(None)], [collection])
    # Exact set, not a membership check: ``hosts`` is hostnames, so
    # nothing in it is ever matched as a substring of a URL.
    assert hosts == frozenset(
        {"collections.example.com", "data.example.org", "cogs.example.org"}
    )


def test_item_host_allowlist_ignores_non_https_hrefs():
    collection = _collection(
        href="http://insecure.example.com/collection.json",
        original={"assets": {"items": {"href": "file:///tmp/items.parquet"}}},
    )
    assert mosaics.item_host_allowlist([_catalog(None)], [collection]) == frozenset()


def test_item_host_allowlist_adds_the_overrides_hosts_lowercased():
    hosts = mosaics.item_host_allowlist(
        [], [], extra_hosts=["NAIPeuwest.Blob.Core.Windows.NET", "  ", "other.example"]
    )
    assert hosts == frozenset({"naipeuwest.blob.core.windows.net", "other.example"})


def test_collection_bbox_reads_extent_spatial_bbox():
    original = {"extent": {"spatial": {"bbox": [[-180.0, -85.0, 180.0, 85.0]]}}}
    assert mosaics.collection_bbox(original) == [-180.0, -85.0, 180.0, 85.0]


def test_collection_bbox_none_when_missing_or_malformed():
    assert mosaics.collection_bbox({}) is None
    assert mosaics.collection_bbox({"extent": {"spatial": {"bbox": []}}}) is None
    assert mosaics.collection_bbox({"extent": {"spatial": {}}}) is None


# ---------------------------------------------------------------------------
# mosaic_minzoom: "from the items' resolution"
# ---------------------------------------------------------------------------


def test_mosaic_minzoom_comes_from_the_items_resolution():
    # A 1 degree DEM tile (copernicus-dem's own real shape) lands close to
    # MOSAIC_QUADKEY_ZOOM itself.
    one_degree = mosaics.mosaic_minzoom([0.0, 0.0, 1.0, 1.0])
    assert one_degree == mosaics.MOSAIC_QUADKEY_ZOOM

    # A much smaller item footprint demands a higher floor -- otherwise a
    # coarse tile would need to merge far more items than
    # MAX_MOSAIC_ITEMS_PER_TILE ever allows.
    tiny = mosaics.mosaic_minzoom([0.0, 0.0, 0.01, 0.01])
    assert tiny > one_degree

    # Never below the quadkey index's own zoom, even for a huge item.
    huge = mosaics.mosaic_minzoom([-180.0, -85.0, 180.0, 85.0])
    assert huge == mosaics.MOSAIC_QUADKEY_ZOOM


def test_mosaic_minzoom_floor_kwarg_raises_the_clamp():
    """Task-6 brief: ``floor`` replaces the hardcoded
    ``MOSAIC_QUADKEY_ZOOM`` clamp, defaulting to it so every existing call
    site is unchanged."""
    # Same huge bbox as above, but a record whose own floor is 10 clamps
    # there instead of at the global constant.
    assert mosaics.mosaic_minzoom([-180.0, -85.0, 180.0, 85.0], floor=10) == 10
    # The default is untouched.
    assert (
        mosaics.mosaic_minzoom([-180.0, -85.0, 180.0, 85.0])
        == mosaics.MOSAIC_QUADKEY_ZOOM
    )


# ---------------------------------------------------------------------------
# Task 6: a per-record quadkey floor, threaded through mosaic_for
# ---------------------------------------------------------------------------


def _global_bbox_parquet(path: Path) -> Path:
    """One item whose bbox spans the whole globe -- ``mosaic_minzoom``'s
    own "huge" case (see ``test_mosaic_minzoom_comes_from_the_items_
    resolution`` above): the zoom its own resolution would compute is
    always below any floor this suite uses, so the document's
    ``minzoom`` is decided by the floor alone, never by the bbox math
    this test is not about."""
    items_url = path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (-180.0, -85.0, 180.0, 85.0),
                "assets": {"B04": "https://example.com/a.tif"},
            }
        ],
    )
    return items_url


def test_a_global_bbox_item_serves_from_the_records_own_floor(tmp_path: Path):
    document, _ = mosaics.mosaic_for(
        str(_global_bbox_parquet(tmp_path)), ["B04"], None, quadkey_zoom=10
    )
    assert document is not None
    assert document["quadkey_zoom"] == 10
    assert document["minzoom"] == 10


def test_the_default_floor_is_unchanged_at_eight(tmp_path: Path):
    document, _ = mosaics.mosaic_for(str(_global_bbox_parquet(tmp_path)), ["B04"], None)
    assert document is not None
    assert (document["quadkey_zoom"], document["minzoom"]) == (8, 8)


def test_the_global_constant_is_still_eight():
    # Review Focus 5: nothing about the 101 existing mosaics may move.
    assert mosaics.MOSAIC_QUADKEY_ZOOM == 8


# ---------------------------------------------------------------------------
# #36 G3: the collection's own overview COG, and the GSD-derived maxzoom
# ---------------------------------------------------------------------------


def _overview_asset(href: str, *, roles: list[str] | None = None, type_: str = COG_TYPE) -> dict:
    """``portolan-spec`` formats.md's "Collection overviews" shape -- the
    one ``glc-fcs30d``/``gwl-fcs30d`` already carry, unchanged."""
    return {
        "href": href,
        "type": type_,
        "roles": roles if roles is not None else ["visual", "overview"],
    }


def test_overview_asset_href_resolves_the_overview_role_whatever_the_key():
    # gwl-fcs30d's own real key (measured live 2026-12-14) is
    # "overview-2022", not "overview" -- resolving by key alone would
    # miss the one collection this feature was built against.
    original = {"assets": {"overview-2022": _overview_asset("./overview-2022.tif")}}
    assert mosaics.overview_asset_href(original) == "./overview-2022.tif"


def test_overview_asset_href_needs_both_the_role_and_a_cog_type():
    # A thumbnail roled "overview" is not a COG; a COG with no overview
    # role is some other collection-level asset entirely.
    assert (
        mosaics.overview_asset_href(
            {"assets": {"o": _overview_asset("./o.png", type_="image/png")}}
        )
        is None
    )
    assert (
        mosaics.overview_asset_href({"assets": {"o": _overview_asset("./o.tif", roles=["data"])}})
        is None
    )
    assert mosaics.overview_asset_href({}) is None


def test_overview_asset_href_picks_canonical_key_then_the_greatest_one():
    # Deterministic, never dict order: the spec's own canonical key
    # first, else the lexicographically greatest -- which for the real
    # "overview-{year}" convention is the most recent year.
    original = {
        "assets": {
            "overview-2000": _overview_asset("./old.tif"),
            "overview-2022": _overview_asset("./new.tif"),
        }
    }
    assert mosaics.overview_asset_href(original) == "./new.tif"
    original["assets"]["overview"] = _overview_asset("./canonical.tif")
    assert mosaics.overview_asset_href(original) == "./canonical.tif"


def test_zoom_for_gsd_reproduces_issue_36s_own_naip_table():
    # #36 G3's table, derived there from
    # 156543.03 * cos(38.6) / 2**z <= gsd: 30 cm Missouri NAIP -> z19,
    # 60 cm Illinois NAIP -> z18, and the collection overview's 10 m
    # -> ~z14.
    assert mosaics.zoom_for_gsd(0.3, None, 38.6) == 19
    assert mosaics.zoom_for_gsd(0.6, None, 38.6) == 18
    assert mosaics.zoom_for_gsd(10.0, None, 38.6) == 14


def test_zoom_for_gsd_reads_a_projected_and_a_geographic_crs_alike():
    # proj:transform[0] is in the item's OWN CRS units: 0.000269494...
    # degrees IS 30 m on the equator (gwl-fcs30d's own real value,
    # measured live), and must land on the same zoom as 30 metres does
    # there.
    degrees = mosaics.zoom_for_gsd(_GWL_GSD_DEGREES, "EPSG:4326", 0.0)
    metres = mosaics.zoom_for_gsd(30.0, "EPSG:32633", 0.0)
    assert degrees == metres == 12


def test_a_geographic_gsd_resolves_at_the_same_zoom_at_every_latitude():
    # Review of #40, the bug this pins: a degree of longitude and a
    # WebMercator pixel shrink by the SAME cos(latitude), so a degree
    # pixel width resolves at one latitude-independent zoom --
    # round(log2(360 / (256 * degrees))), derived here from the
    # definition rather than from the function under test.
    expected = round(math.log2(360.0 / (256.0 * _GWL_GSD_DEGREES)))
    assert expected == 12
    for latitude in (0.0, 38.5, 55.8, 66.5, 80.0, -60.0):
        assert mosaics.zoom_for_gsd(_GWL_GSD_DEGREES, "EPSG:4326", latitude) == expected
    # gwl-fcs30d's own northern edge specifically: the first cut of #40
    # answered z11 here, and the engine then 204'd pixels the items
    # genuinely carry.
    assert mosaics.zoom_for_gsd(_GWL_GSD_DEGREES, "EPSG:4326", 66.5) == 12


def test_a_metre_gsd_falls_with_latitude():
    # A WebMercator tile covers less ground at higher latitude, so the
    # same 30 m PROJECTED item is fully resolved earlier there -- the
    # reason this function takes a latitude at all. Expected values
    # derived from the definition: ground resolution at zoom z and
    # latitude phi is circumference * cos(phi) / (256 * 2**z).
    for latitude, expected in ((0.0, 12), (60.0, 11), (80.0, 10)):
        definition = round(
            math.log2(
                _WEB_MERCATOR_CIRCUMFERENCE_M * math.cos(math.radians(latitude)) / (256 * 30.0)
            )
        )
        assert definition == expected, (latitude, definition)
        assert mosaics.zoom_for_gsd(30.0, "EPSG:32633", latitude) == expected
    # Clamped at the slippy-tile limit, never a cos(90) = 0.
    assert mosaics.zoom_for_gsd(30.0, None, 90.0) == mosaics.zoom_for_gsd(
        30.0, None, mosaics._MAX_WEB_MERCATOR_LAT
    )


def test_zoom_for_gsd_is_none_for_a_missing_or_degenerate_value():
    for value in (None, 0, -1.0, float("nan"), float("inf"), True, "30"):
        assert mosaics.zoom_for_gsd(value, None, 38.6) is None


def test_mosaic_maxzoom_clamps_like_mosaic_minzoom_does():
    # No usable resolution column anywhere -> exactly the pre-#40 value.
    assert mosaics.mosaic_maxzoom(None, 8) == mosaics.MAX_RASTER_ZOOM
    # Never above MAX_RASTER_ZOOM ...
    assert mosaics.mosaic_maxzoom(30, 8) == mosaics.MAX_RASTER_ZOOM
    # ... and never below the record's own minzoom, which would leave an
    # empty zoom range serving nothing at all.
    assert mosaics.mosaic_maxzoom(3, 8) == 8
    assert mosaics.mosaic_maxzoom(12, 8) == 12


#: ``gwl-fcs30d``'s own real ``proj:transform[0]`` (measured live
#: 2026-12-14): 0.000269...° of EPSG:4326, which is 30 m.
_GWL_GSD_DEGREES = 0.0002694945852358564


def _gsd_rows(**extra) -> list[dict]:
    """Two NAIP-shaped DOQQ rows near 38.5°N (#36's own use case), each
    carrying whatever resolution columns a test passes."""
    return [
        {
            "id": "a",
            "bbox": (-90.5, 38.5, -90.4333, 38.5667),
            "assets": {"visual": "https://example.com/a/a.tif"},
            **extra,
        },
        {
            "id": "b",
            "bbox": (-90.4333, 38.5, -90.3666, 38.5667),
            "assets": {"visual": "https://example.com/b/b.tif"},
            **extra,
        },
    ]


def test_mosaic_for_derives_maxzoom_from_the_gsd_column(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(items_url, _gsd_rows(gsd=0.3), resolution_columns=("gsd",))
    document, warnings = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert warnings == []
    assert document is not None
    # 30 cm at 38.5°N, exactly #36 G3's own measured figure -- and no
    # longer the hardcoded 22 this document used to carry.
    assert document["maxzoom"] == 19
    assert document["maxzoom"] < mosaics.MAX_RASTER_ZOOM


def test_mosaic_for_falls_back_to_proj_transform_and_proj_code(tmp_path: Path):
    # gwl-fcs30d's own real columns: no "gsd" at all, a degree-
    # denominated proj:transform, and the proj:code that gives those
    # degrees a meaning.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        _gsd_rows(
            **{
                "proj:transform": [_GWL_GSD_DEGREES, 0.0, 0.0, 0.0, -_GWL_GSD_DEGREES, 0.0],
                "proj:code": "EPSG:4326",
            }
        ),
        resolution_columns=("proj:transform", "proj:code"),
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert warnings == []
    assert document is not None
    # Independently derived, not a call back into the function under
    # test (review of #40): round(log2(360 / (256 * 0.000269494...))).
    assert document["maxzoom"] == 12


def test_a_high_latitude_geographic_mosaic_keeps_its_full_ceiling(tmp_path: Path):
    # Review of #40, end to end: gwl-fcs30d spans to 80°N, and its
    # northern tiles' own 0.000269494° pixels resolve at z12 there just
    # as they do on the equator. The first cut of #40 applied
    # cos(latitude) to the resolution only and answered z11 for rows
    # like these -- the engine would then have refused (204) a zoom of
    # real, present pixels across the whole northern half of the
    # collection.
    items_url = tmp_path / "items.parquet"
    transform = [_GWL_GSD_DEGREES, 0.0, 0.0, 0.0, -_GWL_GSD_DEGREES, 0.0]
    _write_items_parquet(
        items_url,
        [
            # The West Siberian Lowland rows phase3-check's assertion 10
            # draws from (lat 55.8-66.5), plus the collection's own
            # northern edge.
            {
                "id": "siberia",
                "bbox": (67.5, 55.8, 90.0, 66.5),
                "assets": {"visual": "https://example.com/siberia/a.tif"},
                "proj:transform": transform,
                "proj:code": "EPSG:4326",
            },
            {
                "id": "edge",
                "bbox": (67.5, 70.0, 90.0, 80.0),
                "assets": {"visual": "https://example.com/edge/b.tif"},
                "proj:transform": transform,
                "proj:code": "EPSG:4326",
            },
        ],
        resolution_columns=("proj:transform", "proj:code"),
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert warnings == []
    assert document is not None
    assert document["maxzoom"] == round(math.log2(360.0 / (256.0 * _GWL_GSD_DEGREES))) == 12


def test_mosaic_for_prefers_gsd_over_proj_transform(tmp_path: Path):
    # STAC's own "gsd" is metres by definition; proj:transform is in the
    # item's CRS units. When both are present the simpler, unambiguous
    # one wins -- here they disagree by a factor of 2, so which one was
    # read is visible in the result.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        _gsd_rows(
            gsd=0.3,
            **{"proj:transform": [0.6, 0, 0, 0, -0.6, 0], "proj:code": "EPSG:26915"},
        ),
        resolution_columns=("gsd", "proj:transform", "proj:code"),
    )
    document, _ = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert document is not None
    assert document["maxzoom"] == 19


def test_mosaic_for_keeps_the_default_maxzoom_without_any_resolution_column(tmp_path: Path):
    # glc-fcs30d's own real mirror carries none of the three (measured
    # live 2026-12-14) -- "handle missing/degenerate gsd (keep current
    # default)".
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(items_url, _gsd_rows())
    document, warnings = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert warnings == []
    assert document is not None
    assert document["maxzoom"] == mosaics.MAX_RASTER_ZOOM


def test_mosaic_for_ignores_null_and_degenerate_gsd_rows(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    rows = _gsd_rows()
    rows[0]["gsd"] = None
    rows[1]["gsd"] = 0.0
    _write_items_parquet(items_url, rows, resolution_columns=("gsd",))
    document, warnings = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert warnings == []
    assert document is not None
    assert document["maxzoom"] == mosaics.MAX_RASTER_ZOOM


def test_mosaic_for_takes_the_finest_rows_gsd(tmp_path: Path):
    # st-louis-naip's own shape: 30 cm Missouri and 60 cm Illinois items
    # in neighbouring collections, and in principle in one. The mosaic
    # can genuinely show the finest, so refusing above the coarsest
    # would hide real pixels.
    items_url = tmp_path / "items.parquet"
    rows = _gsd_rows()
    rows[0]["gsd"] = 0.6
    rows[1]["gsd"] = 0.3
    _write_items_parquet(items_url, rows, resolution_columns=("gsd",))
    document, _ = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert document is not None
    assert document["maxzoom"] == 19


def test_a_refused_rows_gsd_never_raises_the_ceiling(tmp_path: Path):
    # The resolution read sits AFTER every href gate: a row this mosaic
    # does not serve cannot advertise a zoom it cannot render.
    items_url = tmp_path / "items.parquet"
    rows = _gsd_rows()
    rows[0]["assets"] = {"visual": "http://example.com/a/a.tif"}  # not https -> skipped
    rows[0]["gsd"] = 0.3
    rows[1]["gsd"] = 10.0
    _write_items_parquet(items_url, rows, resolution_columns=("gsd",))
    document, warnings = mosaics.mosaic_for(str(items_url), ["visual"], None)
    assert document is not None
    assert any("skipped" in warning for warning in warnings)
    assert document["maxzoom"] == mosaics.zoom_for_gsd(10.0, None, 38.53335)


# ---------------------------------------------------------------------------
# quadkey math
# ---------------------------------------------------------------------------


def test_quadkey_matches_the_standard_bing_encoding():
    # A known-correct value (Microsoft's own quadkey documentation
    # example): tile (x=3, y=5, z=3) -> "213".
    assert mosaics.quadkey(3, 5, 3) == "213"


def test_quadkeys_for_bbox_covers_the_whole_span():
    keys = mosaics.quadkeys_for_bbox([-1.0, -1.0, 1.0, 1.0], 4)
    assert len(keys) >= 1
    assert len(set(keys)) == len(keys)


# ---------------------------------------------------------------------------
# mosaic_for
# ---------------------------------------------------------------------------


def _two_band_parquet(path: Path) -> Path:
    """Two items, each carrying BOTH a ``dem`` and a ``hem`` href -- the
    shape a band group scans (task-4 brief)."""
    items_url = path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {
                    "dem": "https://example.com/a/a_DEM.tif",
                    "hem": "https://example.com/a/a_HEM.tif",
                },
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {
                    "dem": "https://example.com/b/b_DEM.tif",
                    "hem": "https://example.com/b/b_HEM.tif",
                },
            },
        ],
    )
    return items_url


def _parquet_with_missing_hem(path: Path) -> Path:
    """Three items, the MIDDLE one carrying no ``hem`` href at all -- the
    row a band group must drop from EVERY band array.

    Deliberately the middle one: a naive implementation that appends to
    only the bands a row HAS still produces equal-length arrays when the
    short row is last, and mis-aligns every later item when it is not."""
    items_url = path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {
                    "dem": "https://example.com/a/a_DEM.tif",
                    "hem": "https://example.com/a/a_HEM.tif",
                },
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {"dem": "https://example.com/b/b_DEM.tif", "hem": None},
            },
            {
                "id": "c",
                "bbox": (2.0, 0.0, 3.0, 1.0),
                "assets": {
                    "dem": "https://example.com/c/c_DEM.tif",
                    "hem": "https://example.com/c/c_HEM.tif",
                },
            },
        ],
    )
    return items_url


def _parquet_with_n_antimeridian_rows(path: Path, count: int) -> Path:
    """One placeable item plus ``count`` rows whose bbox crosses the
    antimeridian (``xmin > xmax``) -- which ``quadkeys_for_bbox`` is not
    written for (Review Focus 1)."""
    items_url = path / "items.parquet"
    rows: list[dict] = [
        {
            "id": "a",
            "bbox": (0.0, 0.0, 1.0, 1.0),
            "assets": {"dem": "https://example.com/a/a_DEM.tif"},
        }
    ]
    for index in range(count):
        rows.append(
            {
                "id": f"x{index}",
                "bbox": (179.0, 0.0, -179.0, 1.0),
                "assets": {"dem": f"https://example.com/x{index}/x_DEM.tif"},
            }
        )
    _write_items_parquet(items_url, rows)
    return items_url


def test_a_single_asset_group_emits_todays_flat_items_array(tmp_path: Path):
    # Byte-for-byte back-compat for the 101 global-data mosaics.
    document, _ = mosaics.mosaic_for(str(_two_band_parquet(tmp_path)), ["dem"], None)
    assert isinstance(document["items"], list)
    assert "assets" not in document


def test_a_band_group_emits_parallel_href_arrays_sharing_one_tiles_index(tmp_path: Path):
    document, _ = mosaics.mosaic_for(str(_two_band_parquet(tmp_path)), ["dem", "hem"], None)
    assert document["assets"] == ["dem", "hem"]
    assert set(document["items"]) == {"dem", "hem"}
    assert len(document["items"]["dem"]) == len(document["items"]["hem"])
    # One index addresses the same item in every band array.
    index = next(iter(document["tiles"].values()))[0]
    assert document["items"]["dem"][index].endswith("_DEM.tif")
    assert document["items"]["hem"][index].endswith("_HEM.tif")


def test_an_item_missing_one_band_is_dropped_from_every_band_array(tmp_path: Path):
    # A short band array would silently mis-align the shared tiles index.
    document, warnings = mosaics.mosaic_for(
        str(_parquet_with_missing_hem(tmp_path)), ["dem", "hem"], None
    )
    assert len(document["items"]["dem"]) == len(document["items"]["hem"])
    assert document["item_count"] == 2
    assert any("hem" in w for w in warnings)
    # Equal lengths alone prove nothing -- the middle item was the short
    # one, so every index must still name ONE item in both bands.
    for indices in document["tiles"].values():
        for index in indices:
            dem = document["items"]["dem"][index]
            hem = document["items"]["hem"][index]
            assert dem.rsplit("/", 1)[-1].removesuffix("_DEM.tif") == (
                hem.rsplit("/", 1)[-1].removesuffix("_HEM.tif")
            ), (dem, hem)
    # And "b" is in neither band, not merely absent from "hem".
    assert not any("b_DEM" in href for href in document["items"]["dem"])


def test_a_band_group_repeating_a_key_is_refused(tmp_path: Path):
    """``["dem", "dem"]`` has no honest document: ``items`` is keyed by
    the asset key, so the repeat collapses to ONE array of twice the
    hrefs while ``assets`` claims two bands -- contracts.md §8 says the
    arrays are parallel and equal in length, and that shape is not."""
    document, warnings = mosaics.mosaic_for(
        str(_two_band_parquet(tmp_path)), ["dem", "hem", "dem"], None
    )
    assert document is None
    assert len(warnings) == 1
    assert "'dem'" in warnings[0]
    assert "repeat" in warnings[0]


def test_antimeridian_rows_are_dropped_with_one_counted_warning(tmp_path: Path):
    # Review Focus 1. quadkeys_for_bbox is not written for xmin > xmax;
    # clamping would index a band across the globe and poison first-wins.
    document, warnings = mosaics.mosaic_for(
        str(_parquet_with_n_antimeridian_rows(tmp_path, 3)), ["dem"], None
    )
    assert document["item_count"] == 1
    antimeridian = [w for w in warnings if "antimeridian" in w]
    assert len(antimeridian) == 1
    assert "3" in antimeridian[0]


def test_a_band_group_still_reads_the_resolution_tail_behind_its_href_columns(tmp_path: Path):
    # The row's resolution columns start at 5 + len(asset_keys), not at
    # the hardcoded 6 one href column used to guarantee -- reading them
    # at the old offset would hand ``_row_gsd`` a band's href string.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (-90.5, 38.5, -90.4333, 38.5667),
                "assets": {
                    "dem": "https://example.com/a/a_DEM.tif",
                    "hem": "https://example.com/a/a_HEM.tif",
                },
                "gsd": 0.3,
            }
        ],
        resolution_columns=("gsd",),
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["dem", "hem"], None)
    assert warnings == []
    # The same 30 cm at 38.5 degrees N a one-band mosaic resolves at.
    assert document["maxzoom"] == 19


def test_mosaic_for_reads_only_id_bbox_and_the_named_asset(tmp_path: Path):
    # Absolute https hrefs throughout this file (never a bare relative
    # path) -- final review, I1: a resolved href that is not https is
    # now skipped by mosaic_for's own gate, so a realistic (and this
    # module's own offline-only, module-docstring) fixture needs an
    # absolute https href to exercise the REST of the logic under test;
    # relative-resolution itself is covered directly by
    # test_resolve_item_href_joins_relative_hrefs_against_the_items_item_directory.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {
                    "dem": "https://example.com/a/a_DEM.tif",
                    "hem": "https://example.com/a/a_HEM.tif",
                },
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {
                    "dem": "https://example.com/b/b_DEM.tif",
                    "hem": "https://example.com/b/b_HEM.tif",
                },
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["dem"], None)
    assert warnings == []
    assert document is not None
    all_hrefs = _all_hrefs(document)
    assert any(href.endswith("a_DEM.tif") for href in all_hrefs)
    assert any(href.endswith("b_DEM.tif") for href in all_hrefs)
    # Never the OTHER asset's hrefs -- only "dem" was named.
    assert not any("HEM" in href for href in all_hrefs)


def test_mosaic_quadkeys_cover_every_item_bbox(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"data": "https://example.com/a/data.tif"},
            },
            {
                "id": "b",
                "bbox": (10.0, 10.0, 11.0, 11.0),
                "assets": {"data": "https://example.com/b/data.tif"},
            },
            {
                "id": "c",
                "bbox": (-50.0, -40.0, -45.0, -35.0),
                "assets": {"data": "https://example.com/c/data.tif"},
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None)
    assert warnings == []
    assert document is not None
    all_hrefs = _all_hrefs(document)
    for item_id in ("a", "b", "c"):
        assert any(f"/{item_id}/data.tif" in href for href in all_hrefs)


def test_resolve_item_href_joins_relative_hrefs_against_the_items_item_directory():
    # _resolve_item_href is pure string logic (no I/O) -- tested directly
    # here with an https items_url, since an end-to-end mosaic_for test
    # of the SAME relative-resolution behaviour would need the resolved
    # href to pass I1's own https gate below, which (with a REAL https
    # items_url) would make duckdb's read_parquet a real network call --
    # this module stays fully offline otherwise (module docstring).
    resolved = mosaics._resolve_item_href(
        "https://example.com/col/items.parquet", "N00_E006", "./N00_E006_DEM.tif"
    )
    assert resolved == "https://example.com/col/N00_E006/N00_E006_DEM.tif"


def test_over_MAX_MOSAIC_ITEMS_is_refused_with_a_warning_naming_the_count(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": str(i),
                "bbox": (float(i), 0.0, float(i) + 1, 1.0),
                "assets": {"data": f"./{i}.tif"},
            }
            for i in range(5)
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None, max_items=3)
    assert document is None
    assert len(warnings) == 1
    assert "5" in warnings[0]
    assert "3" in warnings[0]


def test_mosaic_for_returns_none_for_an_unknown_asset_key(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url, [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "./a.tif"}}]
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["nope"], None)
    assert document is None
    assert warnings != []


# ---------------------------------------------------------------------------
# mosaic_for's href gate (final review, I1): items.parquet is third-party,
# attacker-influenced publisher data -- a resolved href must pass the same
# https/deny-host checks rasters._cog_skip_reason already applies to
# collection-level COG/Zarr assets before it is ever handed to GDAL.
# ---------------------------------------------------------------------------


def test_mosaic_for_skips_a_non_https_item_href(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "http://example.com/a.tif"}},
            {"id": "b", "bbox": (1.0, 0.0, 2.0, 1.0), "assets": {"data": "https://example.com/b.tif"}},
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None)
    assert document is not None
    all_hrefs = _all_hrefs(document)
    assert all_hrefs == {"https://example.com/b.tif"}
    assert any("1 item href(s) skipped" in warning for warning in warnings)


def test_mosaic_for_skips_an_item_href_on_a_denied_host(tmp_path: Path):
    # The attack this guards against: a publisher's items.parquet row
    # pointing at a cloud metadata service or another internal host --
    # https, so _is_https alone would let it through.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"data": "https://metadata.internal.example/a.tif"},
            },
            {"id": "b", "bbox": (1.0, 0.0, 2.0, 1.0), "assets": {"data": "https://example.com/b.tif"}},
        ],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, denied_hosts=frozenset({"metadata.internal.example"})
    )
    assert document is not None
    all_hrefs = _all_hrefs(document)
    assert all_hrefs == {"https://example.com/b.tif"}
    assert any("1 item href(s) skipped" in warning for warning in warnings)


def test_mosaic_for_gate_still_applies_when_an_absolute_href_overrides_urljoin(tmp_path: Path):
    # _resolve_item_href joins each row's href against the item's own
    # directory with urljoin -- but urljoin's own standard behaviour lets
    # an ABSOLUTE href in the row completely override that base. A
    # hostile items.parquet row exploiting exactly that (to point
    # anywhere, regardless of the real items_url's own host) is still
    # caught by the gate below, since the gate runs on the final
    # RESOLVED href, not on the row's own (relative-looking) text.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "http://evil.example/a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None)
    assert document is None
    assert any("1 item href(s) skipped" in warning for warning in warnings)
    assert any("no item carries that asset" in warning for warning in warnings)


def test_mosaic_for_keeps_an_https_href_not_on_the_deny_list(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, denied_hosts=frozenset({"denied.example"})
    )
    assert warnings == []
    assert document is not None
    assert _all_hrefs(document) == {"https://example.com/a.tif"}


def test_mosaic_for_skips_an_item_href_outside_the_host_allowlist(tmp_path: Path):
    # #36 "Host safety": the allowlist half of the gate. An https host no
    # registry catalog entry has ever served from is refused even though
    # deny.yaml says nothing about it -- the denylist cannot enumerate
    # every host 50,000 publisher-supplied rows might name.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"data": "https://unknown.example/a.tif"},
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {"data": "https://known.example/b.tif"},
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, allowed_hosts=frozenset({"known.example"})
    )
    assert document is not None
    assert _all_hrefs(document) == {"https://known.example/b.tif"}
    assert any("unknown.example" in warning for warning in warnings)
    assert any("mosaic host allowlist" in warning for warning in warnings)


def test_mosaic_for_allowlist_warning_names_at_most_a_few_hosts(tmp_path: Path):
    # A hostile items.parquet can name a different host on every row;
    # the one summary warning must not echo all of them (§8's warning
    # budget).
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": f"item-{i}",
                "bbox": (float(i), 0.0, float(i) + 1, 1.0),
                "assets": {"data": f"https://host-{i}.example/a.tif"},
            }
            for i in range(10)
        ],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, allowed_hosts=frozenset({"known.example"})
    )
    assert document is None
    allowlist_warning = next(w for w in warnings if "mosaic host allowlist" in w)
    assert "10 item href(s) skipped" in allowlist_warning
    assert allowlist_warning.count(".example") == mosaics._MAX_REPORTED_HOSTS
    assert allowlist_warning.endswith("to allow it")


def test_mosaic_for_without_an_allowlist_keeps_every_https_host(tmp_path: Path):
    # ``allowed_hosts=None`` (the default) is the pre-#39 behaviour: the
    # denylist alone. A caller with no registry-derived host set is never
    # silently emptied.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://anywhere.example/a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None)
    assert warnings == []
    assert _all_hrefs(document) == {"https://anywhere.example/a.tif"}


def test_mosaic_for_skips_items_with_no_href_for_that_asset(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"dem": "https://example.com/a.tif", "hem": None},
            },
            {
                "id": "b",
                "bbox": (1.0, 0.0, 2.0, 1.0),
                "assets": {"dem": None, "hem": "https://example.com/b.tif"},
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["dem"], None)
    assert warnings == []
    assert document is not None
    assert document["item_count"] == 1
    all_hrefs = _all_hrefs(document)
    assert len(all_hrefs) == 1
    assert "a.tif" in next(iter(all_hrefs))


def test_mosaic_documents_are_deterministic(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {"id": "b", "bbox": (1.0, 0.0, 2.0, 1.0), "assets": {"data": "https://example.com/b.tif"}},
            {"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}},
        ],
    )
    first, _ = mosaics.mosaic_for(str(items_url), ["data"], [-180.0, -85.0, 180.0, 85.0])
    second, _ = mosaics.mosaic_for(str(items_url), ["data"], [-180.0, -85.0, 180.0, 85.0])
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_mosaic_for_stores_each_href_once_even_when_several_quadkeys_share_it(tmp_path: Path):
    # Live-verification finding (module docstring): a 1-degree item
    # routinely overlaps MORE than one MOSAIC_QUADKEY_ZOOM tile (a z8
    # tile is ~1.406 degrees wide) -- its href must still appear only
    # ONCE in "items", referenced by the same index from every quadkey
    # that overlaps it.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "N00_E006", "bbox": (6.0, 0.0, 7.0, 1.0), "assets": {"dem": "https://example.com/a.tif"}}],
    )
    document, _ = mosaics.mosaic_for(str(items_url), ["dem"], None)
    assert document is not None
    assert len(document["items"]) == 1
    quadkeys_touched = [key for key, indices in document["tiles"].items() if indices]
    assert len(quadkeys_touched) > 1, "test fixture must straddle more than one quadkey"
    for key in quadkeys_touched:
        assert document["tiles"][key] == [0]


def test_mosaic_for_uses_the_passed_bbox_as_document_bounds(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}}],
    )
    document, _ = mosaics.mosaic_for(str(items_url), ["data"], [-180.0, -85.0, 180.0, 85.0])
    assert document["bounds"] == [-180.0, -85.0, 180.0, 85.0]


def test_mosaic_for_falls_back_to_the_items_bbox_when_none_given(tmp_path: Path):
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https://example.com/a.tif"}}],
    )
    document, _ = mosaics.mosaic_for(str(items_url), ["data"], None)
    assert document["bounds"] == [0.0, 0.0, 1.0, 1.0]


# ---------------------------------------------------------------------------
# documents_for
# ---------------------------------------------------------------------------


def test_documents_for_emits_one_key_per_cog_mosaic_record_with_a_payload():
    full = {
        "rasters": {
            "cat/col/dem": {
                "kind": "cog-mosaic",
                "mosaic": {
                    "quadkey_zoom": 8,
                    "minzoom": 8,
                    "maxzoom": 22,
                    "bounds": [0, 0, 1, 1],
                    "tiles": {},
                },
            },
            "cat/col/other": {"kind": "cog", "mosaic": None},
        }
    }
    docs = mosaics.documents_for(full)
    assert set(docs) == {"raster/cat/col/dem/mosaic.json"}
    assert docs["raster/cat/col/dem/mosaic.json"]["quadkey_zoom"] == 8


def test_documents_for_empty_when_no_mosaic_records():
    assert mosaics.documents_for({"rasters": {}}) == {}
    assert mosaics.documents_for({}) == {}


# ---------------------------------------------------------------------------
# #42 (#36 G5, Option A): the document is sharded by quadkey prefix -- a small
# root plus one shard per prefix, chosen so the national (245,554-item) case
# fits documents.MAX_DOCUMENT_BYTES, which one document never could.
# ---------------------------------------------------------------------------

#: A NAIP quarter-quad's own side, in degrees (3.75 arcmin) -- the real
#: footprint ``nthh-data-publications/naip``'s 245,554 items carry, and
#: what makes the national case a sharding problem at all: a z8 quadkey
#: is 360/256 ≈ 1.406 degrees wide, so one holds a few hundred of these.
_NAIP_QUAD_DEGREES = 0.0625


def _naip_shaped_mosaic(item_count: int) -> dict:
    """A built-``mosaic_for``-shaped payload with ``item_count``
    NAIP-shaped items (``_NAIP_QUAD_DEGREES`` square, laid out across a
    CONUS-shaped box, href lengths matching the real
    ``data.source.coop/nthh/naip`` ones) -- synthesized in memory, never
    read from a parquet file: the thing under test here is how
    ``shard_mosaic`` splits a payload, and a real 245,554-row scan is a
    45 MB download this suite must never make (the marked, opt-in
    ``network`` test below does exactly that, against the real mirror)."""
    west, south, north = -125.0, 24.5, 49.0
    columns = int(59 / _NAIP_QUAD_DEGREES)
    items: list[str] = []
    tiles: dict[str, list[int]] = {}
    index = 0
    while len(items) < item_count:
        x0 = west + (index % columns) * _NAIP_QUAD_DEGREES
        y0 = south + (index // columns) * _NAIP_QUAD_DEGREES
        if y0 > north:
            break
        items.append(
            "https://data.source.coop/nthh/naip/mo/2024/30cm/rgb/"
            f"{int((x0 + 180) * 100):05d}/m_{int((y0 + 90) * 1000):07d}_ne_15_030_20240621.tif"
        )
        for key in mosaics.quadkeys_for_bbox(
            [x0, y0, x0 + _NAIP_QUAD_DEGREES, y0 + _NAIP_QUAD_DEGREES],
            mosaics.MOSAIC_QUADKEY_ZOOM,
        ):
            tiles.setdefault(key, []).append(len(items) - 1)
        index += 1
    return {
        "quadkey_zoom": mosaics.MOSAIC_QUADKEY_ZOOM,
        "minzoom": 12,
        "maxzoom": 22,
        "bounds": [west, south, -66.0, north],
        "items": items,
        "tiles": {key: tiles[key] for key in sorted(tiles)},
        "item_count": len(items),
    }


def _hrefs_from_shard(shard: dict, quadkey: str) -> list[str]:
    """What the engine's own ``hrefs_for_tile`` resolves for ``quadkey``
    out of one shard: shard-LOCAL indices against the shard's own
    ``items`` (the engine's side of this is asserted directly in
    ``test_raster_engine_seam.py``; this is the sync-side mirror)."""
    return [shard["items"][index] for index in shard["tiles"][quadkey]]


def test_documents_for_emits_a_root_plus_one_shard_per_prefix():
    mosaic = _naip_shaped_mosaic(40)
    docs = mosaics.documents_for({"rasters": {"cat/col/mosaic/image": {
        "kind": "cog-mosaic",
        "mosaic": mosaic,
    }}})
    root_key = "raster/cat/col/mosaic/image/mosaic.json"
    assert root_key in docs
    root = docs[root_key]
    shard_keys = sorted(key for key in docs if key != root_key)
    assert shard_keys == sorted(
        f"raster/cat/col/mosaic/image/mosaic/{prefix}.json" for prefix in root["shards"]
    )
    assert len(shard_keys) == root["shard_count"] == len(root["shards"])


def test_the_root_document_carries_exactly_what_the_engine_needs():
    mosaic = _naip_shaped_mosaic(40)
    root, shards = mosaics.shard_mosaic(mosaic)
    assert set(root) == {
        "quadkey_zoom",
        "prefix_len",
        "minzoom",
        "maxzoom",
        "bounds",
        "item_count",
        "shard_count",
        "shards",
    }
    assert root["quadkey_zoom"] == mosaics.MOSAIC_QUADKEY_ZOOM
    assert root["minzoom"] == mosaic["minzoom"]
    assert root["maxzoom"] == mosaic["maxzoom"]
    assert root["bounds"] == mosaic["bounds"]
    assert root["item_count"] == mosaic["item_count"]
    # No items and no tiles in the root: the whole point of the split is
    # that the small document a client/engine always fetches stays small.
    assert "items" not in root and "tiles" not in root
    assert all(prefix in root["shards"] for prefix in shards)


def test_a_sharded_mosaic_resolves_byte_for_byte_the_same_hrefs():
    """The invariant the whole change rests on: for EVERY quadkey the
    unsharded payload indexes, the shard that now owns it resolves the
    identical href list, in the identical first-wins order -- so the
    engine's own ``MAX_MOSAIC_ITEMS_PER_TILE`` truncation sees exactly
    what it saw before sharding."""
    mosaic = _naip_shaped_mosaic(3_000)
    root, shards = mosaics.shard_mosaic(mosaic)
    prefix_len = root["prefix_len"]
    assert mosaic["tiles"], "fixture must index at least one quadkey"
    for quadkey, indices in mosaic["tiles"].items():
        shard = shards[quadkey[:prefix_len]]
        assert _hrefs_from_shard(shard, quadkey) == [mosaic["items"][i] for i in indices]
    # Every quadkey lives in exactly one shard, and no shard holds a
    # quadkey from another prefix.
    assert sum(len(shard["tiles"]) for shard in shards.values()) == len(mosaic["tiles"])
    for prefix, shard in shards.items():
        assert all(key.startswith(prefix) for key in shard["tiles"])


def test_every_shard_carries_the_quadkey_zoom_it_is_indexed_at():
    root, shards = mosaics.shard_mosaic(_naip_shaped_mosaic(40))
    assert shards
    for shard in shards.values():
        assert shard["quadkey_zoom"] == root["quadkey_zoom"]
        assert set(shard) == {"quadkey_zoom", "items", "tiles"}


def _naip_shaped_mosaic_at(item_count: int, quadkey_zoom: int) -> dict:
    """``_naip_shaped_mosaic``, indexed at ``quadkey_zoom`` instead of the
    global ``MOSAIC_QUADKEY_ZOOM`` -- the document shape a record whose
    ``quadkey_zoom`` override raises its own floor (task-6 brief) would
    actually produce. ``tiles`` is rebuilt at ``quadkey_zoom`` rather than
    relabeled, since a quadkey string's own digits depend on the zoom it
    was computed at."""
    west, south, north = -125.0, 24.5, 49.0
    columns = int(59 / _NAIP_QUAD_DEGREES)
    items: list[str] = []
    tiles: dict[str, list[int]] = {}
    index = 0
    while len(items) < item_count:
        x0 = west + (index % columns) * _NAIP_QUAD_DEGREES
        y0 = south + (index // columns) * _NAIP_QUAD_DEGREES
        if y0 > north:
            break
        items.append(
            "https://data.source.coop/nthh/naip/mo/2024/30cm/rgb/"
            f"{int((x0 + 180) * 100):05d}/m_{int((y0 + 90) * 1000):07d}_ne_15_030_20240621.tif"
        )
        for key in mosaics.quadkeys_for_bbox(
            [x0, y0, x0 + _NAIP_QUAD_DEGREES, y0 + _NAIP_QUAD_DEGREES],
            quadkey_zoom,
        ):
            tiles.setdefault(key, []).append(len(items) - 1)
        index += 1
    return {
        "quadkey_zoom": quadkey_zoom,
        "minzoom": 12,
        "maxzoom": 22,
        "bounds": [west, south, -66.0, north],
        "items": items,
        "tiles": {key: tiles[key] for key in sorted(tiles)},
        "item_count": len(items),
    }


def test_a_quadkey_zoom_10_document_shards_consistently():
    """Controller ruling: sharding keys ``prefix_len`` off the document's
    OWN ``quadkey_zoom`` (``shard_mosaic`` already reads
    ``mosaic.get("quadkey_zoom")``), so a record whose floor is raised to
    10 must shard -- with no second plumb -- exactly as consistently as
    the default-floor case: every quadkey resolves the identical href
    list after the split, and the root names the raised floor."""
    mosaic = _naip_shaped_mosaic_at(5_000, 10)
    root, shards = mosaics.shard_mosaic(mosaic, target_bytes=4096)
    assert root["quadkey_zoom"] == 10
    assert root["shard_count"] > 1, "fixture must actually cross a shard boundary"
    assert root["prefix_len"] <= 10
    prefix_len = root["prefix_len"]
    assert mosaic["tiles"], "fixture must index at least one quadkey"
    for quadkey, indices in mosaic["tiles"].items():
        shard = shards[quadkey[:prefix_len]]
        assert shard["quadkey_zoom"] == 10
        assert _hrefs_from_shard(shard, quadkey) == [mosaic["items"][i] for i in indices]


def test_a_small_mosaic_needs_only_the_shortest_prefix():
    root, shards = mosaics.shard_mosaic(_naip_shaped_mosaic(40))
    assert root["prefix_len"] == 1
    # Four prefixes exist at length 1; a CONUS-shaped fixture lands in one.
    assert len(shards) == 1


def test_the_national_item_count_fits_the_document_budget_when_sharded():
    """#36 G5's own success criterion, measured rather than asserted by
    name: 245,554 NAIP-shaped items -- the exact count of
    ``nthh-data-publications/naip`` -- make one document far over
    ``documents.MAX_DOCUMENT_BYTES`` (8 MiB) and a set of shards
    comfortably under it."""
    from portolan_tiles_sync.documents import MAX_DOCUMENT_BYTES
    from portolan_tiles_sync.siteio import compact_json_body

    mosaic = _naip_shaped_mosaic(245_554)
    assert mosaic["item_count"] == 245_554

    unsharded = len(compact_json_body(mosaic).encode("utf-8"))
    # Measured: 24,612,952 bytes compact -- 2.9x the cap (#36 G5's own
    # "≈30 MB" estimate, with this fixture's real href lengths).
    assert unsharded > 2 * MAX_DOCUMENT_BYTES, unsharded

    root, shards = mosaics.shard_mosaic(mosaic)
    assert len(compact_json_body(root).encode("utf-8")) < 4096
    shard_sizes = [len(compact_json_body(shard).encode("utf-8")) for shard in shards.values()]
    assert max(shard_sizes) <= mosaics.MOSAIC_SHARD_TARGET_BYTES, max(shard_sizes)
    assert max(shard_sizes) < MAX_DOCUMENT_BYTES
    # Recorded so the choice is auditable from the published document
    # itself, never re-derived by a reader: the PR's own measurement is
    # prefix_len 5 (14 shards, largest 2.42 MiB) -- prefix_len 4 measures
    # 8.91 MiB, over the cap, which is why 5 and not 4.
    assert root["prefix_len"] == 5
    assert root["shard_count"] == len(shards)


def test_a_prefix_length_that_still_does_not_fit_stops_at_the_quadkey_zoom():
    """The floor case: an absurd target (1 byte) can never be met, so the
    search stops at one shard per indexed quadkey rather than looping or
    refusing -- the §8 writer then measures the result against the real
    cap, as it does for every other document."""
    mosaic = _naip_shaped_mosaic(200)
    root, shards = mosaics.shard_mosaic(mosaic, target_bytes=1)
    assert root["prefix_len"] == mosaics.MOSAIC_QUADKEY_ZOOM
    assert len(shards) == len(mosaic["tiles"])


def test_sharded_documents_are_byte_identical_across_runs():
    """contracts.md §8: an unchanged mosaic must not re-upload nightly.
    Both the root and every shard are built from sorted quadkey order, so
    the compact bodies are identical run to run."""
    from portolan_tiles_sync.siteio import compact_json_body

    full = {"rasters": {"cat/col/mosaic/image": {
        "kind": "cog-mosaic",
        "mosaic": _naip_shaped_mosaic(1_500),
    }}}
    first = {key: compact_json_body(doc) for key, doc in mosaics.documents_for(full).items()}
    second = {key: compact_json_body(doc) for key, doc in mosaics.documents_for(full).items()}
    assert first == second
    assert len(first) > 1


def test_a_malformed_mosaic_payload_is_published_unsharded():
    """A record whose payload has no usable ``items``/``tiles`` pair (a
    hand-written or carried-forward oddity) still publishes exactly the
    pre-#42 single document, never a crash in the documents step."""
    payload = {"quadkey_zoom": 8, "minzoom": 8, "maxzoom": 22, "bounds": [0, 0, 1, 1]}
    root, shards = mosaics.shard_mosaic(payload)
    assert root == payload
    assert shards == {}
    docs = mosaics.documents_for({"rasters": {"c/x/mosaic/d": {
        "kind": "cog-mosaic",
        "mosaic": payload,
    }}})
    assert set(docs) == {"raster/c/x/mosaic/d/mosaic.json"}


def test_the_shard_target_stays_half_the_document_cap():
    """``MOSAIC_SHARD_TARGET_BYTES``' docstring says "half of
    ``documents.MAX_DOCUMENT_BYTES``", and nothing in the modules can
    enforce it (``documents`` imports ``mosaics``, so the constant cannot
    be derived from the cap without a cycle). This is the enforcement:
    raise the cap and this fails until the target is reconsidered
    deliberately, rather than silently leaving a shard target that is no
    longer the fraction it claims to be."""
    from portolan_tiles_sync.documents import MAX_DOCUMENT_BYTES

    assert mosaics.MOSAIC_SHARD_TARGET_BYTES * 2 == MAX_DOCUMENT_BYTES
    # And the relationship that actually matters at write time: a shard
    # sized to the target can never be refused by the §8 writer.
    assert mosaics.MOSAIC_SHARD_TARGET_BYTES < MAX_DOCUMENT_BYTES


def test_shard_keys_are_the_root_key_with_the_prefix_appended():
    """The one string contract between the two sides: the engine derives
    a shard's location from the root URL it already holds
    (``portolan_raster_data.mosaic.shard_url``), so these must agree
    character for character -- asserted across the seam itself in
    ``test_raster_engine_seam.py``."""
    root_key = mosaics.root_document_key("cat/col/mosaic/image")
    assert root_key == "raster/cat/col/mosaic/image/mosaic.json"
    assert (
        mosaics.shard_document_key("cat/col/mosaic/image", "0123")
        == root_key.removesuffix(".json") + "/0123.json"
    )


def test_an_out_of_range_index_in_tiles_is_dropped_rather_than_raising():
    """Defensive, matching the engine's own index bounds check: a payload
    whose ``tiles`` names an index past ``items`` (never written by
    ``mosaic_for``) loses that entry instead of raising mid-step."""
    payload = {
        "quadkey_zoom": 2,
        "minzoom": 2,
        "maxzoom": 22,
        "bounds": [0, 0, 1, 1],
        "items": ["https://example.com/a.tif"],
        "tiles": {"00": [0, 7, -1]},
        "item_count": 1,
    }
    _root, shards = mosaics.shard_mosaic(payload)
    assert shards["0"]["tiles"]["00"] == [0]
    assert shards["0"]["items"] == ["https://example.com/a.tif"]


def test_a_payload_with_odd_key_or_href_types_cannot_raise_out_of_the_step():
    """``documents_for`` runs ONCE, before ``write_documents``' own
    per-document guard, so a carried-forward or hand-written payload with
    a non-string quadkey or a null href must be dropped here rather than
    aborting the whole documents step (contracts.md §8)."""
    payload = {
        "quadkey_zoom": 2,
        "minzoom": 2,
        "maxzoom": 22,
        "bounds": [0, 0, 1, 1],
        "items": ["https://example.com/a.tif", None],
        "tiles": {"00": [0, 1], 7: [0]},
        "item_count": 2,
    }
    root, shards = mosaics.shard_mosaic(payload)
    assert root["shards"] == ["0"]
    assert shards["0"]["tiles"] == {"00": [0]}
    assert shards["0"]["items"] == ["https://example.com/a.tif"]


# ---------------------------------------------------------------------------
# shard_mosaic / _shards_at: a band-group (polymorphic ``items``) payload
# ---------------------------------------------------------------------------

_single_asset_mosaic = _naip_shaped_mosaic

# Captured (2027-01-01) from
# ``mosaics.shard_mosaic(_naip_shaped_mosaic(29_738), target_bytes=4096)``
# against the pre-task-5 code (commit df7cec6, before ``_shards_at``/
# ``shard_mosaic`` learned about band groups at all) -- the oracle for "a
# single-asset mosaic shards exactly as before", not a number chosen to
# make the test pass. ``target_bytes=4096`` is deliberate, not the default
# ``MOSAIC_SHARD_TARGET_BYTES`` (4 MiB): at the default this fixture lands
# in exactly ONE shard, which would let the flat path silently regress to
# never actually crossing a shard boundary while still reading as a
# byte-for-byte check -- review finding, task 5. At 4096 it lands in 129
# shards (``prefix_len`` maxed out at ``quadkey_zoom``, 8).
_EXPECTED_SINGLE_ASSET_SHARDING_SHA256 = (
    "c19c706d24008d54e827815fe0c95d4638210d1b68071ee2cb31863e1629b40d"
)


def _band_group_mosaic(
    n_items: int, *, asset_keys: tuple[str, ...] = ("B04", "B03", "B02")
) -> dict:
    """A built-``mosaic_for``-shaped BAND-GROUP payload with ``n_items``
    Sentinel-2-shaped items across ``asset_keys`` (composite order) --
    synthesized in memory for the same reason ``_naip_shaped_mosaic`` is:
    the thing under test is how ``shard_mosaic`` splits a payload, never a
    real parquet scan. Laid out across the same CONUS-shaped grid as that
    fixture so the quadkey distribution (and therefore the shard count at
    a given item count) is directly comparable to the flat case."""
    west, south, north = -125.0, 24.5, 49.0
    columns = int(59 / _NAIP_QUAD_DEGREES)
    items_by_key: dict[str, list[str]] = {asset_key: [] for asset_key in asset_keys}
    tiles: dict[str, list[int]] = {}
    index = 0
    count = 0
    while count < n_items:
        x0 = west + (index % columns) * _NAIP_QUAD_DEGREES
        y0 = south + (index // columns) * _NAIP_QUAD_DEGREES
        if y0 > north:
            break
        for asset_key in asset_keys:
            items_by_key[asset_key].append(
                "https://data.source.coop/tge-labs/sentinel-2-quarterly-cloudless-mosaics/"
                f"2025.Q4/{asset_key}/"
                f"{int((x0 + 180) * 100):05d}_{int((y0 + 90) * 100):05d}.tif"
            )
        for quadkey in mosaics.quadkeys_for_bbox(
            [x0, y0, x0 + _NAIP_QUAD_DEGREES, y0 + _NAIP_QUAD_DEGREES],
            mosaics.MOSAIC_QUADKEY_ZOOM,
        ):
            tiles.setdefault(quadkey, []).append(count)
        count += 1
        index += 1
    return {
        "quadkey_zoom": mosaics.MOSAIC_QUADKEY_ZOOM,
        "minzoom": 12,
        "maxzoom": 22,
        "bounds": [west, south, -66.0, north],
        "items": {asset_key: items_by_key[asset_key] for asset_key in asset_keys},
        "assets": list(asset_keys),
        "tiles": {quadkey: tiles[quadkey] for quadkey in sorted(tiles)},
        "item_count": count,
    }


def test_a_single_asset_mosaic_shards_exactly_as_before():
    """The 101 live mosaics regression constraint: teaching ``shard_mosaic``/
    ``_shards_at`` about band groups must not change one byte of a flat
    (single-asset) mosaic's sharded output. ``target_bytes=4096`` forces a
    REAL multi-shard split (129 shards) rather than the single shard the
    default target gives this fixture -- a one-shard split could pass this
    SHA-256 check even with a broken cross-shard slice, since there would
    be no shard boundary for the breakage to show up at."""
    import hashlib

    from portolan_tiles_sync.siteio import compact_json_body

    mosaic = _single_asset_mosaic(29_738)
    root, shards = mosaics.shard_mosaic(mosaic, target_bytes=4096)
    assert root["shard_count"] > 1, "fixture must actually cross a shard boundary"
    assert "assets" not in root
    for shard in shards.values():
        assert set(shard) == {"quadkey_zoom", "items", "tiles"}
    payload = {"root": root, "shards": {key: shards[key] for key in sorted(shards)}}
    digest = hashlib.sha256(compact_json_body(payload).encode("utf-8")).hexdigest()
    assert digest == _EXPECTED_SINGLE_ASSET_SHARDING_SHA256


def test_a_sharded_band_group_root_declares_band_order():
    root, shards = mosaics.shard_mosaic(_band_group_mosaic(5_000), target_bytes=4096)
    assert root["assets"] == ["B04", "B03", "B02"]
    assert shards
    for shard in shards.values():
        assert set(shard["items"]) == {"B04", "B03", "B02"}
        # contracts.md §8: ``assets`` rides on every shard that carries
        # ``items``, not only on the root, so a client holding one shard
        # never needs to re-fetch the root just to learn the band order.
        assert shard["assets"] == ["B04", "B03", "B02"]


def test_prefix_len_accounts_for_three_bands_of_hrefs():
    """Sentinel-2's own shape: 29,738 items x 3 bands. Measured, not
    assumed -- the search widens ``prefix_len`` to account for three href
    columns per row rather than the one the adaptive loop was tuned
    against."""
    from portolan_tiles_sync.siteio import compact_json_body

    mosaic = _band_group_mosaic(29_738)
    assert mosaic["item_count"] == 29_738
    root, shards = mosaics.shard_mosaic(mosaic)
    assert shards, "a 29,738-item band group must actually be sharded, not a no-op"
    assert all(
        len(compact_json_body(shard).encode("utf-8")) <= mosaics.MOSAIC_SHARD_TARGET_BYTES
        for shard in shards.values()
    )
    assert root["shard_count"] == len(shards)


def test_a_sharded_band_group_resolves_byte_for_byte_the_same_band_hrefs():
    """The band-group analogue of
    ``test_a_sharded_mosaic_resolves_byte_for_byte_the_same_hrefs``: for
    EVERY quadkey and EVERY band, the shard now owning that quadkey
    resolves the identical href list, in the identical order, as the
    unsharded payload -- the shared index used to slice every band array
    really does stay shared across the split. ``target_bytes=4096`` forces
    a genuine multi-shard split (86 shards at this item count) -- at the
    default target this fixture lands in one shard, where the per-quadkey
    walk below would never actually cross a shard boundary and could pass
    even with a broken cross-shard slice (review finding, task 5)."""
    mosaic = _band_group_mosaic(5_000)
    root, shards = mosaics.shard_mosaic(mosaic, target_bytes=4096)
    assert root["shard_count"] > 1, "fixture must actually cross a shard boundary"
    prefix_len = root["prefix_len"]
    assert mosaic["tiles"], "fixture must index at least one quadkey"
    for quadkey, indices in mosaic["tiles"].items():
        shard = shards[quadkey[:prefix_len]]
        local_indices = shard["tiles"][quadkey]
        for asset_key in mosaic["assets"]:
            resolved = [shard["items"][asset_key][i] for i in local_indices]
            expected = [mosaic["items"][asset_key][i] for i in indices]
            assert resolved == expected


def test_a_band_group_payload_with_mismatched_array_lengths_is_published_unsharded():
    """A hand-written or carried-forward band-group payload whose per-band
    arrays are not all the same length is not a shape ``mosaic_for`` ever
    emits -- published unsharded rather than risking a misaligned slice,
    exactly ``test_a_malformed_mosaic_payload_is_published_unsharded``'s
    rule for the flat case."""
    payload = {
        "quadkey_zoom": 2,
        "minzoom": 2,
        "maxzoom": 22,
        "bounds": [0, 0, 1, 1],
        "items": {"B04": ["https://example.com/r.tif"], "B03": []},
        "assets": ["B04", "B03"],
        "tiles": {"00": [0]},
        "item_count": 1,
    }
    root, shards = mosaics.shard_mosaic(payload)
    assert root == payload
    assert shards == {}


def test_a_band_group_payload_with_a_null_band_href_drops_that_index():
    """Defensive, matching the flat-array rule
    (``test_a_payload_with_odd_key_or_href_types_cannot_raise_out_of_the_step``):
    an index whose href is missing or non-string in ANY band is dropped
    from every band's shard array, never raising mid-split."""
    payload = {
        "quadkey_zoom": 2,
        "minzoom": 2,
        "maxzoom": 22,
        "bounds": [0, 0, 1, 1],
        "items": {
            "B04": ["https://example.com/r.tif", None],
            "B03": ["https://example.com/g.tif", "https://example.com/g2.tif"],
        },
        "assets": ["B04", "B03"],
        "tiles": {"00": [0, 1]},
        "item_count": 2,
    }
    root, shards = mosaics.shard_mosaic(payload)
    assert root["assets"] == ["B04", "B03"]
    assert shards["0"]["tiles"]["00"] == [0]
    assert shards["0"]["items"] == {
        "B04": ["https://example.com/r.tif"],
        "B03": ["https://example.com/g.tif"],
    }
    assert shards["0"]["assets"] == ["B04", "B03"]


def test_band_group_documents_for_carries_assets_through_every_document():
    """End to end through ``documents_for``: the root AND every shard key
    the record publishes carry ``assets``, closing the gap the preflight
    recon found (``shard_mosaic``'s root allowlist and ``_shards_at``'s
    per-shard carry-over used to drop it silently)."""
    mosaic = _band_group_mosaic(40)
    docs = mosaics.documents_for(
        {"rasters": {"cat/col/mosaic/B04-B03-B02": {"kind": "cog-mosaic", "mosaic": mosaic}}}
    )
    root_key = "raster/cat/col/mosaic/B04-B03-B02/mosaic.json"
    assert docs[root_key]["assets"] == ["B04", "B03", "B02"]
    shard_docs = {key: doc for key, doc in docs.items() if key != root_key}
    assert shard_docs
    for doc in shard_docs.values():
        assert doc["assets"] == ["B04", "B03", "B02"]


# ---------------------------------------------------------------------------
# End-to-end through manifest.prepare_manifests: opt-in, absent by default
# ---------------------------------------------------------------------------


def _write_registry_parquet(path: Path, rows: list[dict]) -> None:
    connection = duckdb.connect()
    connection.execute(
        'CREATE TABLE t ("portolan_registry:id" VARCHAR, id VARCHAR, href VARCHAR, '
        "original VARCHAR, type VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO t VALUES (?, ?, ?, ?, ?)",
        [
            (row["catalog"], row["id"], row["href"], json.dumps(row["original"]), "Collection")
            for row in rows
        ],
    )
    connection.execute(f"COPY t TO '{path.as_posix()}' (FORMAT PARQUET)")


def _write_catalogs_json(path: Path, catalog_ids: list[str]) -> None:
    document = {
        "type": "Catalog",
        "id": "test-registry",
        "links": [
            {
                "rel": "child",
                "href": f"https://example.com/{catalog_id}/catalog.json",
                "portolan_registry:id": catalog_id,
                "portolan_registry:status": "valid",
            }
            for catalog_id in catalog_ids
        ],
    }
    path.write_text(json.dumps(document))


def _run(coro):
    return asyncio.run(coro)


def _grid_fixture(tmp_path: Path, *, with_renders: bool = True):
    """One ``synthcat/grid`` collection shaped like ``copernicus-dem``:
    a local ``items.parquet`` (``geoparquet-items``), two item asset
    keys (``dem``/``hem``), and a collection-level ``renders.dem`` entry
    (the real shape measured live) so an opted-in ``dem`` mosaic gets at
    least one preset."""
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": "N00_E006",
                "bbox": (6.0, 0.0, 7.0, 1.0),
                "assets": {
                    "dem": "https://example.com/N00_E006_DEM.tif",
                    "hem": "https://example.com/N00_E006_HEM.tif",
                },
            },
            {
                "id": "N00_E007",
                "bbox": (7.0, 0.0, 8.0, 1.0),
                "assets": {
                    "dem": "https://example.com/N00_E007_DEM.tif",
                    "hem": "https://example.com/N00_E007_HEM.tif",
                },
            },
        ],
    )
    collection_href = f"file://{tmp_path.as_posix()}/collection.json"
    original: dict = {
        "title": "Grid",
        "description": "A grid collection",
        "license": "CC0-1.0",
        "assets": {"geoparquet-items": {"href": f"file://{items_path.as_posix()}"}},
        "extent": {"spatial": {"bbox": [[6.0, 0.0, 8.0, 1.0]]}},
    }
    if with_renders:
        original["renders"] = {
            "dem": {"assets": ["dem"], "colormap_name": "terrain", "rescale": [[0, 4000]]},
        }
    rows = [
        {
            "catalog": "synthcat",
            "id": "grid",
            "href": collection_href,
            "original": original,
        }
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    return parquet_path, catalogs_path, client


async def _prepare(
    *, registry_parquet, registry_catalogs, client, sources_dir=None, catalog_filter=None
):
    async with client:
        return await manifest.prepare_manifests(
            registry_parquet=registry_parquet,
            registry_catalogs=registry_catalogs,
            previous_path=None,
            catalog_filter=catalog_filter,
            full_probe=False,
            probe_deadline_seconds=30.0,
            now=NOW,
            client=client,
            sources_dir=sources_dir,
        )


def test_mosaic_is_opt_in_and_absent_by_default(tmp_path: Path):
    parquet_path, catalogs_path, client = _grid_fixture(tmp_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    # No overrides.yaml at all -- no mosaic, no record of any kind for
    # this collection (it has no collection-level raster asset either).
    assert result.full["rasters"] == {}


def test_copernicus_dem_yields_one_mosaic_per_item_asset_key(tmp_path: Path):
    parquet_path, catalogs_path, client = _grid_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  synthcat/grid/mosaic/dem:\n"
        "    mosaic: true\n"
        "  synthcat/grid/mosaic/hem:\n"
        "    mosaic: true\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    rasters_section = result.full["rasters"]
    assert set(rasters_section) == {"synthcat/grid/mosaic/dem", "synthcat/grid/mosaic/hem"}

    dem = rasters_section["synthcat/grid/mosaic/dem"]
    assert dem["kind"] == "cog-mosaic"
    assert dem["asset_key"] == "dem"
    assert dem["minzoom"] == mosaics.MOSAIC_QUADKEY_ZOOM
    assert dem["bounds"] == [6.0, 0.0, 8.0, 1.0]
    # The collection's own "renders.dem" entry reaches this mosaic
    # record through the SAME preset ladder a COG record uses.
    assert "dem" in dem["presets"]
    all_hrefs = _all_hrefs(dem["mosaic"])
    assert any("N00_E006_DEM.tif" in href for href in all_hrefs)
    assert any("N00_E007_DEM.tif" in href for href in all_hrefs)

    hem = rasters_section["synthcat/grid/mosaic/hem"]
    assert hem["kind"] == "cog-mosaic"
    # "hem" has no "renders" entry in this fixture -- no preset, so it is
    # excluded from the catalog-facing "renderable" set, but the record
    # (and its warnings) still exist.
    assert hem["presets"] == {}


def test_mosaic_record_classification_presets_via_item_assets_fallback(tmp_path: Path):
    # glc-fcs30d/gwl-fcs30d's own real shape, measured live: no top-level
    # "renders", no top-level "data" asset at all -- the classification
    # ladder rung must fall back to "item_assets.data" (presets.py's own
    # ``_asset_entry`` fallback) to find anything.
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [{"id": "a", "bbox": (0.0, 0.0, 5.0, 5.0), "assets": {"data": "https://example.com/a/a.tif"}}],
    )
    collection_href = f"file://{tmp_path.as_posix()}/collection.json"
    original = {
        "title": "Land cover",
        "description": None,
        "license": "CC0-1.0",
        "assets": {"items": {"href": f"file://{items_path.as_posix()}"}},
        "item_assets": {
            "data": {
                "classification:classes": [
                    {"value": 0, "name": "no-data", "color_hint": "000000", "nodata": True},
                    {"value": 10, "name": "cropland", "color_hint": "FFFF64"},
                ]
            }
        },
    }
    rows = [
        {"catalog": "synthcat", "id": "landcover", "href": collection_href, "original": original}
    ]
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, ["synthcat"])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404)))

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/landcover/mosaic/data:\n    mosaic: true\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    record = result.full["rasters"]["synthcat/landcover/mosaic/data"]
    assert record["kind"] == "cog-mosaic"
    assert "classes" in record["presets"]


# ---------------------------------------------------------------------------
# #39 (#36 G2a/G2b): a collection declares its own mosaic, with no entry in
# sources/ at all, and one representative item COG earns it an rgb preset
# ---------------------------------------------------------------------------


def _naip_fixture(
    tmp_path: Path,
    *,
    item_assets: tuple[str, ...] = ("visual",),
    item_host: str = "example.com",
    serve_items: bool = True,
    renders: dict | None = None,
    other_catalog_collection_href: str | None = None,
    item_band_count: int = 3,
    item_gsd: float | None = None,
    overview: str | None = None,
    overview_band_count: int = 3,
    overview_nodata: str | None = "0",
    overview_overview_count: int = 1,
    serve_overview: bool = True,
    relative_items: bool = False,
):
    """One ``synthcat/naip-2024`` collection shaped like the real
    ``taylor-geospatial/st-louis-naip`` one (#36's first use case): a
    conformant ``collection-mirror`` item mirror, COG ``item_assets``,
    **no** ``renders`` block, and per-item COGs served (as real bytes,
    through ``MockTransport``) from ``item_host``.

    The only deliberate difference from the live catalog is scale -- two
    DOQQs rather than 110 -- and the mirror being a local parquet file,
    since this module stays offline (module docstring).

    ``overview`` (#36 G3) is the href of a collection-level
    ``overview``-role COG -- the one ``st-louis-naip``,
    ``glc-fcs30d`` and ``gwl-fcs30d`` all already carry -- served with
    its own band count, so the band-mismatch half of §18's overview
    preset rule is exercised against real probed bytes. ``item_gsd``
    adds the ``gsd`` column to the mirror.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    item_ids = ("mo_30cm_38090", "mo_30cm_38091")
    # ``relative_items`` is the colombia-earthquake-2026-08-10 shape: the
    # mirror stores a RELATIVE asset href and the item itself lives two
    # levels below the collection, under items/<item id>/ -- so the only
    # thing that can place the asset is the collection's own rel="item"
    # link. The links are absolute here because this fixture's collection
    # is a file:// URL while its COGs are served over https.
    if relative_items:
        hrefs = {
            (item_id, key): f"https://{item_host}/naip/2024/items/{item_id}/{key}.tif"
            for item_id in item_ids
            for key in item_assets
        }
        stored = {(item_id, key): f"./{key}.tif" for item_id in item_ids for key in item_assets}
    else:
        hrefs = {
            (item_id, key): f"https://{item_host}/naip/2024/{item_id}/{key}.tif"
            for item_id in item_ids
            for key in item_assets
        }
        stored = dict(hrefs)
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {
                "id": item_id,
                "bbox": (-90.5 + index * 0.0667, 38.5, -90.4333 + index * 0.0667, 38.5667),
                "assets": {key: stored[(item_id, key)] for key in item_assets},
                **({"gsd": item_gsd} if item_gsd is not None else {}),
            }
            for index, item_id in enumerate(item_ids)
        ],
        resolution_columns=("gsd",) if item_gsd is not None else (),
    )
    original: dict = {
        "title": "NAIP 2024",
        "description": "Scene collection, reference-only",
        "license": "proprietary",
        "assets": {"geoparquet-items": _mirror_asset(f"file://{items_path.as_posix()}")},
        "item_assets": {key: {"type": COG_TYPE, "roles": [key]} for key in item_assets},
        "extent": {"spatial": {"bbox": [[-90.5, 38.5, -90.3, 38.6]]}},
    }
    if overview is not None:
        original["assets"]["overview"] = {
            "href": overview,
            "type": COG_TYPE,
            "roles": ["visual", "overview"],
        }
    if renders is not None:
        original["renders"] = renders
    if relative_items:
        original["links"] = [
            {
                "rel": "item",
                "href": f"https://{item_host}/naip/2024/items/{item_id}/{item_id}.json",
                "type": "application/json",
            }
            for item_id in item_ids
        ]
    rows = [
        {
            "catalog": "synthcat",
            "id": "naip-2024",
            "href": f"file://{tmp_path.as_posix()}/collection.json",
            "original": original,
        }
    ]
    catalog_ids = ["synthcat"]
    if other_catalog_collection_href is not None:
        # A second catalog whose own collection is served from the host
        # this fixture's item COGs live on -- the only thing putting that
        # host in the allowlist, and a collection a ``--catalog synthcat``
        # build filters out of ``run_collections`` (review of #39,
        # finding 2).
        catalog_ids.append("othercat")
        rows.append(
            {
                "catalog": "othercat",
                "id": "othercol",
                "href": other_catalog_collection_href,
                "original": {"title": "Another catalog's collection"},
            }
        )
    parquet_path = tmp_path / "collections.parquet"
    catalogs_path = tmp_path / "catalogs.json"
    _write_registry_parquet(parquet_path, rows)
    _write_catalogs_json(catalogs_path, catalog_ids)

    # Every item COG is the same 8-bit blob: what matters to the ladder
    # is the band count and dtype one representative read finds.
    cog_blob = build_cog_bytes(band_count=item_band_count, overview_count=1)
    served = {href: cog_blob for href in hrefs.values()} if serve_items else {}
    if overview is not None and serve_overview:
        # The overview is a DIFFERENT raster from the items it stands in
        # for -- gwl-fcs30d's own is 4-band RGBA over single-band
        # classification items (measured live 2026-12-14).
        served[_urljoin(f"file://{tmp_path.as_posix()}/collection.json", overview)] = (
            build_cog_bytes(
                band_count=overview_band_count,
                nodata=overview_nodata,
                overview_count=overview_overview_count,
            )
        )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url not in served:
            return httpx.Response(404)
        range_header = request.headers.get("Range", "bytes=0-16383")
        start_s, end_s = range_header[len("bytes=") :].split("-")
        start = int(start_s)
        end = min(int(end_s), len(served[url]) - 1)
        return httpx.Response(
            206,
            content=served[url][start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(served[url])}"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return parquet_path, catalogs_path, client


def test_a_collection_declared_mosaic_needs_no_entry_in_sources(tmp_path: Path):
    # #39's acceptance criterion, in miniature: a spec-conformant imagery
    # catalog gets a served mosaic with NO sources/ entry of any kind --
    # no sources_dir is passed at all here.
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    rasters_section = result.full["rasters"]
    assert set(rasters_section) == {"synthcat/naip-2024/mosaic/visual"}
    record = rasters_section["synthcat/naip-2024/mosaic/visual"]
    assert record["kind"] == "cog-mosaic"
    assert record["asset_key"] == "visual"
    assert record["mosaic"]["item_count"] == 2
    assert record["bounds"] == [-90.5, 38.5, -90.3, 38.6]


def test_a_representative_item_probe_earns_plain_rgb_imagery_a_natural_preset(tmp_path: Path):
    # #36 G2b, the decisive half: st-louis-naip carries no "renders",
    # no "classification:classes" and no sidecar, so before #39 its
    # mosaic reached `presets: {}` -- which contracts.md §18 reads as "no
    # tiles, no TileJSON, no WMTS layer and no OGC collection". One
    # ranged read of ONE item COG is what turns that into a served map.
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert set(record["presets"]) == {"natural"}
    assert record["presets"]["natural"]["bidx"] == [1, 2, 3]


def test_a_mosaic_whose_representative_item_cannot_be_probed_falls_back(tmp_path: Path):
    # The neutral probe is still the floor: an unreachable (404) item COG
    # costs this mosaic its probe-shaped rungs, never the record, and
    # never the run.
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, serve_items=False)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert record["kind"] == "cog-mosaic"
    assert record["presets"] == {}


def test_an_unprobeable_representative_item_is_named_in_a_warning(tmp_path: Path):
    """The step that used to be invisible. A 404 representative leaves the
    ladder on the neutral probe, which yields no preset, which leaves the
    record serving nothing (the test above) -- and the only trace anywhere
    was an INFO-level httpx line naming a URL, with nothing saying which
    collection it belonged to. colombia-earthquake-2026-08-10 lost every
    one of its mosaics exactly this way."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, serve_items=False)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    named = [w for w in result.warnings if "representative item" in w]
    assert len(named) == 1, result.warnings
    assert "synthcat/naip-2024/mosaic/visual" in named[0]
    # The url and the probe's own reason (which carries the status).
    assert ".tif" in named[0]
    assert "could not be probed" in named[0]
    assert "serve nothing" in named[0]


def test_a_probeable_representative_item_produces_no_such_warning(tmp_path: Path):
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    assert [w for w in result.warnings if "representative item" in w] == []


def test_an_overrides_preset_still_outranks_the_representative_probe(tmp_path: Path):
    # Ladder rung 1 is unchanged by #39: whatever the representative item
    # looks like, overrides.yaml wins.
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  synthcat/naip-2024/mosaic/visual:\n"
        "    presets:\n"
        "      cir:\n"
        "        bidx: [4, 1, 2]\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert set(record["presets"]) == {"cir"}


def test_collection_renders_still_outrank_the_representative_probe(tmp_path: Path):
    # Rung 2 as well: #36 G2b fix 2 (a collection-level "renders" entry
    # naming the ITEM asset key) remains the publisher's own handle, and
    # the probe only fills in when they have not used it.
    parquet_path, catalogs_path, client = _naip_fixture(
        tmp_path,
        renders={"natural-color": {"assets": ["visual"], "bidx": [1, 2, 3]}},
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert set(record["presets"]) == {"natural-color"}


def test_overrides_mosaic_false_suppresses_an_auto_detected_mosaic(tmp_path: Path):
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/naip-2024/mosaic/visual:\n    mosaic: false\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    assert result.full["rasters"] == {}


def test_a_suppressor_matching_nothing_is_reported(tmp_path: Path):
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/naip-2024/mosaic/nope:\n    mosaic: false\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    assert set(result.full["rasters"]) == {"synthcat/naip-2024/mosaic/visual"}
    assert any(
        "nope" in warning and "nothing proposed it" in warning for warning in result.warnings
    )


def test_item_hrefs_on_a_host_no_registry_entry_uses_are_refused(tmp_path: Path):
    # #36 "Host safety" end to end: st-louis-naip's own `data` asset lives
    # on a Planetary Computer host no registry catalog entry serves from,
    # so a mosaic of it reads nothing until an admin says otherwise.
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, item_host="naipeuwest.example")
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    assert result.full["rasters"] == {}
    assert any("mosaic host allowlist" in warning for warning in result.warnings)


def test_overrides_mosaic_hosts_admits_a_foreign_item_host(tmp_path: Path):
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, item_host="naipeuwest.example")
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "mosaic_hosts:\n"
        "  - host: naipeuwest.example\n"
        "    reason: the publisher's own upstream imagery host\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert record["mosaic"]["item_count"] == 2
    assert all(href.startswith("https://naipeuwest.example/") for href in record["mosaic"]["items"])


def test_one_mosaic_per_cog_item_asset_key(tmp_path: Path):
    parquet_path, catalogs_path, client = _naip_fixture(
        tmp_path, item_assets=("data", "visual")
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    assert set(result.full["rasters"]) == {
        "synthcat/naip-2024/mosaic/data",
        "synthcat/naip-2024/mosaic/visual",
    }


def test_auto_detected_mosaics_respect_MAX_RASTERS_PER_CATALOG(monkeypatch, tmp_path: Path):
    # Auto-detection can propose far more mosaics than an admin ever
    # typed, so the same per-catalog ceiling rasters.cap_per_catalog
    # applies to collection-level assets applies here -- in raster-ID
    # order, so which ones survive never depends on dict order.
    from portolan_tiles_sync import rasters as rasters_mod

    monkeypatch.setattr(rasters_mod, "MAX_RASTERS_PER_CATALOG", 1)
    parquet_path, catalogs_path, client = _naip_fixture(
        tmp_path, item_assets=("data", "visual")
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    assert set(result.full["rasters"]) == {"synthcat/naip-2024/mosaic/data"}
    assert any("raster limit" in warning for warning in result.warnings)


def test_an_auto_detected_mosaic_re_syncs_byte_identically(tmp_path: Path):
    # contracts.md §8's determinism rule, through the auto-detection path:
    # two runs over the same inputs produce the same bytes, sort_keys and
    # all. (``_naip_fixture`` builds a fresh client per run, since an
    # httpx client is single-use here.)
    first_parquet, first_catalogs, first_client = _naip_fixture(tmp_path / "a")
    second_parquet, second_catalogs, second_client = _naip_fixture(tmp_path / "b")
    first = _run(
        _prepare(
            registry_parquet=str(first_parquet),
            registry_catalogs=str(first_catalogs),
            client=first_client,
        )
    )
    second = _run(
        _prepare(
            registry_parquet=str(second_parquet),
            registry_catalogs=str(second_catalogs),
            client=second_client,
        )
    )

    def _documents(result):
        return mosaics.documents_for(result.full)

    first_docs, second_docs = _documents(first), _documents(second)
    # #42: a root plus its quadkey-prefix shards, not one document.
    assert set(first_docs) == {
        "raster/synthcat/naip-2024/mosaic/visual/mosaic.json",
        "raster/synthcat/naip-2024/mosaic/visual/mosaic/0.json",
    }
    # The item hrefs differ only by the tmp_path the mirror was read from,
    # which is not part of the document at all -- compare the documents
    # themselves, byte for byte.
    assert json.dumps(first_docs, sort_keys=True) == json.dumps(second_docs, sort_keys=True)


# ---------------------------------------------------------------------------
# Review of #39: nothing is dropped silently, and the host allowlist is
# derived from the whole crawl even under --catalog
# ---------------------------------------------------------------------------


def test_two_item_asset_keys_that_sanitize_alike_warn_instead_of_vanishing():
    # Finding 1: contracts.md §1's asset-key grammar replaces every
    # character outside it with "-", so "q1 image" and "q1-image" are one
    # raster-ID segment. The first in asset-key order keeps the id (one
    # served mosaic beats none, the same call rasters.assign_raster_ids
    # makes) and the loser is NAMED, never silently gone.
    collection = _collection(
        catalog="synthcat",
        id="naip-2024",
        original={
            "assets": {"geoparquet-items": _mirror_asset("https://example.com/items.parquet")},
            "item_assets": {"q1-image": {"type": COG_TYPE}, "q1 image": {"type": COG_TYPE}},
        },
    )
    warnings: list[str] = []
    targets = manifest._mosaic_targets([collection], {}, warnings=warnings)
    assert [target.raster_id for target in targets] == ["synthcat/naip-2024/mosaic/q1-image"]
    assert [target.asset_key for target in targets] == ["q1 image"]
    assert len(warnings) == 1
    assert "'q1-image'" in warnings[0]
    assert "only the latter is mosaiced" in warnings[0]


def test_distinct_item_asset_keys_still_both_become_targets():
    collection = _collection(
        catalog="synthcat",
        id="naip-2024",
        original={
            "assets": {"geoparquet-items": _mirror_asset("https://example.com/items.parquet")},
            "item_assets": {"data": {"type": COG_TYPE}, "visual": {"type": COG_TYPE}},
        },
    )
    warnings: list[str] = []
    targets = manifest._mosaic_targets([collection], {}, warnings=warnings)
    assert [target.raster_id for target in targets] == [
        "synthcat/naip-2024/mosaic/data",
        "synthcat/naip-2024/mosaic/visual",
    ]
    assert warnings == []


def test_a_catalog_filtered_build_keeps_another_catalogs_hosts_in_the_allowlist(tmp_path: Path):
    # Finding 2: ``--catalog synthcat`` narrows run_collections, so the
    # allowlist is built from the pre-filter snapshot of the crawl (and
    # from run_catalogs, which catalog_filter never touches). Here the
    # ONLY thing admitting the item host is a collection belonging to the
    # other catalog -- if the filtered list were used, this mosaic would
    # lose every item.
    parquet_path, catalogs_path, client = _naip_fixture(
        tmp_path,
        item_host="items.other.example",
        other_catalog_collection_href="https://items.other.example/othercol/collection.json",
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            catalog_filter={"synthcat"},
        )
    )
    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert record["mosaic"]["item_count"] == 2
    assert not any("mosaic host allowlist" in warning for warning in result.warnings)


def test_a_hostless_https_item_href_is_refused_without_naming_an_empty_host(tmp_path: Path):
    # Finding 5: ``_is_https`` is a scheme-prefix test, so a row resolving
    # to "https:///a.tif" (no authority at all) reaches the allowlist with
    # no hostname. It is refused like any other, and the warning says so
    # rather than listing an empty host name.
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "https:///a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, allowed_hosts=frozenset({"known.example"})
    )
    assert document is None
    allowlist_warning = next(w for w in warnings if "mosaic host allowlist" in w)
    assert "1 item href(s) skipped" in allowlist_warning
    assert "no hostname at all" in allowlist_warning


# ---------------------------------------------------------------------------
# #36 G3 / #40 end to end: the overview fallback and the derived ceiling on a
# real, collection-declared mosaic record (contracts.md §17/§18)
# ---------------------------------------------------------------------------

OVERVIEW_HREF = "https://example.com/naip/2024/overview.tif"


def _naip_result(tmp_path: Path, **kwargs):
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, **kwargs)
    return _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
        )
    )


def _visual_record(result) -> dict:
    return result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]


def test_an_overview_cog_becomes_the_records_below_minzoom_fallback(tmp_path: Path):
    # #36 G3's first half, end to end: the collection's own overview COG
    # is recorded, and the record's own minzoom drops to 0 -- which is
    # what makes ONE XYZ URL span z0 to native resolution. The item
    # index's own floor stays, under its own field, because that is the
    # zoom the engine switches datasets at.
    result = _naip_result(tmp_path, overview=OVERVIEW_HREF)
    record = _visual_record(result)
    assert record["overview_href"] == OVERVIEW_HREF
    assert record["minzoom"] == 0
    assert record["mosaic_minzoom"] == record["mosaic"]["minzoom"] > 0
    # Same band count and dtype as the items -> the record's own presets
    # apply to the overview unchanged (§18's overview preset rule).
    assert record["overview_preset"] is None
    # manifest-full.schema.json's raster record is additionalProperties:
    # false, so this also pins the three new field NAMES, not just their
    # values.
    schema_path = Path(__file__).resolve().parents[2] / "schema" / "manifest-full.schema.json"
    jsonschema.validate(result.full, json.loads(schema_path.read_text()))


def test_an_overview_whose_nodata_differs_does_not_inherit_the_items_preset(tmp_path: Path):
    # Review of #40: a preset's own ``nodata`` is a PIXEL VALUE. The
    # items here declare 0 and this overview declares none, so reusing
    # the record's presets on it would treat real zeros as holes. Same
    # band count and dtype, so only the nodata test separates them --
    # the record falls to the neutral treatment instead.
    record = _visual_record(
        _naip_result(tmp_path, overview=OVERVIEW_HREF, overview_nodata=None)
    )
    assert record["overview_href"] == OVERVIEW_HREF
    assert record["overview_preset"] is not None
    assert record["overview_preset"]["bidx"] == [1, 2, 3]
    # The neutral preset is derived from the OVERVIEW's own probe, so it
    # carries the overview's nodata (none), never the items'.
    assert record["overview_preset"]["nodata"] is None
    assert record["minzoom"] == 0


def test_an_overview_with_a_different_band_count_gets_a_neutral_rgb_preset(tmp_path: Path):
    # The band-mismatch case, measured live on gwl-fcs30d: single-band
    # classification items under a multi-band visual overview. Rendering
    # the items' colormap preset against that overview would run its red
    # channel through a land-cover palette, so the record carries one
    # neutral treatment instead.
    record = _visual_record(
        _naip_result(
            tmp_path,
            overview=OVERVIEW_HREF,
            item_band_count=1,
            overview_band_count=4,
        )
    )
    assert record["overview_href"] == OVERVIEW_HREF
    assert record["overview_preset"]["bidx"] == [1, 2, 3]
    assert record["minzoom"] == 0


def test_an_overview_that_is_neither_compatible_nor_rgb_keeps_the_hard_floor(tmp_path: Path):
    # A single-band overview of a 3-band mosaic: the ladder's rgb rung
    # cannot render it and the items' presets do not fit it, so #17's
    # hard floor stands rather than a guess.
    result = _naip_result(
        tmp_path, overview=OVERVIEW_HREF, item_band_count=3, overview_band_count=1
    )
    record = _visual_record(result)
    assert record["overview_href"] is None
    assert record["minzoom"] == record["mosaic_minzoom"] > 0
    assert any("not used below minzoom" in warning for warning in result.warnings)


def test_an_unreachable_overview_keeps_the_hard_floor_and_warns(tmp_path: Path):
    result = _naip_result(tmp_path, overview=OVERVIEW_HREF, serve_overview=False)
    record = _visual_record(result)
    assert record["overview_href"] is None
    assert record["minzoom"] == record["mosaic_minzoom"]
    assert any("could not be probed" in warning for warning in result.warnings)


def test_an_overview_without_overviews_of_its_own_is_not_used(tmp_path: Path):
    # A pyramid-less GeoTIFF read at z0 is a whole-file fetch -- exactly
    # what a below-minzoom fallback must never issue.
    result = _naip_result(
        tmp_path, overview=OVERVIEW_HREF, overview_overview_count=0
    )
    record = _visual_record(result)
    assert record["overview_href"] is None
    assert any("no overview level" in warning for warning in result.warnings)


def test_a_non_https_overview_href_is_refused_by_the_same_gate_a_cog_asset_gets(tmp_path: Path):
    # rasters._cog_skip_reason itself, not a copy of it: this fixture's
    # collection href is a file:// URL, so a relative overview href
    # resolves to file:// -- refused, with the record keeping its floor.
    result = _naip_result(tmp_path, overview="./overview.tif")
    record = _visual_record(result)
    assert record["overview_href"] is None
    assert any("overview asset skipped" in warning for warning in result.warnings)


def test_a_mosaics_maxzoom_comes_from_its_items_gsd(tmp_path: Path):
    # #36 G3's second half, end to end: 30 cm DOQQs near 38.5°N, so the
    # record advertises z19 rather than the hardcoded 22 -- above which
    # the engine refuses instead of issuing an 8x upsampling read.
    record = _visual_record(_naip_result(tmp_path, item_gsd=0.3))
    assert record["maxzoom"] == 19
    assert record["mosaic"]["maxzoom"] == 19


def test_a_mosaic_without_a_gsd_column_keeps_the_default_ceiling(tmp_path: Path):
    record = _visual_record(_naip_result(tmp_path))
    assert record["maxzoom"] == mosaics.MAX_RASTER_ZOOM


def test_the_overview_and_the_derived_ceiling_survive_a_re_sync_byte_identically(
    tmp_path: Path,
):
    first = _naip_result(tmp_path / "a", overview=OVERVIEW_HREF, item_gsd=0.3)
    second = _naip_result(tmp_path / "b", overview=OVERVIEW_HREF, item_gsd=0.3)
    first_record = _visual_record(first)
    second_record = _visual_record(second)
    for field in ("overview_href", "overview_preset", "minzoom", "mosaic_minzoom", "maxzoom"):
        assert first_record[field] == second_record[field]


# ---------------------------------------------------------------------------
# #42: the real national case, against the real mirror. Marked ``network``
# (``pyproject.toml``: "tests that need network access; excluded from the
# default run") because it downloads nthh's own 45 MB stac-geoparquet item
# mirror -- run it with ``uv run pytest -m network -k naip_parquet``. Every
# other test in this module stays offline.
# ---------------------------------------------------------------------------

#: ``nthh-data-publications/naip``'s own item mirror (#36's own measurement:
#: 45 MB, 245,554 items, 2021 -> 2025-11), keyed ``quads`` on the collection
#: and found by ``items_asset_href``'s fallback.
_NAIP_PARQUET = "https://data.source.coop/nthh/naip/stac/naip.parquet"


@pytest.mark.network
def test_the_real_naip_parquet_shards_under_the_document_cap():
    """The end-to-end national proof: scan the real 245,554-item mirror,
    build the real document, shard it, and measure every shard against
    the real cap. Asserts the MECHANISM only -- nothing here registers
    ``nthh-data-publications/naip`` as a mosaic (that needs its own
    ``item_assets`` COG entry, which the collection does not carry yet,
    plus #43's per-year slices)."""
    from portolan_tiles_sync.documents import MAX_DOCUMENT_BYTES
    from portolan_tiles_sync.siteio import compact_json_body

    document, warnings = mosaics.mosaic_for(
        _NAIP_PARQUET,
        ["image"],
        None,
        allowed_hosts=frozenset({"data.source.coop"}),
    )
    assert document is not None, warnings
    assert document["item_count"] > 200_000, document["item_count"]

    root, shards = mosaics.shard_mosaic(document)
    sizes = [len(compact_json_body(shard).encode("utf-8")) for shard in shards.values()]
    assert max(sizes) <= mosaics.MOSAIC_SHARD_TARGET_BYTES, max(sizes)
    assert max(sizes) < MAX_DOCUMENT_BYTES
    assert len(compact_json_body(root).encode("utf-8")) < MAX_DOCUMENT_BYTES
    # The unsharded document is what #36 G5 measured as impossible.
    assert len(compact_json_body(document).encode("utf-8")) > MAX_DOCUMENT_BYTES


# ---------------------------------------------------------------------------
# #50: pricing, the per-run item budget and its admission tiers
#
# The outage these cover: auto-detection (#36 G2a, PR #46) turned
# ``overrides.yaml``'s seven mosaic ids into 3,158 auto-detected candidates
# across the live registry, whose serial item-mirror scans measured ~53
# minutes -- past the job's own 45-minute ``timeout-minutes``, so every
# ``sync.yml`` run from 2026-12-13 20:04 UTC on was killed mid-build and
# published nothing. ``count_items`` + ``admit_within_budget`` are the
# half of the fix that bounds the run's VOLUME (the 1,283 candidates that
# survive ``MAX_RASTERS_PER_CATALOG`` carry 24,303,563 item rows between
# them, measured at 148-545 bytes of ``full.json`` each); the bounded pool
# in ``manifest`` is the half that bounds its TIME.
# ---------------------------------------------------------------------------


def test_count_items_reads_the_row_count(tmp_path: Path):
    items_path = tmp_path / "items.parquet"
    _write_items_parquet(
        items_path,
        [
            {"id": f"i{index}", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "a.tif"}}
            for index in range(5)
        ],
    )
    count, warnings = mosaics.count_items(f"file://{items_path.as_posix()}")
    assert count == 5
    assert warnings == []


def test_count_items_reports_an_unreadable_mirror_instead_of_raising(tmp_path: Path):
    """Auto-detection prices collections nobody opted in, so a mirror that
    is missing or not parquet at all must cost its own candidate and no
    more -- the same degradation ``mosaic_for`` already documents."""
    missing = f"file://{(tmp_path / 'nope.parquet').as_posix()}"
    count, warnings = mosaics.count_items(missing)
    assert count is None
    assert len(warnings) == 1
    assert "could not read item count" in warnings[0]


def _priced(*rows: tuple[str, int | None, int]) -> list[mosaics.BudgetCandidate]:
    return [
        mosaics.BudgetCandidate(key=key, item_count=count, tier=tier) for key, count, tier in rows
    ]


def test_admit_within_budget_admits_everything_that_fits():
    decisions, warnings = mosaics.admit_within_budget(
        _priced(("a", 10, mosaics.ADMIT_NEW), ("b", 20, mosaics.ADMIT_NEW)), budget=100
    )
    assert [(d.key, d.admitted) for d in decisions] == [("a", True), ("b", True)]
    # No deferral, so not one budget warning either: a run that fits says
    # nothing, exactly as it did before this budget existed.
    assert warnings == []


def test_admit_within_budget_defers_what_does_not_fit_and_names_each_one():
    decisions, warnings = mosaics.admit_within_budget(
        _priced(
            ("small", 10, mosaics.ADMIT_NEW),
            ("huge", 500, mosaics.ADMIT_NEW),
            ("also-huge", 400, mosaics.ADMIT_NEW),
        ),
        budget=100,
    )
    assert [(d.key, d.admitted) for d in decisions] == [
        ("small", True),
        ("huge", False),
        ("also-huge", False),
    ]
    # #50's own rule for a cap: a deferred dataset is never a bare count.
    assert any("'also-huge' deferred" in warning and "400 items" in warning for warning in warnings)
    assert any("'huge' deferred" in warning and "500 items" in warning for warning in warnings)
    assert warnings[-1] == (
        "mosaic item budget: 1 mosaic(s) built with 10 of 100 items; 2 deferred"
    )


def test_a_budget_exempt_mosaics_scan_volume_is_still_reported():
    """Review of #111: `ADMIT_OPTED_IN`/`ADMIT_SERVING` are exempt from the
    BUDGET, and deliberately so -- but their items are still scanned every
    run, and this summary line is the one cost number the runbook teaches
    an operator to read. Counting an exempt record among "N mosaic(s)
    built" while leaving its items out of the figure beside it
    under-reported real per-run scan work by the whole of the largest
    record on the service (one exempt band-group record measured ~1.0M
    items a night). Reported BESIDE `spent`, never added to it: adding it
    would change what the budget means."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(
            ("budgeted", 10, mosaics.ADMIT_NEW),
            ("opted-in", 1000, mosaics.ADMIT_OPTED_IN),
            ("serving", 500, mosaics.ADMIT_SERVING),
            ("deferred", 5000, mosaics.ADMIT_NEW),
        ),
        budget=100,
    )
    assert [(d.key, d.admitted) for d in decisions] == [
        ("budgeted", True),
        ("opted-in", True),
        ("serving", True),
        ("deferred", False),
    ]
    # `spent` still counts only what the budget governs...
    assert "3 mosaic(s) built with 10 of 100 items" in warnings[-1]
    # ...and the exempt volume is visible rather than silent.
    assert "2 budget-exempt mosaic(s) scanned a further 1500 items" in warnings[-1]


def test_a_run_with_no_exempt_mosaic_says_nothing_about_exemption():
    """The clause is absent, not zeroed -- a run that fits still says
    nothing, exactly as before."""
    _decisions, warnings = mosaics.admit_within_budget(
        _priced(("small", 10, mosaics.ADMIT_NEW), ("huge", 500, mosaics.ADMIT_NEW)),
        budget=100,
    )
    assert "budget-exempt" not in warnings[-1]


def test_a_stepped_candidate_too_big_for_the_whole_budget_degrades_to_plain():
    """Task 3's deferred minor, now in scope: a stepped candidate whose
    ``count x scan_count`` exceeds the WHOLE budget used to be "deferred
    to a later run" every run forever -- no later run has a bigger budget,
    so the line was simply untrue. When the plain pass alone fits, the
    candidate is DEGRADED to it instead, and told so."""
    decisions, warnings = mosaics.admit_within_budget(
        [
            mosaics.BudgetCandidate(
                key="stepped", item_count=40, tier=mosaics.ADMIT_NEW, scan_count=4
            )
        ],
        budget=100,
    )

    # 40 x 4 = 160 is past the whole budget; one pass over 40 is not.
    assert [(d.key, d.admitted, d.plain_only) for d in decisions] == [("stepped", True, True)]
    assert any("plain mosaic" in w and "no later run" in w for w in warnings), warnings
    assert not any("deferred to a later run" in w for w in warnings), warnings


def test_a_per_file_stepped_candidate_degrades_on_its_mirrors_own_count():
    """Review of R9, important 1: per-URL steps have ``scan_count`` 1, so
    their charge IS ``item_count`` (the sum over separate step tables) and
    the degrade cannot be tested against it. The plain fall-back reads the
    MIRROR, so ``plain_items`` is what decides -- 1,000 items of steps
    past a budget of 100, falling back to the mirror's own 30."""
    decisions, warnings = mosaics.admit_within_budget(
        [
            mosaics.BudgetCandidate(
                key="quarterly",
                item_count=1_000,
                largest_items=400,
                plain_items=30,
                tier=mosaics.ADMIT_NEW,
                scan_count=1,
            )
        ],
        budget=100,
    )

    assert [(d.key, d.admitted, d.plain_only) for d in decisions] == [("quarterly", True, True)]
    assert not any("deferred to a later run" in w for w in warnings), warnings
    # The mirror's own count is what was charged and what the line names,
    # and no scan count is named: each step table is read once.
    assert any(
        "ONE plain mosaic" in w and "1000 items" in w and "(30 items)" in w and "scan(s)" not in w
        for w in warnings
    ), warnings


def test_a_degraded_then_deferred_candidate_names_no_scan_count():
    """Review finding M2: a candidate that degrades to plain and STILL
    does not fit carries ``charge == plain_items``, which is BELOW its own
    item count -- and ``charge // count`` printed that as "over 0
    scan(s)". The degrade line already names both numbers, so the
    deferral line simply says nothing about scans."""
    decisions, warnings = mosaics.admit_within_budget(
        [
            mosaics.BudgetCandidate(
                key="a-filler", item_count=100, tier=mosaics.ADMIT_NEW, scan_count=1
            ),
            mosaics.BudgetCandidate(
                key="b-quarterly",
                item_count=1_000,
                largest_items=400,
                plain_items=30,
                tier=mosaics.ADMIT_NEW,
                scan_count=1,
            ),
        ],
        budget=100,
    )

    assert [(d.key, d.admitted) for d in decisions] == [("a-filler", True), ("b-quarterly", False)]
    deferral = [w for w in warnings if "deferred to a later run" in w]
    assert len(deferral) == 1, warnings
    assert "over 0 scan(s)" not in deferral[0]
    assert "scan(s)" not in deferral[0], deferral[0]
    assert "its 1000 items do not fit" in deferral[0]


def test_a_candidate_whose_largest_step_is_oversized_is_refused_on_that_step():
    """The ceiling's boundary: ``largest_items`` past ``MAX_MOSAIC_ITEMS``
    is refused outright, and the refusal names the largest STEP's count --
    the number that broke the ceiling -- not the sum the run would pay."""
    decisions, warnings = mosaics.admit_within_budget(
        [
            mosaics.BudgetCandidate(
                key="quarterly",
                item_count=mosaics.MAX_MOSAIC_ITEMS * 3,
                largest_items=mosaics.MAX_MOSAIC_ITEMS + 1,
                plain_items=10,
                tier=mosaics.ADMIT_NEW,
            )
        ],
        budget=mosaics.MAX_MOSAIC_ITEMS * 10,
    )

    assert [(d.key, d.admitted) for d in decisions] == [("quarterly", False)]
    assert warnings == [
        f"mosaic 'quarterly' refused: its largest step's {mosaics.MAX_MOSAIC_ITEMS + 1} "
        f"items exceed MAX_MOSAIC_ITEMS ({mosaics.MAX_MOSAIC_ITEMS}); no later run will "
        "build it either"
    ]


def test_a_stepped_candidate_that_fits_a_later_run_is_still_deferred_not_degraded():
    """The degrade is only for a charge no run could ever fit. One that
    merely does not fit what is LEFT of this run keeps its honest
    deferral, because the next run really will build it stepped: 50 items
    over two scans is 100, which a whole budget of 100 fits and the 90
    left after the first candidate does not."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(("first", 10, mosaics.ADMIT_NEW))
        + [
            mosaics.BudgetCandidate(
                key="stepped", item_count=50, tier=mosaics.ADMIT_NEW, scan_count=2
            )
        ],
        budget=100,
    )

    assert [(d.key, d.admitted) for d in decisions] == [("first", True), ("stepped", False)]
    assert any("'stepped' deferred to a later run" in w for w in warnings), warnings
    assert all(not d.plain_only for d in decisions)


def test_the_item_ceiling_reads_one_mosaic_not_the_sum_of_separate_step_tables():
    """``MAX_MOSAIC_ITEMS`` is about how many items ONE mosaic may hold.
    A partition-per-file candidate's ``item_count`` is the SUM over its
    step tables (what the run pays), so the ceiling reads
    ``largest_items`` instead -- otherwise a catalog no step of which is
    oversized would be refused outright, which is R9's headline case at
    36 quarters of 29,738 items."""
    decisions, warnings = mosaics.admit_within_budget(
        [
            mosaics.BudgetCandidate(
                key="quarterly",
                item_count=mosaics.MAX_MOSAIC_ITEMS + 100,
                largest_items=10,
                tier=mosaics.ADMIT_SERVING,
            )
        ],
        budget=10,
    )

    assert [(d.key, d.admitted) for d in decisions] == [("quarterly", True)]
    assert warnings == []


def test_admit_within_budget_keeps_the_callers_order_in_its_decisions():
    """Admission is reordered internally (tier, then size); the decisions
    are not -- the caller zips them against its own target list."""
    decisions, _ = mosaics.admit_within_budget(
        _priced(("z", 1, mosaics.ADMIT_NEW), ("a", 2, mosaics.ADMIT_NEW)), budget=100
    )
    assert [d.key for d in decisions] == ["z", "a"]


def test_admit_within_budget_exempts_an_opted_in_mosaic_from_the_budget():
    """``ADMIT_OPTED_IN`` is exempt, not merely preferred: an admin typed
    the id, so it is built however far past the budget it is."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(("opted-in", 10_000, mosaics.ADMIT_OPTED_IN)), budget=10
    )
    assert [(d.key, d.admitted) for d in decisions] == [("opted-in", True)]
    assert warnings == []


def test_admit_within_budget_exempts_an_already_served_mosaic_from_the_budget():
    """The regression this exemption exists for: run 49298515164 published
    1,283 mosaics, and a budget that merely *preferred* a served mosaic
    would have retired ~350 of them on the very next run. Raster records
    have no graceful retirement, so they would simply vanish."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(("already-serving", 10_000, mosaics.ADMIT_SERVING)), budget=10
    )
    assert [(d.key, d.admitted) for d in decisions] == [("already-serving", True)]
    assert warnings == []


def test_admit_within_budget_does_not_charge_exempt_tiers_against_new_ones():
    """The budget is what one run may ADD: an exempt mosaic's items are
    not spent, so a served giant never starves a small newcomer."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(
            ("served-giant", 10_000, mosaics.ADMIT_SERVING),
            ("opted-giant", 10_000, mosaics.ADMIT_OPTED_IN),
            ("newcomer", 10, mosaics.ADMIT_NEW),
        ),
        budget=10,
    )
    assert all(decision.admitted for decision in decisions)
    assert warnings == []


def test_admit_within_budget_still_caps_a_new_mosaic_beside_exempt_ones():
    decisions, warnings = mosaics.admit_within_budget(
        _priced(
            ("served-giant", 10_000, mosaics.ADMIT_SERVING),
            ("newcomer", 11, mosaics.ADMIT_NEW),
        ),
        budget=10,
    )
    assert [(d.key, d.admitted) for d in decisions] == [
        ("served-giant", True),
        ("newcomer", False),
    ]
    assert any("'newcomer' deferred" in warning for warning in warnings)


def test_admit_within_budget_takes_the_smallest_first_within_one_tier():
    """Smallest-first inside a tier maximizes how many distinct datasets
    one budget serves, and means a 5-item mosaic is never displaced by a
    600,000-item one."""
    decisions, _ = mosaics.admit_within_budget(
        _priced(
            ("big", 90, mosaics.ADMIT_NEW),
            ("tiny-a", 10, mosaics.ADMIT_NEW),
            ("tiny-b", 10, mosaics.ADMIT_NEW),
        ),
        budget=100,
    )
    assert [(d.key, d.admitted) for d in decisions] == [
        ("big", False),
        ("tiny-a", True),
        ("tiny-b", True),
    ]


def test_admit_within_budget_breaks_size_ties_by_key_deterministically():
    first, _ = mosaics.admit_within_budget(
        _priced(("b", 10, mosaics.ADMIT_NEW), ("a", 10, mosaics.ADMIT_NEW)), budget=10
    )
    second, _ = mosaics.admit_within_budget(
        _priced(("a", 10, mosaics.ADMIT_NEW), ("b", 10, mosaics.ADMIT_NEW)), budget=10
    )
    # 'a' wins the single slot whichever order it was handed in.
    assert {d.key for d in first if d.admitted} == {"a"}
    assert {d.key for d in second if d.admitted} == {"a"}


def test_admit_within_budget_does_not_admit_or_charge_a_mosaic_over_max_mosaic_items():
    """``mosaic_for`` would refuse it anyway, so paying a scan to be told
    that -- or charging the budget for items that will never be built --
    would both be wrong."""
    decisions, _ = mosaics.admit_within_budget(
        _priced(
            ("oversized", mosaics.MAX_MOSAIC_ITEMS + 1, mosaics.ADMIT_NEW),
            ("ordinary", 10, mosaics.ADMIT_NEW),
        ),
        budget=100,
    )
    by_key = {d.key: d.admitted for d in decisions}
    assert by_key == {"oversized": False, "ordinary": True}


def test_admit_within_budget_warns_about_a_mosaic_over_max_mosaic_items():
    """Review of #50, finding 2: an earlier cut claimed ``mosaic_for``'s
    own refusal warning covered this. It cannot -- ``mosaic_for`` only
    runs for an ADMITTED candidate -- so an oversized mirror was dropped
    in total silence, the one thing a cap must never do."""
    _, warnings = mosaics.admit_within_budget(
        _priced(("oversized", mosaics.MAX_MOSAIC_ITEMS + 1, mosaics.ADMIT_NEW)), budget=100
    )
    assert len(warnings) == 1
    assert "'oversized' refused" in warnings[0]
    assert str(mosaics.MAX_MOSAIC_ITEMS) in warnings[0]
    # Refused outright, never described as waiting for a later run.
    assert "deferred" not in warnings[0]


def test_admit_within_budget_warns_once_for_an_oversized_exempt_mosaic():
    """``MAX_MOSAIC_ITEMS`` bounds every tier, exemptions included -- and
    still produces exactly one line, not one per tier rule."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(("oversized-opted", mosaics.MAX_MOSAIC_ITEMS + 1, mosaics.ADMIT_OPTED_IN)),
        budget=100,
    )
    assert [(d.key, d.admitted) for d in decisions] == [("oversized-opted", False)]
    assert len(warnings) == 1
    assert "'oversized-opted' refused" in warnings[0]


def test_admit_within_budget_admits_an_unpriced_mosaic_free_of_charge():
    """A mirror whose count could not be read has nothing to price it
    with, and deferring it would turn one transient failure into a
    silently missing dataset."""
    decisions, warnings = mosaics.admit_within_budget(
        _priced(("unpriced", None, mosaics.ADMIT_NEW), ("priced", 100, mosaics.ADMIT_NEW)),
        budget=100,
    )
    assert [(d.key, d.admitted) for d in decisions] == [("unpriced", True), ("priced", True)]
    assert warnings == []


def test_count_items_turns_a_non_duckdb_exception_into_a_warning(monkeypatch):
    """Review of #50, finding 1: ``count_items`` runs inside
    ``manifest._in_pool``, a bare ``ThreadPoolExecutor.map`` with no
    ``guard.item_guard`` around the worker (the serial path it replaced
    had one). ``map`` re-raises a worker's exception in the CALLER, so a
    non-``duckdb`` failure used to propagate out of the pool and abort the
    whole of ``prepare_manifests`` -- the exact "one publisher's bad
    mirror ends the run" failure this change exists to remove."""

    def _boom(url):
        raise OSError("extension directory is read-only")

    monkeypatch.setattr(mosaics, "_connect", _boom)
    count, warnings = mosaics.count_items("https://example.com/items.parquet")

    assert count is None
    assert len(warnings) == 1
    assert "could not read item count" in warnings[0]
    # The TYPE, not the message: an arbitrary exception's text may quote
    # publisher bytes (``guard.failure_warning``'s own convention).
    assert "OSError" in warnings[0]
    assert "read-only" not in warnings[0]


def test_count_items_still_lets_keyboard_interrupt_stop_the_run(monkeypatch):
    """``guard``'s rule: ``KeyboardInterrupt``/``SystemExit`` are
    ``BaseException`` and must never be swallowed, however broad the
    catch around publisher input is."""

    def _interrupt(url):
        raise KeyboardInterrupt

    monkeypatch.setattr(mosaics, "_connect", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        mosaics.count_items("https://example.com/items.parquet")


def test_count_items_catches_a_recursion_error(monkeypatch):
    """Caught on purpose, exactly as ``guard.item_guard`` catches it: a
    maliciously nested document is one publisher's problem."""

    def _deep(url):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(mosaics, "_connect", _deep)
    count, warnings = mosaics.count_items("https://example.com/items.parquet")
    assert count is None
    assert "RecursionError" in warnings[0]


# ---------------------------------------------------------------------------
# relative asset hrefs and the item's own location
#
# colombia-earthquake-2026-08-10 (planet-disasterdata) priced fine and
# published a mosaic of 404s in total silence: its items.parquet stores
# "./20260811_..._visual.tif" and the real file is two levels below the
# collection, under items/<item id>/, not one. Measured across all 472
# registry mirrors on 2026-12-14: 414 carry absolute hrefs; of the 58 that
# carry relative ones, resolving through the collection's own rel="item"
# links reproduced the old answer for all 37 that already worked and
# corrected all 19 that 404ed (every one of those 19 verified 206 after).
# ---------------------------------------------------------------------------


def _rewrite_originals(registry_parquet: Path, mutate) -> None:
    """Rewrite a fixture registry export, applying ``mutate`` to each
    collection's decoded ``original`` in place."""
    connection = duckdb.connect()
    posix = registry_parquet.as_posix()
    rows = connection.execute(f"SELECT * FROM read_parquet('{posix}')").fetchall()
    columns = [d[0] for d in connection.description]
    original_at = columns.index("original")
    rewritten = []
    for row in rows:
        values = list(row)
        original = json.loads(values[original_at])
        mutate(original)
        values[original_at] = json.dumps(original)
        rewritten.append(tuple(values))
    connection.execute(f"CREATE TABLE out AS SELECT * FROM read_parquet('{posix}') LIMIT 0")
    connection.executemany(
        f"INSERT INTO out VALUES ({', '.join('?' * len(columns))})", rewritten
    )
    connection.execute(f"COPY out TO '{posix}' (FORMAT PARQUET)")


def _set_item_asset_bands(registry_parquet: Path, asset_key: str, bands: list[dict]) -> None:
    """Give one ``item_assets`` key an explicit band list -- what
    ``presets.no_rung_can_match`` reads to refuse a candidate no rung can
    serve."""

    def mutate(original: dict) -> None:
        entry = (original.get("item_assets") or {}).get(asset_key)
        if isinstance(entry, dict):
            entry["bands"] = bands

    _rewrite_originals(registry_parquet, mutate)


def _strip_item_links(registry_parquet: Path) -> None:
    """Rewrite a fixture registry export with every ``rel="item"`` link
    removed from each collection's ``original`` -- the ftw-raster-2017 /
    madrid shape, where nothing anywhere says where an item lives."""
    connection = duckdb.connect()
    rows = connection.execute(
        f"SELECT * FROM read_parquet('{registry_parquet.as_posix()}')"
    ).fetchall()
    columns = [d[0] for d in connection.description]
    original_at = columns.index("original")
    rewritten = []
    for row in rows:
        values = list(row)
        original = json.loads(values[original_at])
        original["links"] = [
            link
            for link in (original.get("links") or [])
            if not (isinstance(link, dict) and link.get("rel") == "item")
        ]
        values[original_at] = json.dumps(original)
        rewritten.append(tuple(values))
    connection.execute(
        f"CREATE TABLE out AS SELECT * FROM read_parquet('{registry_parquet.as_posix()}') LIMIT 0"
    )
    connection.executemany(
        f"INSERT INTO out VALUES ({', '.join('?' * len(columns))})", rewritten
    )
    connection.execute(f"COPY out TO '{registry_parquet.as_posix()}' (FORMAT PARQUET)")


def _collection_with_item_links(*item_hrefs: str) -> dict:
    return {
        "links": [
            {"rel": "root", "href": "../../catalog.json"},
            *({"rel": "item", "href": href} for href in item_hrefs),
            {"rel": "items", "href": "./items.parquet"},
        ]
    }


def test_item_bases_maps_each_item_id_to_its_own_directory():
    bases = mosaics.item_bases(
        _collection_with_item_links(
            "./items/20260811_124452_ssc1_u0001/20260811_124452_ssc1_u0001.json",
            "./items/20260811_124452_ssc1_u0002/20260811_124452_ssc1_u0002.json",
        ),
        "https://example.com/col/skysat-2026-08-11/collection.json",
    )
    assert bases == {
        "20260811_124452_ssc1_u0001": (
            "https://example.com/col/skysat-2026-08-11/items/20260811_124452_ssc1_u0001/"
        ),
        "20260811_124452_ssc1_u0002": (
            "https://example.com/col/skysat-2026-08-11/items/20260811_124452_ssc1_u0002/"
        ),
    }


def test_item_bases_ignores_links_that_are_not_items():
    bases = mosaics.item_bases(
        {
            "links": [
                {"rel": "parent", "href": "../collection.json"},
                {"rel": "self", "href": "./collection.json"},
                {"rel": "item", "href": "./items/a/a.json"},
                {"rel": "item"},
                {"rel": "item", "href": ""},
                "not a mapping",
            ]
        },
        "https://example.com/col/collection.json",
    )
    assert bases == {"a": "https://example.com/col/items/a/"}


def test_item_bases_is_empty_without_usable_links():
    assert mosaics.item_bases({}, "https://example.com/col/collection.json") == {}
    assert mosaics.item_bases({"links": "nope"}, "https://example.com/c.json") == {}
    assert mosaics.item_bases({"links": []}, "https://example.com/c.json") == {}


def test_item_bases_keeps_the_first_link_for_a_duplicated_item_id():
    """Deterministic on a malformed collection that names one item twice:
    the document's own order decides, nothing else."""
    bases = mosaics.item_bases(
        _collection_with_item_links("./first/a.json", "./second/a.json"),
        "https://example.com/col/collection.json",
    )
    assert bases == {"a": "https://example.com/col/first/"}


def test_item_bases_resolves_an_absolute_item_link_too():
    bases = mosaics.item_bases(
        _collection_with_item_links("https://other.example/x/a/a.json"),
        "https://example.com/col/collection.json",
    )
    assert bases == {"a": "https://other.example/x/a/"}


def test_item_hrefs_maps_each_item_id_to_its_own_document():
    """``item_bases``' own map before the directory is taken off it --
    the item-level mirror detection needs the document, not its folder."""
    assert mosaics.item_hrefs(
        _collection_with_item_links("./quarter=2025.Q4/2025.Q4.json"),
        "https://example.com/col/collection.json",
    ) == {"2025.Q4": "https://example.com/col/quarter=2025.Q4/2025.Q4.json"}


def test_item_mirror_assets_resolves_the_mirror_and_overview_by_role():
    doc = {
        "type": "Feature",
        "id": "2025.Q4",
        "assets": {
            "data": {
                "href": "./items.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["data"],
            },
            "overview": {
                "href": "./overview.tif",
                "type": "image/tiff; application=geotiff",
                "roles": ["overview", "visual"],
            },
            "thumbnail": {"href": "./t.webp", "type": "image/webp", "roles": ["thumbnail"]},
        },
    }
    mirror, overview = mosaics.item_mirror_assets(doc, "https://e.com/q=2025.Q4/2025.Q4.json")
    assert mirror == "https://e.com/q=2025.Q4/items.parquet"
    assert overview == "https://e.com/q=2025.Q4/overview.tif"


def test_item_mirror_assets_prefers_the_collection_mirror_role_over_the_data_key():
    """The spec-conformant role wins whatever its key, exactly as
    ``items_asset_href`` resolves a collection's own mirror: the ``data``
    key is only the fallback for the publisher who roles it ``["data"]``."""
    doc = {
        "assets": {
            "data": {
                "href": "./wrong.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["data"],
            },
            "mirror": {
                "href": "./right.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["collection-mirror"],
            },
        }
    }
    mirror, overview = mosaics.item_mirror_assets(doc, "https://e.com/q/2025.Q4.json")
    assert mirror == "https://e.com/q/right.parquet"
    assert overview is None


def test_item_mirror_assets_passes_an_absolute_href_through_unjoined():
    doc = {
        "assets": {
            "data": {
                "href": "https://other.example/x/items.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["data"],
            }
        }
    }
    assert mosaics.item_mirror_assets(doc, "https://e.com/q/2025.Q4.json") == (
        "https://other.example/x/items.parquet",
        None,
    )


def test_item_mirror_assets_requires_the_parquet_type_on_every_key_fallback():
    """Review finding 4. An ITEM's ``items``/``quads``/``data`` key
    pointing at a COG must not aim the DuckDB scan at a GeoTIFF. The
    COLLECTION-level fallback (``items_asset_href``) stays key-only and
    untouched -- three real registry catalogs key their mirror correctly
    and role it wrongly, and one of them declares no type at all."""
    for key in ("geoparquet-items", "items", "quads", "data"):
        doc = {
            "assets": {
                key: {
                    "href": "./scene.tif",
                    "type": "image/tiff; application=geotiff",
                    "roles": ["data"],
                }
            }
        }
        assert mosaics.item_mirror_assets(doc, "https://e.com/q/2025.Q4.json")[0] is None, key
        # The same key with the parquet type IS the mirror.
        doc["assets"][key]["type"] = "application/vnd.apache.parquet"
        assert mosaics.item_mirror_assets(doc, "https://e.com/q/2025.Q4.json")[0] == (
            "https://e.com/q/scene.tif"
        ), key


def test_item_mirror_assets_is_empty_for_an_item_with_no_usable_asset():
    assert mosaics.item_mirror_assets({}, "https://e.com/q/2025.Q4.json") == (None, None)
    assert mosaics.item_mirror_assets({"assets": "nope"}, "https://e.com/a.json") == (None, None)
    # A thumbnail is neither a mirror nor an overview, whatever it is keyed.
    assert mosaics.item_mirror_assets(
        {"assets": {"data": {"href": "./t.webp", "type": "image/webp", "roles": ["thumbnail"]}}},
        "https://e.com/q/2025.Q4.json",
    ) == (None, None)


def test_mosaic_for_resolves_a_relative_href_against_the_item_link_base(tmp_path: Path):
    """The colombia shape: the item is TWO levels below the collection,
    under items/<item id>/, which the old {collection dir}/{item id}/
    guess resolved one level short -- every href a 404."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "u0001",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"visual": "./u0001_visual.tif"},
            }
        ],
    )
    bases = mosaics.item_bases(
        _collection_with_item_links("./items/u0001/u0001.json"),
        "https://example.com/col/skysat/collection.json",
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["visual"], None, item_bases_by_id=bases
    )

    assert warnings == []
    assert document is not None
    assert _all_hrefs(document) == {
        "https://example.com/col/skysat/items/u0001/u0001_visual.tif"
    }


def test_mosaic_for_skips_a_relative_href_with_no_base_and_says_why(tmp_path: Path):
    """No rel="item" link names this item, so where its asset lives cannot
    be known. The row is refused -- never resolved against a guess -- and
    one warning names the href and the reason."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "./a.tif"}}],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None, item_bases_by_id={})

    assert document is None
    skipped = [w for w in warnings if "no resolvable base" in w]
    assert len(skipped) == 1
    assert "'./a.tif'" in skipped[0]
    assert 'rel="item"' in skipped[0]
    # Relative hrefs are LEGAL -- stac-geoparquet says of an asset href
    # "Relative and absolute URI are both allowed" -- so the warning must
    # not claim a spec violation.
    assert "should be absolute" not in skipped[0]
    assert "must be absolute" not in skipped[0]


def test_mosaic_for_builds_no_guessed_url_when_a_base_is_missing(tmp_path: Path):
    """The point of the skip: not one wrong URL reaches the document (and
    so not one representative probe goes to a URL nobody published)."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "./a.tif"}},
            {
                "id": "b",
                "bbox": (1.0, 1.0, 2.0, 2.0),
                "assets": {"data": "https://example.com/real/b.tif"},
            },
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None, item_bases_by_id={})

    assert document is not None
    # Only the absolute row survives; nothing named "a.tif" was invented.
    assert _all_hrefs(document) == {"https://example.com/real/b.tif"}
    assert any("no resolvable base" in w for w in warnings)


def test_mosaic_for_leaves_an_absolute_href_alone_with_an_empty_base_map(tmp_path: Path):
    """414 of the 472 live mirrors carry absolute hrefs: they need no base
    and must never be refused for lacking one."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"data": "https://example.com/abs/a.tif"},
            }
        ],
    )
    document, warnings = mosaics.mosaic_for(str(items_url), ["data"], None, item_bases_by_id={})

    assert warnings == []
    assert document is not None
    assert _all_hrefs(document) == {"https://example.com/abs/a.tif"}


def test_mosaic_for_still_gates_an_absolute_href_that_overrides_the_base(tmp_path: Path):
    """The I1 gate runs on the RESOLVED href, and an href with its own
    scheme is now returned directly rather than through urljoin -- so the
    gate must still catch a hostile row that way."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [{"id": "a", "bbox": (0.0, 0.0, 1.0, 1.0), "assets": {"data": "http://evil.example/a.tif"}}],
    )
    bases = mosaics.item_bases(
        _collection_with_item_links("./items/a/a.json"), "https://example.com/c/collection.json"
    )
    document, warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, item_bases_by_id=bases
    )
    assert document is None
    assert any("1 item href(s) skipped" in warning for warning in warnings)


def test_resolve_item_href_without_a_base_map_keeps_the_legacy_convention():
    """``item_bases_by_id=None`` means the caller has no collection
    context, so the pre-existing {collection dir}/{item id}/ convention
    applies and nothing is refused -- the same precedent
    ``allowed_hosts=None`` sets, so a unit test or one-off is never
    silently emptied."""
    assert (
        mosaics._resolve_item_href(
            "https://example.com/col/items.parquet", "N00_E006", "./N00_E006_DEM.tif"
        )
        == "https://example.com/col/N00_E006/N00_E006_DEM.tif"
    )


def test_resolve_item_href_refuses_a_relative_href_with_an_authoritative_empty_map():
    assert (
        mosaics._resolve_item_href(
            "https://example.com/col/items.parquet", "a", "./a.tif", {}
        )
        is None
    )


def test_a_collection_with_relative_item_hrefs_is_served_end_to_end(tmp_path: Path):
    """The whole colombia bug, through ``prepare_manifests``: a mirror of
    relative asset hrefs whose items live under items/<item id>/. Before
    this fix the run built a mosaic of URLs nobody published, every
    representative probe 404ed, the record reached ``presets: {}`` -- which
    contracts.md §18 reads as "no tiles, no TileJSON, no WMTS layer" -- and
    not one warning said so. It also proves the base map is actually WIRED
    through ``_build_mosaics``, which a ``mosaic_for``-level test cannot."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, relative_items=True)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert record["kind"] == "cog-mosaic"
    assert record["mosaic"]["item_count"] == 2
    # Resolved through the collection's rel="item" links, so every href
    # names the real items/<item id>/ location and the representative
    # probe reaches real bytes.
    for href in _all_hrefs(record["mosaic"]):
        assert "/items/mo_30cm_" in href, href
    assert set(record["presets"]) == {"natural"}
    assert [w for w in result.warnings if "representative item" in w] == []
    assert [w for w in result.warnings if "no resolvable base" in w] == []


def test_a_collection_with_relative_hrefs_and_no_item_links_is_warned_not_guessed(tmp_path: Path):
    """The ftw-raster-2017 / madrid shape: relative hrefs and no
    rel="item" link anywhere. 7,466 rows used to become 7,466 404s; now
    the run refuses them and says why, and no record claims to serve
    tiles it cannot."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, relative_items=True)
    # Strip the links the fixture adds, leaving nothing to place the item.
    _strip_item_links(parquet_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    assert "synthcat/naip-2024/mosaic/visual" not in result.full["rasters"]
    named = [w for w in result.warnings if "no resolvable base" in w]
    assert len(named) == 1, result.warnings
    assert "'./visual.tif'" in named[0]
    assert 'rel="item"' in named[0]


# ---------------------------------------------------------------------------
# a built mosaic that earns no preset (#36 G2b follow-up)
# ---------------------------------------------------------------------------


def _two_band_bands() -> list[dict]:
    return [
        {"name": "field", "data_type": "uint8", "description": "field-interior probability"},
        {"name": "boundary", "data_type": "uint8", "description": "field-boundary probability"},
    ]


def test_a_two_band_mosaic_candidate_is_refused_before_it_is_built(tmp_path: Path):
    """The shape of FTW's ftw-raster-YYYY collections. The rgb rung takes 3 or 4 bands and the
    statistics rung takes a single band, so a 2-band asset was always
    going to earn nothing -- after nine collections had each scanned
    14,593 item rows to find out, in silence. Refused up front now, with
    the reason."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    _set_item_asset_bands(parquet_path, "visual", _two_band_bands())
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    assert "synthcat/naip-2024/mosaic/visual" not in result.full["rasters"]
    named = [w for w in result.warnings if "could earn no preset" in w]
    assert len(named) == 1, result.warnings
    assert "declares 2 band(s)" in named[0]
    assert "'visual'" in named[0]
    assert "synthcat" in named[0]


def test_an_override_still_builds_a_two_band_mosaic(tmp_path: Path):
    """Ladder rung 1 is overrides.yaml, so an admin who says how to render
    it must still get the mosaic."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    _set_item_asset_bands(parquet_path, "visual", _two_band_bands())
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n"
        "  synthcat/naip-2024/mosaic/visual:\n"
        "    presets:\n"
        "      probability:\n"
        "        bidx: [1]\n"
        "        colormap_name: viridis\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )

    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert set(record["presets"]) == {"probability"}
    assert [w for w in result.warnings if "could earn no preset" in w] == []


def test_a_built_mosaic_that_earns_no_preset_says_so(tmp_path: Path):
    """The other half: when the refusal above cannot prove it up front
    (here the asset declares 3 bands but the real COG has 2), the build
    happens and the run must still say the record serves nothing. Before
    this, the reason lived only on the record and no warning existed."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path, item_band_count=2)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )

    record = result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]
    assert record["presets"] == {}
    named = [w for w in result.warnings if "earned no preset" in w]
    assert len(named) == 1, result.warnings
    assert "serves nothing" in named[0]
    assert "no rung matched" in named[0]
    assert "built 2 item(s)" in named[0]


def test_a_served_mosaic_produces_no_no_preset_warning(tmp_path: Path):
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path), registry_catalogs=str(catalogs_path), client=client
        )
    )
    assert result.full["rasters"]["synthcat/naip-2024/mosaic/visual"]["presets"]
    assert [w for w in result.warnings if "earned no preset" in w] == []
    assert [w for w in result.warnings if "could earn no preset" in w] == []


# ---------------------------------------------------------------------------
# the built-vs-written invariant (#36 G2b follow-up, part b)
# ---------------------------------------------------------------------------


def test_the_record_invariant_counts_built_against_written_per_catalog():
    rows = manifest.log_raster_record_invariant(
        {
            "a/one": {"catalog": "a", "presets": {"natural": {}}},
            "a/two": {"catalog": "a", "presets": {}},
            "a/three": {"catalog": "a", "presets": {"default": {}}},
            "b/one": {"catalog": "b", "presets": {"default": {}}},
            "junk": {"presets": {"default": {}}},
        }
    )
    assert rows == [("a", 3, 2), ("b", 1, 1)]


def test_the_record_invariant_warns_only_when_built_differs_from_written(caplog):
    with caplog.at_level(logging.INFO, logger="portolan_tiles_sync.manifest"):
        manifest.log_raster_record_invariant(
            {
                "gap/one": {"catalog": "gap", "presets": {}},
                "ok/one": {"catalog": "ok", "presets": {"natural": {}}},
            }
        )
    records = {
        r.levelname: r.getMessage()
        for r in caplog.records
        if "raster records" in r.getMessage()
    }
    assert "catalog=ok built=1 written=1" in records["INFO"]
    assert "catalog=gap built=1 written=0" in records["WARNING"]
    assert "serve nothing" in records["WARNING"]


# ---------------------------------------------------------------------------
# review of this PR
# ---------------------------------------------------------------------------


def test_item_bbox_comes_from_a_row_the_mosaic_actually_serves(tmp_path: Path):
    """Finding 1: ``item_bbox`` was latched before every gate, so a row
    that was then skipped still seeded the document's ``minzoom``
    resolution proxy and its ``bounds`` fallback, and no surviving row
    overwrote it. Here the FIRST row is unresolvable (relative, no item
    link) and spans 90 degrees; the row actually served spans 0.01."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {"id": "a-skipped", "bbox": (0.0, 0.0, 90.0, 90.0), "assets": {"data": "./a.tif"}},
            {
                "id": "b-served",
                "bbox": (10.0, 10.0, 10.01, 10.01),
                "assets": {"data": "https://example.com/real/b.tif"},
            },
        ],
    )
    document, _warnings = mosaics.mosaic_for(
        str(items_url), ["data"], None, item_bases_by_id={}
    )

    assert document is not None
    assert document["item_count"] == 1
    assert document["bounds"] == [10.0, 10.0, 10.01, 10.01]
    assert document["minzoom"] == mosaics.mosaic_minzoom([10.0, 10.0, 10.01, 10.01])
    # The 90-degree skipped row would have floored it at the quadkey zoom.
    assert document["minzoom"] > mosaics.MOSAIC_QUADKEY_ZOOM


def test_item_bbox_ignores_a_row_refused_by_the_host_gate(tmp_path: Path):
    """The same latch sat before the https/deny-host gate too, so this
    half of finding 1 was reachable without any relative href at all."""
    items_url = tmp_path / "items.parquet"
    _write_items_parquet(
        items_url,
        [
            {
                "id": "a-denied",
                "bbox": (0.0, 0.0, 90.0, 90.0),
                "assets": {"data": "http://insecure.example/a.tif"},
            },
            {
                "id": "b-served",
                "bbox": (10.0, 10.0, 10.01, 10.01),
                "assets": {"data": "https://example.com/real/b.tif"},
            },
        ],
    )
    document, _warnings = mosaics.mosaic_for(str(items_url), ["data"], None)

    assert document is not None
    assert document["bounds"] == [10.0, 10.0, 10.01, 10.01]


def test_mosaic_true_alone_does_not_bypass_the_pre_scan_refusal(tmp_path: Path):
    """Finding 3: ``mosaic: true`` opts an id into being BUILT and says
    nothing about how to render it, so it must not buy a full scan that
    still serves nothing. The warning names the override key that would."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    _set_item_asset_bands(parquet_path, "visual", _two_band_bands())
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/naip-2024/mosaic/visual:\n    mosaic: true\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )

    assert "synthcat/naip-2024/mosaic/visual" not in result.full["rasters"]
    named = [w for w in result.warnings if "could earn no preset" in w]
    assert len(named) == 1, result.warnings
    assert "overrides.yaml rasters.synthcat/naip-2024/mosaic/visual.presets" in named[0]


def test_an_empty_presets_override_does_not_bypass_the_pre_scan_refusal(tmp_path: Path):
    """The other half of finding 3: ``presets.from_override({})`` returns
    ``{}``, so an empty mapping supplies no preset either."""
    parquet_path, catalogs_path, client = _naip_fixture(tmp_path)
    _set_item_asset_bands(parquet_path, "visual", _two_band_bands())
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "overrides.yaml").write_text(
        "rasters:\n  synthcat/naip-2024/mosaic/visual:\n    presets: {}\n"
    )
    result = _run(
        _prepare(
            registry_parquet=str(parquet_path),
            registry_catalogs=str(catalogs_path),
            client=client,
            sources_dir=sources_dir,
        )
    )

    assert "synthcat/naip-2024/mosaic/visual" not in result.full["rasters"]
    assert len([w for w in result.warnings if "could earn no preset" in w]) == 1


def test_the_record_invariant_runs_after_collision_exclusion(tmp_path: Path):
    """Finding 2: a record the collision detector pops is not written
    either, so counting it as written while it is on its way out hides the
    gap this log exists to show. ``log_raster_record_invariant`` is called
    with the records that survive, so a popped id is in neither count."""
    rows = manifest.log_raster_record_invariant(
        {"kept/one": {"catalog": "kept", "presets": {"natural": {}}}}
    )
    assert rows == [("kept", 1, 1)]


def test_the_record_invariant_splits_the_gap_by_kind(caplog):
    """Finding 1 (nit): only the mosaic half of a gap is findable in a
    run's warnings -- a plain record's reason reaches the catalog page and
    nothing else -- so the message must not send the reader to warnings
    that were never written for it."""
    with caplog.at_level(logging.WARNING, logger="portolan_tiles_sync.manifest"):
        manifest.log_raster_record_invariant(
            {
                "c/mosaic-a": {"catalog": "c", "kind": "cog-mosaic", "presets": {}},
                "c/mosaic-b": {"catalog": "c", "kind": "cog-mosaic", "presets": {}},
                "c/plain": {"catalog": "c", "kind": "cog", "presets": {}},
                "c/served": {"catalog": "c", "kind": "cog", "presets": {"natural": {}}},
            }
        )
    message = next(r.getMessage() for r in caplog.records if "raster records" in r.getMessage())
    assert "built=4 written=1" in message
    assert "3 record(s) earned no preset" in message
    assert "2 mosaic(s), named in this run's own warnings" in message
    assert "1 other record(s), listed with their reason on the catalog page" in message


# ---------------------------------------------------------------------------
# Memory: one record's documents at a time (the 2026-12-30 sync failure)
#
# The run that died held THREE copies of every mosaic's item index at once:
# the manifest's own ``record["mosaic"]`` payload, ``documents_for``'s dict
# of every root and shard for the whole run, and -- because
# ``manifest/full.json`` is written last -- a full JSON serialization of the
# first. Measured on one catalog (openlandmap-ecodatacube, 1,000 mosaics):
# 7.09 GB peak RSS and a 7.0 GB ``manifest/full.json``. Production had 2,556
# mosaics against a 16 GB runner.
#
# The payload is a build-time intermediate: ``documents_for`` is its only
# reader (``manifest/raster.json``'s compact record never carried it), so it
# has no business in the published manifest or in memory once its own
# documents are bytes.
# ---------------------------------------------------------------------------


def test_iter_documents_for_builds_one_records_documents_at_a_time(monkeypatch):
    """Lazy per record: taking the first document must not have built the
    other records' shards. ``documents_for`` returning one dict for the
    whole run is what made peak memory scale with the run's mosaic COUNT
    rather than with the largest single mosaic."""
    full = {
        "rasters": {
            f"cat/col/mosaic/a{index}": {
                "kind": "cog-mosaic",
                "mosaic": _naip_shaped_mosaic(40),
            }
            for index in range(3)
        }
    }
    sharded: list[str] = []
    real_shard_mosaic = mosaics.shard_mosaic

    def counting_shard_mosaic(mosaic):
        sharded.append("called")
        return real_shard_mosaic(mosaic)

    monkeypatch.setattr(mosaics, "shard_mosaic", counting_shard_mosaic)

    stream = mosaics.iter_documents_for(full)
    next(stream)
    assert len(sharded) == 1, (
        "taking one document built every record's documents: "
        f"{len(sharded)} records sharded, expected 1"
    )


def test_documents_for_still_returns_every_document_as_one_mapping():
    """The eager helper stays, built on the lazy one: its callers (and the
    golden-fixture tests above) are unchanged."""
    full = {
        "rasters": {
            "cat/col/mosaic/image": {"kind": "cog-mosaic", "mosaic": _naip_shaped_mosaic(40)}
        }
    }
    assert mosaics.documents_for(full) == {
        key: document for _raster_id, key, document in mosaics.iter_documents_for(full)
    }


# ---------------------------------------------------------------------------
# Time steps: per-step mosaics, and no quadkey index for a pure series
# (docs/superpowers/specs/2026-12-30-temporal-raster-support-design.md)
#
# Two shapes, two mechanisms. A STEPPED collection is a spatial mosaic per
# partition, so each step gets its own ``mosaic_for`` scan filtered to that
# partition's value and its own document under ``step_document_key``. A pure
# SERIES is one item per step, so it gets no quadkey index at all -- which
# is where the design's 45.8 MB of openlandmap index bytes go away.
# ---------------------------------------------------------------------------


#: One footprint, repeated -- the series shape (openlandmap's LST).
_SERIES_BBOX = (5.0, 45.0, 6.0, 46.0)


def _series_rows(*, months: int = 3) -> list[dict]:
    """``months`` items at ONE footprint, one per month, newest last --
    ``temporal.Shape.SERIES``' own shape."""
    return [
        {
            "id": f"lst_2000_{month:02d}",
            "bbox": _SERIES_BBOX,
            "assets": {"data": f"https://example.com/lst/2000{month:02d}/lst.tif"},
            "start_datetime": f"2000-{month:02d}-15T12:00:00Z",
        }
        for month in range(1, months + 1)
    ]


def _quarter_rows(
    quarters: tuple[tuple[str, str], ...] = (
        ("2025.Q3", "2025-07-01T00:00:00Z"),
        ("2025.Q4", "2025-10-01T00:00:00Z"),
    ),
) -> list[dict]:
    """Two footprints per quarter under a ``quarter`` partition column --
    ``temporal.Shape.STEPPED``' own shape (the Sentinel-2 quarterly
    cloudless mosaics, in miniature)."""
    rows: list[dict] = []
    for label, when in quarters:
        for index, bbox in enumerate(((5.0, 45.0, 6.0, 46.0), (6.0, 45.0, 7.0, 46.0))):
            rows.append(
                {
                    "id": f"{label}-{index}",
                    "bbox": bbox,
                    "assets": {"visual": f"https://example.com/{label}/{index}.tif"},
                    "start_datetime": when,
                    "quarter": label,
                }
            )
    return rows


def _quarter_rows_with_one_empty() -> list[dict]:
    """``2025.Q4`` is a real step; ``2025.Q3`` has rows but not one a
    mosaic can place (a NULL bbox is exactly what ``mosaic_for`` skips),
    so it must not be advertised as a step the engine can serve."""
    rows = [row for row in _quarter_rows() if row["quarter"] == "2025.Q4"]
    rows += [
        {
            "id": f"2025.Q3-{index}",
            "bbox": None,
            "assets": {"visual": f"https://example.com/2025.Q3/{index}.tif"},
            "start_datetime": "2025-07-01T00:00:00Z",
            "quarter": "2025.Q3",
        }
        for index in range(2)
    ]
    return rows


def test_series_steps_returns_one_href_per_label_and_builds_no_tiles(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    steps, meta, warnings = mosaics.series_steps(str(items), "data")
    assert warnings == []
    assert set(meta) >= {"bounds", "minzoom", "maxzoom"}
    assert list(steps) == ["2000-01", "2000-02", "2000-03"]
    assert all(href.endswith(".tif") for href in steps.values())


def test_series_steps_carries_the_same_meta_mosaic_for_would_have(tmp_path: Path):
    """``meta`` is the mosaic document's own header, minus the index: the
    record's ``bounds``/``minzoom``/``maxzoom`` must not change just
    because the collection stopped paying for a quadkey index."""
    items = tmp_path / "items.parquet"
    rows = _series_rows(months=2)
    _write_items_parquet(
        items, rows, temporal_columns=("start_datetime",), resolution_columns=("gsd",)
    )
    _, meta, _ = mosaics.series_steps(str(items), "data")
    document, _ = mosaics.mosaic_for(str(items), ["data"], None)
    assert meta["bounds"] == document["bounds"]
    assert meta["minzoom"] == document["minzoom"]
    assert meta["maxzoom"] == document["maxzoom"]
    assert "tiles" not in meta and "items" not in meta


def test_series_steps_honors_a_raised_quadkey_zoom_floor(tmp_path: Path):
    """Controller ruling (task 6 follow-up): a SERIES-shaped target builds
    no quadkey index at all, but it must still advertise the SAME
    ``minzoom`` an overridden STEPPED/PLAIN build of the same mirror
    would -- otherwise one target's shape (series vs. stepped) would
    silently decide whether its own ``quadkey_zoom`` override took
    effect."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=2), temporal_columns=("start_datetime",))
    _, default_meta, _ = mosaics.series_steps(str(items), "data")
    assert default_meta["minzoom"] == mosaics.MOSAIC_QUADKEY_ZOOM

    _, floored_meta, _ = mosaics.series_steps(str(items), "data", quadkey_zoom=10)
    assert floored_meta["minzoom"] == 10


def test_series_steps_applies_the_same_href_gate_as_a_mosaic(tmp_path: Path):
    """A series' per-step href becomes the record's own ``read_url``, so
    it reaches GDAL exactly as a mosaic item's does -- an ``http://`` row
    must be refused here too, not served because this path is new."""
    items = tmp_path / "items.parquet"
    rows = _series_rows(months=2)
    rows[0]["assets"]["data"] = "http://example.com/lst/200001/lst.tif"
    _write_items_parquet(items, rows, temporal_columns=("start_datetime",))
    steps, _, warnings = mosaics.series_steps(str(items), "data")
    assert list(steps) == ["2000-02"]
    assert any("denied host" in w for w in warnings)


def test_series_steps_reports_a_collection_with_no_time_column_at_all(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=2))
    steps, meta, warnings = mosaics.series_steps(str(items), "data")
    assert steps == {}
    assert meta == {}
    assert any("no time column" in w for w in warnings)


def test_step_labels_prefer_the_partition_value_over_the_timestamp(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, _ = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    assert labels == ["2025.Q3", "2025.Q4"]


def test_step_labels_order_partition_values_by_time_not_by_name(tmp_path: Path):
    """"Oldest first" is the contract (``default_step`` is the LAST
    label), and a publisher's own partition names need not sort that way --
    ``autumn`` precedes ``winter`` alphabetically and follows it here."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(
            quarters=(("winter", "2025-01-01T00:00:00Z"), ("autumn", "2025-10-01T00:00:00Z"))
        ),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, warnings = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    assert labels == ["winter", "autumn"]
    assert warnings == []


def test_step_labels_fall_back_to_the_month_when_there_is_no_partition_key(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    labels, warnings = mosaics.step_labels(
        str(items), partition_key=None, max_steps=MAX_STEPS_PER_RASTER
    )
    assert labels == ["2000-01", "2000-02", "2000-03"]
    assert warnings == []


def test_step_labels_refuse_a_label_that_would_be_renamed_in_a_url(tmp_path: Path):
    """A label is a URL path segment, so it faces ``ids.sanitize_segment``'s
    own character set. A value that sanitizes to something DIFFERENT is
    dropped with a warning rather than silently renamed: the renamed
    segment is not a step the publisher's data has, and a client reading
    the label back would ask for a step nothing serves."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(
            quarters=(("2025/Q3", "2025-07-01T00:00:00Z"), ("2025.Q4", "2025-10-01T00:00:00Z"))
        ),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, warnings = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    assert labels == ["2025.Q4"]
    assert any("2025/Q3" in w for w in warnings)


def test_step_labels_refuse_a_table_with_far_too_many_distinct_labels(tmp_path: Path):
    """The group-by that derives the labels reads one row per DISTINCT
    label into memory, and a declared ``partition:strategy: temporal``
    short-circuits ``temporal.classify`` so nothing counted anything
    first. A table whose label count is a small multiple past
    ``MAX_STEPS_PER_RASTER`` cannot produce an axis this service would
    serve anyway (the cap keeps the newest 400), so it is refused with a
    warning and no axis -- never a crash, and never the unbounded read
    that OOM'd the sync on 2026-12-30."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(
            quarters=tuple(
                (f"2025.P{index}", f"2025-01-01T00:00:0{index}Z") for index in range(5)
            )
        ),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, warnings = mosaics.step_labels(str(items), partition_key="quarter", max_steps=1)
    assert labels == []
    refusal = [w for w in warnings if "MAX_STEPS_PER_RASTER" in w]
    assert len(refusal) == 1, warnings
    # The probe is bounded, so it reports "more than the ceiling" rather
    # than a true total: a count it could only know by building the whole
    # distinct set is the read this guard exists to prevent.
    assert "more than 4 distinct step label(s)" in refusal[0]
    assert "plain mosaic with no time axis" in refusal[0]


def test_step_labels_bound_the_length_of_a_label_in_sql(tmp_path: Path):
    """A label is a third-party string of any length, and the SQL cuts
    each one at ``_MAX_STEP_LABEL_LENGTH``. Two things only that cut
    produces: a label within the bound comes back INTACT, and two labels
    differing only PAST the bound collapse into one group -- so exactly
    one of them is reported, not both."""
    long_legal = "a" * 150
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(
            quarters=(
                (long_legal, "2025-04-01T00:00:00Z"),
                ("x" * 201 + "A", "2025-07-01T00:00:00Z"),
                ("x" * 201 + "B", "2025-08-01T00:00:00Z"),
                ("2025.Q4", "2025-10-01T00:00:00Z"),
            )
        ),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, warnings = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    # Within the bound: served under the publisher's own name, uncut.
    assert labels == [long_legal, "2025.Q4"]
    dropped = [w for w in warnings if "dropped" in w]
    assert len(dropped) == 1, warnings
    # The two 202-character labels are ONE group after the cut, so the
    # warning names one label, not two.
    assert dropped[0].count("'x") == 1, dropped[0]
    assert "A'" not in dropped[0] and "B'" not in dropped[0]


def test_step_labels_keep_a_warning_short_whatever_the_label(tmp_path: Path):
    """The label in that warning is reported in ``full.json``, so it is
    clipped on the way out as well as on the way in."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(
            quarters=(("a" * 5000, "2025-07-01T00:00:00Z"), ("2025.Q4", "2025-10-01T00:00:00Z"))
        ),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, warnings = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    # Too long to be a legal URL segment even cut, so it is dropped for
    # the reason it was always dropped -- but the warning is short.
    assert labels == ["2025.Q4"]
    assert all(len(w) < 400 for w in warnings), [len(w) for w in warnings]
    assert all("a" * 90 not in w for w in warnings), [len(w) for w in warnings]


def test_the_scene_archive_refusal_names_a_single_partition(tmp_path: Path):
    """The wording is load-bearing, which is why it was wrong: it used to
    say a table held "many timestamps inside one temporal partition" when
    the table it was judging held EVERY partition. A glob mirror is
    refused only when one partition of it really does span several
    dates, and the warning a publisher reads has to say so."""
    items = tmp_path / "items.parquet"
    # One partition, many footprints, many dates: a scene archive.
    _write_items_parquet(
        items,
        _quarter_rows(
            quarters=(("2025.Q3", "2025-07-01T00:00:00Z"), ("2025.Q3", "2025-08-02T00:00:00Z"))
        ),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    collection = _collection(
        original={
            "id": "col",
            "partition:keys": [{"name": "quarter"}],
            "partition:strategy": "temporal",
        }
    )
    plan = manifest._plan_time_axis(collection, str(items), max_steps=MAX_STEPS_PER_RASTER)

    assert plan.shape is manifest.temporal_mod.Shape.SCENES
    refusal = [w for w in plan.warnings if "scene archive" in w]
    assert len(refusal) == 1, plan.warnings
    assert "single temporal partition" in refusal[0]
    assert "not one complete view per partition" in refusal[0]
    assert str(items) in refusal[0]


def test_step_document_key_nests_the_step_under_the_raster_id():
    assert (
        mosaics.step_document_key("cat/col/mosaic/visual", "2025.Q4")
        == "raster/cat/col/mosaic/visual/2025.Q4/mosaic.json"
    )


# REVIEW FOCUS 3
def test_a_step_whose_mosaic_is_empty_is_left_out_of_the_labels(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows_with_one_empty(),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    labels, warnings = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    assert "2025.Q3" not in labels
    assert any("2025.Q3" in w for w in warnings)


def test_mosaic_for_a_step_holds_only_that_steps_items(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    document, warnings = mosaics.mosaic_for(
        str(items), ["visual"], None, step="2025.Q4", step_column="quarter"
    )
    assert warnings == []
    assert _all_hrefs(document) == {
        "https://example.com/2025.Q4/0.tif",
        "https://example.com/2025.Q4/1.tif",
    }
    assert document["item_count"] == 2


def test_a_step_value_with_a_quote_cannot_escape_the_filter(tmp_path: Path):
    """The step comes from publisher data and goes into SQL, so it is
    quoted as a LITERAL (never f-string interpolated): a value carrying a
    quote matches nothing and raises nothing."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    document, warnings = mosaics.mosaic_for(
        str(items), ["visual"], None, step="' OR 1=1 --", step_column="quarter"
    )
    assert document is None
    assert any("no item carries that asset" in w for w in warnings)


def test_mosaic_for_refuses_a_step_with_no_column_to_filter_on(tmp_path: Path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _quarter_rows(),
        temporal_columns=("start_datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    document, warnings = mosaics.mosaic_for(str(items), ["visual"], None, step="2025.Q4")
    assert document is None
    assert any("step_column" in w for w in warnings)


def test_a_stepped_record_publishes_one_document_tree_per_step():
    """A stepped record's per-step payloads each publish exactly where a
    plain record's single payload does, one level deeper: the root at
    ``step_document_key`` (which is the step's own ``read_url``) and its
    shards derived from that root the same way the engine derives them."""
    full = {
        "rasters": {
            "cat/col/mosaic/visual": {
                "kind": "cog-mosaic",
                "step_mosaics": {
                    "2025.Q3": _naip_shaped_mosaic(4),
                    "2025.Q4": _naip_shaped_mosaic(4),
                },
            }
        }
    }
    documents = mosaics.documents_for(full)
    q3_root = mosaics.step_document_key("cat/col/mosaic/visual", "2025.Q3")
    q4_root = mosaics.step_document_key("cat/col/mosaic/visual", "2025.Q4")
    assert q3_root in documents
    assert q4_root in documents
    assert mosaics.root_document_key("cat/col/mosaic/visual") not in documents
    assert all(key.startswith("raster/cat/col/mosaic/visual/2025.Q") for key in documents)
    # Every other key is one step's shard, derived from that step's own
    # root exactly as ``shard_document_key`` derives a plain record's.
    for root in (q3_root, q4_root):
        prefix_base = root.removesuffix(".json") + "/"
        shards = [key for key in documents if key.startswith(prefix_base)]
        assert shards == sorted(
            f"{prefix_base}{prefix}.json" for prefix in documents[root]["shards"]
        )


def test_a_series_record_publishes_no_mosaic_document_at_all():
    """The design's whole saving: a pure series serves its steps from the
    publisher's own COGs, so there is no quadkey index to publish.

    The record is ``kind: "cog-mosaic"`` deliberately, so the ruling is
    exercised in ``_mosaic_payloads`` rather than vacuously satisfied by
    the kind filter that runs before it -- a series record carrying
    ``step_urls`` and NEITHER ``mosaic`` nor ``step_mosaics`` is the shape
    whose branch this pins."""
    full = {
        "rasters": {
            "cat/col/lst": {
                "kind": "cog-mosaic",
                "steps": ["2000-01", "2000-02"],
                "step_urls": {
                    "2000-01": "https://example.com/lst/200001/lst.tif",
                    "2000-02": "https://example.com/lst/200002/lst.tif",
                },
            }
        }
    }
    assert mosaics._mosaic_payloads("cat/col/lst", full["rasters"]["cat/col/lst"]) == []
    assert mosaics.documents_for(full) == {}


def test_a_series_record_publishes_nothing_through_the_cog_kind_either():
    """And the kind a series record actually carries (its ``read_url`` is
    one COG, so it serves through the plain ``cog`` path) publishes
    nothing either."""
    full = {
        "rasters": {
            "cat/col/lst": {
                "kind": "cog",
                "steps": ["2000-01"],
                "step_urls": {"2000-01": "https://example.com/lst/200001/lst.tif"},
            }
        }
    }
    assert mosaics.documents_for(full) == {}


def test_step_labels_read_a_hive_partitioned_mirror_through_the_glob(tmp_path: Path):
    """The real Sentinel-2 shape: the quarter is a DIRECTORY
    (``quarter=2025.Q4/items.parquet``) and not a column of any one file.
    Pointed at the collection's own partition glob, DuckDB derives the
    hive key as a column, so the same column read covers both -- and the
    per-step ``mosaic_for`` filter then works against the same glob."""
    for label, when in (("2025.Q3", "2025-07-01T00:00:00Z"), ("2025.Q4", "2025-10-01T00:00:00Z")):
        partition = tmp_path / f"quarter={label}"
        partition.mkdir()
        # No ``quarter`` COLUMN anywhere: the directory name is the only
        # place the quarter is written, exactly as the real mirror has it.
        _write_items_parquet(
            partition / "items.parquet",
            _quarter_rows(quarters=((label, when),)),
            temporal_columns=("start_datetime",),
        )
    glob = str(tmp_path / "quarter=*" / "items.parquet")
    labels, warnings = mosaics.step_labels(
        glob, partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    assert labels == ["2025.Q3", "2025.Q4"]
    assert warnings == []
    document, _ = mosaics.mosaic_for(glob, ["visual"], None, step="2025.Q4", step_column="quarter")
    assert _all_hrefs(document) == {
        "https://example.com/2025.Q4/0.tif",
        "https://example.com/2025.Q4/1.tif",
    }


def test_step_labels_warn_when_the_declared_partition_key_is_not_a_column(tmp_path: Path):
    """One partition's own parquet usually carries neither the key nor
    the directory, so the labels fall back to the month -- a quarterly
    collection silently labelled by month is worth a warning."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _quarter_rows(), temporal_columns=("start_datetime",))
    labels, warnings = mosaics.step_labels(
        str(items), partition_key="quarter", max_steps=MAX_STEPS_PER_RASTER
    )
    assert labels == ["2025-07", "2025-10"]
    assert any("'quarter' is not a column" in w for w in warnings)


def test_a_stepped_records_steps_are_sharded_one_step_at_a_time(monkeypatch):
    """The 2026-12-30 memory failure, one level down: each step of a
    264-step record is a whole global mosaic, so taking the first
    document must not have sharded every step of the record either."""
    full = {
        "rasters": {
            "cat/col/mosaic/visual": {
                "kind": "cog-mosaic",
                "step_mosaics": {
                    f"2025.Q{quarter}": _naip_shaped_mosaic(40) for quarter in range(1, 5)
                },
            }
        }
    }
    sharded: list[str] = []
    real_shard_mosaic = mosaics.shard_mosaic

    def counting_shard_mosaic(mosaic):
        sharded.append("called")
        return real_shard_mosaic(mosaic)

    monkeypatch.setattr(mosaics, "shard_mosaic", counting_shard_mosaic)

    next(mosaics.iter_documents_for(full))
    assert len(sharded) == 1, (
        f"taking one document sharded {len(sharded)} of the record's steps, expected 1"
    )


def test_series_steps_refuses_a_table_too_large_to_read(tmp_path: Path):
    """``series_steps`` reads the whole table into memory, and it is
    reachable with NO count taken before it (``temporal.declared_shape``
    short-circuits ``classify`` with no SQL at all, so a declared
    temporal dimension on a huge mirror lands here directly). A table
    over the ceiling is not a series of single rasters, and reading it is
    the 2026-12-30 OOM again -- so it is refused exactly as
    ``mosaic_for`` refuses one."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    steps, meta, warnings = mosaics.series_steps(str(items), "data", max_items=2)
    assert steps == {}
    assert meta == {}
    assert any("3 items exceeds MAX_MOSAIC_ITEMS (2)" in w for w in warnings)


def test_series_steps_builds_a_table_at_exactly_the_ceiling(tmp_path: Path):
    """The ceiling is inclusive, the same way ``mosaic_for``'s is
    (``count > max_items``): a series of exactly the limit still builds."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    steps, _, warnings = mosaics.series_steps(str(items), "data", max_items=3)
    assert list(steps) == ["2000-01", "2000-02", "2000-03"]
    assert warnings == []


# ---------------------------------------------------------------------------
# Review of #111: three invariants the suite described but did not pin -- each
# of these fails against a one-line mutation of the production code that the
# rest of the suite accepts.
# ---------------------------------------------------------------------------


def test_de_duplication_keys_on_the_whole_band_tuple_not_one_band(tmp_path: Path):
    """Two items that share their RED band but differ elsewhere are two
    items; two that share every band are one.

    The mutation this catches: keying the de-dup on ``group[0]`` instead of
    the whole ``group`` tuple. The whole suite stayed green under it,
    because no fixture had a first-band collision -- and the consequence
    would be one item's red served beside another's green and blue, which
    is the precise failure the band-group design exists to prevent."""
    path = tmp_path / "items.parquet"
    shared_red = "https://example.com/shared_B04.tif"
    _write_items_parquet(
        path,
        [
            {
                "id": "a",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"B04": shared_red, "B03": "https://example.com/a_B03.tif",
                           "B02": "https://example.com/a_B02.tif"},
            },
            # Same red, DIFFERENT green/blue -- a distinct item.
            {
                "id": "b",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"B04": shared_red, "B03": "https://example.com/b_B03.tif",
                           "B02": "https://example.com/b_B02.tif"},
            },
            # Every band identical to "a" -- the SAME item, de-duplicated.
            {
                "id": "c",
                "bbox": (0.0, 0.0, 1.0, 1.0),
                "assets": {"B04": shared_red, "B03": "https://example.com/a_B03.tif",
                           "B02": "https://example.com/a_B02.tif"},
            },
        ],
    )
    document, _warnings = mosaics.mosaic_for(str(path), ["B04", "B03", "B02"], None)
    assert document is not None
    # TWO distinct items, not one (which is what collapsing on red alone
    # would give) and not three. ``item_count`` counts ROWS SCANNED, which
    # is what the budget prices, so the band arrays are the evidence here.
    assert len(document["items"]["B04"]) == 2
    assert document["item_count"] == 3
    assert document["items"]["B04"] == [shared_red, shared_red]
    assert document["items"]["B03"] == [
        "https://example.com/a_B03.tif",
        "https://example.com/b_B03.tif",
    ]
    # Every band array stays the same length, whatever the de-dup did.
    assert len({len(array) for array in document["items"].values()}) == 1


def test_a_band_group_segment_is_refused_exactly_at_the_length_limit(tmp_path: Path):
    """The boundary itself, not a join 19 characters past it: mutating the
    bound by one (``> MAX_ASSET_KEY_LENGTH + 1``) survived the suite
    because nothing sat at 64/65."""
    declared = {"a" * 30, "b" * 33, "c" * 34}
    at_limit = ("a" * 30, "b" * 33)  # 30 + 1 + 33 = 64
    over_limit = ("a" * 30, "c" * 34)  # 30 + 1 + 34 = 65
    assert len("-".join(at_limit)) == mosaics.MAX_ASSET_KEY_LENGTH
    assert len("-".join(over_limit)) == mosaics.MAX_ASSET_KEY_LENGTH + 1

    segment, warnings = mosaics.band_group_segment(at_limit, declared)
    assert segment == "-".join(at_limit)
    assert warnings == []

    segment, warnings = mosaics.band_group_segment(over_limit, declared)
    assert segment is None
    assert any(str(mosaics.MAX_ASSET_KEY_LENGTH) in warning for warning in warnings)
