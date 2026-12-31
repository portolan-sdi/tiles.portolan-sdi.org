"""WMTS capabilities documents (contracts.md §15, task-13 brief).

Pure logic, no network and no AWS: every function here takes a slice of
``manifest/full.json`` (contracts.md §6) and returns plain data or an XML
string. Nothing in this module writes to disk -- that is the orchestrator's
job (a later task), the same split ``documents.py`` and ``basemaps.py``
already use.

One ``<Layer>`` per tileset that is "eligible" (``layer_records``): it has
at least one published style (its own ``styles`` list -- ``styles.py`` only
ever appends a style id there once that style's document serialized
successfully, so this list already IS "published styles", never a rejected
or still-pending one) or it is a raster PMTiles tileset, which gets a single
synthetic ``default`` style pointing at the plain ``/vector/{id}/...`` tile
route instead of a rendered PNG (there is nothing to render -- the archive
already serves images). A catalog literally named ``basemaps`` is excluded
entirely (contracts.md §2: that site-bucket key is reserved for the
service's *own* basemap sets' document, built separately by
``basemap_layer_records``/``documents_for`` below) with a warning, rather
than silently colliding with it.

The XML is built with ``xml.etree.ElementTree`` only -- never string
templating -- so every publisher-derived string (a title, an abstract) is
escaped by the serializer, the same defence-in-depth rule ``styles.py`` and
``pages.py`` already follow for HTML/JSON.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from . import documents, ids, sanitize
from .styles import PUBLIC_BASE

# ---------------------------------------------------------------------------
# constants (contracts.md §15)
# ---------------------------------------------------------------------------

#: A catalog (or its sharded documents) over this many eligible layers gets
#: one document per first collection-path segment, plus a catalog-level
#: document truncated to this many layers -- highest admission tier first,
#: ties by tileset ID (``LAYER_TIER_*``, contracts.md §15).
MAX_WMTS_LAYERS_PER_DOCUMENT = 500

#: ``kind`` of a raster record that item-level mosaic auto-detection
#: (#36 G2a) proposed, as opposed to one an admin published.
_MOSAIC_KIND = "cog-mosaic"

# Which layers a truncated catalog-level document keeps, lowest number
# first (#50, the WMTS half).
#
# Truncation used to be purely alphabetical, which was harmless while
# every layer was something an admin had published: whatever fell past
# layer 500 was one more of the same kind of thing. Auto-detection (#36
# G2a, PR #46) broke that. It proposed a mosaic for every collection
# mirror crossed with every COG-typed ``item_assets`` key, and the 369
# ``.../mosaic/...`` layers it added to ``global-data`` sort early enough
# by tileset ID to take 369 of the catalog document's 500 slots -- pushing
# layers an admin HAD published out of it. Measured live on 2026-12-14:
# ``wmts/global-data/1.0.0/WMTSCapabilities.xml`` said "truncated to the
# first 500 of 1160 layers" and ``global-data/ftw-raster-2024`` (preset
# ``natural``, an explicitly-published COG) was no longer in it at all,
# which is what phase3-check assertion 3 reads.
#
# So the catalog-level document admits by tier: a layer an admin
# published is never displaced by one nobody asked for. Within a tier the
# tileset ID still decides, so the choice stays deterministic.
#
#: A vector/raster PMTiles tileset -- always something an admin published.
LAYER_TIER_TILESET = 0
#: A raster record that is not an auto-detected mosaic: a collection-level
#: COG or Zarr asset, published because the collection itself advertises it.
LAYER_TIER_EXPLICIT_RASTER = 1
#: A ``kind: "cog-mosaic"`` raster record. Last, because auto-detection
#: proposes these in bulk from third-party registry metadata.
LAYER_TIER_AUTO_MOSAIC = 2

#: The tiers that reserve slots in a truncated catalog-level document:
#: everything an admin published. Each reserves what it needs up to an equal
#: share, so no published tier can shut another out (2026-12-18).
#:
#: An allow-list, and a share derived from its length, on purpose. Written as
#: "every tier but ``LAYER_TIER_AUTO_MOSAIC``" with a hardcoded half, adding a
#: fourth tier would silently give the new tier and tier 1 half the document
#: each and leave ``LAYER_TIER_TILESET`` with NOTHING -- reintroducing exactly
#: the bug the reserve exists to fix, one tier later and just as quietly.
RESERVING_LAYER_TIERS = (LAYER_TIER_TILESET, LAYER_TIER_EXPLICIT_RASTER)

#: How many omitted layers a truncation warning names before it stops
#: listing them and reports a remainder instead (``global-data`` omits
#: 660, and one warning must not become a wall of text).
MAX_NAMED_TRUNCATED_LAYERS = 20

#: The two tile matrix sets every WMTS document declares, with identical
#: geometry (contracts.md §15).
MATRIX_SET_IDS: tuple[str, ...] = ("GoogleMapsCompatible", "WebMercatorQuad")

#: Levels 0-22 only, even though an archive's own header may claim a higher
#: ``maxzoom`` (contracts.md §15 / §2's ``/rendered`` route caps at 22 too).
MAX_WMTS_ZOOM = 22

#: contracts.md §15: the standard WebMercator/"Google Maps compatible" well-
#: known scale set, level 0, 256px tiles. Verified against the published
#: GoogleMapsCompatible well-known scale set (OGC 07-057r7 Annex E):
#: 156543.033928041 m/px at level 0, divided by the OGC "standardized
#: rendering pixel size" of 0.00028 m.
_LEVEL_0_SCALE_DENOMINATOR = 559082264.028717

#: contracts.md §15: constant across every level of both matrix sets.
_TOP_LEFT_CORNER = (-20037508.3427892, 20037508.3427892)
_TILE_SIZE = 256
_WMTS_LEVEL_COUNT = 23  # levels 0..22 inclusive

#: Both matrix sets this service declares project onto EPSG:3857; the only
#: difference between them is their identifier (contracts.md §15 names only
#: one CRS URN, for "GoogleMapsCompatible" -- the "identical geometry"
#: requirement extends that same CRS to "WebMercatorQuad").
_MATRIX_SET_CRS = "urn:ogc:def:crs:EPSG::3857"

#: A style result that means it has a published document to link to (the
#: same vocabulary ``documents.py``'s ``_PUBLISHED_STYLE_RESULTS`` uses).
_PUBLISHED_STYLE_RESULTS = frozenset({"ok", "ok_with_notes"})

#: contracts.md §15: a published catalog style is always rendered through
#: ``/rendered/...``, which rasterizes to PNG regardless of the underlying
#: archive's own tile type -- never the archive's own format.
_RENDERED_STYLE_FORMAT = "image/png"

#: Fix round 1, I1: a raster PMTiles tileset's single ``default`` style
#: points straight at the archive's own ``/vector/{id}/...`` route
#: (``_raster_resource_url``), which serves the archive's real bytes
#: unrasterized -- so its declared ``Format``/``ResourceURL@format`` must
#: match the archive's own tile type, not always ``image/png``. Keyed on
#: the same ``pmtiles.TILE_EXTENSIONS`` vocabulary (``mvt`` excluded: a
#: ``kind: raster`` tileset's ``tile_type`` is never ``mvt``,
#: ``manifest.py``'s ``tile_type_to_kind`` assigns ``raster`` for exactly
#: the tile types below).
_RASTER_MIME_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "avif": "image/avif",
}


def _raster_mime_type(tile_type: Any) -> str:
    """The MIME type a raster PMTiles tileset's ``default`` style's
    ``Format``/``ResourceURL@format`` must declare, from its header's own
    ``tile_type`` (fix round 1, I1). Raises ``ValueError`` for anything
    outside ``_RASTER_MIME_TYPES`` -- a ``kind: raster`` record came from
    this run's own validated manifest, so an unknown tile type here is a
    bug, never silently ``image/png`` (the same stance
    ``documents._tile_extension`` takes for the route extension)."""
    try:
        return _RASTER_MIME_TYPES[tile_type]
    except KeyError:
        raise ValueError(f"unknown raster tile type: {tile_type!r}") from None

#: contracts.md §2: a registry catalog literally named this collides with
#: the service's own basemaps WMTS document and gets no WMTS layer at all.
_RESERVED_BASEMAPS_CATALOG = "basemaps"

NS_WMTS = "http://www.opengis.net/wmts/1.0"
NS_OWS = "http://www.opengis.net/ows/1.1"
NS_XLINK = "http://www.w3.org/1999/xlink"

ET.register_namespace("", NS_WMTS)
ET.register_namespace("ows", NS_OWS)
ET.register_namespace("xlink", NS_XLINK)


def _qn(namespace: str, tag: str) -> str:
    """A Clark-notation qualified tag name for ``ET.SubElement``."""
    return f"{{{namespace}}}{tag}"


# ---------------------------------------------------------------------------
# tile matrix sets (contracts.md §15)
# ---------------------------------------------------------------------------


def matrix_set(identifier: str) -> dict[str, Any]:
    """The full definition of one WMTS tile matrix set: its 23 levels'
    scale denominators, the constant top-left corner, and 256px tiles
    (contracts.md §15). ``GoogleMapsCompatible`` and ``WebMercatorQuad``
    have identical geometry -- only ``identifier``/``crs`` differ."""
    if identifier not in MATRIX_SET_IDS:
        raise ValueError(f"unknown WMTS tile matrix set identifier: {identifier!r}")
    levels = []
    for level in range(_WMTS_LEVEL_COUNT):
        matrix_dim = 2**level
        levels.append(
            {
                "identifier": str(level),
                "scale_denominator": _LEVEL_0_SCALE_DENOMINATOR / matrix_dim,
                "top_left_corner": _TOP_LEFT_CORNER,
                "tile_width": _TILE_SIZE,
                "tile_height": _TILE_SIZE,
                "matrix_width": matrix_dim,
                "matrix_height": matrix_dim,
            }
        )
    return {"identifier": identifier, "crs": _MATRIX_SET_CRS, "levels": levels}


# ---------------------------------------------------------------------------
# per-layer TileMatrixSetLimits (contracts.md §15)
# ---------------------------------------------------------------------------


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _lon_to_col(lon: float, matrix_dim: int) -> int:
    col = math.floor((lon + 180.0) / 360.0 * matrix_dim)
    return _clamp(col, 0, matrix_dim - 1)


#: The WebMercator projection's own latitude limit (where the standard
#: spherical projection's y coordinate diverges); a header bound past this
#: is clamped to it before the row calculation, the same way every other
#: WebMercator tiler does.
_MAX_WEB_MERCATOR_LATITUDE = 85.0511287798066


def _lat_to_row(lat: float, matrix_dim: int) -> int:
    lat = _clamp(lat, -_MAX_WEB_MERCATOR_LATITUDE, _MAX_WEB_MERCATOR_LATITUDE)
    lat_rad = math.radians(lat)
    # WMTS/XYZ tiling counts TileRow from the TOP (north) of the matrix --
    # the same orientation a slippy map uses, and the opposite of the
    # bare Web Mercator y coordinate, which increases southward from 0 at
    # the equator but is unbounded, not matrix-relative.
    row = math.floor(
        (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * matrix_dim
    )
    return _clamp(row, 0, matrix_dim - 1)


def layer_limits(header: Mapping[str, Any]) -> list[dict[str, int]]:
    """Per-level ``TileMatrixSetLimits`` for one tileset, from its header's
    ``bounds`` and ``[minzoom, maxzoom]`` (contracts.md §15), clamped to
    ``MAX_WMTS_ZOOM``. WMTS counts ``TileRow`` from the top, so the
    *northern* edge of ``bounds`` gives the smallest row and the *southern*
    edge gives the largest."""
    west, south, east, north = (float(v) for v in header["bounds"])
    minzoom = _clamp(int(header.get("minzoom", 0)), 0, MAX_WMTS_ZOOM)
    maxzoom = _clamp(int(header.get("maxzoom", minzoom)), minzoom, MAX_WMTS_ZOOM)
    limits = []
    for level in range(minzoom, maxzoom + 1):
        matrix_dim = 2**level
        limits.append(
            {
                "tile_matrix": level,
                "min_tile_row": _lat_to_row(north, matrix_dim),
                "max_tile_row": _lat_to_row(south, matrix_dim),
                "min_tile_col": _lon_to_col(west, matrix_dim),
                "max_tile_col": _lon_to_col(east, matrix_dim),
            }
        )
    return limits


# ---------------------------------------------------------------------------
# ResourceURL templates (contracts.md §15)
# ---------------------------------------------------------------------------


def rendered_template(catalog: str, collection_path: str, style_id: str, ext: str = "png") -> str:
    """The absolute ``ResourceURL`` template for one style's rendered tiles
    (contracts.md §15): ``{PUBLIC_BASE}/rendered/{catalog}/{collection
    path}/{style ID}/{TileMatrix}/{TileCol}/{TileRow}.{ext}`` -- column
    before row; the placeholders are named, so that ordering is this
    service's own, not WMTS's.

    ``collection_path`` may be empty (the service's own basemaps: contracts
    §2's ``/rendered/basemaps/{name}/...`` route has no collection-path
    segment at all), in which case it is omitted rather than leaving a
    double slash.
    """
    segments = [catalog]
    if collection_path:
        segments.append(collection_path)
    segments.append(style_id)
    path = "/".join(segments)
    return f"{PUBLIC_BASE}/rendered/{path}/{{TileMatrix}}/{{TileCol}}/{{TileRow}}.{ext}"


def _raster_resource_url(tileset_id: str, record: Mapping[str, Any]) -> str:
    """The ``ResourceURL`` template for a raster PMTiles tileset's single
    ``default`` style (contracts.md §15): the plain, unversioned
    ``/vector/{id}/{z}/{x}/{y}.{ext}`` tile route
    (``documents.unversioned_tiles_url``), with its ``{z}``/``{x}``/``{y}``
    placeholders renamed to WMTS's own ``{TileMatrix}``/``{TileCol}``/
    ``{TileRow}`` -- the archive already serves images directly, so there is
    nothing for the rasterizer to render."""
    template = documents.unversioned_tiles_url(tileset_id, record)
    return template.format(z="{TileMatrix}", x="{TileCol}", y="{TileRow}")


# ---------------------------------------------------------------------------
# layer eligibility (contracts.md §15 / §8 "no single item may abort the run")
# ---------------------------------------------------------------------------


def _has_bounds(header: Any) -> bool:
    if not isinstance(header, Mapping):
        return False
    bounds = header.get("bounds")
    if not isinstance(bounds, list | tuple) or len(bounds) != 4:
        return False
    return all(
        isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
        for v in bounds
    )


def _style_entries_for_tileset(
    tileset_id: str, record: Mapping[str, Any], full: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Every published style of ``tileset_id``, ordered default first then
    by style ID (contracts.md §15). ``record["styles"]`` already holds only
    published style ids (``styles.py`` appends an id there only once that
    style serialized successfully), but each entry's catalog-wide style
    record is still consulted -- never assumed still published -- for its
    ``is_default`` flag and to defend a hand-built/carried-forward manifest
    naming a style key that is missing or no longer published."""
    catalog = record["catalog"]
    collection_path = ids.collection_path(record["collection_id"])
    styles_by_key = full.get("styles", {})
    entries = []
    for style_id in record.get("styles") or []:
        if not isinstance(style_id, str):
            continue
        key = f"{catalog}/{collection_path}/{style_id}"
        style_record = styles_by_key.get(key)
        if not isinstance(style_record, Mapping):
            continue
        if style_record.get("result") not in _PUBLISHED_STYLE_RESULTS:
            continue
        entries.append(
            {
                "id": style_id,
                "is_default": bool(style_record.get("is_default")),
                "format": _RENDERED_STYLE_FORMAT,
            }
        )
    entries.sort(key=lambda entry: (not entry["is_default"], entry["id"]))
    return entries


