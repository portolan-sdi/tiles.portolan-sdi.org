"""Item-level COG mosaics for the large grid catalogs (task-17 brief;
``docs/contracts.md`` §6/§8/§17/§18), for a collection whose real raster
data is many per-item COGs, not one collection-level asset --
``copernicus-dem/glo-30-2024-1`` (five mosaics, one per item asset key:
``dem``, ``hem``, ``edm``, ``flm``, ``wbm``), ``glc-fcs30d`` and
``gwl-fcs30d`` (one each, asset key ``data``) in task 17's own phase.

**Collection-declared since #39 (#36 G2a).** A collection no longer
needs an admin to merge an ``overrides.yaml`` entry into this repo to be
mosaiced: ``candidates_for`` detects a candidate from the metadata
``portolan-spec`` already mandates -- a ``collection-mirror``-role
``application/vnd.apache.parquet`` item mirror (``items_asset_href``,
role first and ``ITEMS_ASSET_KEYS`` as the fallback) crossed with each
``item_assets`` entry whose media type is a COG's. ``overrides.yaml``
keeps both of its other jobs: ``mosaic: true`` is still the escape hatch
for a collection whose metadata auto-detection cannot read, and
``mosaic: false`` is how one auto-detected candidate is suppressed.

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
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import duckdb

from .models import Catalog, Collection
from .rasters import COG_TYPE_PREFIX, MAX_RASTER_ZOOM, _denied_host_reason, _is_https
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

#: ``portolan-spec`` ``formats.md`` ("Item mirror") makes exactly this
#: role/type pair a MUST for a scene collection's own item mirror, so it
#: -- not the asset KEY -- is what ``items_asset_href`` resolves first
#: (#36 G2a). The key lookup above stays as the fallback: 3 of the 5
#: catalogs surveyed for #36 key their mirror correctly but role it
#: wrongly (``nthh-data-publications/naip``'s mirror is keyed ``quads``
#: and found only by that fallback), so dropping it would un-mosaic
#: collections this service already serves.
MIRROR_ROLE = "collection-mirror"
MIRROR_TYPE = "application/vnd.apache.parquet"

#: How many distinct refused hostnames one allowlist summary warning
#: names before it elides the rest -- a hostile items.parquet can name a
#: different host on every one of its ``MAX_MOSAIC_ITEMS`` rows, and §8's
#: warning budget is not the place to echo 50,000 of them.
_MAX_REPORTED_HOSTS = 5

#: contracts.md §4's slippy-tile Web Mercator latitude limit -- clamped
#: here for the same reason rio-tiler/morecantile clamp it: the tangent
#: in ``_tile_y`` diverges at the poles.
_MAX_WEB_MERCATOR_LAT = 85.05112878


def _asset_href(asset: object) -> str | None:
    if not isinstance(asset, Mapping):
        return None
    href = asset.get("href")
    return href if isinstance(href, str) and href else None


def _is_mirror_asset(asset: object) -> bool:
    """Whether ``asset`` is a spec-conformant item mirror: role
    ``collection-mirror`` AND media type ``application/vnd.apache.
    parquet`` (any media-type parameters ignored), with an href."""
    if not isinstance(asset, Mapping) or _asset_href(asset) is None:
        return False
    roles = asset.get("roles")
    if not (isinstance(roles, (list, tuple)) and MIRROR_ROLE in roles):
        return False
    asset_type = asset.get("type")
    if not isinstance(asset_type, str):
        return False
    return asset_type.split(";")[0].strip().lower() == MIRROR_TYPE


def _mirror_key_rank(key: str) -> tuple[int, str]:
    """Tie-break order for a collection carrying more than one conformant
    mirror asset: ``ITEMS_ASSET_KEYS``' own priority first, then the key
    itself -- never input (dict) order, so a re-sync is byte-identical."""
    try:
        return (ITEMS_ASSET_KEYS.index(key), key)
    except ValueError:
        return (len(ITEMS_ASSET_KEYS), key)


def items_asset_href(collection_original: Mapping[str, Any]) -> str | None:
    """The collection's own items-table (item mirror) asset href, or
    ``None`` when it carries none -- a collection with no items table
    simply cannot be mosaiced.

    Resolution order (#36 G2a, "resolve by role first, then fall back to
    ``ITEMS_ASSET_KEYS`` by key -- today the lookup is key-only, so the
    spec-mandated role is ignored"):

    1. any asset with role ``collection-mirror`` and type
       ``application/vnd.apache.parquet`` (``portolan-spec``
       ``formats.md``'s own MUST), whatever its key -- several such
       assets are ordered by ``_mirror_key_rank``, never by dict order;
    2. the first of ``ITEMS_ASSET_KEYS`` present, regardless of role or
       type -- the pre-#39 behaviour, kept because real registry
       catalogs do key their mirror correctly while rolling it wrongly.
    """
    assets = collection_original.get("assets")
    if not isinstance(assets, Mapping):
        return None
    by_role = sorted(
        (key for key, asset in assets.items() if isinstance(key, str) and _is_mirror_asset(asset)),
        key=_mirror_key_rank,
    )
    if by_role:
        return _asset_href(assets[by_role[0]])
    for key in ITEMS_ASSET_KEYS:
        href = _asset_href(assets.get(key))
        if href is not None:
            return href
    return None


@dataclass(frozen=True, slots=True)
class MosaicCandidate:
    """One auto-detected mosaic candidate (#36 G2a): the collection's own
    item mirror crossed with ONE of its ``item_assets`` keys whose media
    type is a COG's. ``asset_key`` is the raw STAC key (what the DuckDB
    scan reads out of the mirror's ``assets`` struct), never the
    sanitized raster-ID segment -- the caller sanitizes that itself
    (``rasters.sanitize_asset_key``)."""

    items_href: str
    asset_key: str
    asset_type: str


def candidates_for(collection_original: Mapping[str, Any]) -> list[MosaicCandidate]:
    """Every mosaic candidate this collection declares by itself, with no
    ``overrides.yaml`` entry of any kind (#36 G2a): the item mirror
    (``items_asset_href``) crossed with each ``item_assets`` entry whose
    ``type`` starts with ``rasters.COG_TYPE_PREFIX``, in asset-key order.

    Empty (no candidate at all, and no items table ever read) for a
    collection with no mirror, with no ``item_assets``, or whose
    ``item_assets`` describe no COG -- which is every vector collection
    in the registry, and every scene collection whose per-item assets are
    something else entirely. Nothing here looks at a catalog or
    collection id, exactly as the rest of this module does not: a
    collection qualifies purely by the metadata ``portolan-spec`` already
    mandates for it.
    """
    items_href = items_asset_href(collection_original)
    if items_href is None:
        return []
    item_assets = collection_original.get("item_assets")
    if not isinstance(item_assets, Mapping):
        return []
    out: list[MosaicCandidate] = []
    for key in sorted(k for k in item_assets if isinstance(k, str)):
        entry = item_assets[key]
        if not isinstance(entry, Mapping):
            continue
        asset_type = entry.get("type")
        if not (isinstance(asset_type, str) and asset_type.lower().startswith(COG_TYPE_PREFIX)):
            continue
        out.append(MosaicCandidate(items_href=items_href, asset_key=key, asset_type=asset_type))
    return out


def _hostname(href: object) -> str | None:
    """The lowercased hostname of an ``https://`` href -- ``None`` for
    anything else, so a plain-``http``/``file`` href never silently adds
    its host to an allowlist."""
    if not isinstance(href, str) or not _is_https(href):
        return None
    return (urlsplit(href).hostname or "").lower() or None


def item_host_allowlist(
    catalogs: Sequence[Catalog],
    collections: Sequence[Collection],
    *,
    extra_hosts: Iterable[str] = (),
) -> frozenset[str]:
    """The hosts a mosaic's own item hrefs may be read from (#36's "Host
    safety" paragraph): every host the registry's own catalog entries
    already use, plus ``overrides.yaml``'s own additions
    (``extra_hosts``).

    ``deny.yaml``'s ``hosts`` is a DENYlist, and for a collection-level
    asset that is the right shape: an admin saw the asset. A mosaic's
    item hrefs are different in kind -- up to ``MAX_MOSAIC_ITEMS``
    (50,000) rows of third-party parquet no admin ever reads -- so they
    get an ALLOWlist instead, and a compromised or sloppy
    ``items.parquet`` cannot point this service's Lambda at a host the
    registry does not already serve from.

    Derived from what this run actually crawled, never hardcoded: each
    catalog's own href, each collection's own href, and every href
    those collections already hand to the probe or the gateway (their
    PMTiles archives, styles, COG/Zarr/metadata assets) plus every
    ``assets`` href on their own STAC documents -- which is where the
    item mirror and the collection overview live, so a publisher whose
    items sit next to their own mirror needs no override at all. Only
    ``https`` hrefs contribute (``_hostname``).
    """
    hosts: set[str] = set()

    def _add(href: object) -> None:
        host = _hostname(href)
        if host is not None:
            hosts.add(host)

    for catalog in catalogs:
        _add(catalog.href)
    for collection in collections:
        _add(collection.href)
        for tileset in collection.tilesets:
            _add(tileset.href)
        for style in collection.styles:
            _add(style.href)
        for asset in (
            *collection.raster_assets,
            *collection.zarr_assets,
            *collection.metadata_assets,
        ):
            _add(asset.href)
        original = collection.original if isinstance(collection.original, Mapping) else {}
        assets = original.get("assets")
        if isinstance(assets, Mapping):
            for asset_entry in assets.values():
                _add(_asset_href(asset_entry))
    for host in extra_hosts:
        if isinstance(host, str) and host.strip():
            hosts.add(host.strip().lower())
    return frozenset(hosts)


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
    allowed_hosts: AbstractSet[str] | None = None,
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

    **Host allowlist (#36's "Host safety").** ``allowed_hosts``, when it
    is not ``None``, is the set of hostnames a resolved item href may be
    served from (``item_host_allowlist``) -- a row on any other host is
    skipped exactly like a denied one, and folded into its own summary
    warning naming up to ``_MAX_REPORTED_HOSTS`` of the hosts it refused
    so an operator can decide whether to add one to ``overrides.yaml``.
    ``None`` (the default) runs the denylist alone, the pre-#39
    behaviour, so a caller that has no registry-derived host set -- a
    unit test, a one-off -- is never silently emptied.

    A document actually built is never checked against contracts.md §8's
    byte cap here -- that happens for free at write time, through the
    same bounded writer every other generated document already goes
    through (``documents.write_documents``): one oversized mosaic costs
    only its own write, exactly like one oversized tileset TileJSON.
    """
    warnings: list[str] = []
    url_literal = _quoted_literal(items_url)

    try:
        # #39: opening the connection is inside the guard too. Auto-
        # detection means this runs for collections nobody opted in, so
        # ``INSTALL httpfs`` failing (no extension repository reachable,
        # a read-only extension directory) must degrade to this
        # function's documented "(None, warnings)", never raise out of
        # it.
        connection = _connect(items_url)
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
    not_allowed = 0
    refused_hosts: set[str] = set()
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
        # #36 "Host safety": the allowlist half of the same gate -- a
        # denylist cannot keep 50,000 publisher-supplied rows from
        # naming a host nothing in the registry has ever served.
        if allowed_hosts is not None:
            host = _hostname(resolved)
            # ``host is None`` is reachable even here, where ``_is_https``
            # has already passed (review of #39, finding 5): that check is
            # a scheme prefix test, so a row whose resolved href is
            # ``https:///a.tif`` -- no authority at all, which ``urljoin``
            # preserves -- is https with NO hostname. Refused like any
            # other host outside the allowlist, and deliberately not added
            # to ``refused_hosts``: there is no host to name, and an
            # empty string in that warning's own list would read as one.
            if host is None or host not in allowed_hosts:
                not_allowed += 1
                if host is not None:
                    refused_hosts.add(host)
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
    if not_allowed:
        reported = sorted(refused_hosts)[:_MAX_REPORTED_HOSTS]
        suffix = ", ..." if len(refused_hosts) > _MAX_REPORTED_HOSTS else ""
        # No named host at all when every refused row was hostless (see
        # the ``host is None`` comment above) -- never an empty list,
        # which would read as a host whose name is the empty string.
        named = f"{', '.join(reported)}{suffix}" if reported else "no hostname at all"
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_key!r}: {not_allowed} item href(s) "
            f"skipped (host not in the mosaic host allowlist: {named}) -- "
            "add it under overrides.yaml's mosaic_hosts to allow it"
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
