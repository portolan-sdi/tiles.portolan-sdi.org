"""OGC API - Tiles documents (contracts.md §16, task-14 brief).

Pure logic, no network and no AWS: every function here takes a slice of
``manifest/full.json`` (contracts.md §6) and returns a plain ``dict`` ready
for ``siteio.json_body``. Nothing in this module writes to disk -- that is
the orchestrator's job, the same split ``documents.py``/``wmts.py`` already
use.

``WebMercatorQuad`` only (contracts.md §16): one *collection* per eligible
**tileset** (never per STAC collection -- a collection with two archives is
two tileset IDs and so two OGC collections, exactly as everywhere else in
this service). The geometry math -- ``TileMatrixSetLimits``, a tile matrix
set's per-level scale/size numbers, a rendered tile's ``ResourceURL`` -- is
never restated here: ``wmts.layer_limits``, ``wmts.matrix_set`` and
``wmts.rendered_template`` (task-13) are the one implementation, reused and
only reshaped (TMS 2.0 field names, lowercase ``{tileMatrix}``/``{tileCol}``/
``{tileRow}`` placeholders instead of WMTS's ``{TileMatrix}``/``{TileCol}``/
``{TileRow}``) for OGC API - Tiles' own JSON shapes.

A raster PMTiles tileset's single item link reuses ``wmts._raster_mime_type``
for its ``type`` too (task-13's lesson, generalized here): the brief's own
wording ("a png item link to vector") assumed every raster archive serves
PNG, but a raster PMTiles archive's real tile type is one of
``wmts._RASTER_MIME_TYPES`` (png/jpg/webp/avif) -- the item link's ``type``
MUST match the archive's own tile type, never a hard-coded ``image/png``,
exactly like the WMTS ``<Format>``/``ResourceURL@format`` it was fixed to
match in task-13's review round 1.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import documents, ids, sanitize, wmts

# ---------------------------------------------------------------------------
# constants (contracts.md §16)
# ---------------------------------------------------------------------------

PUBLIC_BASE = documents.PUBLIC_BASE

TILE_MATRIX_SET_ID = "WebMercatorQuad"
TILE_MATRIX_SET_URI = "http://www.opengis.net/def/tilematrixset/OGC/1.0/WebMercatorQuad"
CRS_3857 = "http://www.opengis.net/def/crs/EPSG/0/3857"

#: The OGC API Common default geographic CRS (WGS84, lon/lat order) --
#: distinct from ``CRS_3857``, which is this service's one TILING CRS. Used
#: ONLY for a collection's ``extent.spatial.crs`` and a tileset's
#: ``centerPoint.crs``, both taken straight from the manifest header's own
#: WGS84 ``bounds``/``center`` (the same values ``build_tilejson`` writes
#: unconverted) -- never reprojected to EPSG:3857.
CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"

#: contracts.md §16, verified 2026-12-05 against the OGC reference
#: implementation at https://maps.gnosis.earth/ogcapi/conformance. Exactly
#: this list -- ``dataset-tilesets`` is deliberately NOT declared
#: (deviation D4, docs/plan.md): this service never implements the
#: dataset-wide ``/tiles`` resource that class describes, only the
#: per-collection one.
CONFORMANCE_CLASSES: tuple[str, ...] = (
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/core",
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/tileset",
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/tilesets-list",
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/geodata-tilesets",
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/mvt",
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/png",
    "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/oas30",
    "http://www.opengis.net/spec/tms/2.0/conf/tilematrixset",
    "http://www.opengis.net/spec/tms/2.0/conf/tilematrixsetlimits",
    "http://www.opengis.net/spec/tms/2.0/conf/tilesetmetadata",
    "http://www.opengis.net/spec/tms/2.0/conf/json-tilematrixset",
    "http://www.opengis.net/spec/tms/2.0/conf/json-tilematrixsetlimits",
    "http://www.opengis.net/spec/tms/2.0/conf/json-tilesetmetadata",
)

#: contracts.md §16: "the document set and key mapping given in §2" -- a
#: catalog's ``collections`` list is truncated to this many entries (sorted
#: by tileset ID, like every other truncated list in this package), with the
#: true count recorded alongside it. Each eligible tileset's OWN three
#: documents (collection/tiles/tileset) are never truncated away by this --
#: only the discovery list that names them, the same split
#: ``documents.truncated_catalog_index`` draws between a catalog's full
#: per-tileset documents and its own bounded listing.
MAX_COLLECTIONS_IN_LIST = 2000

#: contracts.md §5: an ``/ogc/`` path's decoded ``{collectionId}`` is parsed
#: from the LEFT against §16's fixed grammar, and ``/tiles`` is recognised
#: at its LAST occurrence -- so a collection-path segment literally equal to
#: ``tiles`` would be indistinguishable from that ``/tiles`` suffix once
#: ``%2F`` is decoded (and likewise for ``tileMatrixSets``, the segment that
#: follows ``/tiles/`` in the fixed grammar). §5 states the fix directly: a
#: tileset whose collection path contains either segment "is left out of
#: the OGC documents entirely (§16), so the ambiguous form is never
#: advertised." (Fix round 1, task-14 review Minor: the previous comment
#: here guessed a different, hypothetical rationale -- a future
#: catalog-scoped mirror of ``/ogc/tileMatrixSets`` or a per-catalog
#: dataset-tilesets route -- which is not what contracts.md actually says;
#: the values were already correct, only the reasoning was wrong.)
RESERVED_COLLECTION_SEGMENTS = frozenset({"tiles", "tileMatrixSets"})

#: contracts.md §2: a registry catalog literally named this has no `/ogc`
#: document at all -- same reservation ``wmts.py``'s own
#: ``_RESERVED_BASEMAPS_CATALOG`` makes, for the same reason (it is reserved
#: for this service's own basemaps, built separately, never through this
#: per-catalog path).
_RESERVED_BASEMAPS_CATALOG = "basemaps"

#: Discovery-document visibility, matching ``documents.ELIGIBLE_TILESET_STATUSES``
#: (task-6 decisions): a tileset whose gateway keeps answering under
#: ``unavailable``/``retired`` (contracts.md §7: "they keep answering") is
#: still a live route, but this service does not ADVERTISE it in a new
#: discovery document either -- the same choice already made for
#: ``index.json``/``catalogs/{catalog}/index.json``, applied here for
#: consistency. (Not one of the three reasons the task-14 brief names for
#: ``is_eligible`` -- see the task-14 report's concerns.)
_ELIGIBLE_STATUSES = frozenset({"ok", "degraded"})

#: A style's ``result`` that means it has a published document to link to
#: (the same vocabulary ``wmts.py``'s and ``documents.py``'s own
#: ``_PUBLISHED_STYLE_RESULTS`` use -- each module keeps its own copy of
#: this small constant, matching existing precedent, rather than importing
#: it across modules).
_PUBLISHED_STYLE_RESULTS = frozenset({"ok", "ok_with_notes"})

#: TMS 2.0's ``cellSize`` is the ground size of one pixel, in the tile
#: matrix set's CRS units, at a level's declared ``scaleDenominator``: the
#: OGC "standardized rendering pixel size" is 0.28 mm (the same constant
#: ``wmts._LEVEL_0_SCALE_DENOMINATOR``'s own docstring derives its level-0
#: value from, in the other direction).
_STANDARD_PIXEL_SIZE_M = 0.00028


# ---------------------------------------------------------------------------
# collection IDs (contracts.md §16)
# ---------------------------------------------------------------------------


def collection_id(tileset_id: str) -> str:
    """The OGC API ``collectionId`` for ``tileset_id`` (contracts.md §16):
    the tileset ID, unchanged -- a tileset ID may itself contain ``/``
    (contracts.md §1: ``{catalog}/{collection path}[/{archive stem}]``),
    which is kept here and percent-encoded only where it becomes a single
    URL path segment (``encoded_collection_id``)."""
    return tileset_id


def encoded_collection_id(tileset_id: str) -> str:
    """``collection_id(tileset_id)`` with every ``/`` percent-encoded as
    ``%2F`` (contracts.md §16), for use in an ``href`` string INSIDE a
    document body ONLY -- never for a site-bucket key (fix round 1, C1):
    contracts.md §5 has the edge DECODE ``%2F`` back to ``/`` before it
    builds the key it looks up, so the key this module writes under must
    already be in that same decoded (plain ``tileset_id``) form, or the
    edge requests a key that was never written. Every tileset-ID segment is
    restricted to RFC 3986 unreserved characters plus ``:``/``-``
    (contracts.md §1's ``sanitize_segment``), which never includes ``%``, so
    a plain ``str.replace`` can never produce an ambiguous or
    double-encoded result."""
    return tileset_id.replace("/", "%2F")


# ---------------------------------------------------------------------------
# eligibility (contracts.md §16 / §8 "no single item may abort the run")
# ---------------------------------------------------------------------------


def is_eligible(full: Mapping[str, Any], tileset_id: str) -> tuple[bool, str | None]:
    """Whether ``tileset_id`` gets an OGC API collection at all, and why not
    when it doesn't (contracts.md §16). Unlike ``wmts.layer_records``, a
    tileset need not have a published style to be eligible here (a vector
    tileset with none still gets a collection/tileset document -- just with
    no rendered-tiles item link, ``_item_links``); only a reserved
    collection-path segment, the reserved ``basemaps`` catalog, a status
    this service does not advertise, or a header missing ``bounds`` exclude
    it."""
    tilesets = full.get("tilesets", {})
    record = tilesets.get(tileset_id) if isinstance(tilesets, Mapping) else None
    if not isinstance(record, Mapping):
        return False, f"tileset {tileset_id!r} skipped: record is not an object"

    catalog = record.get("catalog")
    if catalog == _RESERVED_BASEMAPS_CATALOG:
        return False, (
            f"tileset {tileset_id!r} skipped: catalog {_RESERVED_BASEMAPS_CATALOG!r} "
            "has no OGC API document (reserved for the service's own basemaps)"
        )
    if not isinstance(catalog, str):
        return False, f"tileset {tileset_id!r} skipped: record has no catalog"

    # I2 (final review): contracts.md §5:363-365 excludes a tileset whose
    # collection path CONTAINS a segment equal to "tiles"/"tileMatrixSets"
    # anywhere, not just first -- the edge's routeOgc grammar searches the
    # RAW `/ogc/` path for "/tiles" at its LAST occurrence, so
    # `cat/a/tiles/b` is ambiguous regardless of which segment carries the
    # marker. Checking only the first segment (as
    # `wmts._first_collection_segment` legitimately does, for WMTS
    # sharding -- an unrelated purpose, kept as-is) let that tileset's OGC
    # documents be advertised at a URL the edge itself refuses in its
    # equivalent decoded form.
    rest = tileset_id[len(catalog) + 1 :]
    segments = rest.split("/") if rest else []
    reserved_segment = next(
        (segment for segment in segments if segment in RESERVED_COLLECTION_SEGMENTS), None
    )
    if reserved_segment is not None:
        return False, (
            f"tileset {tileset_id!r} skipped: collection-path segment "
            f"{reserved_segment!r} is reserved"
        )

    if record.get("status") not in _ELIGIBLE_STATUSES:
        return False, f"tileset {tileset_id!r} skipped: status is not ok/degraded"

    if not wmts._has_bounds(record.get("header")):
        return False, f"tileset {tileset_id!r} skipped: header missing bounds"

    return True, None


# ---------------------------------------------------------------------------
# item links (contracts.md §16: templated mvt/png item links)
# ---------------------------------------------------------------------------


def _default_published_style_id(record: Mapping[str, Any], full: Mapping[str, Any]) -> str | None:
    """The one style a vector tileset's rendered-tiles item link points at:
    the default published style if there is one, else the first published
    style by ID, else ``None`` (no published style at all -- no png item
    link, contracts.md §16). The same default-first-then-by-ID ordering
    ``wmts._style_entries_for_tileset`` sorts its full list by; this needs
    only the one winner."""
    catalog = record["catalog"]
    collection_path = ids.collection_path(record["collection_id"])
    styles_by_key = full.get("styles", {})
    if not isinstance(styles_by_key, Mapping):
        return None
    candidates: list[tuple[bool, str]] = []
    for style_id in record.get("styles") or []:
        if not isinstance(style_id, str):
            continue
        style_record = styles_by_key.get(f"{catalog}/{collection_path}/{style_id}")
        if not isinstance(style_record, Mapping):
            continue
        if style_record.get("result") not in _PUBLISHED_STYLE_RESULTS:
            continue
        candidates.append((not bool(style_record.get("is_default")), style_id))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


def _ogc_placeholders(template: str) -> str:
    """``wmts.rendered_template``'s WMTS-cased placeholders, renamed to OGC
    API - Tiles' own lowercase-initial spelling (contracts.md §16:
    ``{tileMatrix}``/``{tileCol}``/``{tileRow}``) -- the one place this
    module reshapes rather than restates ``rendered_template``'s URL-
    building math."""
    return (
        template.replace("{TileMatrix}", "{tileMatrix}")
        .replace("{TileCol}", "{tileCol}")
        .replace("{TileRow}", "{tileRow}")
    )


def _item_links(
    tileset_id: str, record: Mapping[str, Any], full: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Every templated ``item`` link for one tileset's ``tileset_document``
    (contracts.md §16). A raster PMTiles tileset gets exactly one: its
    archive's own ``/vector/{id}/...`` route (there is nothing to render),
    with ``type`` the archive's REAL tile MIME type (``wmts._raster_mime_type``)
    -- generalized from the brief's "png item link to vector" wording, which
    assumed every raster archive serves PNG; a raster PMTiles archive's tile
    type may just as well be jpg/webp/avif (task-13's lesson). A vector
    tileset always gets the ``mvt`` link, and a ``png`` link to its default
    published style's rendered tiles ONLY when it has one -- a vector
    tileset with no published style gets no png item link at all."""
    if record.get("kind") == "raster":
        mime = wmts._raster_mime_type(record["header"].get("tile_type"))
        template = documents.unversioned_tiles_url(tileset_id, record)
        href = template.format(z="{tileMatrix}", x="{tileCol}", y="{tileRow}")
        return [
            {
                "rel": "item",
                "type": mime,
                "title": "Tiles",
                "href": href,
                "templated": True,
            }
        ]

    links = [
        {
            "rel": "item",
            "type": "application/vnd.mapbox-vector-tile",
            "title": "Tiles",
            "href": f"{PUBLIC_BASE}/vector/{tileset_id}/{{tileMatrix}}/{{tileCol}}/{{tileRow}}.mvt",
            "templated": True,
        }
    ]
    style_id = _default_published_style_id(record, full)
    if style_id is not None:
        collection_path = ids.collection_path(record["collection_id"])
        rendered = wmts.rendered_template(record["catalog"], collection_path, style_id)
        links.append(
            {
                "rel": "item",
                "type": "image/png",
                "title": "Rendered tiles",
                "href": _ogc_placeholders(rendered),
                "templated": True,
            }
        )
    return links


