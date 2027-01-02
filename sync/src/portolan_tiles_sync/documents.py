"""Generated public JSON documents (contracts.md §8, task-6 brief part B):
TileJSON per tileset, ``lookup.json``, its 256 ``lookup/{prefix}.json``
shards (issue #3), ``index.json``, each catalog's
``catalogs/{catalog}/index.json``, and ``errors/404.json``.

Every builder here is pure (no I/O); ``write_documents`` is the thin
orchestrator ``cli.py`` calls, which writes everything through
``siteio.write_json`` -- the one confining writer (contracts.md §8). The
``generated`` timestamp is taken from the manifest's own ``full["generated"]``
rather than computed again here, and appears only in ``lookup.json``,
``index.json`` and every ``lookup/{prefix}.json`` shard -- never in a
per-tileset TileJSON document or a catalog index -- so an unchanged
tileset or catalog never re-uploads on an otherwise quiet night.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import guard, sanitize, siteio, urlsafety
from . import mosaics as mosaics_mod
from .ids import collection_path
from .pmtiles import tile_extension
from .styles import PUBLIC_BASE

#: contracts.md task-6 decisions: only these tileset statuses appear in
#: index.json, catalog indexes and pages. lookup.json and TileJSON are
#: written for every tileset present in gateway.json instead (see
#: ``write_documents``), regardless of status.
ELIGIBLE_TILESET_STATUSES = frozenset({"ok", "degraded"})

#: A style's ``result`` that means it has a published document to link to.
_PUBLISHED_STYLE_RESULTS = frozenset({"ok", "ok_with_notes"})

#: Review fix round 4, item 1c: how many ``layers``/``default_layers`` ids
#: one tileset entry of a catalog index carries. A page shows at most 100
#: anyway (``pages.MAX_LAYERS_SHOWN_ON_PAGE``) and uses the accompanying
#: ``layer_count``/``default_layer_count`` integers for its "+N more" text,
#: so carrying more here only grew the document -- 62 hostile tilesets'
#: worth of 1,000 ids each made ``catalogs/{catalog}/index.json`` 26.2MB.
MAX_LAYERS_IN_INDEX_ENTRY = 100

#: And at most this many bytes of serialized output per list (review fix
#: round 5, ruling 2): 100 ids is 100 ids whatever alphabet they are in, and
#: 100 non-BMP ids of 200 characters each measured 204,850 bytes in one
#: entry. Whichever bound comes first stops the list; the counts stay true.
MAX_LAYERS_BYTES_IN_INDEX_ENTRY = 16_384

#: contracts.md §8 / task-13 brief C2: a tileset entry lists at most 50
#: style keys (and at most 16,384 written bytes of them) with the true
#: total as ``style_count``. A style key is a lookup handle, so the list is
#: bounded by dropping whole keys, never by cutting one.
MAX_STYLES_IN_INDEX_ENTRY = 50
MAX_STYLES_BYTES_IN_INDEX_ENTRY = 16_384

#: task-15 brief: a tileset entry's ``rendered_urls`` dict is capped at
#: the same count as its ``styles`` list (it is built from that same,
#: already count-bounded list), but NOT at the same 16,384-byte budget --
#: measured (never guessed) against the task-13 C7 ceiling
#: (test_bounds_ceilings.py's `test_c7_catalog_index_entry_stays_under_
#: 64000_bytes`, the worst-case tileset entry of 500 non-BMP-alphabet
#: styles): reusing MAX_STYLES_BYTES_IN_INDEX_ENTRY in full pushed that
#: worst-case entry from comfortably under 64,000 B to 66,613 B, because
#: a rendered-tile URL is a whole PUBLIC_BASE + catalog + collection path
#: + style id template, far longer than the bare style key "styles"
#: budgets for. 12,000 B keeps the same worst case at 61,984 B -- inside
#: the existing budget, with headroom to spare.
MAX_RENDERED_URLS_BYTES_IN_INDEX_ENTRY = 12_000

#: And a style entry names at most this many tileset ids, with the true
#: total as ``tileset_id_count`` -- the mirror of the bound above, and what
#: keeps "500 styles each referencing 500 tilesets" from multiplying out
#: inside one catalog index (task-13 brief C7).
MAX_TILESET_IDS_IN_STYLE_ENTRY = 50
MAX_TILESET_IDS_BYTES_IN_STYLE_ENTRY = 16_384

#: contracts.md §8: "The catalog-level ``styles`` list holds at most 500
#: entries with the true ``style_count``" (task-13 brief C3).
MAX_STYLES_IN_CATALOG_INDEX = 500

#: A displayed ``collection_id`` is cut like any other display text
#: (task-13 brief C2); the manifest record keeps the original, which is a
#: lookup key.
MAX_COLLECTION_ID_BYTES_IN_INDEX_ENTRY = sanitize.MAX_TITLE_JSON_BYTES

#: Portolan Browser's own origin (pages-brief part 2): the one named
#: constant the built deep-link is always anchored to.
PORTOLAN_BROWSER_ORIGIN = "https://browser.portolan-sdi.org"

#: Fix round 1, F4: the link is optional, so ``browser_url`` is
#: conservative beyond what ``urlsafety.unsafe_url_reasons`` itself
#: requires (that check rejects a backslash only inside the authority;
#: an href like ``https://host/a\\evil.com/b`` otherwise passes it
#: unchanged). This is ``browser_url``'s own extra rule, not a change to
#: ``urlsafety``'s shared behaviour for its other callers.
MAX_BROWSER_URL_HREF_LENGTH = 2048
_HOSTILE_BROWSER_URL_HREF_RE = re.compile(r"[\\\x00-\x1f\x7f\s]")


def browser_url(href: Any) -> str | None:
    """The Portolan Browser deep link for a publisher collection/catalog
    URL, or ``None`` when ``href`` is missing, longer than
    ``MAX_BROWSER_URL_HREF_LENGTH`` characters, contains a backslash, an
    ASCII control character or whitespace anywhere (fix round 1, F4), or
    fails the package's own URL-safety check (``urlsafety.
    unsafe_url_reasons`` -- requires ``https``, no userinfo, no explicit
    port, an ASCII authority with no ``%``/backslash/whitespace/control
    character, and a hostname shaped like a real public domain). A caller
    omits the ``browser_url`` key entirely when this returns ``None`` --
    no link is ever rendered for such an href (pages-brief part 2).

    Mirrors the production getter in the read-only reference
    ``~/repos/portolan-browser``, ``src/store/index.js`` lines 491-503
    (``toBrowserPath``), for the https-only case this field is gated to:
    no protocol segment (https is the router's own default), then the
    authority, then the path with exactly ONE leading slash dropped
    (fix round 1, F3: mirroring line 497's ``.replace(/^\\//, '')``,
    never every leading slash -- ``str.lstrip`` strips all of them and so
    silently collapsed a hostile or malformed ``//evil.com`` path
    artifact), then a literal ``?`` + query when ``href`` has one.
    ``href``'s own fragment (if any) is never reassembled -- ``urlsplit``
    already separated it out, the same way the production getter's
    ``.query()`` never sees anything past a ``#`` either -- so a hostile
    ``#`` in ``href`` can never introduce a second ``#`` into the result:
    the string this function returns always contains exactly one,
    immediately after ``PORTOLAN_BROWSER_ORIGIN``'s trailing slash, so it
    can never change the origin or break out of that one fragment.
    """
    if not isinstance(href, str) or not href:
        return None
    if len(href) > MAX_BROWSER_URL_HREF_LENGTH:
        return None
    if _HOSTILE_BROWSER_URL_HREF_RE.search(href):
        return None
    if urlsafety.unsafe_url_reasons(href):
        return None
    parts = urlsplit(href)
    path = f"/external/{parts.netloc}/{parts.path.removeprefix('/')}"
    if parts.query:
        path += f"?{parts.query}"
    return f"{PORTOLAN_BROWSER_ORIGIN}/#{path}"


#: URL templates a client can fill in itself (contracts.md §8 ``index.json``).
ENDPOINTS = {
    "tilejson": f"{PUBLIC_BASE}/vector/{{tileset_id}}/tilejson.json",
    "tiles": f"{PUBLIC_BASE}/vector/{{tileset_id}}/{{z}}/{{x}}/{{y}}.{{ext}}",
    "style": f"{PUBLIC_BASE}/styles/{{catalog}}/{{collection_path}}/{{style_id}}.json",
    "catalog_index": f"{PUBLIC_BASE}/catalogs/{{catalog}}/index.json",
    "catalog_page": f"{PUBLIC_BASE}/catalogs/{{catalog}}/",
    "basemap_tilejson": f"{PUBLIC_BASE}/basemaps/{{set}}.json",
    "basemap_style": f"{PUBLIC_BASE}/basemaps/styles/{{name}}.json",
    # fixed URLs (no placeholder), same pattern as `thumbnails_index` below:
    # the human/agent landing pages this document's own `catalogs` array and
    # the basemaps section don't otherwise name directly.
    "catalogs_index": f"{PUBLIC_BASE}/catalogs/",
    "basemaps_index": f"{PUBLIC_BASE}/basemaps/",
    "basemap_page": f"{PUBLIC_BASE}/basemaps/{{name}}/",
    # the site-root agent entry point (`llmstxt.build_llms_txt`, called from
    # pages.py) -- named here too so a client that only ever reads
    # `index.json` still finds it, without having to know the convention in
    # advance.
    "llms_txt": f"{PUBLIC_BASE}/llms.txt",
    "href_lookup_shard": f"{PUBLIC_BASE}/lookup/{{prefix}}.json",
    # task-15 brief: the three new endpoint families (contracts.md §15/§16).
    "wmts_capabilities": f"{PUBLIC_BASE}/wmts/{{catalog}}/1.0.0/WMTSCapabilities.xml",
    "ogc_landing": f"{PUBLIC_BASE}/ogc/{{catalog}}/",
    "rendered_tiles": (
        f"{PUBLIC_BASE}/rendered/{{catalog}}/{{collection_path}}/{{style_id}}/{{z}}/{{x}}/{{y}}.png"
    ),
    # task-15 brief / contracts.md §2/§18: the two raster-document
    # templates. A raster preset has no version token (unlike a vector
    # tileset's tiles[], §8 PR #19 ruling B) -- there is only ever one
    # tile template here, never a versioned twin.
    "raster_tiles": f"{PUBLIC_BASE}/raster/{{raster_id}}/{{preset}}/{{z}}/{{x}}/{{y}}.png",
    "raster_tilejson": f"{PUBLIC_BASE}/raster/{{raster_id}}/{{preset}}/tilejson.json",
    # contracts.md §2 /thumbnails: the mirrored collection thumbnail and its
    # self-describing discovery document (served suffixless -- see
    # publish.headers_for_key's exact-key rule).
    "thumbnail": f"{PUBLIC_BASE}/thumbnails/{{catalog}}/{{collection_path}}/thumbnail.png",
    "thumbnails_index": f"{PUBLIC_BASE}/thumbnails/index",
}

#: Every ``lookup/{prefix}.json`` shard key (issue #3): the 256 two-lowercase-
#: hex-character prefixes, in order -- one shard per prefix, every build,
#: even when a prefix has no hrefs at all (contracts.md §8).
SHARD_PREFIXES: tuple[str, ...] = tuple(f"{i:02x}" for i in range(256))


def _tile_extension(record: Mapping[str, Any]) -> str:
    """The route extension for one tileset record. Raises ``ValueError``
    for a tile type outside ``pmtiles.TILE_EXTENSIONS`` (review fix round
    1, item 5): every record here came from this run's own validated
    manifest, so an unknown tile type is a bug, never silently ``mvt``."""
    return tile_extension(record["header"]["tile_type"])


def tiles_url(tileset_id: str, record: Mapping[str, Any]) -> str:
    """The XYZ tile URL template for one tileset's TileJSON `tiles[]` entry
    ONLY (contracts.md §2/§8): issue #18's **versioned** route,
    `/vector/{id}/{v}/{z}/{x}/{y}.{ext}`. The gateway serves this with an
    immutable cache policy when the path's `v` still matches its manifest,
    and under the same mutable policy the unversioned route uses when it
    does not -- design ruling A of the PR #19 review -- so a mismatch now
    degrades instead of breaking.

    Design ruling B of that same review: this versioned template is handed
    out HERE ONLY, in TileJSON's `tiles[]` -- never anywhere a human might
    paste or bookmark a tile URL directly. TileJSON is refetched
    mechanically by clients (it is not something a person copies out of a
    page), so a cached copy going stale is self-healing; a pasted URL is
    not refetched by anything and must keep working across a resync no
    matter how long it sits in someone's QGIS project or a catalog index a
    mirror cached forever. Every human-paste surface -- the page's "Tile
    URL" display, the QGIS/OpenLayers snippets, and
    `catalogs/{catalog}/index.json`'s own `tiles_url` -- uses
    `unversioned_tiles_url` instead. The plain unversioned route keeps
    serving unchanged for a direct XYZ client that builds its own URL."""
    ext = _tile_extension(record)
    return f"{PUBLIC_BASE}/vector/{tileset_id}/{record['version']}/{{z}}/{{x}}/{{y}}.{ext}"


def unversioned_tiles_url(tileset_id: str, record: Mapping[str, Any]) -> str:
    """The XYZ tile URL template for every human-paste surface (contracts.md
    §2/§8, PR #19 review design ruling B): the page's "Tile URL" display,
    the QGIS/OpenLayers snippets, and `catalogs/{catalog}/index.json`'s own
    `tiles_url` all use this -- the plain unversioned route, which keeps
    working across a resync -- rather than `tiles_url` above, which is
    reserved for TileJSON's `tiles[]`."""
    ext = _tile_extension(record)
    return f"{PUBLIC_BASE}/vector/{tileset_id}/{{z}}/{{x}}/{{y}}.{ext}"


def tilejson_url(tileset_id: str) -> str:
    return f"{PUBLIC_BASE}/vector/{tileset_id}/tilejson.json"


def style_url(catalog: str, collection_id: str, style_id: str) -> str:
    return f"{PUBLIC_BASE}/styles/{catalog}/{collection_path(collection_id)}/{style_id}.json"


def wmts_capabilities_url(catalog: str) -> str:
    """The catalog-level WMTS capabilities document URL (contracts.md
    §2/§15, task-15 brief): ``ENDPOINTS["wmts_capabilities"]`` with
    ``catalog`` filled in."""
    return ENDPOINTS["wmts_capabilities"].format(catalog=catalog)


def ogc_landing_url(catalog: str) -> str:
    """The catalog's OGC API - Tiles landing page URL (contracts.md
    §2/§16, task-15 brief): ``ENDPOINTS["ogc_landing"]`` with ``catalog``
    filled in."""
    return ENDPOINTS["ogc_landing"].format(catalog=catalog)


def rendered_tile_url(catalog: str, collection_path_str: str, style_id: str) -> str:
    """One style's rendered-tile XYZ URL template (contracts.md §2/§15,
    task-15 brief): catalog/collection path/style id filled in, PNG (the
    format every rendered style is always available as, contracts.md §2),
    with ``{z}``/``{x}``/``{y}`` left as literal placeholders for the
    client to fill in -- the human-paste surface mirror of
    ``wmts.rendered_template``, which uses WMTS's own
    ``{TileMatrix}``/``{TileCol}``/``{TileRow}`` spelling instead."""
    return (
        f"{PUBLIC_BASE}/rendered/{catalog}/{collection_path_str}/{style_id}"
        "/{z}/{x}/{y}.png"
    )


def raster_tile_url(raster_id: str, preset_id: str, step: str | None = None) -> str:
    """contracts.md §2/§17/§18, task-15/task-8 briefs: the raster tile XYZ
    URL for one raster record's own preset -- used in that preset's own
    TileJSON ``tiles[]`` entry (``build_raster_tilejson``), and reshaped
    by both WMTS's ``ResourceURL`` (``wmts.raster_resource_url``) and OGC
    API's templated item link (``ogcapi._raster_item_links``). This is
    the single source of that template for all three -- a caller reshapes
    only its own ``{z}``/``{x}``/``{y}`` placeholder spelling, never the
    route shape itself. ``{z}``/``{x}``/``{y}`` are left as literal
    placeholders for the client, exactly like ``unversioned_tiles_url``
    leaves them for a vector tileset. A raster preset carries no version
    token (unlike issue #18's versioned ``tiles_url``) -- there is only
    ever this one template, never a versioned twin.

    ``step`` is the optional segment between the preset and ``{z}/{x}/{y}``
    (contracts.md §17: "the segment immediately before ``{z}/{x}/{y}``"),
    omitted entirely when ``None`` -- the step-less URL a non-temporal
    record, or a default-step request, always uses, byte-identical at
    every zoom (Task 7 review, R10). A caller advertising the time AXIS
    itself, rather than one fixed step, passes its own placeholder text
    (WMTS's ``"{TIME}"``, OGC's ``"{datetime}"``) as ``step`` -- this
    function never knows or cares which kind of placeholder it is, only
    where it sits in the path."""
    segment = f"/{step}" if step is not None else ""
    return f"{PUBLIC_BASE}/raster/{raster_id}/{preset_id}{segment}/{{z}}/{{x}}/{{y}}.png"


def raster_tilejson_url(raster_id: str, preset_id: str) -> str:
    """``raster/{raster_id}/{preset}/tilejson.json`` (contracts.md §2/§8/§18),
    fully filled in -- the key ``build_raster_tilejson`` is written at."""
    return f"{PUBLIC_BASE}/raster/{raster_id}/{preset_id}/tilejson.json"


def raster_tile_url_template(raster_id: str) -> str:
    """The same tile URL, but with ``{preset}`` ALSO left as a literal
    placeholder (task-15 brief): what a catalog index raster entry shows
    as ``tiles_url`` -- a human (or a client) picks one of the entry's own
    ``presets`` before filling it in, the same way ``{z}``/``{x}``/``{y}``
    are already left for the client to fill in."""
    return f"{PUBLIC_BASE}/raster/{raster_id}/{{preset}}/{{z}}/{{x}}/{{y}}.png"


def raster_tilejson_url_template(raster_id: str) -> str:
    """The catalog-index raster entry's ``tilejson_url`` -- ``{preset}``
    left as a literal placeholder, the TileJSON twin of
    ``raster_tile_url_template``."""
    return f"{PUBLIC_BASE}/raster/{raster_id}/{{preset}}/tilejson.json"


def raster_mosaic_url(raster_id: str) -> str:
    """``raster/{raster_id}/mosaic.json``'s own site-bucket KEY (task-17
    brief, contracts.md §8) -- a ``kind: "cog-mosaic"`` record's own
    ``read_url``/compact ``"u"`` field (§18): raster-data reads this
    document straight from the site bucket over S3 (final review, C3 --
    the same ruling as C1's manifest fetch), never through the public
    edge, which stays closed for it (§2). The RELATIVE key returned here
    is exactly ``mosaics.documents_for``'s own dict key for the same
    document -- NOT a ``PUBLIC_BASE``-prefixed URL, unlike every other
    ``read_url`` this module builds.

    Since #42 (#36 G5) this names the small ROOT document only: the
    quadkey-prefix shards beside it
    (``raster/{raster_id}/mosaic/{prefix}.json``,
    ``mosaics.shard_document_key``) are never listed on the record -- the
    engine derives a shard's key from this one
    (``portolan_raster_data.mosaic.shard_url``), so the manifest carries
    exactly one URL per mosaic however many documents it publishes."""
    return f"raster/{raster_id}/mosaic.json"


# ---------------------------------------------------------------------------
# TileJSON (contracts.md §8)
# ---------------------------------------------------------------------------


def build_tilejson(tileset_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """TileJSON 3.0.0 for one tileset. No ``generated`` field: this document
    changes only when the tileset itself changes (task-6 decisions).

    A raster tileset's document omits ``vector_layers`` entirely (review
    fix round 1, item 5), rather than carrying an always-empty list."""
    header = record["header"]
    doc = {
        "tilejson": "3.0.0",
        "name": record.get("title") or tileset_id,
        "description": record.get("description") or "",
        "attribution": sanitize.plain_attribution(record.get("attribution")),
        "scheme": "xyz",
        "tiles": [tiles_url(tileset_id, record)],
        "minzoom": header["minzoom"],
        "maxzoom": header["maxzoom"],
        "bounds": list(header["bounds"]),
        "center": list(header["center"]),
        "portolan:source": record["href"],
        "portolan:version": record["version"],
    }
    if record["kind"] != "raster":
        doc["vector_layers"] = list(record.get("vector_layers") or [])
    return doc


# ---------------------------------------------------------------------------
# lookup.json (contracts.md §8)
# ---------------------------------------------------------------------------


def _by_href_map(full: Mapping[str, Any], gateway: Mapping[str, Any]) -> dict[str, list[str]]:
    """Every tileset present in ``gateway.json`` (any status), grouped by
    publisher archive href -- the literal ``record["href"]`` string, as
    produced by resolving a relative STAC asset href to an absolute URL at
    crawl time (``crawl._resolve``, ``urllib.parse.urljoin``) and then
    ``sanitize.bounded_url``'s length/character bounds check, which only
    ever rejects outright, never mutates. ``urljoin`` itself DOES apply
    four silent transformations before ``bounded_url`` sees the result,
    measured against ``sync/.python-version``'s pinned CPython 3.14
    (contracts.md §8 spells them out precisely, and states why the pin
    is part of this contract -- one of the four differs on 3.11): scheme
    lower-casing, an empty trailing ``?``/``#`` preserved, every
    tab/CR/LF removed anywhere in the string, and leading (never
    trailing) C0 controls/space stripped. This is the one function both
    ``build_lookup``'s
    ``by_href`` and every ``lookup/{prefix}.json`` shard
    (``build_lookup_shards``) key on, so the two can never disagree about
    which hrefs exist or which tileset IDs they map to."""
    tilesets = full.get("tilesets", {})
    by_href: dict[str, list[str]] = defaultdict(list)
    for tileset_id in gateway.get("vector", {}):
        record = tilesets[tileset_id]
        by_href[record["href"]].append(tileset_id)
    return {href: sorted(ids) for href, ids in by_href.items()}


#: How many preset ids one ``by_raster_href`` entry carries -- the same
#: bound a catalog-index raster entry's own ``presets`` list already uses
#: (``MAX_PRESET_IDS_IN_RASTER_ENTRY``/``MAX_PRESET_IDS_BYTES_IN_RASTER_ENTRY``,
#: mirroring ``presets.MAX_PRESETS_PER_RASTER``), named separately here so
#: the lookup branch's own budget can move without touching the catalog
#: index's. A truncated list is still a working handle: every id in it
#: resolves to a real TileJSON, and the catalog index carries the full set.
MAX_PRESET_IDS_IN_LOOKUP_ENTRY = 50
MAX_PRESET_IDS_BYTES_IN_LOOKUP_ENTRY = 4_096


def raster_lookup_href(record: Mapping[str, Any]) -> str | None:
    """The one href a client actually HOLDS for this raster record -- the
    ``by_raster_href`` key it hashes (issue #41, #36 G4), or ``None`` for a
    record that has none.

    - ``kind: "cog"`` / ``kind: "zarr"``: the record's own ``href``, the
      absolute COG/Zarr asset URL ``crawl._resolve`` produced -- exactly
      the string the publisher's own STAC collection hands a client, and
      the same shape of key ``_by_href_map`` uses for a PMTiles archive.
    - ``kind: "cog-mosaic"``: the collection's **item-mirror** URL
      (``items_url``, the ``collection-mirror`` GeoParquet
      ``mosaics.items_asset_href`` resolved). A mosaic's own ``href`` is
      ``None`` by construction (it is never one probed dataset) and its
      ``read_url`` is a private site-bucket key (``raster_mosaic_url``,
      never public), so the mirror is the only URL a client can hold and
      hash. One mirror maps to one mosaic per item asset key, which is why
      an entry carries ``asset_key``.

    Not a URL the client must re-derive: it is stored verbatim, hashed
    verbatim (``href_shard_prefix``), with the same "hash it exactly as
    received" client rule ``by_href`` already has (contracts.md §8)."""
    if record.get("kind") == "cog-mosaic":
        items_url = record.get("items_url")
        return items_url if isinstance(items_url, str) and items_url else None
    href = record.get("href")
    return href if isinstance(href, str) and href else None


def raster_lookup_hrefs(record: Mapping[str, Any]) -> list[str]:
    """Every href a client can discover IN STAC that this record serves
    tiles for -- the full set ``_by_raster_href_map`` keys the record
    under. This is the fix for the actual gap issue #41's widget hit
    (``cng-map-widgets``, 2026-12-15: nine scene hrefs checked, all
    absent): it resolves a collection-level overview COG by href against
    ``lookup/{shard}.json``, and until now only ``items_url``/``href``
    (``raster_lookup_href``, kept above unchanged) were ever keyed, so a
    declared overview COG was invisible to that check and the widget fell
    back to client-rendering the full-resolution asset.

    The set, in order, de-duplicated:

    - ``raster_lookup_href(record)`` -- the record's own primary href,
      unchanged from before this task (``href`` for ``cog``/``zarr``,
      ``items_url`` for ``cog-mosaic``).
    - ``record["items_url"]`` when set, even when it was not already the
      primary href above -- the one case that adds it is a time SERIES
      (``kind: "cog"`` with its own ``items_url``, contracts.md §6's "one
      exception": identified by *two* hrefs, its ``href`` and its item
      mirror). This closes §6's own promise -- "``by_raster_href`` keys
      it under both" -- which this task makes true in code.
    - ``record["overview_href"]`` when set: the collection-level overview
      COG declared in STAC (contracts.md §18's ``_compact_overview``'s
      ``"u"``) -- the href the widget actually needed.
    - For a time SERIES, every value of ``record["step_urls"]``: each one
      a declared per-step item href. ``rasters.MAX_STEPS_PER_RASTER``
      already bounds how many ``step_urls`` can ever hold, so this never
      needs its own cap.

    Deliberately NOT keyed: a STEPPED mosaic's per-step overview COGs
    (``record["step_overview_hrefs"]``, the compact ``o.s`` -- issue
    #108). These ARE declared assets, one per Item, so the original
    reason given here ("nothing in STAC declares those hrefs") stopped
    being true once the build started resolving them; the reason that
    survives is the shard budget. ``by_raster_href`` exists so a client
    holding ONE href -- the collection's own item mirror, or the overview
    the browser widget was about to render -- can find the record. The
    default step's overview is keyed above and answers that for the
    dataset a step-less request renders, which is the only one a client
    holding a collection reaches for. Keying the rest would add up to
    ``rasters.MAX_STEPS_PER_RASTER`` extra keys per stepped record to a
    document under §6's hard byte cap, to answer a lookup no client makes.

    Never raises on a malformed ``step_urls``/``overview_href`` value --
    skipped, not fatal (contracts.md §8's "one bad record costs only
    itself").

    **A band group also keys its collection href (task-7 brief, spec
    call 5).** A band group's raster ID ends in a synthesized segment
    (``mosaics.band_group_segment``, e.g. ``B04-B03-B02``) that is no
    real STAC asset key -- so unlike a single-asset mosaic, nothing in
    the collection's own metadata names this record's item-mirror URL as
    ITS asset. The collection's own href is the one handle a client (the
    browser, holding only the collection it is looking at) can still
    resolve the record through. Gated on ``asset_key`` being a ``list``
    -- every single-asset mosaic, the 101 live today, keeps exactly the
    hrefs it already had."""
    hrefs: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value and value not in hrefs:
            hrefs.append(value)

    _add(raster_lookup_href(record))
    _add(record.get("items_url"))
    _add(record.get("overview_href"))
    step_urls = record.get("step_urls")
    if isinstance(step_urls, Mapping):
        for value in step_urls.values():
            _add(value)
    if record.get("kind") == "cog-mosaic" and isinstance(record.get("asset_key"), list):
        _add(record.get("collection_href"))
    return hrefs


def _raster_lookup_entry(raster_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """One ``by_raster_href`` value: a typed entry, never a bare id string,
    so it can never be mistaken for one of ``by_href``'s own tileset IDs
    (contracts.md §18 makes a raster ID and a tileset ID that stringify
    identically a real collision, which the tileset wins -- the two
    namespaces genuinely overlap, so the shape has to carry the
    distinction rather than the value).

    ``presets`` is the part a client cannot derive: ``/raster/{raster ID}/
    {preset}/tilejson.json`` names a preset, unlike ``/vector/{tileset ID}/
    tilejson.json``, so an href-keyed resolver that stopped at the raster
    ID would still leave the client one unanswerable question. ``asset_key``
    is carried when the record has one -- load-bearing for a mosaic (one
    item mirror, one mosaic per COG item asset key), informational for a
    plain COG, omitted entirely for a record whose key is ``None`` (a Zarr
    record addressed by variable), never written ``null``. For a band
    group (task-7 brief) it is the ordered ``list[str]`` verbatim, not
    re-joined into a string -- the entry is how a client distinguishes
    several band-group records that share one mirror/collection href."""
    entry: dict[str, Any] = {"id": raster_id, "kind": record.get("kind")}
    asset_key = record.get("asset_key")
    if isinstance(asset_key, str) and asset_key:
        entry["asset_key"] = asset_key
    elif isinstance(asset_key, list) and asset_key:
        entry["asset_key"] = list(asset_key)
    entry["presets"] = sanitize.bounded_id_list(
        sorted((record.get("presets") or {}).keys()),
        count_limit=MAX_PRESET_IDS_IN_LOOKUP_ENTRY,
        total_byte_limit=MAX_PRESET_IDS_BYTES_IN_LOOKUP_ENTRY,
    )
    return entry


def _by_raster_href_map(full: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """``by_raster_href`` (issue #41, #36 G4): the raster branch of the
    lookup documents, keyed on every href a client can discover in STAC
    for the record (``raster_lookup_hrefs`` -- an ``items_url``, a
    declared ``overview_href``, and for a time SERIES every ``step_urls``
    value, in addition to the record's own primary href) and valued with
    typed entries (``_raster_lookup_entry``), the same one entry object
    under each of that record's hrefs.

    Only RENDERABLE records appear (``renderable_rasters``, defined below
    with the other raster builders -- the same function
    ``build_raster_manifest`` and ``write_documents``'s TileJSON loop
    read): a record with no preset has no tiles, no TileJSON, no WMTS
    layer and no OGC collection (contracts.md §18), so advertising it
    here would resolve an href to a dead end. It stays visible as the
    catalog index's own ``rasters_unrenderable`` entry, with the reason.

    Built from the manifest's raster records whatever ``--skip-raster``
    did this run, exactly as ``_by_href_map`` is built from tileset
    records whatever ``--skip-styles`` did: such a run carries every
    raster record forward unchanged and leaves the previous build's
    raster documents in place, so the branch stays accurate rather than
    emptying out under a partial build."""
    by_raster_href: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raster_id, record in renderable_rasters(full).items():
        hrefs = raster_lookup_hrefs(record)
        if not hrefs:
            continue
        entry = _raster_lookup_entry(raster_id, record)
        for href in hrefs:
            by_raster_href[href].append(entry)
    return {
        href: sorted(entries, key=lambda entry: entry["id"])
        for href, entries in by_raster_href.items()
    }


def build_lookup(
    full: Mapping[str, Any], gateway: Mapping[str, Any], now_iso: str
) -> dict[str, Any]:
    """``lookup.json``: every tileset present in ``gateway.json`` (any
    status), grouped by publisher archive URL and by original collection,
    plus ``by_raster_href`` -- every renderable raster record, grouped by
    the href a client holds for it (issue #41).

    ``by_raster_href`` is a PARALLEL map rather than extra entries in
    ``by_href`` (issue #41 left the choice open): ``by_href``'s values are
    documented as bare tileset-ID strings and existing clients
    (``portolan-browser``'s ``tileServer.js``) take one and fetch
    ``/vector/{id}/tilejson.json`` from it, so a raster id mixed into that
    map would send every one of them to a 404. A separate key is additive
    -- an old client ignores it, a new one reads it -- and it keeps the
    "which namespace is this id in?" question answered by the document's
    shape instead of by guessing at the value."""
    tilesets = full.get("tilesets", {})
    by_collection: dict[str, list[str]] = defaultdict(list)
    for tileset_id in gateway.get("vector", {}):
        record = tilesets[tileset_id]
        key = f"{record['catalog']}|{record['collection_id']}"
        by_collection[key].append(tileset_id)
    return {
        "schema": 1,
        "generated": now_iso,
        "by_href": _by_href_map(full, gateway),
        "by_raster_href": _by_raster_href_map(full),
        "by_collection": {key: sorted(ids) for key, ids in by_collection.items()},
    }


def href_shard_prefix(href: str) -> str:
    """The ``lookup/{prefix}.json`` shard a client must fetch to resolve
    ``href`` (contracts.md §8, issue #3): the first 2 lowercase hex
    characters of the SHA-256 digest of ``href``'s UTF-8 bytes, taken
    EXACTLY as ``href`` is stored on a tileset record and keyed in
    ``by_href``/``_by_href_map``. A client that already holds a
    ``by_href``/shard key hashes it as received -- no further
    normalization. A client starting from a raw (unresolved) STAC asset
    href must first resolve it against its collection's own href with
    the pinned CPython 3.14 ``urllib.parse.urljoin`` semantics
    (``sync/.python-version``; contracts.md §8 spells out exactly which
    four transformations that applies and why the pinned version
    matters) before hashing; anything else lands on the wrong shard."""
    return hashlib.sha256(href.encode("utf-8")).hexdigest()[:2]


def build_lookup_shards(
    full: Mapping[str, Any], gateway: Mapping[str, Any], now_iso: str
) -> dict[str, dict[str, Any]]:
    """``lookup/{prefix}.json`` for every one of the 256 ``SHARD_PREFIXES``
    (contracts.md §8, issue #3): the same ``by_href`` entries ``lookup.json``
    carries, partitioned by ``href_shard_prefix`` so a client transfers one
    small file to resolve one href instead of the whole index. Every prefix
    gets a document every build, even one with no hrefs at all -- the same
    ``{"schema":1,"generated":…,"by_href":{},"by_raster_href":{}}`` shape,
    never a missing key or a 404. The union of every shard's ``by_href``,
    with no href duplicated across two shards, is exactly ``lookup.json``'s
    own ``by_href`` -- both are built from the same ``_by_href_map`` call
    -- and the same holds for ``by_raster_href`` (issue #41) against
    ``_by_raster_href_map``, sharded by the SAME ``href_shard_prefix`` of
    the SAME kind of key, so one client fetch of one shard resolves either
    kind of href."""
    by_href = _by_href_map(full, gateway)
    by_raster_href = _by_raster_href_map(full)
    shards: dict[str, dict[str, list[str]]] = {prefix: {} for prefix in SHARD_PREFIXES}
    raster_shards: dict[str, dict[str, list[dict[str, Any]]]] = {
        prefix: {} for prefix in SHARD_PREFIXES
    }
    for href, ids in by_href.items():
        shards[href_shard_prefix(href)][href] = ids
    for href, entries in by_raster_href.items():
        raster_shards[href_shard_prefix(href)][href] = entries
    return {
        prefix: {
            "schema": 1,
            "generated": now_iso,
            "by_href": shards[prefix],
            "by_raster_href": raster_shards[prefix],
        }
        for prefix in SHARD_PREFIXES
    }


#: issue #3's own measurement, on the live 7,106-href lookup.json
#: (2026-12): largest shard 1,964 B gzipped -- about 2.1x headroom under
#: this line, crossed around ~15,000 hrefs. A soft guideline, logged so an
#: operator notices well before a client's "fetch one small shard" premise
#: breaks down; never a reason to skip writing the shard (unlike
#: MAX_DOCUMENT_BYTES, which bounds the much larger raw/on-disk size).
MAX_SHARD_GZIPPED_BYTES = 4096


def _shard_gzip_size(doc: Mapping[str, Any]) -> int:
    """The gzip level 9 (matching issue #3's own measurement) byte size a
    client actually transfers for one shard -- what the issue's "largest
    shard below 4 KB gzipped" check is about, distinct from the larger
    raw size ``_write_bounded``/``MAX_DOCUMENT_BYTES`` already bound."""
    return len(gzip.compress(siteio.json_body(doc).encode("utf-8"), compresslevel=9))


# ---------------------------------------------------------------------------
# index.json (contracts.md §8)
# ---------------------------------------------------------------------------


def _eligible_tilesets_by_catalog(full: Mapping[str, Any]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for tileset_id, record in full.get("tilesets", {}).items():
        if record.get("status") in ELIGIBLE_TILESET_STATUSES:
            grouped[record["catalog"]].append(tileset_id)
    return grouped


def build_index(full: Mapping[str, Any], now_iso: str) -> dict[str, Any]:
    grouped = _eligible_tilesets_by_catalog(full)
    catalogs = full.get("catalogs", {})
    catalogs_out = []
    for catalog_id in sorted(catalogs):
        entry = catalogs[catalog_id]
        catalogs_out.append(
            {
                "id": catalog_id,
                "title": sanitize.display_text(
                    entry.get("title") or catalog_id,
                    sanitize.MAX_TITLE_LENGTH,
                    byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
                ),
                "tilesets": len(grouped.get(catalog_id, [])),
                "index": ENDPOINTS["catalog_index"].format(catalog=catalog_id),
                "page": ENDPOINTS["catalog_page"].format(catalog=catalog_id),
            }
        )
    style_results = [s.get("result") for s in full.get("styles", {}).values()]
    return {
        "schema": 1,
        "service": "tiles.portolan-sdi.org",
        "generated": now_iso,
        "counts": {
            "catalogs": len(catalogs_out),
            "tilesets": sum(len(ids) for ids in grouped.values()),
            "styles": len(style_results),
            "styles_published": sum(
                1 for result in style_results if result in _PUBLISHED_STYLE_RESULTS
            ),
        },
        "endpoints": dict(ENDPOINTS),
        "catalogs": catalogs_out,
    }


# ---------------------------------------------------------------------------
# catalogs/{catalog}/index.json (contracts.md §8)
# ---------------------------------------------------------------------------


def _layer_ids(record: Mapping[str, Any]) -> list[str]:
    """Every layer id from the archive's ``vector_layers``, in archive
    order (review fix round 1, item 2) -- the full list, distinct from
    ``default_layers`` (the subset a style shows by default)."""
    vector_layers = record.get("vector_layers") or []
    return [vl["id"] for vl in vector_layers if isinstance(vl, dict) and "id" in vl]


def _build_tileset_style_index(
    catalog_id: str, styles: Mapping[str, Mapping[str, Any]]
) -> dict[str, list[str]]:
    """``{tileset_id: [full style keys]}`` for every *published*
    (``ok``/``ok_with_notes``) style of this catalog, built once from a
    single pass over ``styles`` (review fix round 3, item 3: a per-tileset
    rescan of every style made ``build_catalog_index`` O(tilesets ×
    styles) -- measured by the reviewer at 3.4s for 5,000 tilesets x 5,000
    styles -- so this builds the index exactly once per catalog instead).

    A rejected style is excluded even if its ``tileset_ids`` still names a
    tileset (e.g. it resolved to one that has since become unavailable):
    only a style a client can actually fetch belongs in a tileset's list.
    Keyed by the full style key -- never the bare style id -- because two
    collections in the same catalog commonly both publish a style called
    ``default``; the bare id alone cannot tell them apart (review fix
    round 2, item 3).
    """
    index: dict[str, list[str]] = defaultdict(list)
    for style_key, style_record in styles.items():
        if not style_key.startswith(f"{catalog_id}/"):
            continue
        if style_record.get("result") not in _PUBLISHED_STYLE_RESULTS:
            continue
        for tileset_id in style_record.get("tileset_ids") or []:
            index[tileset_id].append(style_key)
    # The default style first, then by key. Plain alphabetical order put
    # whichever key sorted first at the head, so a collection whose default
    # is named "satellite" or "topo" had a non-default style treated as its
    # default by every reader of this list: the catalog page's preview (it
    # uses entry 0), its style picker, and the paginated browser path.
    #
    # It also matters for the MAX_STYLES_IN_INDEX_ENTRY cut below, which
    # truncates this list: alphabetically, a tileset with more styles than
    # the cap could lose its default altogether. This is the same reasoning
    # styles.py already applies to its own per-collection cap.
    def rank(style_key: str) -> tuple[bool, str]:
        return (not styles[style_key].get("is_default"), style_key)

    return {tileset_id: sorted(keys, key=rank) for tileset_id, keys in index.items()}


def _catalog_tileset_entry(
    tileset_id: str,
    record: Mapping[str, Any],
    *,
    tileset_style_index: Mapping[str, list[str]],
) -> dict[str, Any]:
    header = record["header"]
    layer_ids = _layer_ids(record)
    default_layer_ids = [
        layer_id
        for layer_id in (record.get("default_layers") or [])
        if isinstance(layer_id, str)
    ]
    style_keys = list(tileset_style_index.get(tileset_id, []))
    entry: dict[str, Any] = {
        "id": tileset_id,
        "collection_id": sanitize.cut_to_json_bytes(
            record["collection_id"], MAX_COLLECTION_ID_BYTES_IN_INDEX_ENTRY
        ),
        "title": sanitize.display_text(
            record.get("title") or tileset_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "description": sanitize.display_text(
            record.get("description") or "",
            sanitize.MAX_DESCRIPTION_LENGTH,
            byte_limit=sanitize.MAX_DESCRIPTION_JSON_BYTES,
            preserve_newlines=True,
        ),
        "status": record["status"],
        "kind": record["kind"],
        "minzoom": header["minzoom"],
        "maxzoom": header["maxzoom"],
        "bounds": list(header["bounds"]),
        # review fix round 4, item 1c: at most MAX_LAYERS_IN_INDEX_ENTRY ids
        # each (and each already cut to 200 characters), plus the true total
        # as an integer -- a page needs the count to say "+N more", not the
        # ids themselves, and the full list is in this tileset's TileJSON.
        "layers": sanitize.display_layers(
            layer_ids,
            count_limit=MAX_LAYERS_IN_INDEX_ENTRY,
            total_byte_limit=MAX_LAYERS_BYTES_IN_INDEX_ENTRY,
        ),
        "layer_count": len(layer_ids),
        "default_layers": sanitize.display_layers(
            default_layer_ids,
            count_limit=MAX_LAYERS_IN_INDEX_ENTRY,
            total_byte_limit=MAX_LAYERS_BYTES_IN_INDEX_ENTRY,
        ),
        "default_layer_count": len(default_layer_ids),
        "tilejson_url": tilejson_url(tileset_id),
        "tiles_url": unversioned_tiles_url(tileset_id, record),
        "source_url": record["href"],
        "attribution": sanitize.plain_attribution(record.get("attribution")),
        "license": sanitize.display_text(
            record.get("license") or "",
            sanitize.MAX_LICENSE_LENGTH,
            byte_limit=sanitize.MAX_LICENSE_JSON_BYTES,
        ),
        "styles": sanitize.bounded_id_list(
            style_keys,
            count_limit=MAX_STYLES_IN_INDEX_ENTRY,
            total_byte_limit=MAX_STYLES_BYTES_IN_INDEX_ENTRY,
        ),
        "style_count": len(style_keys),
    }
    # task-15 brief: at most MAX_STYLES_IN_INDEX_ENTRY rendered-tile URLs,
    # one per style already named in `entry["styles"]` (so this can never
    # advertise a style the "styles" list itself dropped), bounded again
    # by written bytes since a URL is far longer than a bare style key. A
    # raster tileset publishes no style record at all (contracts.md §15:
    # its own route serves real bytes directly, never through
    # /rendered/), so `entry["styles"]` -- and this -- is empty for one.
    collection_path_str = collection_path(record["collection_id"])
    entry["rendered_urls"] = sanitize.bounded_url_dict(
        [
            (style_key.rsplit("/", 1)[-1], rendered_tile_url(
                record["catalog"], collection_path_str, style_key.rsplit("/", 1)[-1]
            ))
            for style_key in entry["styles"]
        ],
        count_limit=MAX_STYLES_IN_INDEX_ENTRY,
        total_byte_limit=MAX_RENDERED_URLS_BYTES_IN_INDEX_ENTRY,
    )
    # pages-brief part 2: an OPTIONAL deep link to this tileset's collection
    # in Portolan Browser, omitted entirely (never written as null) when
    # collection_href is missing or fails the URL-safety check.
    link = browser_url(record.get("collection_href"))
    if link is not None:
        entry["browser_url"] = link
    return entry


def _catalog_style_entry(
    style_key: str, catalog_id: str, style_record: Mapping[str, Any]
) -> dict[str, Any] | None:
    parts = style_key.split("/")
    if not parts or parts[0] != catalog_id or len(parts) < 2:
        return None
    style_id = parts[-1]
    collection_path_part = "/".join(parts[1:-1])
    tileset_ids = sorted(style_record.get("tileset_ids") or [])
    entry: dict[str, Any] = {
        "key": style_key,
        "id": style_id,
        "collection_path": collection_path_part,
        "title": sanitize.display_text(
            style_record.get("title") or style_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "is_default": bool(style_record.get("is_default")),
        "result": style_record.get("result"),
        "notes": sanitize.display_notes(style_record.get("notes")),
        "source_url": style_record.get("source_href"),
        "tileset_ids": sanitize.bounded_id_list(
            tileset_ids,
            count_limit=MAX_TILESET_IDS_IN_STYLE_ENTRY,
            total_byte_limit=MAX_TILESET_IDS_BYTES_IN_STYLE_ENTRY,
        ),
        "tileset_id_count": len(tileset_ids),
    }
    if entry["result"] in _PUBLISHED_STYLE_RESULTS:
        if not collection_path_part:
            # ids.collection_path never returns "" (contracts.md §1's
            # dot-only/empty-segment fallback), so a style key reaching
            # here always has a real collection-path segment; this is a
            # defensive raise, not a silent /styles/{catalog}/{id}.json
            # URL pointing at a route that doesn't exist (review fix
            # round 1, item 5).
            raise ValueError(f"style key {style_key!r} has no collection path segment")
        entry["url"] = f"{PUBLIC_BASE}/styles/{catalog_id}/{collection_path_part}/{style_id}.json"
    return entry


def build_catalog_index(catalog_id: str, full: Mapping[str, Any]) -> dict[str, Any]:
    """``catalogs/{catalog}/index.json``: every tileset and style of the
    catalog (contracts.md §8). Only ``ok``/``degraded`` tilesets are listed
    (task-6 decisions); styles are listed regardless of result, including
    rejected ones, so their notes stay visible.

    No ``generated`` field: unlike ``index.json`` and ``lookup.json``, a
    catalog index changes only when the catalog itself changes (task-6
    decisions -- otherwise every catalog's document would re-upload every
    night along with the manifests)."""
    catalog_entry = full.get("catalogs", {}).get(catalog_id, {})
    styles = full.get("styles", {})
    tileset_style_index = _build_tileset_style_index(catalog_id, styles)

    tilesets_out = [
        _catalog_tileset_entry(tileset_id, record, tileset_style_index=tileset_style_index)
        for tileset_id, record in sorted(full.get("tilesets", {}).items())
        if record["catalog"] == catalog_id and record["status"] in ELIGIBLE_TILESET_STATUSES
    ]

    styles_out = []
    for style_key, style_record in sorted(styles.items()):
        entry = _catalog_style_entry(style_key, catalog_id, style_record)
        if entry is not None:
            styles_out.append(entry)

    # task-15 brief / contracts.md §6/§18: this catalog's own raster
    # records, split into renderable (at least one preset) and
    # unrenderable (none -- the missing-field reason is shown instead).
    catalog_rasters = {
        raster_id: record
        for raster_id, record in sorted((full.get("rasters") or {}).items())
        if isinstance(record, Mapping) and record.get("catalog") == catalog_id
    }
    rasters_renderable = [
        _catalog_raster_entry(raster_id, record)
        for raster_id, record in catalog_rasters.items()
        if record.get("presets")
    ]
    rasters_unrenderable = [
        _catalog_raster_unrenderable_entry(raster_id, record)
        for raster_id, record in catalog_rasters.items()
        if not record.get("presets")
    ]

    doc: dict[str, Any] = {
        "schema": 1,
        "catalog": catalog_id,
        "title": sanitize.display_text(
            catalog_entry.get("title") or catalog_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "catalog_url": catalog_entry.get("catalog_url"),
        "stac_valid": catalog_entry.get("stac_valid"),
        # task-15 brief: the catalog-level WMTS/OGC entry points.
        "wmts_url": wmts_capabilities_url(catalog_id),
        "ogc_url": ogc_landing_url(catalog_id),
        "tilesets": tilesets_out,
        # contracts.md §8 / task-13 brief C3: at most 500 style entries,
        # with the true total beside them so the page and ``site.js`` can
        # both say "and N more" from the same number.
        "styles": styles_out[:MAX_STYLES_IN_CATALOG_INDEX],
        "style_count": len(styles_out),
        # task-15 brief: bounded the same way styles/layers are -- count
        # and total written bytes, whichever comes first (contracts.md §8).
        "rasters": _bounded_json_list(
            rasters_renderable,
            count_limit=MAX_RASTERS_IN_INDEX,
            total_byte_limit=MAX_RASTERS_BYTES_IN_INDEX,
        ),
        "rasters_unrenderable": _bounded_json_list(
            rasters_unrenderable,
            count_limit=MAX_RASTERS_UNRENDERABLE_IN_INDEX,
            total_byte_limit=MAX_RASTERS_UNRENDERABLE_BYTES_IN_INDEX,
        ),
    }
    # pages-brief part 2: same OPTIONAL deep link as a tileset entry's, for
    # the catalog itself, built from its own catalog_url.
    link = browser_url(catalog_entry.get("catalog_url"))
    if link is not None:
        doc["browser_url"] = link
    return doc


# ---------------------------------------------------------------------------
# errors/404.json (contracts.md §8)
# ---------------------------------------------------------------------------


def errors_404() -> dict[str, str]:
    return {"error": "not found"}


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------


#: Review fix round 4: the last line of defence on the *output* side. Every
#: other bound in this package is on an input; this one holds whatever
#: happens upstream -- a bug here, a manifest left by an older build, a
#: shape nobody anticipated. A public JSON document larger than this is not
#: written at all; the run records a warning naming the document and its
#: size and carries on (a catalog index gets a truncated stand-in instead,
#: so the page's "see index.json" links still resolve).
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024

#: ``lookup.json`` and ``index.json`` are the documents a client needs
#: to find anything at all, and ``manifest/raster.json`` is what the
#: raster-data Lambda needs to answer at all; ``publish.py --delete``
#: removes from the bucket whatever this run did not write -- so refusing
#: to write one for its size would delete it from production (review fix
#: round 5, ruling 6: the reviewer measured ``lookup.json`` at 15,196,029
#: bytes for 5,002 tilesets with 2,048-character hrefs, i.e. gone; the
#: 2026-12-30 outage: ``manifest/raster.json`` at 21,882,885 bytes was
#: skipped, deleted, and every ``/raster`` request 502ed). They are exempt from
#: ``MAX_DOCUMENT_BYTES`` and bounded by this far higher hard limit instead;
#: past it the documents step raises and the build stops, having written
#: nothing, rather than publishing a site missing its index.
MAX_CRITICAL_DOCUMENT_BYTES = 64 * 1024 * 1024


class DocumentTooLargeError(RuntimeError):
    """A document that must always be written is past the hard limit
    (``MAX_CRITICAL_DOCUMENT_BYTES``). The documents step raises this
    before writing anything, so a partial site is never published."""


@dataclass(frozen=True, slots=True)
class DocumentsWritten:
    """What ``write_documents`` did: the site-bucket keys it wrote, any
    run-level warnings (a document refused for its size, or truncated),
    and the keys it INTENDED to write but could not (contracts.md §6
    ``"skipped"``, fix round 2 M2) -- a guarded per-item failure, not a
    document refused for its size (that is bounded and reported
    separately, never a crash).

    ``incomplete_compat_catalogs`` (task-15 review round 2, F2):
    ``{"wmts": [...], "ogc": [...]}``, the catalogs (per family) whose
    compat-document BUILD -- not a single key's write -- raised and was
    caught this run. There is no exact previously-written key list for a
    BUILD failure to name in ``skipped``, so it is named by catalog here
    instead; ``cli.py`` carries this into
    ``full["incomplete_compat_catalogs"]``, which ``publish.py`` reads to
    keep that catalog's whole ``wmts/``/``ogc/`` key prefix out of
    deletion candidates, the same way ``skipped`` already protects an
    exact key."""

    keys: list[str]
    warnings: list[str]
    skipped: list[str] = field(default_factory=list)
    incomplete_compat_catalogs: dict[str, list[str]] = field(
        default_factory=lambda: {"wmts": [], "ogc": []}
    )


#: How much indentation one entry of the ``tilesets``/``styles`` array
#: gains from its place in the document: the array is a member of the root
#: object (indent 2) and its elements sit one level deeper again (indent 4),
#: so every line of an entry encoded on its own is prefixed by four spaces.
_ENTRY_INDENT = 4


def _entry_cost(entry: Any) -> int:
    """An upper bound on the bytes one list entry adds to a document
    ``siteio.json_body`` encodes: its own indented encoding, plus the
    indentation every one of its lines gains from its place in the
    document, plus its separating comma and newline."""
    encoded = siteio.json_body(entry)
    return len(encoded.encode("utf-8")) + _ENTRY_INDENT * (encoded.count("\n") + 1) + 2


def _fit_entries(entries: list[Any], remaining: int) -> tuple[list[Any], int]:
    """As many leading ``entries`` as ``remaining`` bytes allow, in order,
    and what is left of the allowance afterwards."""
    kept: list[Any] = []
    for entry in entries:
        cost = _entry_cost(entry)
        if cost > remaining:
            break
        remaining -= cost
        kept.append(entry)
    return kept, remaining


def truncated_catalog_index(doc: Mapping[str, Any], *, limit: int = MAX_DOCUMENT_BYTES) -> dict:
    """A stand-in for a catalog index that does not fit in ``limit`` bytes:
    the same document with only as many leading ``tilesets`` (then
    ``styles``) entries as fit, ``"truncated": true``, and the true totals
    as ``tileset_count``/``style_count``."""
    base = {key: value for key, value in doc.items() if key not in ("tilesets", "styles")}
    tilesets = list(doc.get("tilesets") or [])
    styles = list(doc.get("styles") or [])
    base["truncated"] = True
    # The counts the full document already carries are the TRUE totals (the
    # ``styles`` list it holds is itself capped at 500, task-13 brief C3),
    # so they are preserved rather than recomputed from the capped lists.
    base["tileset_count"] = doc.get("tileset_count", len(tilesets))
    base["style_count"] = doc.get("style_count", len(styles))
    base["tilesets"] = []
    base["styles"] = []
    remaining = limit - len(siteio.json_body(base).encode("utf-8"))
    kept_tilesets, remaining = _fit_entries(tilesets, remaining)
    kept_styles, _remaining = _fit_entries(styles, remaining)
    base["tilesets"] = kept_tilesets
    base["styles"] = kept_styles
    # ``_entry_cost`` is an upper bound, so this loop is not expected to
    # run; it is here so that a wrong bound could only ever cost a few
    # entries, never a document over the limit. (In review fix round 4 it
    # did run, and caught exactly that: the first version of _entry_cost
    # allowed two spaces of nesting indentation where an array element in
    # the root object gains four.)
    while len(siteio.json_body(base).encode("utf-8")) > limit and (
        base["styles"] or base["tilesets"]
    ):
        (base["styles"] or base["tilesets"]).pop()
    return base


def _write_bounded(
    out_dir: Path,
    key: str,
    doc: Any,
    *,
    keys: list[str],
    warnings: list[str],
    compact: bool = False,
) -> bool:
    """Write ``doc`` unless it would exceed ``MAX_DOCUMENT_BYTES``. Returns
    whether it was written; a refusal is a warning, never an exception.

    ``compact`` (task-17 brief): use ``siteio.compact_json_body`` instead
    of the usual pretty-printed ``json_body`` -- for a mosaic.json, whose
    size is dominated by a large array of small integers (measured live:
    up to ~1.7x over ``MAX_DOCUMENT_BYTES`` pretty-printed, comfortably
    under it compact) and which no human is meant to read directly. Every
    other caller of this function leaves it ``False`` -- this is never a
    change to the cap itself, only to which serializer's byte count is
    checked against it."""
    body = siteio.compact_json_body(doc) if compact else siteio.json_body(doc)
    size = len(body.encode("utf-8"))
    if size > MAX_DOCUMENT_BYTES:
        warnings.append(
            f"{key} not written: {size} bytes exceeds the {MAX_DOCUMENT_BYTES}-byte "
            f"per-document limit"
        )
        return False
    siteio.write_site_file(out_dir, key, body)
    keys.append(key)
    return True


def catalog_index_document(
    catalog_id: str, full: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """The catalog index exactly as it will be written: the full document
    when it fits in ``MAX_DOCUMENT_BYTES``, else the truncated stand-in,
    with a warning describing what was cut.

    ``pages.py`` builds its page from this same function (review fix round
    5, ruling 5) rather than from ``full`` directly, so a truncated index
    and the page that links to it can never disagree about how many
    tilesets there are -- previously the page paginated over tilesets the
    index no longer listed, leaving them unreachable with no indication.
    It is a pure function of ``(catalog_id, full)``, so both callers get the
    identical document."""
    doc = build_catalog_index(catalog_id, full)
    body_size = len(siteio.json_body(doc).encode("utf-8"))
    if body_size <= MAX_DOCUMENT_BYTES:
        return doc, None
    truncated = truncated_catalog_index(doc, limit=MAX_DOCUMENT_BYTES)
    warning = (
        f"catalogs/{catalog_id}/index.json is {body_size} bytes, over the "
        f"{MAX_DOCUMENT_BYTES}-byte per-document limit; wrote a truncated index "
        f"({len(truncated['tilesets'])} of {truncated['tileset_count']} tilesets, "
        f"{len(truncated['styles'])} of {truncated['style_count']} styles)"
    )
    return truncated, warning


def _write_critical(out_dir: Path, key: str, doc: Any, *, keys: list[str]) -> None:
    """Write a document that must always exist (``lookup.json``,
    ``index.json``), exempt from ``MAX_DOCUMENT_BYTES``. Past
    ``MAX_CRITICAL_DOCUMENT_BYTES`` it raises ``DocumentTooLargeError``
    instead of writing anything."""
    body = siteio.json_body(doc)
    size = len(body.encode("utf-8"))
    if size > MAX_CRITICAL_DOCUMENT_BYTES:
        raise DocumentTooLargeError(
            f"{key} is {size} bytes, over the {MAX_CRITICAL_DOCUMENT_BYTES}-byte hard "
            "limit for a document that must always be written; nothing was written "
            "this step. The output tree is incomplete and must not be published."
        )
    siteio.write_site_file(out_dir, key, body)
    keys.append(key)


# ---------------------------------------------------------------------------
# Raster documents: manifest/raster.json, per-preset TileJSON, and the
# catalog index's rasters/rasters_unrenderable arrays (contracts.md §18,
# task-15 brief).
# ---------------------------------------------------------------------------

#: contracts.md §18's compact preset key map -- exhaustive, in the order
#: the contract lists them: "i" bidx, "r" rescale, "m" colormap, "n"
#: colormap_name, "d" nodata, "s" resampling, "e" sel, "f" color_formula
#: (task-10 brief, appended last).
_COMPACT_PRESET_KEYS: tuple[tuple[str, str], ...] = (
    ("bidx", "i"),
    ("rescale", "r"),
    ("colormap", "m"),
    ("colormap_name", "n"),
    ("nodata", "d"),
    ("resampling", "s"),
    ("sel", "e"),
    ("color_formula", "f"),
)


def _is_empty_preset_value(value: Any) -> bool:
    """contracts.md §18: "a key with an empty/null value is omitted
    rather than written null". ``None`` and an empty list/dict/string are
    empty; a falsy-but-real value (e.g. ``nodata: 0``) is NOT -- only
    ``len() == 0`` counts, never Python truthiness, so a real nodata of 0
    is kept rather than mistaken for "unset"."""
    if value is None:
        return True
    if isinstance(value, (list, dict, str)):
        return len(value) == 0
    return False


def compact_preset(preset: Mapping[str, Any]) -> dict[str, Any]:
    """One preset, compacted to contracts.md §18's single-letter keys.

    CRITICAL (carried forward from Task 4's review): the result must
    NEVER be truthy-checked by a caller. An all-defaults preset (no
    ``bidx``/``rescale``/``colormap``/.../``sel`` set at all -- e.g. a
    Zarr ``natural`` preset, which per Task 4's C2 ruling never carries
    ``bidx``) compacts to ``{}``, and ``{}`` is a VALID, renderable
    compact preset -- the all-defaults natural render, Italy's only
    preset. ``if compact_preset(preset): ...`` would silently drop it;
    every caller in this module instead always includes the key this
    returns for, regardless of whether the value is empty."""
    out: dict[str, Any] = {}
    for full_key, short_key in _COMPACT_PRESET_KEYS:
        value = preset.get(full_key)
        if _is_empty_preset_value(value):
            continue
        out[short_key] = value
    return out


def _compact_overview(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """contracts.md §18's compact ``"o"`` sub-object -- a ``cog-mosaic``
    record's below-``minzoom`` overview fallback (#36 G3) -- or ``None``
    for every record that has none (every COG and Zarr record, and every
    mosaic whose collection carries no usable ``overview``-role COG).

    ``{"u": the overview COG's URL, "z": the zoom the engine switches
    from the overview to the item mosaic at (the mosaic index's own
    floor), "p": the compact preset to render the overview with instead
    of the request's own}``. ``"p"`` is omitted when the record's own
    presets apply to the overview unchanged -- ``manifest.
    _attach_mosaic_overviews`` decides that from the two probes, never
    the engine at request time.

    ``"s"`` (issue #108) is a STEPPED mosaic's per-step map, step label
    -> that step's OWN overview URL, for every non-default step the
    build resolved and probed one for. ``"u"`` stays the DEFAULT step's,
    which is what a step-less request renders (R10(a)), and ``"z"``/
    ``"p"`` stay shared across steps. Omitted entirely -- never
    ``{}`` -- when there is no such step, the same presence-gated rule
    ``"p"`` and ``"t"`` follow; a non-default step with no entry answers
    R10(b)'s 204 rather than the default step's pixels."""
    href = record.get("overview_href")
    if not isinstance(href, str) or not href:
        return None
    switch_zoom = record.get("mosaic_minzoom")
    if not isinstance(switch_zoom, int) or isinstance(switch_zoom, bool):
        return None
    out: dict[str, Any] = {"u": href, "z": switch_zoom}
    preset = record.get("overview_preset")
    if isinstance(preset, Mapping):
        out["p"] = compact_preset(preset)
    step_hrefs = record.get("step_overview_hrefs")
    if isinstance(step_hrefs, Mapping):
        per_step = {
            step: href
            for step, href in step_hrefs.items()
            if isinstance(step, str) and isinstance(href, str) and href
        }
        if per_step:
            out["s"] = per_step
    return out


def _compact_raster_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """One full.json raster record, compacted to contracts.md §18's
    ``manifest/raster.json`` shape. Every preset in ``record["presets"]``
    is written to ``"p"`` -- including one whose own ``compact_preset``
    is ``{}`` (see that function's docstring); only the record's PRESETS
    MAPPING being empty excludes the whole record, and that is the
    caller's job (``renderable_rasters``), not this function's.

    ``"t"`` is the record's compact time axis -- ``{"s": steps, "d":
    default_step}``, plus ``"m": step_urls`` only for a time SERIES --
    and is omitted entirely from a record with no time axis (``steps``
    is ``None``/empty), exactly as ``"o"`` is omitted from a record with
    no overview fallback.

    ``"a"`` is ``record["asset_key"]`` verbatim (task-7 brief): already
    polymorphic by the time it gets here -- a bare ``str`` for the single
    key every pre-band-group mosaic has, an ordered ``list[str]`` for a
    band group (``rasters.mosaic_record``) -- so no branch is needed
    here; the ``if asset_key:`` guard below is truthy for either a
    non-empty string or a non-empty list alike."""
    out: dict[str, Any] = {
        "u": record["read_url"],
        "k": record["kind"],
    }
    asset_key = record.get("asset_key")
    if asset_key:
        out["a"] = asset_key
    variable = record.get("variable")
    if variable:
        out["v"] = variable
    crs = record.get("crs")
    if crs:
        out["c"] = crs
    bounds = record.get("bounds")
    if bounds:
        out["b"] = list(bounds)
    out["z"] = [record["minzoom"], record["maxzoom"]]
    overview = _compact_overview(record)
    if overview is not None:
        out["o"] = overview
    levels = record.get("levels")
    if levels:
        out["l"] = [dict(level) for level in levels]
    steps = record.get("steps")
    if steps:
        time_axis: dict[str, Any] = {"s": list(steps), "d": record.get("default_step")}
        step_urls = record.get("step_urls")
        if step_urls:
            time_axis["m"] = dict(step_urls)
        out["t"] = time_axis
    out["p"] = {
        preset_id: compact_preset(preset)
        for preset_id, preset in sorted((record.get("presets") or {}).items())
    }
    return out


def renderable_rasters(full: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Every raster record of ``full["rasters"]`` with at least one preset
    (contracts.md §6/§18: "a raster record with no preset ... is excluded
    from /raster, WMTS, OGC and TileJSON"), sorted by raster ID.
    ``build_raster_manifest`` and the per-preset TileJSON writer in
    ``write_documents`` both read this, so they can never disagree about
    which records are servable."""
    rasters = full.get("rasters")
    if not isinstance(rasters, Mapping):
        return {}
    return {
        raster_id: record
        for raster_id, record in sorted(rasters.items())
        if isinstance(record, Mapping) and record.get("presets")
    }


def build_raster_manifest(
    full: Mapping[str, Any], now_iso: str, *, warnings: list[str] | None = None
) -> dict[str, Any]:
    """``manifest/raster.json`` (contracts.md §18): the private, compact
    runtime manifest raster-data loads at cold start -- never routed by
    the edge, exactly like ``manifest/gateway.json``. Written whole,
    all-or-nothing, like ``gateway.json`` (one bounded write -- see
    ``write_documents``).

    ``warnings`` (contracts.md §8: "one raster record with a write error
    costs only its own document"): one malformed record -- missing
    ``minzoom``/``maxzoom``/``read_url``/``kind``, or any other shape
    error -- is skipped and reported here, rather than raising and
    aborting the whole document. ``write_documents`` always passes its
    own warnings list; a caller that passes none still gets a document
    with that one record silently excluded, never a crash."""
    collected = warnings if warnings is not None else []
    rasters_out: dict[str, dict[str, Any]] = {}
    for raster_id, record in renderable_rasters(full).items():
        try:
            compacted = _compact_raster_record(record)
            compacted_bytes = len(json.dumps(compacted).encode("utf-8"))
            if compacted_bytes > MAX_RASTER_RECORD_BYTES:
                collected.append(
                    f"raster {raster_id!r}: compact manifest record is "
                    f"{compacted_bytes} bytes, over the {MAX_RASTER_RECORD_BYTES}-byte "
                    "per-record cap (first live sync: oversized colormaps made the "
                    "whole manifest unwritable); skipped. This is an assertion that is "
                    "never expected to fire: trim_raster_time_axes already trimmed or "
                    "REMOVED every over-cap record from full['rasters'], so reaching "
                    "here means this document was built from an untrimmed full.json "
                    "and the other writers may be advertising this record"
                )
                continue
            rasters_out[raster_id] = compacted
        except Exception as exc:  # noqa: BLE001 - one bad record costs only itself
            collected.append(
                f"raster {raster_id!r}: could not be written to manifest/raster.json "
                f"({type(exc).__name__}: {exc}); skipped"
            )
    return {"schema": 1, "generated": now_iso, "rasters": rasters_out}


#: contracts.md §18: web-mercator's own full extent -- the TileJSON
#: ``bounds``/``center`` fallback for a raster record that carries no
#: ``bounds`` of its own (today, every COG record: ``rasters._build_record``
#: always leaves a COG's ``bounds`` ``None`` -- a known gap flagged by
#: Task 3's own report, not invented around here).
#: One compact manifest record's byte budget (contracts.md §8's "one bad
#: record costs only itself", applied to size): a record over this is
#: trimmed, and failing that removed from ``full["rasters"]`` altogether
#: (``trim_raster_time_axes``), rather than ever making
#: manifest/raster.json itself unwritable against documents.py's 8 MiB
#: per-document limit -- or being skipped from that manifest alone while
#: the other writers go on advertising it.
MAX_RASTER_RECORD_BYTES = 65_536

DEFAULT_RASTER_BOUNDS = (-180.0, -85.05112878, 180.0, 85.05112878)


def trim_raster_time_axes(
    rasters: MutableMapping[str, Any], *, warnings: list[str] | None = None
) -> None:
    """Ruling R14, applied IN PLACE to ``full["rasters"]``: shorten any
    record whose COMPACT form (``_compact_raster_record``) would exceed
    ``MAX_RASTER_RECORD_BYTES`` until it fits, by dropping steps from the
    OLDEST end of its time axis -- and REMOVE any renderable record that
    is still over the cap once there is nothing left to trim.

    Why here and not in ``build_raster_manifest``: a record over that cap
    used to be skipped from ``manifest/raster.json`` alone, while the FULL
    record it was compacted from stayed in ``full.json`` -- so TileJSON
    (``build_raster_tilejson``), WMTS (§15) and OGC (§16) all went on
    advertising a record, and a whole step axis, the engine had never
    loaded. That is advertise-then-404, the design's core taboo. Trimming
    the full record, before any document is written from it, keeps every
    reader looking at one axis.

    A long-href time SERIES is the shape that reaches the cap: its
    ``step_urls`` map carries one publisher URL per step, so ~300 hrefs of
    ~200 characters is already past 64 KiB. Trimming from the oldest end
    is what keeps the record coherent: ``default_step`` is the NEWEST step
    (§6), so it -- and ``read_url``, which names it -- never move, and
    ``step_urls`` is trimmed in lockstep with ``steps`` so that everything
    still advertised is still servable.

    One step is never dropped: an axis of one is left alone even if it
    still does not fit, because the record's own ``read_url`` names it.

    **What happens when trimming cannot close the gap** (review of PR #93,
    finding 2). An over-cap record need not be step-driven at all: an
    oversized classification colormap in ``presets`` is the documented
    live cause, and a single-step record cannot be shortened either. Such
    a record used to be left in ``full["rasters"]`` and skipped by
    ``build_raster_manifest`` alone -- the same advertise-then-404 this
    ruling exists to remove, only persistent: TileJSON, WMTS and OGC kept
    advertising a record the engine's manifest never carried. So it is
    REMOVED from ``full["rasters"]`` here, in this one pass, before any
    document is written from it, with one warning naming the record and
    its byte size. ``build_raster_manifest``'s own cap check then becomes a
    pure assertion -- it can no longer be reached.

    The trim loop stops when trimming cannot help: at one remaining step,
    or -- the belt-and-braces case -- when an iteration fails to reduce
    the serialized size at all. Be honest about what that buys: the
    compact form really does shrink by a few bytes per label while steps
    remain, so a colormap-bloated MULTI-step record is still ground down
    to one step before it is removed. What the removal fixes is the
    outcome, not the grinding: the record goes whole, with whatever axis
    it has left, instead of staying half-advertised.

    A removed record gets the removal warning ALONE, never the "every
    step still advertised is still servable" one, which would be false of
    a record nothing advertises; a KEPT record that lost steps always gets
    that one, whether or not it ended up under the cap.

    Only a RENDERABLE record (one with presets, ``renderable_rasters``) is
    ever removed: a record with no preset is already excluded from
    /raster, WMTS, OGC and TileJSON by §6/§18, and the catalog index's
    ``rasters_unrenderable`` array still has to name it and why.

    ``step_mosaics`` is popped in lockstep with ``steps`` too (P3-d): a
    dropped step's whole per-step document tree would otherwise still be
    built and published every run, unreachable -- the engine refuses any
    step absent from the manifest's own axis.

    ``step_overview_hrefs`` is trimmed in lockstep as well (review of
    PR #117), and for a sharper reason than tidiness: it is the ONE
    per-step map whose entries are pure compact-record WEIGHT. Leaving a
    dropped step's ``o.s`` href behind means the loop sheds the label it
    can see while keeping the ~100-200-byte URL it cannot, so a wide
    axis of long hrefs grinds every step off the record and is STILL
    over the cap -- trimming the axis to nothing and then removing the
    record outright, for bytes no reader could ever have requested."""
    collected = warnings if warnings is not None else []

    def _compact_size(record: Mapping[str, Any]) -> int | None:
        """``None`` when the compact form cannot be built at all -- a
        malformed record is ``build_raster_manifest``'s own warning to
        make, once, rather than this function's to make twice."""
        try:
            return len(json.dumps(_compact_raster_record(record)).encode("utf-8"))
        except Exception:  # noqa: BLE001 - see above.
            return None

    for raster_id, record in sorted(rasters.items()):
        if not isinstance(record, MutableMapping):
            continue
        dropped = 0
        size = _compact_size(record)
        while size is not None and size > MAX_RASTER_RECORD_BYTES:
            steps = list(record.get("steps") or ())
            if len(steps) <= 1:
                break
            oldest = steps.pop(0)
            record["steps"] = steps
            step_urls = record.get("step_urls")
            if isinstance(step_urls, Mapping):
                record["step_urls"] = {
                    label: url for label, url in step_urls.items() if label != oldest
                }
            step_mosaics = record.get("step_mosaics")
            if isinstance(step_mosaics, Mapping):
                record["step_mosaics"] = {
                    label: payload
                    for label, payload in step_mosaics.items()
                    if label != oldest
                }
            step_overviews = record.get("step_overview_hrefs")
            if isinstance(step_overviews, Mapping):
                record["step_overview_hrefs"] = {
                    label: href for label, href in step_overviews.items() if label != oldest
                }
            dropped += 1
            after = _compact_size(record)
            if after is not None and after >= size:
                # Dropping a step bought literally nothing, so nothing
                # more is to be had from this axis. Rare: a label always
                # costs a few bytes while steps remain, so in practice the
                # loop stops at one step instead (see the docstring).
                size = after
                break
            size = after
        # A record is KEPT when it now fits, when its compact form could
        # not be measured at all, or when it has no preset -- the last
        # because nothing advertises a preset-less record anyway, while
        # the catalog index's ``rasters_unrenderable`` array still has to
        # name it and why.
        kept_record = (
            size is None
            or size <= MAX_RASTER_RECORD_BYTES
            or not record.get("presets")
        )
        if kept_record:
            # One warning per record: a kept record that lost steps says
            # so, whether or not it ended up under the cap -- dropping
            # steps silently would be the same unrecorded mutation this
            # ruling exists to stop.
            if dropped:
                kept = list(record.get("steps") or ())
                collected.append(
                    f"raster {raster_id!r}: its compact manifest record exceeded the "
                    f"{MAX_RASTER_RECORD_BYTES}-byte per-record cap, so the {dropped} "
                    f"oldest step(s) of its time axis were dropped (oldest step served "
                    f"now: {kept[0]!r} of {len(kept)}); every step still advertised is "
                    "still servable"
                )
            continue
        rasters.pop(raster_id, None)
        collected.append(
            f"raster {raster_id!r}: its compact manifest record is still {size} bytes "
            f"after step-trimming ({dropped} oldest step(s) dropped), over the "
            f"{MAX_RASTER_RECORD_BYTES}-byte per-record cap, so the whole record is "
            "removed -- full.json, its TileJSONs, WMTS and OGC stop advertising it "
            "together with manifest/raster.json, rather than advertising what the "
            "engine cannot load"
        )


def _raster_center(bounds: Sequence[float], minzoom: int, maxzoom: int) -> list[float]:
    lon = (bounds[0] + bounds[2]) / 2
    lat = (bounds[1] + bounds[3]) / 2
    zoom = (minzoom + maxzoom) / 2
    return [lon, lat, zoom]


def build_raster_tilejson(
    raster_id: str, preset_id: str, record: Mapping[str, Any]
) -> dict[str, Any]:
    """TileJSON for one raster record's one preset (contracts.md §2/§8/§18):
    ``raster/{raster_id}/{preset}/tilejson.json`` -- static and
    unversioned (a raster preset has no version token to go stale, unlike
    a vector tileset's own TileJSON, §8 PR #19 ruling B). ``tiles[]`` is
    built from ``raster_tile_url`` -- ``PUBLIC_BASE`` only, never a
    ``lambda-url`` hostname anywhere in this document.

    ``tileSize: 256`` states §17's fixed tile size in the one document a
    MapLibre ``{type: "raster"}`` source is built from -- a raster source
    needs it, a vector one has no such field.

    ``portolan:source`` (issue #41) is the href-lookup round trip closed
    from the other end: the same string ``raster_lookup_href`` keys this
    record under in ``by_raster_href`` (the COG/Zarr asset URL, or a
    mosaic's item-mirror URL), so a client that resolved an href to this
    document can confirm it landed on the record it meant, and one that
    arrived by any other route can recover the publisher URL the service
    read -- exactly what the key means on a vector tileset's own TileJSON
    (§8). Omitted entirely, never written ``null``, for a record with no
    such href.

    ``steps``/``default_step`` are carried, in that order, only when the
    record has a time axis (``record["steps"]`` truthy) -- the whole step
    list in one document is what makes animating through steps one fetch
    instead of N, and is why no per-step TileJSON route exists: that
    route would land in the shared edge function, which has 17 B of
    headroom (task-5 brief)."""
    minzoom = record["minzoom"]
    maxzoom = record["maxzoom"]
    bounds = list(record.get("bounds") or DEFAULT_RASTER_BOUNDS)
    doc = {
        "tilejson": "3.0.0",
        "name": record.get("title") or raster_id,
        "tiles": [raster_tile_url(raster_id, preset_id)],
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "bounds": bounds,
        "center": _raster_center(bounds, minzoom, maxzoom),
        "tileSize": 256,
        "attribution": sanitize.plain_attribution(record.get("attribution")),
        "scheme": "xyz",
    }
    source = raster_lookup_href(record)
    if source is not None:
        doc["portolan:source"] = source
    steps = record.get("steps")
    if steps:
        doc["steps"] = list(steps)
        doc["default_step"] = record.get("default_step")
    return doc


#: task-15 brief: a catalog index's own "rasters"/"rasters_unrenderable"
#: arrays are bounded the same way "styles" is (contracts.md §8) -- count
#: and total written bytes, whichever comes first. Task 3's own per-
#: catalog cap (``rasters.MAX_RASTERS_PER_CATALOG``, 1,000) already bounds
#: how many raster records one catalog can ever have at all.
MAX_RASTERS_IN_INDEX = 500
MAX_RASTERS_BYTES_IN_INDEX = 64_000
MAX_RASTERS_UNRENDERABLE_IN_INDEX = 500
MAX_RASTERS_UNRENDERABLE_BYTES_IN_INDEX = 64_000

#: How many preset ids one catalog-index raster entry's own "presets"
#: list carries (mirrors ``presets.MAX_PRESETS_PER_RASTER``, 24, with
#: headroom -- this module does not import ``presets.py`` to avoid a
#: dependency a pure document builder does not otherwise need).
MAX_PRESET_IDS_IN_RASTER_ENTRY = 50
MAX_PRESET_IDS_BYTES_IN_RASTER_ENTRY = 4_096

#: How many asset keys a catalog-index raster entry's ``assets`` list
#: carries. A band group is a handful of keys by construction
#: (``mosaics.band_group_segment``) and a plain record has exactly one, so
#: this is a ceiling against a malformed record rather than a budget any
#: real one approaches.
MAX_ASSET_KEYS_IN_RASTER_ENTRY = 16
MAX_ASSET_KEYS_BYTES_IN_RASTER_ENTRY = 1_024


def _raster_entry_assets(record: Mapping[str, Any]) -> list[str]:
    """Which part of its collection a raster record renders, as a list of
    one or more keys: a COG's ``asset_key`` (a band GROUP is already a list
    of them -- ``mosaics.band_group_segment``'s own input), else a Zarr
    record's ``variable``, which is the same answer for a store as an asset
    key is for a collection of files (§18).

    Why this is on the entry at all: every raster record of one collection
    inherits that collection's title verbatim
    (``rasters.candidates``), so a collection published as several band
    records -- the Sentinel-2 quarterly mosaics publish a natural-colour
    group and a single blue band -- read IDENTICALLY wherever that title is
    shown, and only the preset id distinguished them. The asset keys are
    the one field that says which is which, and they come from the
    publisher's own STAC rather than from any band-name table of ours:
    `B04` is red on Sentinel-2 and near-infrared on Landsat, so a
    hardcoded map from key to colour would be wrong on some sensor.

    Always a list, so a client needs no type check, and empty when the
    record names neither -- the caller then writes no ``assets`` member at
    all, the way it writes no ``temporal`` member rather than a false one."""
    asset_key = record.get("asset_key")
    keys: list[str]
    if isinstance(asset_key, str):
        keys = [asset_key]
    elif isinstance(asset_key, list | tuple):
        keys = [key for key in asset_key if isinstance(key, str) and key]
    else:
        keys = []
    if not keys:
        variable = record.get("variable")
        keys = [variable] if isinstance(variable, str) and variable else []
    return sanitize.bounded_id_list(
        [key for key in keys if key],
        count_limit=MAX_ASSET_KEYS_IN_RASTER_ENTRY,
        total_byte_limit=MAX_ASSET_KEYS_BYTES_IN_RASTER_ENTRY,
    )


def _catalog_raster_entry(raster_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """One renderable raster's entry in ``catalogs/{catalog}/index.json``'s
    ``rasters`` array (task-15 brief): ``id``, ``title``, ``kind``,
    ``presets`` (the preset ids a client may pick from), ``tilejson_url``
    and ``tiles_url`` -- the latter two are templates with ``{preset}``
    (and, for ``tiles_url``, ``{z}``/``{x}``/``{y}``) left as literal
    placeholders, the same "ready-to-paste" shape a tileset entry's own
    URLs already have.

    ``bounds`` is the same ``[w, s, e, n]`` every one of this record's own
    per-preset TileJSONs carries (``build_raster_tilejson``: the record's
    own bounds, else ``DEFAULT_RASTER_BOUNDS``) -- a tileset entry has
    carried its ``bounds`` since task 6, and the catalog page's preview
    map needs a raster's the same way, to frame the record without
    fetching its TileJSON first (raster-preview brief part 2). Stated
    here rather than derived in the page, so the page, the index
    document and the TileJSON can never disagree about where a record
    is."""
    preset_ids = sorted((record.get("presets") or {}).keys())
    entry: dict[str, Any] = {
        "id": raster_id,
        "title": sanitize.display_text(
            record.get("title") or raster_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "kind": record.get("kind"),
        "presets": sanitize.bounded_id_list(
            preset_ids,
            count_limit=MAX_PRESET_IDS_IN_RASTER_ENTRY,
            total_byte_limit=MAX_PRESET_IDS_BYTES_IN_RASTER_ENTRY,
        ),
        "tilejson_url": raster_tilejson_url_template(raster_id),
        "tiles_url": raster_tile_url_template(raster_id),
        "bounds": list(record.get("bounds") or DEFAULT_RASTER_BOUNDS),
    }
    assets = _raster_entry_assets(record)
    if assets:
        # Absent rather than empty when the record names neither an asset
        # key nor a variable, the same rule ``temporal`` follows below.
        entry["assets"] = assets
    if record.get("steps"):
        # Review finding P3-k: otherwise finding a catalog's temporal
        # rasters means fetching one TileJSON per (record, preset). Present
        # ONLY on a record with a time axis -- a ``false`` on every other
        # entry would be noise in a document a client reads whole. The step
        # labels themselves stay in the per-preset TileJSON (§8's ``steps``/
        # ``default_step``), which is the one exhaustive list.
        entry["temporal"] = True
    return entry


def _raster_unrenderable_reason(record: Mapping[str, Any]) -> str:
    """contracts.md §6/§18: "the catalog page says which field is
    missing" -- the preset ladder's own reasons (``presets.presets_for``/
    ``zarr_presets_for`` return exactly this kind of "no rung matched: ..."
    string), already collected into the record's own ``warnings`` by
    whatever assembled ``full["rasters"]``. Falls back to a generic
    sentence when a record has none, so the page never shows a blank
    reason."""
    warnings_list = [w for w in (record.get("warnings") or []) if isinstance(w, str)]
    if warnings_list:
        return "; ".join(warnings_list)
    return "no renderable preset"


def _catalog_raster_unrenderable_entry(
    raster_id: str, record: Mapping[str, Any]
) -> dict[str, Any]:
    """One unrenderable raster's entry in ``catalogs/{catalog}/index.json``'s
    ``rasters_unrenderable`` array (contracts.md §6/§18, task-15 brief):
    ``id``, ``title``, ``kind`` and the missing-field ``reason``."""
    return {
        "id": raster_id,
        "title": sanitize.display_text(
            record.get("title") or raster_id,
            sanitize.MAX_TITLE_LENGTH,
            byte_limit=sanitize.MAX_TITLE_JSON_BYTES,
        ),
        "kind": record.get("kind"),
        "reason": sanitize.display_text(
            _raster_unrenderable_reason(record),
            sanitize.MAX_DESCRIPTION_LENGTH,
            byte_limit=sanitize.MAX_DESCRIPTION_JSON_BYTES,
        ),
    }


def _bounded_json_list(
    entries: Sequence[Any], *, count_limit: int, total_byte_limit: int
) -> list[Any]:
    """Count- and byte-bounded the same way ``truncated_catalog_index``
    trims ``tilesets``/``styles`` (``_fit_entries``) -- reused here for a
    catalog index's ``rasters``/``rasters_unrenderable`` arrays, whose
    entries are small dicts rather than plain strings, so
    ``sanitize.bounded_id_list`` does not apply."""
    kept, _remaining = _fit_entries(list(entries)[:count_limit], total_byte_limit - 2)
    return kept


def _drop_mosaic_payload(full: Mapping[str, Any], raster_id: str | None) -> None:
    """Remove one record's built mosaic payload(s), once its own documents
    have been written (the 2026-12-30 sync failure -- see the mosaic loop in
    ``write_documents``).

    BOTH payload fields: a plain record's ``mosaic`` and a temporal one's
    ``step_mosaics``, which is up to ``rasters.MAX_STEPS_PER_RASTER`` whole
    spatial mosaics on ONE record -- so leaving it behind would put a single
    stepped collection past the peak this function exists to bound, never
    mind a run of them.

    A no-op for ``None`` (nothing written yet), for a ``full`` or record
    that is not mutable, and for a record that has no payload -- so a caller
    that passes the same id twice, or a ``full`` built by a test from plain
    mappings, is never an error. The payload's only reader is
    ``mosaics.iter_documents_for``, which is done with this record by the
    time this is called."""
    if raster_id is None:
        return
    rasters = full.get("rasters")
    if not isinstance(rasters, dict):
        return
    record = rasters.get(raster_id)
    if isinstance(record, dict):
        record.pop("mosaic", None)
        record.pop("step_mosaics", None)


def write_documents(
    out_dir: Path,
    full: Mapping[str, Any],
    gateway: Mapping[str, Any],
    *,
    skip_compat: bool = False,
    skip_raster: bool = False,
) -> DocumentsWritten:
    """Write every generated JSON document into ``out_dir`` (contracts.md §8),
    through ``siteio``. Returns the keys written and any run-level warnings;
    a document over ``MAX_DOCUMENT_BYTES`` is skipped (a catalog index is
    replaced by a truncated one) rather than written or raised over.

    ``lookup.json`` and ``index.json`` are the exception (review fix round
    5, ruling 6): they are always written, and ``DocumentTooLargeError`` is
    raised *before anything is written at all* when either is past
    ``MAX_CRITICAL_DOCUMENT_BYTES``, so the build stops with a complete
    previous site rather than publishing one without its index.

    ``skip_compat`` (task-15 brief, mirroring ``--skip-styles``): when
    ``True``, the WMTS (contracts.md §15) and OGC API - Tiles (§16)
    document families are not generated or written at all this run. The
    caller (``cli.py``) marks the manifest ``partial`` in that case, the
    same way a ``--skip-styles``/``--skip-basemaps``/``--skip-pages`` run
    does, so such a build is never published without ``--allow-partial``.

    ``skip_raster`` (task-15 brief, mirroring ``--skip-compat`` exactly):
    when ``True``, ``manifest/raster.json`` and every per-preset raster
    TileJSON are not generated or written at all this run -- the previous
    build's raster documents are left completely alone (``cli.py`` marks
    the manifest ``partial``, same as above)."""
    now_iso = full["generated"]
    tilesets = full.get("tilesets", {})
    written: list[str] = []
    warnings: list[str] = []
    #: contracts.md §6, fix round 2 M2: keys this step INTENDED to write
    #: and could not -- never a document dropped at intake, which has no
    #: key in the first place.
    skipped: list[str] = []
    #: One per-item loop is homogeneous in warning ``kind``, so each gets
    #: its own counts dict for the 200-per-kind cap (``guard.finish_counts``).
    tileset_counts: dict[str, int] = {}
    catalog_counts: dict[str, int] = {}
    shard_counts: dict[str, int] = {}

    # Built and measured first: if either is impossibly large this step
    # writes nothing, rather than part of a site.
    lookup_doc = build_lookup(full, gateway, now_iso)
    index_doc = build_index(full, now_iso)
    for key, doc in (("lookup.json", lookup_doc), ("index.json", index_doc)):
        size = len(siteio.json_body(doc).encode("utf-8"))
        if size > MAX_CRITICAL_DOCUMENT_BYTES:
            raise DocumentTooLargeError(
                f"{key} is {size} bytes, over the {MAX_CRITICAL_DOCUMENT_BYTES}-byte "
                "hard limit for a document that must always be written; nothing was "
                "written this step. The output tree is incomplete and must not be "
                "published."
            )

    for tileset_id in sorted(gateway.get("vector", {})):
        # contracts.md §8: one tileset's TileJSON never aborts the step --
        # not a malformed carried-forward record, not a key the writer
        # refuses. ``DocumentTooLargeError`` is re-raised: it means the
        # tree would be unpublishable, which is a run-level decision.
        tilejson_key = f"vector/{tileset_id}/tilejson.json"
        with guard.item_guard(
            "tileset TileJSON",
            tileset_id,
            warnings,
            reraise=(DocumentTooLargeError,),
            skipped=skipped,
            key=tilejson_key,
            counts=tileset_counts,
        ):
            _write_bounded(
                out_dir,
                tilejson_key,
                build_tilejson(tileset_id, tilesets[tileset_id]),
                keys=written,
                warnings=warnings,
            )
    guard.finish_counts(tileset_counts, warnings)

    _write_critical(out_dir, "lookup.json", lookup_doc, keys=written)
    _write_critical(out_dir, "index.json", index_doc, keys=written)

    # issue #3: the same by_href data as lookup.json, partitioned into 256
    # small shards so a client resolving one href transfers one small file
    # instead of the whole index. Written through the ordinary bounded
    # writer, like a tileset TileJSON or catalog index -- never the
    # all-or-nothing critical path lookup.json/index.json use, since a
    # client that already has lookup.json loses nothing a shard would have
    # added, and one hostile/oversized shard must cost that shard alone.
    for prefix, shard_doc in sorted(build_lookup_shards(full, gateway, now_iso).items()):
        shard_key = f"lookup/{prefix}.json"
        with guard.item_guard(
            "lookup shard",
            shard_key,
            warnings,
            reraise=(DocumentTooLargeError,),
            skipped=skipped,
            key=shard_key,
            counts=shard_counts,
        ):
            was_written = _write_bounded(
                out_dir, shard_key, shard_doc, keys=written, warnings=warnings
            )
            if was_written:
                gzipped_size = _shard_gzip_size(shard_doc)
                if gzipped_size > MAX_SHARD_GZIPPED_BYTES:
                    warnings.append(
                        f"{shard_key} is {gzipped_size} bytes gzipped, over the "
                        f"{MAX_SHARD_GZIPPED_BYTES}-byte guideline from issue #3 "
                        "(a client expects one small shard); written anyway"
                    )
    guard.finish_counts(shard_counts, warnings)

    for catalog_id in sorted(full.get("catalogs", {})):
        catalog_key = f"catalogs/{catalog_id}/index.json"
        with guard.item_guard(
            "catalog index",
            catalog_key,
            warnings,
            reraise=(DocumentTooLargeError,),
            skipped=skipped,
            key=catalog_key,
            counts=catalog_counts,
        ):
            _write_catalog_index(out_dir, catalog_id, full, keys=written, warnings=warnings)
    guard.finish_counts(catalog_counts, warnings)

    # task-15 brief, Step 3: every raster document goes through the same
    # bounded per-item writer (guard.item_guard + siteio.write_json, via
    # _write_bounded), right after the catalog indexes -- so
    # skipped/warnings/finish_counts cover them with no new policy, and
    # one unreadable raster record or oversized TileJSON costs only its
    # own document (contracts.md §8).
    raster_manifest_counts: dict[str, int] = {}
    raster_tilejson_counts: dict[str, int] = {}
    if not skip_raster:
        with guard.item_guard(
            "raster manifest",
            "manifest/raster.json",
            warnings,
            reraise=(DocumentTooLargeError,),
            skipped=skipped,
            key="manifest/raster.json",
            counts=raster_manifest_counts,
        ):
            raster_manifest_doc = build_raster_manifest(full, now_iso, warnings=warnings)
            # manifest/raster.json is load-bearing the same way lookup.json
            # and index.json are: the raster-data Lambda holds /healthz at
            # 503 until it loads this document, so a run that skips it for
            # size lets ``publish.py --delete`` remove it from the bucket
            # and every /raster request 502s until the next good publish
            # (2026-12-30 outage: 21,882,885 bytes against the 8 MiB
            # MAX_DOCUMENT_BYTES). Write it as critical: exempt from the
            # per-document cap, hard-fail past MAX_CRITICAL_DOCUMENT_BYTES.
            _write_critical(
                out_dir,
                "manifest/raster.json",
                raster_manifest_doc,
                keys=written,
            )
        guard.finish_counts(raster_manifest_counts, warnings)

        for raster_id, record in renderable_rasters(full).items():
            for preset_id in sorted(record.get("presets") or {}):
                tilejson_key = f"raster/{raster_id}/{preset_id}/tilejson.json"
                with guard.item_guard(
                    "raster tilejson",
                    tilejson_key,
                    warnings,
                    reraise=(DocumentTooLargeError,),
                    skipped=skipped,
                    key=tilejson_key,
                    counts=raster_tilejson_counts,
                ):
                    _write_bounded(
                        out_dir,
                        tilejson_key,
                        build_raster_tilejson(raster_id, preset_id, record),
                        keys=written,
                        warnings=warnings,
                    )
        guard.finish_counts(raster_tilejson_counts, warnings)

        # task-17 brief, as sharded by #42 (#36 G5): per item-level COG
        # mosaic, one small ``raster/{raster ID}/mosaic.json`` root plus
        # its ``raster/{raster ID}/mosaic/{prefix}.json`` shards
        # (contracts.md §8/§18), every one of them through the SAME
        # bounded per-item writer every other generated document already
        # goes through -- an oversized document is skipped with a warning
        # here, never written or raised over, exactly like an oversized
        # tileset TileJSON above, and now per shard: one refused shard
        # costs only itself, the root and its siblings still land.
        #
        # Streamed one record at a time, and each record's payload dropped
        # as soon as its own documents are bytes (the 2026-12-30 sync
        # failure). ``mosaics.iter_documents_for`` yields per record rather
        # than returning the whole run's documents at once; this loop then
        # removes ``record["mosaic"]``/``record["step_mosaics"]``, whose
        # ONLY reader it is. Two things
        # follow, and the run that died needed both:
        #
        #   * this step holds one record's item index at a time instead of
        #     every record's, and
        #   * ``manifest/full.json`` -- written LAST (cli.py, contracts.md
        #     §6), so every payload was still live and got serialized whole,
        #     twice, since ``oversized_manifest_warning`` re-sizes it --
        #     stops carrying the indexes at all. Measured on one catalog's
        #     1,000 mosaics: a 7.0 GB full.json and 7.09 GB peak RSS,
        #     against a 16 GB runner, at 2,556 mosaics in production.
        #
        # ``manifest/raster.json`` is built ABOVE this loop and never
        # carried the payload (``_compact_raster_record``), so nothing
        # downstream loses a field it used to read.
        raster_mosaic_counts: dict[str, int] = {}
        mosaic_payload_owner: str | None = None
        for raster_id, mosaic_key, mosaic_doc in mosaics_mod.iter_documents_for(full):
            if raster_id != mosaic_payload_owner:
                _drop_mosaic_payload(full, mosaic_payload_owner)
                mosaic_payload_owner = raster_id
            with guard.item_guard(
                "raster mosaic document",
                mosaic_key,
                warnings,
                skipped=skipped,
                key=mosaic_key,
                counts=raster_mosaic_counts,
            ):
                _write_bounded(
                    out_dir, mosaic_key, mosaic_doc, keys=written, warnings=warnings, compact=True
                )
        _drop_mosaic_payload(full, mosaic_payload_owner)
        guard.finish_counts(raster_mosaic_counts, warnings)

    #: task-15 review round 2, F2: the catalogs (per family) whose
    #: wmts/ogc BUILD failed this run -- empty when ``skip_compat`` is
    #: True, same as every other compat-family output.
    incomplete_wmts_catalogs: list[str] = []
    incomplete_ogc_catalogs: list[str] = []

    if not skip_compat:
        # local imports: wmts.py and ogcapi.py both import this module
        # (wmts.py for documents.unversioned_tiles_url/MAX_DOCUMENT_BYTES,
        # ogcapi.py for the same plus wmts.py itself) -- importing them
        # back here at module load time would be a real import cycle;
        # deferring to call time (both modules are always fully loaded by
        # then) sidesteps it entirely.
        from . import ogcapi as ogcapi_mod
        from . import wmts as wmts_mod

        catalog_entries = full.get("catalogs", {})
        compat_catalog_ids = (
            sorted(c for c in catalog_entries if isinstance(c, str))
            if isinstance(catalog_entries, Mapping)
            else []
        )

        # task-15 review round 1, I1: a catalog's WMTS documents, and
        # separately its OGC documents, are each their own guarded unit of
        # BUILD-plus-write -- mirroring the one-guard-per-catalog shape
        # the ordinary catalog index already has above -- so a catalog
        # whose manifest shape makes ogcapi's landing/api/collections
        # builders (or a future wmts change) raise costs only that one
        # catalog's documents in that ONE family: never another catalog,
        # never the sibling family for the SAME catalog (wmts and ogc are
        # guarded independently below), and never the whole step
        # (contracts.md §8). Before this fix, `wmts_mod.documents_for(full)`/
        # `ogcapi_mod.documents_for(full)` were each called once for every
        # catalog at once, with `guard.item_guard` wrapping only the
        # per-key WRITE that followed -- an exception from the BUILD itself
        # (e.g. a future change to a catalog-level OGC builder) would have
        # propagated out of this whole function uncaught, taking down every
        # catalog's compat documents and the rest of the build with it.
        #
        # Build and write happen inside the SAME guard for each catalog
        # (unlike the per-key loops above, which build everything up front
        # and then guard each write alone) because one catalog's wmts/ogc
        # output is many keys, not one -- there is no single ``key`` a
        # catalog-level BUILD failure could be attributed to. A write
        # failure reaching INTO this guard (a key siteio itself refuses,
        # same as any other family) is still caught at its own, inner,
        # per-key granularity by the nested guard around each write below,
        # which still records that one key in ``skipped`` exactly as
        # before this fix.
        wmts_build_counts: dict[str, int] = {}
        wmts_write_counts: dict[str, int] = {}
        ogc_build_counts: dict[str, int] = {}
        ogc_write_counts: dict[str, int] = {}
        # task-15 review round 2, F2: a catalog-level BUILD failure (the
        # outer guard below catching) has no exact previously-written key
        # list to name in ``skipped`` -- unlike a per-key WRITE failure,
        # which still does and is still recorded there exactly as before.
        # Left unrecorded anywhere, that catalog's previously published
        # wmts/ogc documents would be indistinguishable, to ``publish``,
        # from a genuine removal: production's nightly publish runs
        # ``--delete`` unconditionally, so a guarded build failure would
        # delete that catalog's live documents the same night. Recorded
        # instead by CATALOG (not by key) in ``incomplete_compat_catalogs``,
        # which ``manifest.py``/``cli.py`` carry into
        # ``full["incomplete_compat_catalogs"]`` and ``publish.py`` reads
        # to exclude that catalog's whole ``wmts/{catalog}/``/
        # ``ogc/{catalog}/`` prefix from deletion candidates -- the same
        # prefix-based shape ``compute_invalidation_paths`` already uses
        # for these two families, chosen because the exact-key
        # ``skipped`` list cannot express "every key this catalog ever
        # published, most of which this run never even attempted to
        # rebuild."
        for catalog in compat_catalog_ids:
            if catalog == wmts_mod._RESERVED_BASEMAPS_CATALOG:
                continue

            wmts_build_ok = False
            with guard.item_guard(
                "wmts catalog documents",
                catalog,
                warnings,
                counts=wmts_build_counts,
            ):
                wmts_docs, wmts_dropped, wmts_notes = wmts_mod.documents_for_catalog(
                    full, catalog
                )
                for key in sorted(wmts_docs):
                    with guard.item_guard(
                        "wmts capabilities document",
                        key,
                        warnings,
                        skipped=skipped,
                        key=key,
                        counts=wmts_write_counts,
                    ):
                        siteio.write_site_file(out_dir, key, wmts_docs[key])
                        written.append(key)
                # contracts.md §15: wmts.documents_for_catalog already drops
                # any document over MAX_DOCUMENT_BYTES silently (returning
                # it in its own dropped-key list instead of re-deriving the
                # keys it attempted independently, task-15 review round 1,
                # M1), so each is reported here as a plain warning, not an
                # exception -- there is nothing to guard against.
                for dropped_key in sorted(wmts_dropped):
                    warnings.append(
                        f"{dropped_key} not written: exceeds the "
                        f"{MAX_DOCUMENT_BYTES}-byte per-document limit"
                    )
                # #50: the catalog-level document's own truncation, named
                # here for the same reason -- documents_for_catalog makes
                # that decision, so nothing else can report it.
                warnings.extend(wmts_notes)
                wmts_build_ok = True
            if not wmts_build_ok:
                incomplete_wmts_catalogs.append(catalog)

            ogc_build_ok = False
            with guard.item_guard(
                "ogc catalog documents",
                catalog,
                warnings,
                counts=ogc_build_counts,
            ):
                # contracts.md §16: ogcapi.documents_for_catalog does no
                # size filtering of its own, so every document it returns
                # goes through the same bounded writer (_write_bounded) a
                # tileset TileJSON does -- a document over
                # MAX_DOCUMENT_BYTES is skipped with a warning here, never
                # written or raised over.
                for key, doc in sorted(
                    ogcapi_mod.documents_for_catalog(full, catalog).items()
                ):
                    with guard.item_guard(
                        "ogc api document",
                        key,
                        warnings,
                        reraise=(DocumentTooLargeError,),
                        skipped=skipped,
                        key=key,
                        counts=ogc_write_counts,
                    ):
                        _write_bounded(out_dir, key, doc, keys=written, warnings=warnings)
                ogc_build_ok = True
            if not ogc_build_ok:
                incomplete_ogc_catalogs.append(catalog)
        guard.finish_counts(wmts_build_counts, warnings)
        guard.finish_counts(wmts_write_counts, warnings)
        guard.finish_counts(ogc_build_counts, warnings)
        guard.finish_counts(ogc_write_counts, warnings)

        # Catalog-independent documents: the one basemaps WMTS capabilities
        # document, and OGC's /ogc/ and /ogc/tileMatrixSets[...] documents.
        # Each gets its own guard too, same "no single item may abort the
        # run" rule -- they are no longer built inside the same call that
        # also built every real catalog's documents, so nothing upstream
        # protects them otherwise.
        with guard.item_guard(
            "wmts basemaps document",
            wmts_mod._RESERVED_BASEMAPS_CATALOG,
            warnings,
            skipped=skipped,
            key=f"wmts/{wmts_mod._RESERVED_BASEMAPS_CATALOG}/1.0.0/WMTSCapabilities.xml",
        ):
            basemap_docs, basemap_dropped = wmts_mod.basemaps_documents(full)
            for key in sorted(basemap_docs):
                siteio.write_site_file(out_dir, key, basemap_docs[key])
                written.append(key)
            for dropped_key in sorted(basemap_dropped):
                warnings.append(
                    f"{dropped_key} not written: exceeds the "
                    f"{MAX_DOCUMENT_BYTES}-byte per-document limit"
                )

        # task-15 review round 2, F1: ``ogcapi_mod.root_documents(full)``
        # must be built INSIDE a guard, not as part of this loop's own
        # ``sorted(...)`` header -- evaluated there, a build-time exception
        # (``root_document`` iterates every catalog and calls
        # ``_catalog_title`` for each) would still propagate straight out
        # of ``write_documents`` uncaught, reproducing I1's exact failure
        # mode scoped to these 3 keys.
        #
        # task-15 review round 3: these 3 keys are catalog-INDEPENDENT, so
        # ``incomplete_compat_catalogs`` (keyed by catalog, F2 above) cannot
        # protect them from the same unconditional-nightly-``--delete``
        # risk F2 fixed for a per-catalog build failure -- a build failure
        # here left all 3 global OGC entry points absent from both the
        # local tree and ``skipped``, so they would be deleted the same
        # night. Unlike a per-catalog build (whose keys are not known ahead
        # of a successful build), this one's key set IS statically known
        # (``ogcapi.ROOT_DOCUMENT_KEYS``) independently of ``full``'s
        # content, so on a BUILD failure here all 3 are added to
        # ``skipped`` directly -- the same real protection the single,
        # always-one-key basemaps WMTS document below already has via its
        # own guard's ``skipped=``/``key=``.
        ogc_root_counts: dict[str, int] = {}
        ogc_root_build_ok = False
        with guard.item_guard(
            "ogc root documents",
            "ogc/*",
            warnings,
            counts=ogc_root_counts,
        ):
            root_docs = ogcapi_mod.root_documents(full)
            for key, doc in sorted(root_docs.items()):
                with guard.item_guard(
                    "ogc root document",
                    key,
                    warnings,
                    reraise=(DocumentTooLargeError,),
                    skipped=skipped,
                    key=key,
                ):
                    _write_bounded(out_dir, key, doc, keys=written, warnings=warnings)
            ogc_root_build_ok = True
        if not ogc_root_build_ok:
            skipped.extend(ogcapi_mod.ROOT_DOCUMENT_KEYS)
        guard.finish_counts(ogc_root_counts, warnings)

    with guard.item_guard(
        "errors/404.json", "errors/404.json", warnings, skipped=skipped, key="errors/404.json"
    ):
        _write_bounded(out_dir, "errors/404.json", errors_404(), keys=written, warnings=warnings)

    return DocumentsWritten(
        keys=written,
        warnings=warnings,
        skipped=skipped,
        incomplete_compat_catalogs={
            "wmts": sorted(incomplete_wmts_catalogs),
            "ogc": sorted(incomplete_ogc_catalogs),
        },
    )


def _write_catalog_index(
    out_dir: Path,
    catalog_id: str,
    full: Mapping[str, Any],
    *,
    keys: list[str],
    warnings: list[str],
) -> None:
    """One catalog index, built and written.

    Extracted so ``guard.item_guard`` wraps exactly one catalog's work
    (contracts.md §8): a malformed record in one catalog costs that
    catalog's index, never ``lookup.json``, ``index.json`` or the other
    catalogs.
    """
    key = f"catalogs/{catalog_id}/index.json"
    doc, warning = catalog_index_document(catalog_id, full)
    if warning is not None:
        warnings.append(warning)
    # contracts.md §8 / task-13 brief C5: "``catalogs/{catalog}/index.json``
    # is always written" -- over the limit it is cut to the first entries
    # that fit, possibly none, and written anyway. Refusing it for its size
    # would leave the catalog page's "see index.json" links (and
    # ``site.js``'s pagination fetch) pointing at nothing, and with
    # ``publish --delete`` would remove the previous copy.
    body = siteio.json_body(doc)
    size = len(body.encode("utf-8"))
    if size > MAX_DOCUMENT_BYTES:
        warnings.append(
            f"{key} is {size} bytes, over the {MAX_DOCUMENT_BYTES}-byte "
            "per-document limit even with no entries at all; written anyway "
            "(a catalog index is never missing)"
        )
    siteio.write_site_file(out_dir, key, body)
    keys.append(key)
