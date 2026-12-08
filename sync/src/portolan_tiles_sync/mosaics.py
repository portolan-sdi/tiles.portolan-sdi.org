"""Item-level COG mosaics for the large grid catalogs (task-17 brief;
``docs/contracts.md`` §6/§8/§17/§18). Opt-in through
``sources/overrides.yaml`` (``rasters.{raster ID}.mosaic``) for a
collection whose real raster data is many per-item COGs, not one
collection-level asset -- ``copernicus-dem/glo-30-2024-1`` (five mosaics,
one per item asset key: ``dem``, ``hem``, ``edm``, ``flm``, ``wbm``),
``glc-fcs30d`` and ``gwl-fcs30d`` (one each, asset key ``data``) this
phase.

**NAIP is overview-only, by measurement, not by name (carried ruling,
contracts.md §18).** ``nthh-data-publications``' own ``naip`` collection
has 245,554 items in its ``quads`` table -- ``MAX_MOSAIC_ITEMS`` below is
the gate that keeps it out: a document built from that many items would
be roughly 30 MB, well over ``documents.MAX_DOCUMENT_BYTES`` (8 MiB).
Nothing in this module ever checks a catalog or collection id; a
collection qualifies or not purely by how many rows its items table has.

One ``duckdb`` query per mosaic (the package's own existing dependency --
no new one): read every item's ``id``, ``bbox`` and the one asset's
``href`` from the collection's items table (found via
``items_asset_href``), then build a MosaicJSON-shaped tile index in
Python -- a dict keyed by quadkey string at ``MOSAIC_QUADKEY_ZOOM``, each
holding the ordered (first-wins), deterministic list of item hrefs whose
footprint overlaps that quadkey. No per-item COG is ever opened or
probed: a mosaic's own ``minzoom`` is therefore derived from its items'
bbox span (the only "resolution" proxy the one query's column list
leaves available), not from a real ground sample distance the way
``rasters.CogProbe.maxzoom`` is -- see ``mosaic_minzoom``.

**Why ``tiles`` holds indices, not hrefs (live-verification finding, not
in the original brief).** A grid item's bbox is routinely NOT aligned to
``MOSAIC_QUADKEY_ZOOM``'s own tile grid (a WebMercator z8 tile is
``360/256 ≈ 1.406`` degrees wide; a 1-degree ``copernicus-dem`` tile and a
5-degree ``glc-fcs30d``/``gwl-fcs30d`` tile both routinely straddle more
than one of them), so one item's href would otherwise need to be written
out, in full, once per quadkey it overlaps -- measured live:
``copernicus-dem/glo-30-2024-1`` (26,475 items, the brief's own "≈3 MB,
fine" estimate) actually built a 13.6 MB document per asset key, and
``gwl-fcs30d`` (22,011 much-larger 5°×5° items, so a much higher
quadkey-to-item ratio) built an 87 MB one -- both far over
``documents.MAX_DOCUMENT_BYTES`` (8 MiB), for every one of this phase's
three target collections, not only NAIP's already-flagged case. Storing
every item's href exactly ONCE, in ``items``, and letting ``tiles``
reference it by a small integer index (repeated as many times as that
item's bbox has overlapping quadkeys, same as before, just 1-5 bytes
each instead of each href's own ~90) brings every one of this phase's
three real collections back under cap (re-measured after this change:
see ``task-17-report.md``) without changing a single byte of what the
document actually MEANS -- `rio_tiler`/MosaicJSON tooling never reads
this file directly (nothing outside ``sync``/``raster-data`` ever
parses it), so there is no external format contract to preserve.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any
from urllib.parse import urljoin

import duckdb

from .rasters import MAX_RASTER_ZOOM, _denied_host_reason, _is_https
from .textio import is_http_url

#: task-17 brief: the hard cap on a collection's item count for mosaicing
#: at all. NAIP's 245,554 items would make a ~30 MB document, over
#: ``documents.MAX_DOCUMENT_BYTES`` (8 MiB) by nearly 4x -- this is the
#: gate (see module docstring), never a hardcoded catalog/collection name.
MAX_MOSAIC_ITEMS = 50_000

#: The fixed zoom level a mosaic's own quadkey tile index is built at
#: (task-17 brief). Every mosaic's own ``minzoom`` (``mosaic_minzoom``) is
#: clamped to be at least this, so the engine only ever needs the
#: ancestor-quadkey lookup -- shift the requested tile's own x/y right by
#: ``z - MOSAIC_QUADKEY_ZOOM`` bits -- never a descendant-enumeration one
#: that would need to union many child quadkeys' asset lists.
MOSAIC_QUADKEY_ZOOM = 8

#: contracts.md §17's own candidate keys for a collection's items-table
#: asset, in priority order -- each measured against a real registry
#: collection this phase mosaics or named in its brief: ``geoparquet-
#: items`` (``copernicus-dem/glo-30-2024-1``), ``items`` (``gwl-fcs30d``),
#: ``quads`` (NAIP's own table, measured so it is never guessed at twice,
#: never mosaiced -- see module docstring).
ITEMS_ASSET_KEYS = ("geoparquet-items", "items", "quads")

#: contracts.md §4's slippy-tile Web Mercator latitude limit -- clamped
#: here for the same reason rio-tiler/morecantile clamp it: the tangent
#: in ``_tile_y`` diverges at the poles.
_MAX_WEB_MERCATOR_LAT = 85.05112878


def items_asset_href(collection_original: Mapping[str, Any]) -> str | None:
    """The collection's own items-table asset href: the first of
    ``ITEMS_ASSET_KEYS`` present on ``collection_original["assets"]``, or
    ``None`` when it carries none of them -- a collection with no items
    table simply cannot be mosaiced."""
    assets = collection_original.get("assets")
    if not isinstance(assets, Mapping):
        return None
    for key in ITEMS_ASSET_KEYS:
        asset = assets.get(key)
        if isinstance(asset, Mapping):
            href = asset.get("href")
            if isinstance(href, str) and href:
                return href
    return None


def collection_bbox(collection_original: Mapping[str, Any]) -> list[float] | None:
    """The collection's own declared extent (STAC ``extent.spatial.
    bbox[0]``), or ``None`` when it is absent or malformed -- ``mosaic_for``
    falls back to the union of the items it actually reads when this is
    ``None``, but a collection's own declared extent is preferred (it is
    already known without reading ``items.parquet`` at all)."""
    extent = collection_original.get("extent")
    if not isinstance(extent, Mapping):
        return None
    spatial = extent.get("spatial")
    if not isinstance(spatial, Mapping):
        return None
    bbox_list = spatial.get("bbox")
    if not isinstance(bbox_list, list) or not bbox_list:
        return None
    first = bbox_list[0]
    if not (isinstance(first, list) and len(first) >= 4):
        return None
    try:
        return [float(value) for value in first[:4]]
    except (TypeError, ValueError):
        return None


def mosaic_minzoom(bbox: Sequence[float]) -> int:
    """The zoom whose WebMercator tile span most closely matches one
    item's own bbox span (task-17 brief: "``MOSAIC_MIN_ZOOM`` (from the
    items' resolution)") -- the only resolution proxy available from a
    query that reads an item's ``bbox`` and nothing about its raster
    itself (no pixel size, no shape). Clamped to never go below
    ``MOSAIC_QUADKEY_ZOOM`` (serving any coarser than the index's own
    zoom would need the descendant-quadkey union this module and the
    engine do not implement) and never above ``rasters.MAX_RASTER_ZOOM``.
    """
    west, south, east, north = bbox
    span = max(east - west, north - south)
    if span <= 0:
        return MOSAIC_QUADKEY_ZOOM
    zoom = round(math.log2(360.0 / span))
    return max(MOSAIC_QUADKEY_ZOOM, min(MAX_RASTER_ZOOM, zoom))


def _clamp_lat(lat: float) -> float:
    return max(-_MAX_WEB_MERCATOR_LAT, min(_MAX_WEB_MERCATOR_LAT, lat))


def _tile_x(lon: float, z: int) -> int:
    n = 2**z
    x = int((lon + 180.0) / 360.0 * n)
    return max(0, min(n - 1, x))


def _tile_y(lat: float, z: int) -> int:
    n = 2**z
    lat_rad = math.radians(_clamp_lat(lat))
    y = int(
        (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
    )
    return max(0, min(n - 1, y))


def quadkey(x: int, y: int, z: int) -> str:
    """The standard Bing/MosaicJSON quadkey string for WebMercator tile
    ``(x, y, z)``."""
    digits: list[str] = []
    for i in range(z, 0, -1):
        mask = 1 << (i - 1)
        digit = (1 if x & mask else 0) + (2 if y & mask else 0)
        digits.append(str(digit))
    return "".join(digits)


def quadkeys_for_bbox(bbox: Sequence[float], zoom: int) -> list[str]:
    """Every quadkey at ``zoom`` whose tile overlaps ``bbox`` (west,
    south, east, north) -- a short list for one of this phase's grid
    items (a 1 degree DEM tile or a 5 degree land-cover tile is rarely
    more than a couple of ``MOSAIC_QUADKEY_ZOOM`` tiles wide). An item
    crossing the antimeridian is not handled -- none of this phase's
    three target collections' items do."""
    west, south, east, north = bbox
    x0, x1 = _tile_x(west, zoom), _tile_x(east, zoom)
    if x0 > x1:
        x0, x1 = x1, x0
    y0, y1 = _tile_y(north, zoom), _tile_y(south, zoom)
    if y0 > y1:
        y0, y1 = y1, y0
    return [quadkey(x, y, zoom) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]