# ---------------------------------------------------------------------------
# collection documents (contracts.md §16)
# ---------------------------------------------------------------------------


#: ETS triage #1 (ogc-ets-triage.md, OGC API - Tiles 1.0 "GeoData Tilesets"
#: requirements class, Requirements 13/14): a collection's tiles-resource
#: link ``rel`` must be one of exactly three ``tilesets-*``-prefixed
#: values, never the generic ``.../rel/ogc/1.0/tiles`` this module used to
#: emit -- the ETS's own decompiled check does
#: ``rel.startswith(".../rel/ogc/1.0/tilesets-")`` against a collection's
#: links before doing anything else, so the wrong generic value made six
#: of the ETS's test methods unable to even locate the tileset resource.
#: Same ``kind == "raster"`` test ``tilesets_document()`` already uses for
#: its own ``dataType``.
def _tilesets_link_rel(record: Mapping[str, Any]) -> str:
    kind = "map" if record.get("kind") == "raster" else "vector"
    return f"http://www.opengis.net/def/rel/ogc/1.0/tilesets-{kind}"


def _collection_entry(tileset_id: str, record: Mapping[str, Any], catalog: str) -> dict[str, Any]:
    """The collection-resource shape shared by one entry of
    ``collections_document``'s ``collections`` list and ``collection_document``
    itself (contracts.md §16: ``id``, ``title``, ``extent.spatial.bbox``,
    ``crs``, ``links``) -- built once so the two can never disagree."""
    header = record["header"]
    bbox = [float(v) for v in header["bounds"]]
    title = sanitize.display_text(
        record.get("title") or tileset_id,
        sanitize.MAX_TITLE_LENGTH,
        byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
    )
    description = sanitize.display_text(
        record.get("description") or "",
        sanitize.MAX_DESCRIPTION_LENGTH,
        byte_limit=sanitize.MAX_DESCRIPTION_JSON_BYTES,
        preserve_newlines=True,
    )
    base = f"{PUBLIC_BASE}/ogc/{catalog}/collections/{encoded_collection_id(tileset_id)}"
    return {
        "id": collection_id(tileset_id),
        "title": title,
        "description": description,
        "extent": {"spatial": {"bbox": [bbox], "crs": CRS84}},
        "crs": [CRS_3857],
        "links": [
            {"rel": "self", "type": "application/json", "title": title, "href": base},
            {
                "rel": _tilesets_link_rel(record),
                "type": "application/json",
                "title": "Tiles",
                "href": f"{base}/tiles",
            },
        ],
    }