def _layer_record_for_tileset(
    tileset_id: str, record: Mapping[str, Any], full: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """One layer record for ``tileset_id``, or ``(None, reason)`` when it is
    not eligible (contracts.md §15). Never raises on a malformed ``record``
    -- the caller wraps this so one bad tileset record skips only that
    layer (contracts.md §8)."""
    if not isinstance(record, Mapping):
        return None, f"tileset {tileset_id!r} skipped: record is not an object"

    header = record.get("header")
    if not _has_bounds(header):
        return None, f"tileset {tileset_id!r} skipped: header missing bounds"

    catalog = record["catalog"]
    collection_path = ids.collection_path(record["collection_id"])

    if record.get("kind") == "raster":
        raster_format = _raster_mime_type(header.get("tile_type"))
        styles = [{"id": "default", "is_default": True, "format": raster_format}]
        resource_urls = {"default": _raster_resource_url(tileset_id, record)}
    else:
        styles = _style_entries_for_tileset(tileset_id, record, full)
        if not styles:
            return None, f"tileset {tileset_id!r} skipped: no published style"
        resource_urls = {
            style["id"]: rendered_template(catalog, collection_path, style["id"])
            for style in styles
        }

    layer = {
        "identifier": tileset_id,
        "title": sanitize.display_text(
            record.get("title") or tileset_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "abstract": sanitize.display_text(
            record.get("description") or "",
            sanitize.MAX_DESCRIPTION_LENGTH,
            byte_limit=sanitize.MAX_DESCRIPTION_JSON_BYTES,
            preserve_newlines=True,
        ),
        "bbox": [float(v) for v in header["bounds"]],
        "limits": layer_limits(header),
        "styles": styles,
        "resource_urls": resource_urls,
    }
    return layer, None


def _eligible_records_and_reasons(
    full: Mapping[str, Any], catalog: str
) -> tuple[list[dict[str, Any]], list[str]]:
    if catalog == _RESERVED_BASEMAPS_CATALOG:
        return [], [
            f"catalog named {_RESERVED_BASEMAPS_CATALOG!r} excluded: no WMTS layer "
            "(that site-bucket key is reserved for the service's own basemaps document)"
        ]

    tilesets = full.get("tilesets", {})
    if not isinstance(tilesets, Mapping):
        return [], []

    tileset_ids = sorted(
        tileset_id
        for tileset_id, record in tilesets.items()
        if isinstance(record, Mapping) and record.get("catalog") == catalog
    )

    records: list[dict[str, Any]] = []
    reasons: list[str] = []
    for tileset_id in tileset_ids:
        record = tilesets[tileset_id]
        try:
            layer, reason = _layer_record_for_tileset(tileset_id, record, full)
        except Exception as exc:  # noqa: BLE001 - one bad record skips only itself.
            reasons.append(
                f"tileset {tileset_id!r} skipped: unexpected {type(exc).__name__} "
                "while processing it"
            )
            continue
        if reason is not None:
            reasons.append(reason)
            continue
        assert layer is not None
        records.append(layer)
    return records, reasons


# ---------------------------------------------------------------------------
# raster records (contracts.md §15/§18, task-16 brief)
#
# A raster record (``full["rasters"]``) is a wholly separate manifest
# section from a tileset -- it has no ``header``: its ``bounds``/
# ``minzoom``/``maxzoom`` live directly on the record (``raster_header``
# reshapes them into a ``layer_limits``-compatible dict so that function's
# maths is reused rather than restated, exactly as the brief asks). One
# ``<Layer>`` per raster record with at least one preset; one ``<Style>``
# per preset, each pointing at ``/raster/{raster ID}/{preset}/...``
# (``raster_resource_url``, itself a thin reshape of
# ``documents.raster_tile_url``). ``raster_exclusion_reason`` is the ONE
# place this eligibility is decided -- reused, not restated, by
# ``ogcapi.py``'s own raster collection builder (contracts.md §16: "the
# same ... exclusions apply here, so a raster record either appears in
# both document families or in neither").
# ---------------------------------------------------------------------------

#: contracts.md §2/§15/§16, task-16 brief: a raster ID whose path (after
#: its catalog prefix) contains any of these segments is excluded from
#: BOTH document families -- "tiles"/"tileMatrixSets" disambiguate the
#: ``/ogc/`` URL grammar (the same rule ``ogcapi.RESERVED_COLLECTION_SEGMENTS``
#: enforces for a vector tileset's collection path), and "tilejson"/"info"
#: disambiguate the ``/raster/...`` route itself (contracts.md §2: the
#: ``*.json`` cache behaviour would catch a literal ``tilejson.json``
#: segment, and ``/raster/.../info`` is the suffixless dataset-level
#: route) -- checked at every segment depth, not just the first (the same
#: ETS-triage lesson that fixed ``ogcapi.is_eligible``'s equivalent check).
RESERVED_RASTER_SEGMENTS = frozenset({"tiles", "tileMatrixSets", "tilejson", "info"})

#: contracts.md §15/§16: a raster record with one of these statuses is
#: excluded from both document families (the inverse of
#: ``documents.ELIGIBLE_TILESET_STATUSES``, applied to rasters).
_RASTER_INELIGIBLE_STATUSES = frozenset({"unavailable", "retired"})


def raster_header(record: Mapping[str, Any]) -> dict[str, Any]:
    """A ``layer_limits``-compatible header-shaped dict for one raster
    record (contracts.md §15/§18): its own ``bounds`` -- falling back to
    the world extent exactly as ``documents.build_raster_tilejson`` does
    when a COG record carries none (§18's own "known gap", never an
    exclusion reason here: contracts.md §15/§16 list no "missing bounds"
    exclusion for a raster record, unlike a tileset's header) -- and its
    own ``minzoom``/``maxzoom``, never a PMTiles archive header, so a Zarr
    store with no pyramid advertises only the zooms it can actually serve
    (contracts.md §15's "WMTS half of the 204 rule")."""
    bounds = record.get("bounds") or list(documents.DEFAULT_RASTER_BOUNDS)
    return {
        "bounds": bounds,
        "minzoom": record.get("minzoom", 0),
        "maxzoom": record.get("maxzoom", 0),
    }


def raster_resource_url(raster_id: str, preset_id: str, *, temporal: bool = False) -> str:
    """The ``ResourceURL`` template for one raster record's one preset
    (contracts.md §15): ``documents.raster_tile_url``'s own template, with
    its ``{z}``/``{x}``/``{y}`` placeholders renamed to WMTS's own
    ``{TileMatrix}``/``{TileCol}``/``{TileRow}`` -- column before row, the
    same reshape ``_raster_resource_url`` already applies for a raster
    PMTiles tileset's ``/vector/...`` route.

    ``temporal`` (task-8 brief) puts the literal ``{TIME}`` placeholder in
    the step slot instead of leaving it out: this service is RESTful-WMTS
    only (no KVP ``TIME=``, ``capabilities_xml``'s own docstring), so a
    temporal layer's one ``ResourceURL`` per preset is the only place a
    client can substitute a step at all, and ``<Dimension>``
    (``_layer_record_for_raster``) advertises exactly that placeholder."""
    template = documents.raster_tile_url(
        raster_id, preset_id, step="{TIME}" if temporal else None
    )
    return template.format(z="{TileMatrix}", x="{TileCol}", y="{TileRow}", TIME="{TIME}")


def raster_exclusion_reason(
    full: Mapping[str, Any], raster_id: str, record: Mapping[str, Any]
) -> str | None:
    """Why ``raster_id`` gets neither a WMTS layer nor an OGC collection
    (contracts.md §15/§16), or ``None`` when it is eligible for both --
    reused as-is by ``ogcapi.raster_is_eligible`` so the two document
    families can never disagree about which raster records are excluded."""
    if not isinstance(record, Mapping):
        return f"raster {raster_id!r} skipped: record is not an object"

    catalog = record.get("catalog")
    if catalog == _RESERVED_BASEMAPS_CATALOG:
        return (
            f"raster {raster_id!r} skipped: catalog {_RESERVED_BASEMAPS_CATALOG!r} has "
            "no WMTS layer or OGC collection (reserved for the service's own basemaps)"
        )

    presets = record.get("presets")
    if not isinstance(presets, Mapping) or not presets:
        return f"raster {raster_id!r} skipped: no preset"

    if isinstance(catalog, str) and raster_id.startswith(f"{catalog}/"):
        rest = raster_id[len(catalog) + 1 :]
    else:
        rest = raster_id
    segments = rest.split("/") if rest else []
    reserved_segment = next(
        (segment for segment in segments if segment in RESERVED_RASTER_SEGMENTS), None
    )
    if reserved_segment is not None:
        return (
            f"raster {raster_id!r} skipped: path segment {reserved_segment!r} is reserved"
        )

    tilesets = full.get("tilesets", {})
    if isinstance(tilesets, Mapping) and raster_id in tilesets:
        return (
            f"raster {raster_id!r} skipped: collides with a tileset ID of the same "
            "string; the tileset wins (contracts.md §18)"
        )

    if record.get("status") in _RASTER_INELIGIBLE_STATUSES:
        return f"raster {raster_id!r} skipped: status is unavailable/retired"

    return None


def _layer_record_for_raster(
    raster_id: str, record: Mapping[str, Any], full: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """One layer record for ``raster_id``, or ``(None, reason)`` when it is
    not eligible (contracts.md §15). Never raises on a malformed ``record``
    -- the caller wraps this so one bad raster record skips only that
    layer (contracts.md §8)."""
    reason = raster_exclusion_reason(full, raster_id, record)
    if reason is not None:
        return None, reason

    preset_ids = sorted(record["presets"])
    styles = [
        {"id": preset_id, "is_default": index == 0, "format": _RENDERED_STYLE_FORMAT}
        for index, preset_id in enumerate(preset_ids)
    ]
    steps = record.get("steps")
    temporal = bool(steps)
    resource_urls = {
        preset_id: raster_resource_url(raster_id, preset_id, temporal=temporal)
        for preset_id in preset_ids
    }

    header = raster_header(record)
    layer = {
        "identifier": raster_id,
        "title": sanitize.display_text(
            record.get("title") or raster_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "abstract": sanitize.display_text(
            record.get("description") or "",
            sanitize.MAX_DESCRIPTION_LENGTH,
            byte_limit=sanitize.MAX_DESCRIPTION_JSON_BYTES,
            preserve_newlines=True,
        ),
        "bbox": [float(v) for v in header["bounds"]],
        "limits": layer_limits(header),
        "styles": styles,
        "resource_urls": resource_urls,
    }
    if temporal:
        # Task 3's own ordering/default invariant (contracts.md §18:
        # ``default_step`` is the last of ``steps``) is trusted, not
        # reverified here -- ``record.get("default_step")`` is carried
        # verbatim as WMTS's own ``<Default>``.
        layer["dimensions"] = [
            {"identifier": "TIME", "default": record.get("default_step"), "values": list(steps)}
        ]
    return layer, None


def _eligible_raster_records_and_reasons(
    full: Mapping[str, Any], catalog: str
) -> tuple[list[dict[str, Any]], list[str]]:
    rasters = full.get("rasters", {})
    if not isinstance(rasters, Mapping):
        return [], []

    raster_ids = sorted(
        raster_id
        for raster_id, record in rasters.items()
        if isinstance(record, Mapping) and record.get("catalog") == catalog
    )

    records: list[dict[str, Any]] = []
    reasons: list[str] = []
    for raster_id in raster_ids:
        record = rasters[raster_id]
        try:
            layer, reason = _layer_record_for_raster(raster_id, record, full)
        except Exception as exc:  # noqa: BLE001 - one bad record skips only itself.
            reasons.append(
                f"raster {raster_id!r} skipped: unexpected {type(exc).__name__} "
                "while processing it"
            )
            continue
        if reason is not None:
            reasons.append(reason)
            continue
        assert layer is not None
        records.append(layer)
    return records, reasons


def layer_records(full: Mapping[str, Any], catalog: str) -> list[dict[str, Any]]:
    """Every eligible layer record of ``catalog`` -- tileset AND raster
    alike -- sorted by identifier (contracts.md §15: "a raster record
    counts toward MAX_WMTS_LAYERS_PER_DOCUMENT like any other layer", so
    the two kinds share one combined, sorted list rather than two
    independently-sharded ones)."""
    records, _reasons = _eligible_records_and_reasons(full, catalog)
    raster_records, _raster_reasons = _eligible_raster_records_and_reasons(full, catalog)
    combined = [*records, *raster_records]
    combined.sort(key=lambda record: record["identifier"])
    return combined


def excluded_reasons(full: Mapping[str, Any], catalog: str) -> list[str]:
    """Why some of ``catalog``'s tilesets/raster records (or the catalog
    itself) got no WMTS layer (contracts.md §15/§2): one reason per
    excluded tileset or raster record, or a single reason when the whole
    catalog is excluded (``catalog`` is literally ``"basemaps"``)."""
    _records, reasons = _eligible_records_and_reasons(full, catalog)
    _raster_records, raster_reasons = _eligible_raster_records_and_reasons(full, catalog)
    return [*reasons, *raster_reasons]


# ---------------------------------------------------------------------------
# the service's own basemaps (contracts.md §2 ``/wmts/basemaps/...``)
# ---------------------------------------------------------------------------


def basemap_layer_records(full: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One layer record per basemap *set* (``full["basemaps"]``, contracts.md
    §6), sorted by set name. Every style a set lists is rendered through
    ``/rendered/basemaps/{style name}/...`` (contracts.md §2) -- a basemap
    set's own built styles have no ``is_default`` flag anywhere in the
    manifest (unlike a catalog tileset's styles), so they are simply sorted
    by name."""
    basemaps = full.get("basemaps", {})
    if not isinstance(basemaps, Mapping):
        return []

    records: list[dict[str, Any]] = []
    for set_name in sorted(name for name in basemaps if isinstance(name, str)):
        entry = basemaps[set_name]
        try:
            if not isinstance(entry, Mapping):
                continue
            header = entry.get("header")
            if not _has_bounds(header):
                continue
            style_names = sorted(
                name for name in (entry.get("styles") or []) if isinstance(name, str)
            )
            if not style_names:
                continue
            styles = [
                {"id": name, "is_default": False, "format": _RENDERED_STYLE_FORMAT}
                for name in style_names
            ]
            resource_urls = {
                name: rendered_template(_RESERVED_BASEMAPS_CATALOG, "", name)
                for name in style_names
            }
            records.append(
                {
                    "identifier": set_name,
                    "title": sanitize.display_text(
                        set_name,
                        sanitize.MAX_TITLE_LENGTH,
                        byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
                    ),
                    "abstract": sanitize.plain_attribution(entry.get("attribution")),
                    "bbox": [float(v) for v in header["bounds"]],
                    "limits": layer_limits(header),
                    "styles": styles,
                    "resource_urls": resource_urls,
                }
            )
        except Exception:  # noqa: BLE001 - one bad basemap entry skips only itself.
            continue
    return records


# ---------------------------------------------------------------------------
# XML (xml.etree.ElementTree only -- never string templating)
# ---------------------------------------------------------------------------


def _add_text_element(parent: ET.Element, namespace: str, tag: str, text: str) -> ET.Element:
    element = ET.SubElement(parent, _qn(namespace, tag))
    element.text = text
    return element


def _add_layer(contents: ET.Element, record: Mapping[str, Any]) -> None:
    """One ``<Layer>``, with its children in the exact order OWS Common
    1.1's ``DatasetDescriptionSummaryBaseType`` (which ``LayerType``
    extends) requires -- confirmed against the live schema (fix round 1,
    C1): ``Title*, Abstract*, WGS84BoundingBox*, Identifier``, then WMTS's
    own ``Style+, Format+, Dimension*, TileMatrixSetLink+, ResourceURL*``.
    ``WGS84BoundingBox`` MUST precede ``Identifier``; the original
    implementation had that backwards. ``Dimension`` sits between
    ``Format`` and ``TileMatrixSetLink`` -- WMTS 1.0.0's own ``LayerType``
    schema fixes that position (task-8 brief), and this file has already
    gotten element order wrong once (the ``WGS84BoundingBox``/
    ``Identifier`` bug above), so it is placed exactly there and nowhere
    more convenient."""
    layer = ET.SubElement(contents, _qn(NS_WMTS, "Layer"))
    _add_text_element(layer, NS_OWS, "Title", record["title"])
    _add_text_element(layer, NS_OWS, "Abstract", record["abstract"])

    west, south, east, north = record["bbox"]
    bbox_el = ET.SubElement(layer, _qn(NS_OWS, "WGS84BoundingBox"))
    _add_text_element(bbox_el, NS_OWS, "LowerCorner", f"{west} {south}")
    _add_text_element(bbox_el, NS_OWS, "UpperCorner", f"{east} {north}")

    _add_text_element(layer, NS_OWS, "Identifier", record["identifier"])

    for style in record["styles"]:
        style_el = ET.SubElement(layer, _qn(NS_WMTS, "Style"))
        if style.get("is_default"):
            style_el.set("isDefault", "true")
        _add_text_element(style_el, NS_OWS, "Title", style["id"])
        _add_text_element(style_el, NS_OWS, "Identifier", style["id"])

    # Fix round 1, I1: one <Format> per distinct MIME type among this
    # layer's styles (almost always one -- a vector/rendered layer's
    # styles are all "image/png"; a raster layer has exactly one style),
    # in order of first appearance, deduplicated -- never a single
    # hard-coded "image/png" regardless of what the styles actually serve.
    seen_formats: list[str] = []
    for style in record["styles"]:
        style_format = style.get("format", _RENDERED_STYLE_FORMAT)
        if style_format not in seen_formats:
            seen_formats.append(style_format)
    for style_format in seen_formats:
        _add_text_element(layer, NS_WMTS, "Format", style_format)

    # task-8 brief: one <Dimension> per entry of the layer record's own
    # optional "dimensions" (today, at most one -- TIME), omitted entirely
    # for a layer with no time axis, so a non-temporal layer's XML is
    # byte-identical to before this change.
    for dimension in record.get("dimensions") or []:
        dimension_el = ET.SubElement(layer, _qn(NS_WMTS, "Dimension"))
        _add_text_element(dimension_el, NS_OWS, "Identifier", dimension["identifier"])
        _add_text_element(dimension_el, NS_WMTS, "Default", dimension["default"])
        for value in dimension["values"]:
            _add_text_element(dimension_el, NS_WMTS, "Value", value)

    for matrix_set_id in MATRIX_SET_IDS:
        link = ET.SubElement(layer, _qn(NS_WMTS, "TileMatrixSetLink"))
        _add_text_element(link, NS_WMTS, "TileMatrixSet", matrix_set_id)
        limits_el = ET.SubElement(link, _qn(NS_WMTS, "TileMatrixSetLimits"))
        for limit in record["limits"]:
            limit_el = ET.SubElement(limits_el, _qn(NS_WMTS, "TileMatrixLimits"))
            _add_text_element(limit_el, NS_WMTS, "TileMatrix", str(limit["tile_matrix"]))
            _add_text_element(limit_el, NS_WMTS, "MinTileRow", str(limit["min_tile_row"]))
            _add_text_element(limit_el, NS_WMTS, "MaxTileRow", str(limit["max_tile_row"]))
            _add_text_element(limit_el, NS_WMTS, "MinTileCol", str(limit["min_tile_col"]))
            _add_text_element(limit_el, NS_WMTS, "MaxTileCol", str(limit["max_tile_col"]))

    for style in record["styles"]:
        url = record["resource_urls"].get(style["id"])
        if url is None:
            continue
        resource_el = ET.SubElement(layer, _qn(NS_WMTS, "ResourceURL"))
        resource_el.set("format", style.get("format", _RENDERED_STYLE_FORMAT))
        resource_el.set("resourceType", "tile")
        resource_el.set("template", url)


def _add_tile_matrix_set(contents: ET.Element, definition: Mapping[str, Any]) -> None:
    tms = ET.SubElement(contents, _qn(NS_WMTS, "TileMatrixSet"))
    _add_text_element(tms, NS_OWS, "Identifier", definition["identifier"])
    _add_text_element(tms, NS_OWS, "SupportedCRS", definition["crs"])
    for level in definition["levels"]:
        tm = ET.SubElement(tms, _qn(NS_WMTS, "TileMatrix"))
        _add_text_element(tm, NS_OWS, "Identifier", level["identifier"])
        _add_text_element(tm, NS_WMTS, "ScaleDenominator", str(level["scale_denominator"]))
        top_left = level["top_left_corner"]
        _add_text_element(tm, NS_WMTS, "TopLeftCorner", f"{top_left[0]} {top_left[1]}")
        _add_text_element(tm, NS_WMTS, "TileWidth", str(level["tile_width"]))
        _add_text_element(tm, NS_WMTS, "TileHeight", str(level["tile_height"]))
        _add_text_element(tm, NS_WMTS, "MatrixWidth", str(level["matrix_width"]))
        _add_text_element(tm, NS_WMTS, "MatrixHeight", str(level["matrix_height"]))


def capabilities_xml(
    records: Sequence[Mapping[str, Any]], *, title: str, truncated_total: int | None
) -> str:
    """One complete WMTS 1.0.0 capabilities document for ``records``
    (contracts.md §15): a ``<Layer>`` per record, then the two
    ``GoogleMapsCompatible``/``WebMercatorQuad`` ``<TileMatrixSet>``
    declarations. Built with ``xml.etree.ElementTree`` only, so every
    publisher-derived string (``title``, a layer's own title/abstract) is
    escaped by the serializer -- never string-templated.

    ``truncated_total`` is the true number of eligible layers when
    ``records`` is a truncated prefix of them (contracts.md §15: a catalog
    over ``MAX_WMTS_LAYERS_PER_DOCUMENT`` gets a catalog-level document
    truncated to 500 -- by tier, with each published tier's reserve, NOT
    by raw tileset ID; see ``admitted_catalog_layers``); it adds an XML
    comment saying so. ``None`` means ``records`` is the complete list.

    A KVP ``GetCapabilities``/``GetTile`` rewrite is explicitly deferred
    (contracts.md §15); this document carries no ``OperationsMetadata``.
    """
    root = ET.Element(_qn(NS_WMTS, "Capabilities"), {"version": "1.0.0"})

    service_id = ET.SubElement(root, _qn(NS_OWS, "ServiceIdentification"))
    _add_text_element(service_id, NS_OWS, "Title", title)
    _add_text_element(service_id, NS_OWS, "ServiceType", "OGC WMTS")
    _add_text_element(service_id, NS_OWS, "ServiceTypeVersion", "1.0.0")

    contents = ET.SubElement(root, _qn(NS_WMTS, "Contents"))
    if truncated_total is not None:
        contents.append(
            ET.Comment(
                f" truncated to {len(records)} of {truncated_total} layers, "
                "selected by tier with each published tier's reserve "
                "(contracts.md §15), NOT by raw tileset ID; every layer left "
                "out is advertised in its own per-segment document "
            )
        )
    for record in records:
        _add_layer(contents, record)
    for matrix_set_id in MATRIX_SET_IDS:
        _add_tile_matrix_set(contents, matrix_set(matrix_set_id))

    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


# ---------------------------------------------------------------------------
# documents_for (contracts.md §2/§15)
# ---------------------------------------------------------------------------


def _add_document(
    out: dict[str, str],
    key: str,
    records: Sequence[Mapping[str, Any]],
    *,
    title: str,
    truncated_total: int | None = None,
    dropped: list[str] | None = None,
) -> None:
    """Build and add one document to ``out``, unless it would exceed
    ``documents.MAX_DOCUMENT_BYTES`` (contracts.md §15: such a document is
    not written at all). When given, ``dropped`` collects ``key`` in that
    case -- the run warning itself is still the orchestrator's job, but
    task-15 review round 1, M1: this is now the ONE place that decides a
    document was dropped for its size, so a caller no longer needs to
    independently re-derive which keys were attempted to find out."""
    xml_text = capabilities_xml(records, title=title, truncated_total=truncated_total)
    if len(xml_text.encode("utf-8")) > documents.MAX_DOCUMENT_BYTES:
        if dropped is not None:
            dropped.append(key)
        return
    out[key] = xml_text


def layer_tier(full: Mapping[str, Any], identifier: str) -> int:
    """Which ``LAYER_TIER_*`` ``identifier`` belongs to (#50).

    Derived from ``full`` rather than carried on the layer record on
    purpose: ``layer_records`` still returns exactly the records, sorted
    exactly the way contracts.md §15 has always described, so no published
    document gains a field and no document's layer ORDER changes -- only
    which layers a truncated catalog-level document selects.
    """
    rasters = full.get("rasters", {})
    if not isinstance(rasters, Mapping):
        return LAYER_TIER_TILESET
    record = rasters.get(identifier)
    if not isinstance(record, Mapping):
        # Not a raster record at all, so it came from ``full["tilesets"]``.
        return LAYER_TIER_TILESET
    if record.get("kind") == _MOSAIC_KIND:
        return LAYER_TIER_AUTO_MOSAIC
    return LAYER_TIER_EXPLICIT_RASTER


def admitted_catalog_layers(
    full: Mapping[str, Any], records: Sequence[Mapping[str, Any]]
) -> tuple[list[Mapping[str, Any]], list[str]]:
    """``(the layers a catalog-level document keeps, the identifiers it
    leaves out)`` -- see ``LAYER_TIER_*`` for why this is not simply
    ``records[:MAX_WMTS_LAYERS_PER_DOCUMENT]`` (#50).

    The kept list is returned in identifier order, the same order every
    WMTS document has always used: the tier decides MEMBERSHIP, never the
    order layers appear in. A caller holding ``MAX_WMTS_LAYERS_PER_DOCUMENT``
    or fewer records should not call this at all -- there is nothing to
    choose between.

    Strict tier order is not enough on its own, which is what #50 missed
    and growth then exposed. Both ``LAYER_TIER_TILESET`` and
    ``LAYER_TIER_EXPLICIT_RASTER`` are things an admin published, so
    neither should be able to shut the other out entirely -- but taking
    them in tier order alone lets the first swallow every slot. Measured
    live on 2026-12-18: ``global-data`` had grown to 611 tilesets, so
    tier 0 filled all 500 slots on its own and **none** of its 101
    explicitly-published rasters appeared in the catalog-level document,
    ``global-data/ftw-raster-2024`` included. #50's own note put that
    layer at "322 of 622", which was true when the catalog held about 500
    tilesets and silently stopped being true as it grew.

    So each admin-published tier reserves what it needs, up to half the
    document, before the other fills the rest. Half, rather than
    unbounded, so the guarantee cannot invert and let rasters starve
    tilesets either. Auto-detected mosaics reserve nothing and still come
    last: #50's rule that bulk third-party proposals never displace
    published layers is unchanged.
    """
    by_tier: dict[int, list[Mapping[str, Any]]] = {}
    for record in records:
        by_tier.setdefault(layer_tier(full, record["identifier"]), []).append(record)
    for tier_records in by_tier.values():
        tier_records.sort(key=lambda record: record["identifier"])

    reserved_cap = MAX_WMTS_LAYERS_PER_DOCUMENT // len(RESERVING_LAYER_TIERS)
    kept: list[Mapping[str, Any]] = []
    dropped: list[Mapping[str, Any]] = []
    remaining = MAX_WMTS_LAYERS_PER_DOCUMENT
    for tier in sorted(by_tier):
        tier_records = by_tier[tier]
        # What the reserving tiers after this one are owed, so this tier
        # cannot take slots they are entitled to.
        held_back = sum(
            min(len(by_tier[later]), reserved_cap)
            for later in by_tier
            if later > tier and later in RESERVING_LAYER_TIERS
        )
        take = max(0, min(len(tier_records), remaining - held_back))
        kept.extend(tier_records[:take])
        dropped.extend(tier_records[take:])
        remaining -= take

    # Collected as the loop goes rather than by subtracting identifiers
    # afterwards: two records can carry the SAME identifier (a tileset ID
    # colliding with a raster ID), and a set difference then reports the
    # omitted copy as kept, losing the warning entirely.
    omitted = sorted(record["identifier"] for record in dropped)
    kept.sort(key=lambda record: record["identifier"])
    return kept, omitted


def _truncation_warning(catalog: str, total: int, omitted: Sequence[str]) -> str:
    """One warning naming what the catalog-level document left out (#50).

    Every omitted layer is still advertised in its own per-segment
    document (contracts.md §15 shards a catalog over the limit "in
    addition to, never instead of" the catalog-level document), so this is
    a warning about an incomplete overview, not about an unreachable
    layer -- and it says so, since otherwise an operator reading it would
    go looking for a tile endpoint that is working perfectly well.
    """
    named = list(omitted[:MAX_NAMED_TRUNCATED_LAYERS])
    rest = len(omitted) - len(named)
    tail = f", and {rest} more" if rest > 0 else ""
    return (
        f"wmts/{catalog}/1.0.0/WMTSCapabilities.xml is truncated to "
        f"{MAX_WMTS_LAYERS_PER_DOCUMENT} of {total} layers (each published tier "
        f"reserves an equal share, auto-detected mosaics last, then by tileset ID); "
        f"these are advertised only in their per-segment documents: "
        f"{', '.join(named)}{tail}"
    )


def _first_collection_segment(tileset_id: str, catalog: str) -> str:
    """The first ``/``-separated segment of ``tileset_id`` after its
    catalog -- what a sharded catalog's per-segment WMTS document
    (contracts.md §15) groups by."""
    rest = tileset_id[len(catalog) + 1 :]
    return rest.split("/", 1)[0] if rest else "_"


def _add_catalog_documents(
    out: dict[str, str],
    catalog: str,
    records: list[dict[str, Any]],
    *,
    full: Mapping[str, Any],
    dropped: list[str] | None = None,
    notes: list[str] | None = None,
) -> None:
    key = f"wmts/{catalog}/1.0.0/WMTSCapabilities.xml"
    if len(records) <= MAX_WMTS_LAYERS_PER_DOCUMENT:
        _add_document(out, key, records, title=catalog, dropped=dropped)
        return

    # contracts.md §15: a catalog over the limit gets one document per
    # first collection-path segment, in addition to (never instead of) a
    # catalog-level document truncated to the limit. The per-segment
    # documents are NOT truncated and are not tiered either -- every
    # eligible layer of a segment is in its own segment's document, which
    # is why a truncated catalog document costs an overview rather than an
    # advertisement.
    shards: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        segment = _first_collection_segment(record["identifier"], catalog)
        shards[segment].append(record)
    for segment in sorted(shards):
        shard_key = f"wmts/{catalog}/{segment}/1.0.0/WMTSCapabilities.xml"
        _add_document(
            out, shard_key, shards[segment], title=f"{catalog}/{segment}", dropped=dropped
        )

    # By tier, not by raw alphabet (#50): see ``LAYER_TIER_*``.
    kept, omitted = admitted_catalog_layers(full, records)
    if omitted and notes is not None:
        notes.append(_truncation_warning(catalog, len(records), omitted))
    _add_document(
        out,
        key,
        kept,
        title=catalog,
        truncated_total=len(records),
        dropped=dropped,
    )


def documents_for_catalog(
    full: Mapping[str, Any], catalog: str
) -> tuple[dict[str, str], list[str], list[str]]:
    """One (non-basemaps) catalog's WMTS capabilities document(s)
    (contracts.md §15) -- the per-catalog unit of work ``write_documents``
    guards individually (task-15 review round 1, I1) -- plus the keys
    ``_add_document`` attempted but dropped for exceeding
    ``documents.MAX_DOCUMENT_BYTES``, plus any run-level notes the caller
    should warn about. The dropped list is the sole source of truth for
    which keys were dropped (task-15 review round 1, M1): replaces an
    earlier, independently re-derived diff against a separate "expected
    keys" helper in ``documents.py``, which had to track this function's
    own sharding decision by hand.

    The notes list (#50) carries the truncation warning, for the same
    reason: this function makes the truncation decision, so it is the only
    place that knows which layers the catalog-level document left out."""
    out: dict[str, str] = {}
    dropped: list[str] = []
    notes: list[str] = []
    records = layer_records(full, catalog)
    _add_catalog_documents(out, catalog, records, full=full, dropped=dropped, notes=notes)
    return out, dropped, notes


def basemaps_documents(full: Mapping[str, Any]) -> tuple[dict[str, str], list[str]]:
    """The one, catalog-independent, basemaps WMTS capabilities document
    (contracts.md §15), plus its own dropped-key list (empty unless it
    alone exceeds ``documents.MAX_DOCUMENT_BYTES``) -- guarded on its own
    by ``write_documents``, the same "no single item may abort the run"
    rule every other document family gets (contracts.md §8)."""
    out: dict[str, str] = {}
    dropped: list[str] = []
    _add_document(
        out,
        f"wmts/{_RESERVED_BASEMAPS_CATALOG}/1.0.0/WMTSCapabilities.xml",
        basemap_layer_records(full),
        title="Basemaps",
        dropped=dropped,
    )
    return out, dropped


def documents_for(full: Mapping[str, Any]) -> dict[str, str]:
    """Every WMTS capabilities document this manifest produces
    (contracts.md §2/§15): one per catalog (sharded, plus a truncated
    catalog-level document, over ``MAX_WMTS_LAYERS_PER_DOCUMENT``), and one
    for the service's own basemaps. A catalog literally named ``basemaps``
    is skipped entirely (``excluded_reasons``); a document that would
    exceed ``documents.MAX_DOCUMENT_BYTES`` is left out of the result
    rather than written (contracts.md §15).

    Deterministic: both the catalog/tileset iteration and every per-layer
    field are built from sorted keys and bounded sanitizing helpers, so the
    same ``full`` always yields byte-identical XML. A convenience that
    merges ``documents_for_catalog``/``basemaps_documents`` for every
    catalog at once; ``write_documents`` calls those two directly instead,
    so one catalog's compat-document BUILD failure can be guarded on its
    own (task-15 review round 1, I1) -- this function itself still has no
    such protection, as before.
    """
    out: dict[str, str] = {}
    catalogs = full.get("catalogs", {})
    if isinstance(catalogs, Mapping):
        for catalog in sorted(c for c in catalogs if isinstance(c, str)):
            if catalog == _RESERVED_BASEMAPS_CATALOG:
                continue
            docs, _dropped, _notes = documents_for_catalog(full, catalog)
            out.update(docs)

    basemap_docs, _dropped = basemaps_documents(full)
    out.update(basemap_docs)

    return out