def _quoted_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _quoted_ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _connect(url: str) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect()
    if is_http_url(url):
        connection.execute("INSTALL httpfs")
        connection.execute("LOAD httpfs")
    return connection


def _resolve_item_href(items_url: str, item_id: str, href: str) -> str:
    """An item asset's own (usually relative) href, resolved against that
    item's own directory -- ``{items_url's own directory}/{item id}/``,
    the real shape every registry collection measured for this task uses
    (a STAC item's assets are relative to the ITEM's own location, which
    is a subdirectory next to the collection's ``items.parquet``, not to
    the parquet file's own directory directly)."""
    base = items_url.rsplit("/", 1)[0] + "/"
    return urljoin(f"{base}{item_id}/", href)


def mosaic_for(
    items_url: str,
    asset_key: str,
    bbox: Sequence[float] | None,
    *,
    max_items: int = MAX_MOSAIC_ITEMS,
    denied_hosts: AbstractSet[str] = frozenset(),
) -> tuple[dict[str, Any] | None, list[str]]:
    """Build one MosaicJSON-shaped document for ``asset_key`` of every
    item in ``items_url``'s table (task-17 brief).

    Returns ``(None, warnings)`` when the collection has more than
    ``max_items`` items (named in the one warning -- the controller's own
    ruling, carried into contracts.md §18, is "leave NAIP's item level to
    Phase 4," never implemented sharded here) or when nothing in the
    table carries a non-null ``asset_key`` href at all (including
    ``asset_key`` not existing in the table's ``assets`` struct -- a
    ``duckdb.Error`` there is caught and turned into the same kind of
    warning, never raised).

    **Href gate (final review, I1).** Every resolved item href is checked
    with the SAME ``rasters._is_https``/``_denied_host_reason`` gate
    ``rasters.candidates()`` already applies to a collection-level COG/
    Zarr asset (``_cog_skip_reason``) -- a mosaicked collection's
    ``items.parquet`` is third-party publisher data, read here with no
    schema guarantee at all, so an item row naming an ``http://`` or
    metadata-service/denied-host href is skipped (never written to
    ``items``/``tiles``) rather than handed to GDAL at request time
    inside the Lambda. Sync-time, not request-time: one rule in one
    module, and it costs nothing on the serving path. Skipped rows are
    folded into ONE summary warning rather than one per row -- an
    attacker-controlled parquet can have up to ``max_items`` (50,000)
    rows, and this phase's §8 "one item costs only itself" convention
    assumes a handful of collection-level assets, not that many.

    A document actually built is never checked against contracts.md §8's
    byte cap here -- that happens for free at write time, through the
    same bounded writer every other generated document already goes
    through (``documents.write_documents``): one oversized mosaic costs
    only its own write, exactly like one oversized tileset TileJSON.
    """
    warnings: list[str] = []
    connection = _connect(items_url)
    url_literal = _quoted_literal(items_url)

    try:
        count = connection.execute(
            f"SELECT count(*) FROM read_parquet({url_literal})"
        ).fetchone()[0]
    except duckdb.Error as exc:
        warnings.append(f"mosaic for {items_url!r}: could not read item count: {exc}")
        return None, warnings

    if count > max_items:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_key!r} refused: {count} items "
            f"exceeds MAX_MOSAIC_ITEMS ({max_items})"
        )
        return None, warnings

    asset_ident = _quoted_ident(asset_key)
    try:
        rows = connection.execute(
            f"""
            SELECT id, bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax,
                   assets.{asset_ident}.href
            FROM read_parquet({url_literal})
            ORDER BY id
            """
        ).fetchall()
    except duckdb.Error as exc:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_key!r}: could not read items table: {exc}"
        )
        return None, warnings

    # "items" + index-referencing "tiles" (module docstring): a grid
    # item's href is written out exactly once here, however many
    # quadkeys its bbox overlaps -- each quadkey's own list in "tiles"
    # repeats only this item's small integer position in "items", never
    # its href string again.
    items: list[str] = []
    href_index: dict[str, int] = {}
    tiles: dict[str, list[int]] = {}
    item_bbox: list[float] | None = None
    used = 0
    denied = 0
    for item_id, xmin, ymin, xmax, ymax, href in rows:
        if (
            href is None
            or xmin is None
            or ymin is None
            or xmax is None
            or ymax is None
            or item_id is None
        ):
            continue
        row_bbox = [float(xmin), float(ymin), float(xmax), float(ymax)]
        if item_bbox is None:
            item_bbox = row_bbox
        resolved = _resolve_item_href(items_url, item_id, href)
        # I1 (final review): the one href path that bypassed
        # rasters._cog_skip_reason's own https/deny-host gate -- a
        # hostile or malformed items.parquet row (http://, a metadata-
        # service host, an absolute-URL override that defeats
        # urljoin's own resolution) is skipped here, never written to
        # items/tiles, never handed to GDAL at request time.
        if not _is_https(resolved) or _denied_host_reason(resolved, denied_hosts) is not None:
            denied += 1
            continue
        index = href_index.get(resolved)
        if index is None:
            index = len(items)
            href_index[resolved] = index
            items.append(resolved)
        for key in quadkeys_for_bbox(row_bbox, MOSAIC_QUADKEY_ZOOM):
            tiles.setdefault(key, []).append(index)
        used += 1

    if denied:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_key!r}: {denied} item href(s) "
            "skipped (not https, or a denied host)"
        )

    if used == 0 or item_bbox is None:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_key!r}: no item carries that "
            "asset; skipped"
        )
        return None, warnings

    minzoom = mosaic_minzoom(item_bbox)
    document_bounds = list(bbox) if bbox else item_bbox
    document = {
        "quadkey_zoom": MOSAIC_QUADKEY_ZOOM,
        "minzoom": minzoom,
        "maxzoom": MAX_RASTER_ZOOM,
        "bounds": document_bounds,
        "items": items,
        "tiles": {key: tiles[key] for key in sorted(tiles)},
        "item_count": used,
    }
    return document, warnings


def documents_for(full: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``raster/{raster ID}/mosaic.json`` for every ``full["rasters"]``
    record of kind ``cog-mosaic`` that carries a built ``mosaic`` payload
    (``manifest._attach_raster_mosaics`` attaches it before this ever
    runs). Pure: reads ``full`` only, writes nothing -- ``documents.
    write_documents`` is what turns this into site-bucket keys, through
    the same bounded per-item writer every other generated document goes
    through (contracts.md §8), so an oversized mosaic document is skipped
    with a warning there, never here."""
    rasters = full.get("rasters")
    if not isinstance(rasters, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raster_id, record in rasters.items():
        if not isinstance(record, Mapping) or record.get("kind") != "cog-mosaic":
            continue
        mosaic = record.get("mosaic")
        if isinstance(mosaic, Mapping):
            out[f"raster/{raster_id}/mosaic.json"] = dict(mosaic)
    return out