def collection_document(full: Mapping[str, Any], tileset_id: str) -> dict[str, Any]:
    """``/ogc/{catalog}/collections/{collectionId}`` (contracts.md §16)."""
    record = full["tilesets"][tileset_id]
    return _collection_entry(tileset_id, record, record["catalog"])


def collections_document(full: Mapping[str, Any], catalog: str) -> dict[str, Any]:
    """``/ogc/{catalog}/collections`` (contracts.md §16): every eligible
    tileset AND raster record of ``catalog`` as a collection entry, sorted
    together by ID, truncated to ``MAX_COLLECTIONS_IN_LIST`` with the true
    count recorded as ``numberMatched`` -- each entry's OWN three documents
    are generated for all of them regardless (``documents_for``)."""
    tilesets = full.get("tilesets", {})
    rasters = full.get("rasters", {})
    entries_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(tilesets, Mapping):
        for tileset_id, record in tilesets.items():
            if (
                isinstance(record, Mapping)
                and record.get("catalog") == catalog
                and is_eligible(full, tileset_id)[0]
            ):
                entries_by_id[tileset_id] = _collection_entry(tileset_id, record, catalog)
    if isinstance(rasters, Mapping):
        for raster_id, record in rasters.items():
            if (
                isinstance(record, Mapping)
                and record.get("catalog") == catalog
                and raster_is_eligible(full, raster_id)[0]
            ):
                entries_by_id[raster_id] = _raster_collection_entry(raster_id, record, catalog)

    eligible_ids = sorted(entries_by_id)
    shown_ids = eligible_ids[:MAX_COLLECTIONS_IN_LIST]
    collections = [entries_by_id[entry_id] for entry_id in shown_ids]
    return {
        "links": [
            {
                "rel": "self",
                "type": "application/json",
                "title": "Collections",
                "href": f"{PUBLIC_BASE}/ogc/{catalog}/collections",
            }
        ],
        "collections": collections,
        "numberMatched": len(eligible_ids),
        "numberReturned": len(collections),
    }


# ---------------------------------------------------------------------------
# tiles / tileset metadata documents (contracts.md §16)
# ---------------------------------------------------------------------------


def tilesets_document(full: Mapping[str, Any], tileset_id: str) -> dict[str, Any]:
    """``/ogc/{catalog}/collections/{collectionId}/tiles`` (contracts.md
    §16): the one ``WebMercatorQuad`` entry this service ever lists."""
    record = full["tilesets"][tileset_id]
    catalog = record["catalog"]
    base = f"{PUBLIC_BASE}/ogc/{catalog}/collections/{encoded_collection_id(tileset_id)}"
    data_type = "map" if record.get("kind") == "raster" else "vector"
    return {
        "links": [
            {
                "rel": "self",
                "type": "application/json",
                "title": "Tile matrix sets",
                "href": f"{base}/tiles",
            }
        ],
        "tilesets": [
            {
                "tileMatrixSetId": TILE_MATRIX_SET_ID,
                "tileMatrixSetURI": TILE_MATRIX_SET_URI,
                "dataType": data_type,
                "links": [
                    {
                        "rel": "self",
                        "type": "application/json",
                        "title": "Tileset metadata",
                        "href": f"{base}/tiles/{TILE_MATRIX_SET_ID}",
                    }
                ],
            }
        ],
    }


def tileset_document(full: Mapping[str, Any], tileset_id: str) -> dict[str, Any]:
    """``/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad``
    (contracts.md §16): ``title``, ``tileMatrixSetURI``, ``crs``,
    ``dataType``, ``tileMatrixSetLimits`` (from ``wmts.layer_limits``,
    reshaped to TMS 2.0 field names), ``layers``, ``centerPoint``, and the
    templated ``mvt``/``png`` item links (``_item_links``)."""
    record = full["tilesets"][tileset_id]
    header = record["header"]
    data_type = "map" if record.get("kind") == "raster" else "vector"
    title = sanitize.display_text(
        record.get("title") or tileset_id,
        sanitize.MAX_TITLE_LENGTH,
        byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
    )

    limits = [
        {
            "tileMatrix": str(limit["tile_matrix"]),
            "minTileRow": limit["min_tile_row"],
            "maxTileRow": limit["max_tile_row"],
            "minTileCol": limit["min_tile_col"],
            "maxTileCol": limit["max_tile_col"],
        }
        for limit in wmts.layer_limits(header)
    ]

    if data_type == "vector":
        layers = [
            {"id": vector_layer["id"]}
            for vector_layer in (record.get("vector_layers") or [])
            if isinstance(vector_layer, dict) and "id" in vector_layer
        ]
    else:
        layers = []

    center = header.get("center") or [0.0, 0.0, 0]
    center_point = {
        "coordinates": [float(center[0]), float(center[1])],
        "crs": CRS84,
        "tileMatrix": str(int(center[2])) if len(center) > 2 else "0",
    }

    return {
        "title": title,
        "tileMatrixSetURI": TILE_MATRIX_SET_URI,
        "crs": CRS_3857,
        "dataType": data_type,
        "tileMatrixSetLimits": limits,
        "layers": layers,
        "centerPoint": center_point,
        "links": _item_links(tileset_id, record, full),
    }


# ---------------------------------------------------------------------------
# raster collections (contracts.md §16/§18, task-16 brief)
#
# A raster record (``full["rasters"]``) is a wholly separate manifest
# section from a tileset -- these three functions are deliberately
# independent of ``_collection_entry``/``tilesets_document``/
# ``tileset_document`` above (never reusing or modifying them: the vector
# functions are untouched by this task) rather than unified with them,
# mirroring the "added branch, not a rewrite" shape the brief itself
# describes for ``wmts.layer_records``/``ogcapi.is_eligible``'s existing
# ``kind`` branch. Eligibility (``raster_is_eligible``) delegates entirely
# to ``wmts.raster_exclusion_reason`` -- the ONE place that decision is
# made, so the WMTS and OGC document families can never disagree about
# which raster records are excluded (contracts.md §16).
# ---------------------------------------------------------------------------


def raster_is_eligible(full: Mapping[str, Any], raster_id: str) -> tuple[bool, str | None]:
    """Whether ``raster_id`` gets an OGC API collection at all, and why not
    when it doesn't (contracts.md §16/§18) -- ``wmts.raster_exclusion_reason``
    reused unchanged, so this document family and WMTS's own raster layer
    eligibility can never drift apart."""
    rasters = full.get("rasters", {})
    record = rasters.get(raster_id) if isinstance(rasters, Mapping) else None
    if not isinstance(record, Mapping):
        return False, f"raster {raster_id!r} skipped: record is not an object"
    reason = wmts.raster_exclusion_reason(full, raster_id, record)
    return reason is None, reason


def _raster_item_links(raster_id: str, record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One templated ``image/png`` item link per preset (contracts.md §16)
    -- NEVER an ``application/vnd.mapbox-vector-tile`` link, since a
    raster collection carries no MVT at all. Built from
    ``documents.raster_tile_url`` directly (never ``wmts.raster_resource_url``,
    which renames the placeholders to WMTS's own ``{TileMatrix}``/
    ``{TileCol}``/``{TileRow}`` spelling) -- reshaped to OGC API - Tiles'
    lowercase-initial ``{tileMatrix}``/``{tileCol}``/``{tileRow}`` instead.

    A temporal record (task-8 brief, mirroring ``wmts.raster_resource_url``'s
    own ``{TIME}``) gains a literal ``{datetime}`` placeholder in the step
    slot, so the one templated href a client already has also covers every
    declared step, not just the default one -- a non-temporal record's href
    is unchanged, byte-identical to before this change."""
    temporal = bool(record.get("steps"))
    links = []
    for preset_id in sorted(record["presets"]):
        href = documents.raster_tile_url(
            raster_id, preset_id, step="{datetime}" if temporal else None
        ).format(z="{tileMatrix}", x="{tileCol}", y="{tileRow}", datetime="{datetime}")
        links.append(
            {
                "rel": "item",
                "type": "image/png",
                "title": f"Tiles ({preset_id})",
                "href": href,
                "templated": True,
            }
        )
    return links


#: ETS lesson (contracts.md §16, ported from the phase-2 conformance run's
#: triage -- OGC API - Tiles 1.0's "GeoData Tilesets" requirements class,
#: Requirements 13/14): a collection's tiles-resource link ``rel`` must be
#: one of the three ``tilesets-*``-prefixed values, never the generic
#: ``.../rel/ogc/1.0/tiles``. A raster collection's ``dataType`` is always
#: ``"map"`` (never ``"vector"`` or a mix, contracts.md §16), so this is
#: always ``tilesets-map`` here -- unlike the vector-only ``_collection_entry``
#: above, which still emits the pre-ETS-fix generic value (that fix lands
#: separately, PR #23/ets-triage-2; left untouched here, see the task-16
#: report).
_RASTER_TILESETS_LINK_REL = "http://www.opengis.net/def/rel/ogc/1.0/tilesets-map"


def _raster_collection_entry(
    raster_id: str, record: Mapping[str, Any], catalog: str
) -> dict[str, Any]:
    """The collection-resource shape for one raster record (contracts.md
    §16): same fields as ``_collection_entry``, but ``bounds`` comes from
    ``wmts.raster_header`` (the record's own ``bounds``, world-extent
    fallback) rather than a tileset's ``header``.

    Deliberately carries no ``extent.temporal`` for a temporal record
    (task-8 review, R13): a declared step label like ``"2025.Q4"`` is a
    publisher partition, not a verified RFC 3339 date-time, and
    ``extent.temporal.interval`` is a position strict OGC API clients parse
    as one -- advertising a pseudo-date there risks breaking them for no
    gain, since the step list is already discoverable through the WMTS
    ``<Dimension>`` and this record's own ``{datetime}``-templated item
    link. Add a true interval once a record carries real per-step
    instants, not before."""
    header = wmts.raster_header(record)
    bbox = [float(v) for v in header["bounds"]]
    title = sanitize.display_text(
        record.get("title") or raster_id,
        sanitize.MAX_TITLE_LENGTH,
        byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
    )
    description = sanitize.display_text(
        record.get("description") or "",
        sanitize.MAX_DESCRIPTION_LENGTH,
        byte_limit=sanitize.MAX_DESCRIPTION_JSON_BYTES,
        preserve_newlines=True,
    )
    base = f"{PUBLIC_BASE}/ogc/{catalog}/collections/{encoded_collection_id(raster_id)}"
    links = [
        {"rel": "self", "type": "application/json", "title": title, "href": base},
        {
            "rel": _RASTER_TILESETS_LINK_REL,
            "type": "application/json",
            "title": "Tiles",
            "href": f"{base}/tiles",
        },
    ]
    # F7a (2027-01-01 adversarial review, finding 7): extent.temporal is
    # deliberately omitted above (R13) and the item link's {datetime}
    # segment is templated, not enumerated, so without this a step-aware
    # OGC-JSON agent has no way to discover this record's step values
    # short of parsing WMTS XML. One describedby link per preset, pointing
    # at that preset's own TileJSON -- which carries steps/default_step,
    # contracts.md §8 -- closes the dead end.
    # The "(lists steps and default_step)" parenthetical only holds for a
    # temporal record -- a non-temporal one's TileJSON carries neither
    # field (contracts.md §8), so stating it unconditionally would be the
    # same overclaim class F6 fixed in llms.txt.
    temporal = bool(record.get("steps"))
    for preset_id in sorted(record["presets"]):
        describedby_title = f"TileJSON for preset '{preset_id}'"
        if temporal:
            describedby_title += " (lists steps and default_step)"
        links.append(
            {
                "rel": "describedby",
                "type": "application/json",
                "title": describedby_title,
                "href": documents.raster_tilejson_url(raster_id, preset_id),
            }
        )
    return {
        "id": collection_id(raster_id),
        "title": title,
        "description": description,
        "extent": {"spatial": {"bbox": [bbox], "crs": CRS84}},
        "crs": [CRS_3857],
        "links": links,
    }


def raster_tilesets_document(full: Mapping[str, Any], raster_id: str) -> dict[str, Any]:
    """``/ogc/{catalog}/collections/{collectionId}/tiles`` for a raster
    record (contracts.md §16): the one ``WebMercatorQuad`` entry this
    service ever lists, ``dataType`` always ``"map"``.

    ETS lesson: the per-tileset link's ``rel`` here is ``self`` (NOT
    ``item`` -- OGC API - Tiles 1.0's TileSetList schema names the
    describedby-style self-reference ``self``; the phase-2 conformance
    run's triage found the vector ``tilesets_document`` emitting ``item``
    here, fixed on PR #25/ets-triage-2, not yet merged into this branch's
    history -- see the task-16 report). This function is new code, never
    shared with the vector ``tilesets_document``, so it emits ``self``
    from the start rather than reintroducing that bug."""
    record = full["rasters"][raster_id]
    catalog = record["catalog"]
    base = f"{PUBLIC_BASE}/ogc/{catalog}/collections/{encoded_collection_id(raster_id)}"
    return {
        "links": [
            {
                "rel": "self",
                "type": "application/json",
                "title": "Tile matrix sets",
                "href": f"{base}/tiles",
            }
        ],
        "tilesets": [
            {
                "tileMatrixSetId": TILE_MATRIX_SET_ID,
                "tileMatrixSetURI": TILE_MATRIX_SET_URI,
                "dataType": "map",
                "links": [
                    {
                        "rel": "self",
                        "type": "application/json",
                        "title": "Tileset metadata",
                        "href": f"{base}/tiles/{TILE_MATRIX_SET_ID}",
                    }
                ],
            }
        ],
    }


def raster_tileset_document(full: Mapping[str, Any], raster_id: str) -> dict[str, Any]:
    """``/ogc/{catalog}/collections/{collectionId}/tiles/WebMercatorQuad``
    for a raster record (contracts.md §16): ``title``, ``tileMatrixSetURI``,
    ``crs``, ``dataType`` (always ``"map"``), ``tileMatrixSetLimits`` (from
    ``wmts.layer_limits``, reshaped to TMS 2.0 field names -- the record's
    own bounds/zooms, ``wmts.raster_header``, never a PMTiles header),
    ``layers`` (always empty: a raster collection has no vector layers),
    ``centerPoint`` and the templated ``image/png`` item links
    (``_raster_item_links``)."""
    record = full["rasters"][raster_id]
    header = wmts.raster_header(record)
    title = sanitize.display_text(
        record.get("title") or raster_id,
        sanitize.MAX_TITLE_LENGTH,
        byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
    )

    limits = [
        {
            "tileMatrix": str(limit["tile_matrix"]),
            "minTileRow": limit["min_tile_row"],
            "maxTileRow": limit["max_tile_row"],
            "minTileCol": limit["min_tile_col"],
            "maxTileCol": limit["max_tile_col"],
        }
        for limit in wmts.layer_limits(header)
    ]

    center = documents._raster_center(header["bounds"], header["minzoom"], header["maxzoom"])
    center_point = {
        "coordinates": [float(center[0]), float(center[1])],
        "crs": CRS84,
        "tileMatrix": str(int(center[2])),
    }

    return {
        "title": title,
        "tileMatrixSetURI": TILE_MATRIX_SET_URI,
        "crs": CRS_3857,
        "dataType": "map",
        "tileMatrixSetLimits": limits,
        "layers": [],
        "centerPoint": center_point,
        "links": _raster_item_links(raster_id, record),
    }


# ---------------------------------------------------------------------------
# tile matrix set documents (contracts.md §16, TMS 2.0 JSON)
# ---------------------------------------------------------------------------


def tile_matrix_sets_document() -> dict[str, Any]:
    """``/ogc/tileMatrixSets``: the one tile matrix set this service ever
    declares through OGC API - Tiles."""
    return {
        "tileMatrixSets": [
            {
                "id": TILE_MATRIX_SET_ID,
                "uri": TILE_MATRIX_SET_URI,
                "links": [
                    {
                        "rel": "self",
                        "type": "application/json",
                        "title": TILE_MATRIX_SET_ID,
                        "href": f"{PUBLIC_BASE}/ogc/tileMatrixSets/{TILE_MATRIX_SET_ID}",
                    }
                ],
            }
        ]
    }


def tile_matrix_set_document() -> dict[str, Any]:
    """``/ogc/tileMatrixSets/WebMercatorQuad``: the TMS 2.0 JSON encoding of
    ``wmts.matrix_set("WebMercatorQuad")`` -- ids ``"0"``-``"22"``,
    ``scaleDenominator``/``pointOfOrigin`` taken unchanged, ``cellSize``
    derived from ``scaleDenominator`` by the one OGC standardized-pixel-size
    constant (``_STANDARD_PIXEL_SIZE_M``), ``tileWidth``/``tileHeight`` 256,
    ``matrixWidth``/``matrixHeight`` ``2**z`` -- every number taken from
    ``wmts.matrix_set`` rather than restated."""
    definition = wmts.matrix_set(TILE_MATRIX_SET_ID)
    matrices = [
        {
            "id": level["identifier"],
            "scaleDenominator": level["scale_denominator"],
            "cellSize": level["scale_denominator"] * _STANDARD_PIXEL_SIZE_M,
            "pointOfOrigin": list(level["top_left_corner"]),
            "tileWidth": level["tile_width"],
            "tileHeight": level["tile_height"],
            "matrixWidth": level["matrix_width"],
            "matrixHeight": level["matrix_height"],
        }
        for level in definition["levels"]
    ]
    return {
        "id": TILE_MATRIX_SET_ID,
        "uri": TILE_MATRIX_SET_URI,
        "crs": CRS_3857,
        "tileMatrices": matrices,
    }


# ---------------------------------------------------------------------------
# landing / root / conformance / api documents (contracts.md §16)
# ---------------------------------------------------------------------------


def _catalog_title(full: Mapping[str, Any], catalog: str) -> str:
    catalogs = full.get("catalogs", {})
    entry = catalogs.get(catalog) if isinstance(catalogs, Mapping) else None
    raw = entry.get("title") if isinstance(entry, Mapping) else None
    return sanitize.display_text(
        raw or catalog, sanitize.MAX_TITLE_LENGTH, byte_limit=sanitize.MAX_TITLE_JSON_BYTES
    )


def landing_document(full: Mapping[str, Any], catalog: str) -> dict[str, Any]:
    """``/ogc/{catalog}/`` (contracts.md §16): the CONFORMANT entry point
    for one catalog -- ``self``, ``service-desc`` (the ``api`` document),
    ``conformance``, ``data`` (``collections``), the tiling-schemes list,
    and the catalog's existing human-readable page as ``alternate`` (D3: no
    HTML representation is generated here, so the page is the only
    human-readable companion)."""
    title = _catalog_title(full, catalog)
    base = f"{PUBLIC_BASE}/ogc/{catalog}"
    return {
        "title": title,
        "description": f"OGC API - Tiles for the {title} catalog.",
        "links": [
            {
                "rel": "self",
                "type": "application/json",
                "title": "This document",
                "href": f"{base}/",
            },
            {
                "rel": "service-desc",
                "type": "application/vnd.oai.openapi+json;version=3.0",
                "title": "API definition",
                "href": f"{base}/api",
            },
            {
                "rel": "conformance",
                "type": "application/json",
                "title": "Conformance declaration",
                "href": f"{base}/conformance",
            },
            {
                "rel": "data",
                "type": "application/json",
                "title": "Collections",
                "href": f"{base}/collections",
            },
            {
                "rel": "http://www.opengis.net/def/rel/ogc/1.0/tiling-schemes",
                "type": "application/json",
                "title": "Tiling schemes",
                "href": f"{PUBLIC_BASE}/ogc/tileMatrixSets",
            },
            {
                "rel": "alternate",
                "type": "text/html",
                "title": f"{title} catalog page",
                "href": documents.ENDPOINTS["catalog_page"].format(catalog=catalog),
            },
        ],
    }


def root_document(full: Mapping[str, Any]) -> dict[str, Any]:
    """``/ogc/`` (contracts.md §16): a convenience index, NOT itself a
    conformant landing page -- one link per catalog's own conformant
    landing document (``landing_document``), plus the tiling-schemes list.
    The ``basemaps`` catalog is excluded (it has no ``/ogc`` document at
    all, ``is_eligible``/``_RESERVED_BASEMAPS_CATALOG``)."""
    catalogs = full.get("catalogs", {})
    links = [
        {
            "rel": "self",
            "type": "application/json",
            "title": "This document",
            "href": f"{PUBLIC_BASE}/ogc/",
        },
        {
            "rel": "http://www.opengis.net/def/rel/ogc/1.0/tiling-schemes",
            "type": "application/json",
            "title": "Tiling schemes",
            "href": f"{PUBLIC_BASE}/ogc/tileMatrixSets",
        },
    ]
    if isinstance(catalogs, Mapping):
        for catalog_id in sorted(
            c for c in catalogs if isinstance(c, str) and c != _RESERVED_BASEMAPS_CATALOG
        ):
            links.append(
                {
                    "rel": "item",
                    "type": "application/json",
                    "title": _catalog_title(full, catalog_id),
                    "href": f"{PUBLIC_BASE}/ogc/{catalog_id}/",
                }
            )
    return {
        "title": "OGC API - Tiles",
        "description": "Index of every catalog's own OGC API - Tiles landing page.",
        "links": links,
    }


def conformance_document() -> dict[str, Any]:
    """``/ogc/{catalog}/conformance`` (contracts.md §16): exactly
    ``CONFORMANCE_CLASSES`` -- catalog-independent, so every catalog shares
    the identical document."""
    return {"conformsTo": list(CONFORMANCE_CLASSES)}


def _catalog_has_any_vector_tileset(full: Mapping[str, Any], catalog: str) -> bool:
    """Whether ``catalog`` has at least one tileset whose ``kind`` is not
    ``"raster"`` -- used only to pick ``api_document``'s tile-operation
    ``operationId`` vector/map suffix (ETS lesson, below)."""
    tilesets = full.get("tilesets", {})
    if not isinstance(tilesets, Mapping):
        return False
    return any(
        isinstance(record, Mapping)
        and record.get("catalog") == catalog
        and record.get("kind") != "raster"
        for record in tilesets.values()
    )


def api_document(full: Mapping[str, Any], catalog: str) -> dict[str, Any]:
    """``/ogc/{catalog}/api`` (contracts.md §16): ONE small OpenAPI 3.0
    document per catalog with PARAMETERISED paths
    (``/collections/{collectionId}/tiles/{tileMatrixSetId}``), never one
    path per collection -- a catalog with thousands of tilesets must not
    multiply this document's size by its tileset count.

    ETS lesson (ported from the phase-2 conformance run's triage): the two
    tile-related operations carry a Table-11-conformant ``operationId``
    (oas30 Requirement 23), ending in ``.collection.{vector,map}.getTileSetsList``
    / ``.getTileSet``. Since this document is per-catalog with one shared,
    parameterised path -- deliberately, to avoid per-tileset path
    multiplication -- and a single catalog can mix vector tilesets, raster
    PMTiles tilesets and raster COG/Zarr records, the vector/map segment
    cannot always be chosen correctly for every collection from a single
    shared path. RULING (matches the phase-2 ets-triage.md ruling,
    generalized to task-16's new raster records): use the vector form
    whenever the catalog has ANY vector tileset (``mvt`` is the
    universally-declared class, contracts.md §16's ``conf/mvt``; ``conf/png``
    only ever describes rendered raster *output*, never a tileset's own
    data type), falling back to the map form only for an all-raster/all-
    COG-or-Zarr catalog. A mixed catalog's raster collections therefore get
    a vector-suffixed operationId on this shared path -- a known, accepted
    imprecision, not a per-kind path."""
    title = _catalog_title(full, catalog)
    base = f"{PUBLIC_BASE}/ogc/{catalog}"
    tile_kind = "vector" if _catalog_has_any_vector_tileset(full, catalog) else "map"
    collection_id_param = {
        "name": "collectionId",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
    }
    tile_matrix_set_param = {
        "name": "tileMatrixSetId",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "enum": [TILE_MATRIX_SET_ID]},
    }

    def _op(
        summary: str,
        parameters: list[dict[str, Any]] | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        op: dict[str, Any] = {
            "summary": summary,
            "responses": {"200": {"description": "Successful response"}},
        }
        if parameters:
            op["parameters"] = parameters
        if operation_id:
            op["operationId"] = operation_id
        return op

    return {
        "openapi": "3.0.3",
        "info": {"title": f"{title} - OGC API - Tiles", "version": "1.0.0"},
        "servers": [{"url": base}],
        "paths": {
            "/": {"get": _op("Landing page")},
            "/conformance": {"get": _op("Conformance declaration")},
            "/collections": {"get": _op("Collections")},
            "/collections/{collectionId}": {"get": _op("A collection", [collection_id_param])},
            "/collections/{collectionId}/tiles": {
                "get": _op(
                    "Available tile matrix sets",
                    [collection_id_param],
                    operation_id=f"{catalog}.collection.{tile_kind}.getTileSetsList",
                )
            },
            "/collections/{collectionId}/tiles/{tileMatrixSetId}": {
                "get": _op(
                    "Tileset metadata",
                    [collection_id_param, tile_matrix_set_param],
                    operation_id=f"{catalog}.collection.{tile_kind}.getTileSet",
                )
            },
        },
    }


# ---------------------------------------------------------------------------
# documents_for (contracts.md §2/§16)
# ---------------------------------------------------------------------------


def documents_for_catalog(full: Mapping[str, Any], catalog: str) -> dict[str, dict[str, Any]]:
    """One catalog's OGC API - Tiles documents (contracts.md §16): its
    landing/conformance/api/collections documents, plus the three
    per-tileset documents for each of its eligible tilesets.

    The catalog-level documents are built directly here, with no
    try/except of their own: ``write_documents`` wraps this entire call
    in its own per-catalog guard (task-15 review round 1, I1), so a
    catalog whose manifest shape makes ``landing_document``/
    ``api_document``/``collections_document`` raise costs only that
    catalog's own documents, never another catalog's. A bad TILESET
    record is unaffected by that change and still costs only its own
    three documents (contracts.md §8), via the unchanged inner
    try/except below."""
    out: dict[str, dict[str, Any]] = {}
    tilesets = full.get("tilesets", {})
    if not isinstance(tilesets, Mapping):
        return out

    out[f"ogc/{catalog}/index.json"] = landing_document(full, catalog)
    out[f"ogc/{catalog}/conformance/index.json"] = conformance_document()
    out[f"ogc/{catalog}/api/index.json"] = api_document(full, catalog)
    out[f"ogc/{catalog}/collections/index.json"] = collections_document(full, catalog)

    tileset_ids = sorted(
        tileset_id
        for tileset_id, record in tilesets.items()
        if isinstance(record, Mapping) and record.get("catalog") == catalog
    )
    for tileset_id in tileset_ids:
        eligible, _reason = is_eligible(full, tileset_id)
        if not eligible:
            continue
        try:
            collection_doc = collection_document(full, tileset_id)
            tilesets_doc = tilesets_document(full, tileset_id)
            tileset_doc = tileset_document(full, tileset_id)
        except Exception:  # noqa: BLE001 - one bad record skips only itself.
            continue
        # contracts.md §5 (fix round 1, C1): "%2F/%2f inside the
        # {collectionId} segment of an /ogc/ path...is decoded to /
        # before the segment character check and before the key is
        # built" -- so the SITE-BUCKET KEY must use the plain,
        # undecoded tileset ID (real slashes, repeating the catalog
        # segment: collectionId is the whole tileset ID, which always
        # starts with "{catalog}/", contracts.md §1), never
        # ``encoded_collection_id``. The encoded (%2F) form stays
        # correct for every ``href`` string INSIDE a document body
        # (``_collection_entry``, ``tilesets_document``) -- those are
        # what a client requests, and the edge is the one that decodes
        # them; only the key this module writes under must already be
        # in decoded form to match what the edge looks up.
        base_key = f"ogc/{catalog}/collections/{collection_id(tileset_id)}"
        out[f"{base_key}/index.json"] = collection_doc
        out[f"{base_key}/tiles/index.json"] = tilesets_doc
        out[f"{base_key}/tiles/{TILE_MATRIX_SET_ID}/index.json"] = tileset_doc

    # task-16 brief / contracts.md §16: a raster record's own three
    # documents, exactly parallel to a tileset's above -- a colliding
    # raster ID (``wmts.raster_exclusion_reason``'s tileset-collision
    # rule) is excluded by ``raster_is_eligible`` before it ever reaches
    # here, so it never overwrites the tileset's own key.
    rasters = full.get("rasters", {})
    if isinstance(rasters, Mapping):
        raster_ids = sorted(
            raster_id
            for raster_id, record in rasters.items()
            if isinstance(record, Mapping) and record.get("catalog") == catalog
        )
        for raster_id in raster_ids:
            eligible, _reason = raster_is_eligible(full, raster_id)
            if not eligible:
                continue
            try:
                raster_collection_doc = _raster_collection_entry(
                    raster_id, rasters[raster_id], catalog
                )
                raster_tilesets_doc = raster_tilesets_document(full, raster_id)
                raster_tileset_doc = raster_tileset_document(full, raster_id)
            except Exception:  # noqa: BLE001 - one bad record skips only itself.
                continue
            raster_base_key = f"ogc/{catalog}/collections/{collection_id(raster_id)}"
            out[f"{raster_base_key}/index.json"] = raster_collection_doc
            out[f"{raster_base_key}/tiles/index.json"] = raster_tilesets_doc
            out[f"{raster_base_key}/tiles/{TILE_MATRIX_SET_ID}/index.json"] = raster_tileset_doc

    return out


#: The exact, statically-known key set ``root_documents`` returns --
#: computable with no risk of raising (contracts.md §16, task-15 review
#: round 3) unlike ``root_documents`` itself, since it names no document
#: body. The ONE place that names these three keys: ``root_documents``
#: below builds its return dict from this tuple instead of restating the
#: strings, and ``write_documents`` uses it to protect all three from
#: deletion when the BUILD itself raises (there is no other way to learn
#: which keys a failed build would have produced).
ROOT_DOCUMENT_KEYS: tuple[str, str, str] = (
    "ogc/index.json",
    "ogc/tileMatrixSets/index.json",
    f"ogc/tileMatrixSets/{TILE_MATRIX_SET_ID}/index.json",
)


def root_documents(full: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The three catalog-independent OGC documents (contracts.md §16):
    the ``/ogc/`` convenience index and the two tiling-scheme documents --
    guarded individually by ``write_documents``, the same "no single item
    may abort the run" rule every other document family gets (contracts.md
    §8), now that they are no longer built inside the same call that also
    builds every catalog's own documents."""
    return {
        ROOT_DOCUMENT_KEYS[0]: root_document(full),
        ROOT_DOCUMENT_KEYS[1]: tile_matrix_sets_document(),
        ROOT_DOCUMENT_KEYS[2]: tile_matrix_set_document(),
    }


def documents_for(full: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Every OGC API - Tiles document this manifest produces (contracts.md
    §2/§16): site-bucket key (always ending ``/index.json``, mirroring §2's
    edge rewrite) -> document.

    Deterministic: catalogs and tileset IDs are both iterated sorted, and
    every per-document field is built from sorted/bounded helpers, so the
    same ``full`` always yields byte-identical documents.

    One malformed/unparseable tileset record costs only ITS OWN three
    documents (collection/tiles/tileset, contracts.md §8) -- never the
    catalog's landing/conformance/api/collections documents, and never
    another tileset's. A convenience that merges ``root_documents``/
    ``documents_for_catalog`` for every catalog at once;
    ``write_documents`` calls those two directly instead, so one
    catalog's own landing/api/collections BUILD failure can be guarded on
    its own (task-15 review round 1, I1) -- this function itself still has
    no such protection, as before."""
    out: dict[str, dict[str, Any]] = dict(root_documents(full))

    catalogs = full.get("catalogs", {})
    tilesets = full.get("tilesets", {})
    if not isinstance(catalogs, Mapping) or not isinstance(tilesets, Mapping):
        return out

    for catalog in sorted(c for c in catalogs if isinstance(c, str)):
        if catalog == _RESERVED_BASEMAPS_CATALOG:
            continue
        out.update(documents_for_catalog(full, catalog))

    return out
