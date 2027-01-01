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

**Sharded by quadkey prefix since #42 (#36 G5, Option A).** The
document a mosaic publishes is no longer one file: ``documents_for``
writes a small ROOT document (``raster/{id}/mosaic.json``, carrying
``quadkey_zoom``/``prefix_len``/``minzoom``/``maxzoom``/``bounds``/
``item_count`` and the list of shard prefixes that exist) plus one SHARD
per quadkey prefix (``raster/{id}/mosaic/{prefix}.json``, carrying the
``items``/``tiles`` pair for the quadkeys under that prefix) --
mirroring the ``lookup.json`` -> ``lookup/{prefix}.json`` split this
repo already operates (#3). ``prefix_len`` is chosen per mosaic
(``shard_mosaic``), recorded in the root, and read back by the engine,
so the national case fits under ``documents.MAX_DOCUMENT_BYTES`` without
any catalog ever being special-cased -- and a single tile request stops
pulling a 7.4 MB document to read one quadkey's worth of it.

**NAIP is no longer gated by document size (#42 amends the carried
ruling; contracts.md §18).** ``nthh-data-publications``' own ``naip``
collection has 245,554 items in its ``quads`` table, which an UNSHARDED
document could not hold (~30 MB against an 8 MiB cap). Sharded, the same
item set fits comfortably (measured in ``tests/test_mosaics.py``'s own
synthesized NAIP-shaped case), so ``MAX_MOSAIC_ITEMS`` below is a
tunable policy ceiling rather than the wall it was: what still bounds a
mosaic is DuckDB scan time over a remote mirror, this process's own
memory for one scan's rows, and the bytes the built documents add to
``manifest/full.json`` (which embeds each record's ``mosaic`` payload).
Nothing in this module ever checks a catalog or collection id; a
collection qualifies or not purely by how many rows its items table has
and by what its own metadata declares.

One ``duckdb`` query per mosaic (the package's own existing dependency --
no new one): read every item's ``id``, ``bbox`` and the one asset's
``href`` from the collection's items table (found via
``items_asset_href``), then build a MosaicJSON-shaped tile index in
Python -- a dict keyed by quadkey string at ``MOSAIC_QUADKEY_ZOOM``, each
holding the ordered (first-wins), deterministic list of item hrefs whose
footprint overlaps that quadkey. No per-item COG is ever opened or
probed for the index itself: a mosaic's own ``minzoom`` is therefore
derived from its items' bbox span, not from a real ground sample
distance the way ``rasters.CogProbe.maxzoom`` is -- see
``mosaic_minzoom``.

**Zoom range (#36 G3, since #40).** Both ends of that range moved. The
same scan now also reads whichever of ``gsd``/``proj:transform``/
``proj:code`` the mirror carries, so ``maxzoom`` is the finest zoom the
items actually resolve at (``zoom_for_gsd``/``mosaic_maxzoom``) rather
than a hardcoded 22 -- above it the engine answers 204 instead of
issuing an upsampling range read into someone else's COG. And the
collection's own ``overview``-role COG (``overview_asset_href``) is
recorded on the mosaic record so the engine can render THAT below
``minzoom``, where §17's hard floor used to answer 204 -- which is what
makes one XYZ URL span z0 to native resolution.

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

import logging
import math
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import duckdb

from .ids import is_valid_segment
from .models import Catalog, Collection
from .probe import MAX_WEB_MERCATOR_LAT as _MAX_WEB_MERCATOR_LAT
from .probe import zoom_from_gsd
from .rasters import (
    COG_TYPE_PREFIX,
    MAX_ASSET_KEY_LENGTH,
    MAX_RASTER_ZOOM,
    _denied_host_reason,
    _is_https,
    sanitize_asset_key,
)
from .siteio import compact_json_body
from .textio import is_http_url

logger = logging.getLogger(__name__)

#: The cap on a collection's item count for mosaicing at all -- a
#: TUNABLE policy ceiling since #42 (#36 G5), not the document-size wall
#: it was. The 50,000 it held through task 17 was derived from one
#: unsharded document's 8 MiB budget (NAIP's 245,554 items would have
#: made ~30 MB of it); quadkey-prefix sharding removed that derivation,
#: so this is now set from what one sync RUN can afford rather than what
#: one document can hold:
#:
#: * the DuckDB scan is one ``SELECT ... ORDER BY id`` over a remote
#:   stac-geoparquet mirror (``naip.parquet`` is 45 MB for 245,554 rows,
#:   so ~180 MB of transfer at this ceiling) and its rows are
#:   materialized with ``fetchall()`` -- roughly 400 MB of Python tuples
#:   at 1,000,000 rows, plus the ``items``/``tiles`` structures built
#:   from them and the transient compact-JSON bodies ``shard_mosaic``
#:   measures, so ~1.5 GB peak for one mosaic at this ceiling;
#: * every built document's payload is also embedded in
#:   ``manifest/full.json`` (``rasters.{id}.mosaic``), pretty-printed --
#:   ~35 MB per NAIP-sized mosaic, four times that here.
#:
#: 4x NAIP's own national item count, which is the largest real
#: candidate in the registry survey (#36/``docs/plans/seamless-raster.md``);
#: the next one up, ``tge-labs/s2-stac-geoparquet`` at 31,531,697 items,
#: is 30x past this on purpose -- a dense scene archive needs #36's
#: Option B (GDAL ``GTI``) or client-side search, not a bigger ceiling
#: here. Never a hardcoded catalog/collection name (see module docstring).
MAX_MOSAIC_ITEMS = 1_000_000

#: The whole RUN's item budget across every mosaic it builds (#50) -- the
#: ceiling ``MAX_MOSAIC_ITEMS`` above is NOT, because it bounds one mosaic
#: and the run builds as many as the registry proposes.
#:
#: **Measured, not guessed** (live registry, 2026-12-14; the measurement
#: that diagnosed the #50 outage). Auto-detection (#36 G2a, PR #46) made
#: the candidate set the whole registry's rather than ``overrides.yaml``'s
#: ~7 ids: ``candidates_for`` proposes **3,158 mosaic raster ids** across
#: 461 collections, of which **1,283** survive
#: ``rasters.MAX_RASTERS_PER_CATALOG`` and reach ``mosaic_for``, carrying
#: **24,303,563 item rows** between them. Every one of those rows is
#: scanned and materialized by ``fetchall()``; whichever survive the
#: asset-key and host-allowlist gates then become ``items``/``tiles``
#: entries, are embedded in ``manifest/full.json``
#: (``rasters.{id}.mosaic``, pretty-printed) and are sharded into
#: documents, at a measured 148-545 bytes of ``full.json`` per surviving
#: item (``global-data/it_1_2020`` 148 B/item, ``gwl-fcs30d`` 545 B/item).
#:
#: Far fewer survive than are scanned -- measured, 656,068 built items out
#: of 1,994,550 rows priced, because many candidates name an asset key the
#: mirror's struct does not have, or item hosts the allowlist refuses --
#: so the SCAN is the cost that is always paid in full, and the embedded
#: size varies with what each publisher exposes. Either way the row count
#: is what both scale with, and it is what this bounds.
#:
#: What produces it is not the grid catalogs this feature is for: it is ML
#: training-chip collections, whose metadata is indistinguishable from a
#: grid catalog's (a conformant item mirror, COG ``item_assets``) but whose
#: items are hundreds of thousands of tiny chips --
#: ``global-data``/``ftw`` benchmark data alone is 2,875 of the 3,158
#: candidates, at up to 624,030 chips per collection across 9 asset keys
#: (``decode_boundary_mask``, ``decode_distance_mask``, ...). Such a
#: mosaic is not servable even when built: measured,
#: ``global-data/it_1_2020``'s 4,963 items land in **7** quadkeys at
#: ``MOSAIC_QUADKEY_ZOOM``, and the engine reads at most
#: ``MAX_MOSAIC_ITEMS_PER_TILE`` (8) of a quadkey's items per tile.
#:
#: **This is a per-run GROWTH budget, not a total** (see
#: ``_BUDGET_EXEMPT_TIERS``): an admin-opted or already-served mosaic is
#: built whatever it costs, and this caps only what one run may ADD. So
#: the number is sized as "how much new mosaic work is one run allowed to
#: take on", not "how much may exist".
#:
#: 2,000,000 is ~10x the real pre-#46 volume (the seven ``overrides.yaml``
#: mosaics total ~190,000 items), so a registry that grows normally never
#: notices it, while the 3,158-candidate step change that caused the #50
#: outage is taken on over several runs instead of one -- each of them
#: logging exactly what it deferred, by name. Never a catalog or
#: collection name: a collection is deferred by what it costs.
MAX_MOSAIC_ITEMS_PER_RUN = 2_000_000

#: How many mosaic item-mirror reads may be in flight at once (#50).
#:
#: **Measured, not guessed.** One ``mosaic_for`` call costs 1.2-3.7 s
#: against a live ``data.source.coop`` mirror and barely scales with row
#: count -- a 1-row mirror costs 1.22 s and a 105,175-row one costs
#: 2.95 s -- so the cost is HTTPS round trips (connect, ``count(*)``,
#: ``LIMIT 0`` schema read, the ``ORDER BY id`` scan), not bytes or CPU.
#: Run serially, as PR #46 left it, the 1,283 candidates above cost
#: ~53 minutes, which is what the job's 45-minute ``timeout-minutes``
#: killed. Measured against all 450 distinct live mirrors at this width:
#: 268.1 s of per-call time in **17.0 s** of wall clock, a **15.7x**
#: speedup -- near-linear, which is the signature of pure latency.
#:
#: 16 is deliberately modest next to that: the reads are spread over the
#: registry's own publisher hosts (overwhelmingly one, Source
#: Cooperative), so this is also a politeness ceiling on a third party,
#: and it is the width the 15.7x was actually measured at rather than an
#: extrapolation from a wider one.
MOSAIC_SCAN_WORKERS = 16

#: The per-SHARD byte target ``shard_mosaic`` sizes ``prefix_len``
#: against: half of ``documents.MAX_DOCUMENT_BYTES`` (8 MiB), kept as a
#: literal because ``documents`` imports THIS module (the reverse import
#: would be a cycle) -- keep the two in step.
#:
#: Deliberately half the cap rather than the cap itself: a shard is
#: fetched on the SERVING path, once per cold quadkey prefix per
#: container, so its size is a latency budget before it is a write-time
#: one (#36 G5: "today a single tile request can force a fetch of a
#: 7.4 MB document"). The 8 MiB cap still applies at write time, through
#: the same bounded writer every other generated document goes through,
#: so this target can never silently publish an oversized shard.
MOSAIC_SHARD_TARGET_BYTES = 4 * 1024 * 1024

#: The fixed zoom level a mosaic's own quadkey tile index is built at
#: (task-17 brief). Every mosaic's own ``minzoom`` (``mosaic_minzoom``) is
#: clamped to be at least this, so the engine only ever needs the
#: ancestor-quadkey lookup -- shift the requested tile's own x/y right by
#: ``z - MOSAIC_QUADKEY_ZOOM`` bits -- never a descendant-enumeration one
#: that would need to union many child quadkeys' asset lists.
#:
#: **The next real limit for a dense collection, and deliberately NOT
#: touched by #42** (whose scope is the document's SIZE): one z8 quadkey
#: is ``360/256 ≈ 1.406°`` wide, so a NAIP-shaped 0.0625° scene grid puts
#: roughly 390 items under a single quadkey, while the engine reads at
#: most ``MAX_MOSAIC_ITEMS_PER_TILE`` (8) of them per tile, first-wins
#: by item id. Sharding makes the national document fit; it does not make
#: per-tile asset SELECTION right at that density -- the index zoom
#: itself has to move (it is already carried per document in
#: ``quadkey_zoom``, which the engine reads rather than assumes, so that
#: is a one-constant change here, interacting with ``mosaic_minzoom``'s
#: floor and #36 G3's zoom work rather than with this module's sharding).
MOSAIC_QUADKEY_ZOOM = 8

#: contracts.md §17's own candidate keys for a collection's items-table
#: asset, in priority order -- each measured against a real registry
#: collection this phase mosaics or named in its brief: ``geoparquet-
#: items`` (``copernicus-dem/glo-30-2024-1``), ``items`` (``gwl-fcs30d``),
#: ``quads`` (NAIP's own table, measured so it is never guessed at twice,
#: never mosaiced -- see module docstring).
ITEMS_ASSET_KEYS = ("geoparquet-items", "items", "quads")

#: The one extra key ``item_mirror_assets`` accepts for an ITEM's own
#: mirror: ``sentinel-2-quarterly-cloudless-mosaics`` keys each quarter's
#: ``items.parquet`` ``data`` and roles it ``["data"]``, so neither the
#: spec role nor ``ITEMS_ASSET_KEYS`` claims it. Deliberately NOT in
#: ``ITEMS_ASSET_KEYS``: ``data`` is what most collections key their one
#: COLLECTION-level raster asset, whose key fallback is key-only, so a
#: match there would point the items scan at a GeoTIFF. Every item-level
#: key fallback, this one included, additionally requires
#: ``MIRROR_TYPE``.
ITEM_MIRROR_FALLBACK_KEY = "data"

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

#: ``portolan-spec`` ``formats.md`` ("Collection overviews") SHOULD-s a
#: collection-level COG covering the whole collection at a coarse
#: resolution, roled ``overview`` -- what ``overview_asset_href`` resolves
#: for #36 G3's below-``minzoom`` fallback. Measured live (2026-12-14):
#: ``glc-fcs30d`` keys it ``overview`` and ``gwl-fcs30d`` keys it
#: ``overview-2022``, both roled ``["visual", "overview"]``, both real
#: COGs -- so the ROLE, never the key, is what this resolves on.
OVERVIEW_ROLE = "overview"

#: STAC's own link relation naming one of a collection's items. A static
#: STAC collection lists one per item, and resolved against the
#: collection's own href each gives that ITEM's absolute location -- the
#: only authoritative base a relative asset href in the item mirror can be
#: resolved against. See ``item_bases``.
ITEM_LINK_REL = "item"

#: The STAC property names an items table may carry a ground sample
#: distance under, in the order ``mosaic_for`` prefers them (#36 G3):
#: ``gsd`` directly -- which STAC defines as METRES, whatever the item's
#: own CRS is -- then ``proj:transform``'s first element, which is a
#: pixel width in the item's OWN CRS units and so is paired with
#: ``proj:code``. Measured live (2026-12-14): ``gwl-fcs30d``'s mirror
#: carries ``proj:code``/``proj:transform`` and no ``gsd``;
#: ``glc-fcs30d``'s carries neither (it keeps the default ``maxzoom``);
#: ``nthh-data-publications/naip``'s carries all three.
GSD_COLUMN = "gsd"
PROJ_TRANSFORM_COLUMN = "proj:transform"
PROJ_CODE_COLUMN = "proj:code"

#: The timestamp columns a stac-geoparquet mirror may carry, in the order
#: a reader should prefer them. A real mirror carries some subset: a
#: collection with no time axis at all carries none of them, which is
#: exactly what ``_present_columns`` is asked to detect (naming an absent
#: column in a ``SELECT`` would fail the whole query, the same trap the
#: resolution columns above spring).
#:
#: Defined HERE, beside the only SQL that reads it, rather than in
#: ``temporal`` -- which owns the classification rules and imports this
#: module, so the dependency can only run one way. ``temporal``
#: re-exports it under the same name.
TEMPORAL_COLUMNS = ("datetime", "start_datetime", "end_datetime")

#: How many characters of a rendered timestamp a MONTH label keeps:
#: ``"2000-01-15 12:00:00+00"[:7] == "2000-01"``. Month is the
#: granularity a step label normalises to when the publisher declares no
#: partition value to take it from (the design's "Step labels"), and the
#: truncation is done in SQL rather than with ``strftime`` because the
#: rendered string is already what every other temporal query here casts
#: to -- see ``_set_utc`` for why the rendering is pinned to UTC.
_MONTH_LABEL_LENGTH = 7

#: How many distinct step labels one summary warning names before it
#: elides the rest -- the same budget, and the same reason, as
#: ``_MAX_REPORTED_HOSTS``: a 264-step collection is real and §8's
#: warning budget is not the place to echo every label of one.
_MAX_REPORTED_STEPS = 5

#: How many characters of ONE reported label a summary warning carries
#: (``_named_steps``). Every label a warning names is one that failed a
#: check, so it is an arbitrary third-party string -- and these warnings
#: are published in ``full.json``. Enough for a publisher to recognise
#: which of their own labels it is.
_MAX_REPORTED_LABEL_CHARS = 80

#: How many characters of one step label ``step_labels`` reads out of the
#: table at all -- one past ``ids.sanitize_segment``'s 200-character
#: ceiling, so a label that had to be cut still fails ``is_valid_segment``
#: and is dropped rather than served under a name the publisher's data
#: does not use. A partition value is a third-party string of any length.
_MAX_STEP_LABEL_LENGTH = 201

#: How far past ``rasters.MAX_STEPS_PER_RASTER`` a table's DISTINCT label
#: count may go before ``step_labels`` refuses to read its labels at all.
#: A small multiple, not an equality: a collection a little over the cap
#: is served (its newest ``MAX_STEPS_PER_RASTER`` steps) and is a shape
#: the design expects, while one several times past it is a catalog whose
#: "steps" are not a time axis -- and reading one row per distinct label
#: out of such a table is the 2026-12-30 OOM again.
_STEP_LABEL_CEILING_FACTOR = 4

#: How many distinct refused hostnames one allowlist summary warning
#: names before it elides the rest -- a hostile items.parquet can name a
#: different host on every one of its ``MAX_MOSAIC_ITEMS`` rows, and §8's
#: warning budget is not the place to echo a million of them.
_MAX_REPORTED_HOSTS = 5



def _asset_href(asset: object) -> str | None:
    if not isinstance(asset, Mapping):
        return None
    href = asset.get("href")
    return href if isinstance(href, str) and href else None


def _is_parquet_asset(asset: object) -> bool:
    """Whether ``asset`` has an href and media type ``application/vnd.
    apache.parquet`` (any media-type parameters ignored) -- the type half
    of ``_is_mirror_asset``, on its own for the item-level ``data`` key
    fallback in ``item_mirror_assets``."""
    if not isinstance(asset, Mapping) or _asset_href(asset) is None:
        return False
    asset_type = asset.get("type")
    if not isinstance(asset_type, str):
        return False
    return asset_type.split(";")[0].strip().lower() == MIRROR_TYPE


def _is_mirror_asset(asset: object) -> bool:
    """Whether ``asset`` is a spec-conformant item mirror: role
    ``collection-mirror`` AND media type ``application/vnd.apache.
    parquet`` (any media-type parameters ignored), with an href."""
    if not (isinstance(asset, Mapping) and _is_parquet_asset(asset)):
        return False
    roles = asset.get("roles")
    return isinstance(roles, (list, tuple)) and MIRROR_ROLE in roles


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
    return _mirror_href(collection_original, ITEMS_ASSET_KEYS)


def _mirror_href(
    document: Mapping[str, Any], keys: Sequence[str], *, typed_keys: bool = False
) -> str | None:
    """``items_asset_href``'s resolution, parameterized by the key
    fallback so an ITEM's own mirror (``item_mirror_assets``) resolves by
    the same rules against a different key list.

    ``typed_keys`` makes the KEY fallback require ``MIRROR_TYPE`` too.
    Off for a collection (``items_asset_href``), whose key-only fallback
    is load-bearing and must stay byte-for-byte what it was: 3 of the 5
    catalogs surveyed for #36 key their mirror correctly and role it
    wrongly, and one declares no media type at all. On for an Item, which
    no catalog has ever resolved this way, so requiring the type costs
    nothing and stops an ``items``/``quads``/``data`` key that points at a
    COG from aiming the DuckDB scan at a GeoTIFF.
    """
    assets = document.get("assets")
    if not isinstance(assets, Mapping):
        return None
    by_role = sorted(
        (key for key, asset in assets.items() if isinstance(key, str) and _is_mirror_asset(asset)),
        key=_mirror_key_rank,
    )
    if by_role:
        return _asset_href(assets[by_role[0]])
    for key in keys:
        asset = assets.get(key)
        if typed_keys and not _is_parquet_asset(asset):
            continue
        href = _asset_href(asset)
        if href is not None:
            return href
    return None


def _is_overview_asset(asset: object) -> bool:
    """Whether ``asset`` is a collection overview COG: role ``overview``
    AND a ``image/tiff`` media type (``rasters.COG_TYPE_PREFIX``, the
    same prefix every other COG in this service is detected by), with an
    href. The ``profile=cloud-optimized`` parameter is NOT required here
    for the same reason ``rasters.candidates`` does not require it: a
    plain-``image/tiff`` asset is still probed, and a probe that finds no
    internal tiling is what rejects it (``_attach_mosaic_overviews``
    keeps an overview only when its probe succeeded)."""
    if not isinstance(asset, Mapping) or _asset_href(asset) is None:
        return False
    roles = asset.get("roles")
    if not (isinstance(roles, (list, tuple)) and OVERVIEW_ROLE in roles):
        return False
    asset_type = asset.get("type")
    return isinstance(asset_type, str) and asset_type.lower().startswith(COG_TYPE_PREFIX)


def overview_asset_href(collection_original: Mapping[str, Any]) -> str | None:
    """The collection's own overview COG href (``portolan-spec``
    ``formats.md``, "Collection overviews"), or ``None`` when it carries
    none -- #36 G3's below-``minzoom`` fallback dataset.

    Resolved by ROLE (``overview``) and media type, never by key: the two
    real registry collections that carry one key it differently
    (``overview`` for ``glc-fcs30d``, ``overview-2022`` for
    ``gwl-fcs30d``). A collection carrying several conformant overviews
    is resolved deterministically, never by dict order: the exact key
    ``overview`` first (the spec's own canonical key), then the
    lexicographically GREATEST key -- for the real ``overview-{year}``
    convention above that is the most recent year, which is the right
    default for a fallback meant to look like the mosaic underneath it.
    """
    assets = collection_original.get("assets")
    if not isinstance(assets, Mapping):
        return None
    keys = sorted(
        key for key, asset in assets.items() if isinstance(key, str) and _is_overview_asset(asset)
    )
    if not keys:
        return None
    key = OVERVIEW_ROLE if OVERVIEW_ROLE in keys else keys[-1]
    return _asset_href(assets[key])


def item_mirror_assets(
    item_document: Mapping[str, Any], item_href: str
) -> tuple[str | None, str | None]:
    """``(that Item's own item-mirror href, that Item's own overview COG
    href)``, each absolute or ``None`` (task-3 brief).

    **Why an ITEM carries a mirror at all.** A collection whose real unit
    of publication is a period -- ``sentinel-2-quarterly-cloudless-
    mosaics``' quarters -- puts each period's own ``items.parquet`` and
    overview COG on that period's Item, not on the collection. Detection
    therefore gains a second, clearly separated source: the collection's
    own assets (``items_asset_href``/``overview_asset_href``) for the
    collection-level mosaics, and this for the one Item an
    ``overrides.yaml`` id names. Nothing here crawls: the caller has
    already fetched exactly one Item document, for exactly one id.

    Both hrefs resolve against ``item_href`` -- the Item document's OWN
    url, not its directory -- which is what ``urljoin`` wants and what
    ``_resolve_item_href`` already does for an item asset.

    The mirror resolves by the same rules as a collection's
    (``_mirror_href``: role ``collection-mirror`` with the parquet type
    first, whatever its key, then ``ITEMS_ASSET_KEYS`` by key), with two
    differences, both item-only:

    - the key ``ITEM_MIRROR_FALLBACK_KEY`` (``data``) is accepted too.
      ``sentinel-2-quarterly-cloudless-mosaics`` roles its quarter mirror
      ``["data"]`` and keys it ``data``, so nothing above claims it;
    - **every** key fallback requires the parquet media type
      (``_mirror_href``'s ``typed_keys``). A collection's key-only
      fallback exists because real catalogs key their mirror right and
      role it wrong; no Item has ever been resolved this way, so
      requiring the type costs nothing and stops an ``items``/``quads``/
      ``data`` key that points at a thumbnail or a COG from aiming the
      DuckDB scan at something that is not an items table at all.

    The overview resolves through ``overview_asset_href`` unchanged: it
    reads only ``assets``, and role ``overview`` plus an ``image/tiff``
    type means the same thing on an Item as on a Collection.
    """
    mirror = _mirror_href(
        item_document, (*ITEMS_ASSET_KEYS, ITEM_MIRROR_FALLBACK_KEY), typed_keys=True
    )
    overview = overview_asset_href(item_document)
    return (
        urljoin(item_href, mirror) if mirror is not None else None,
        urljoin(item_href, overview) if overview is not None else None,
    )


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


def band_group_segment(
    asset_keys: Sequence[str], declared_keys: AbstractSet[str]
) -> tuple[str | None, list[str]]:
    """The raster-id segment for a band group: its ``asset_keys``, in the
    override author's own order, joined with ``-`` and run through
    ``rasters.sanitize_asset_key`` -- or ``(None, warnings)`` when the
    group is refused outright.

    A group of exactly one key returns ``rasters.sanitize_asset_key(key)``
    unchanged: the 101 global-data mosaics that predate band groups depend
    on this being byte-identical to the single-asset segment they already
    carry, so a one-element group is never treated as a "group" at all.

    Two refusals, both checked on the PRE-sanitize join (never the
    sanitized one):

    - The join is already one of ``declared_keys`` -- some other item
      asset, or another band group's own segment, already sanitizes (or
      simply IS) that exact string. The group is DROPPED, never renamed
      around the collision: a synthesized id silently landing on top of
      a real asset's raster would serve the wrong bytes at that path, and
      a renamed one would not match what the override author typed in
      ``overrides.yaml``.
    - The join is longer than ``rasters.MAX_ASSET_KEY_LENGTH`` characters.
      ``sanitize_asset_key`` itself never refuses a long key -- it
      truncates and appends a hash suffix -- which is exactly wrong here:
      a synthesized segment with a hash tail is not anything an override
      author wrote, so it is refused before sanitizing ever sees it
      rather than silently produced.
    """
    joined = "-".join(asset_keys)
    if len(asset_keys) == 1:
        return sanitize_asset_key(joined), []
    if joined in declared_keys:
        return None, [
            f"band group {list(asset_keys)!r}: segment {joined!r} collides with an "
            "existing asset key; dropping the group rather than renaming it"
        ]
    if len(joined) > MAX_ASSET_KEY_LENGTH:
        return None, [
            f"band group {list(asset_keys)!r}: joined segment {joined!r} is "
            f"{len(joined)} characters, over the {MAX_ASSET_KEY_LENGTH}-character "
            "limit; dropping the group"
        ]
    return sanitize_asset_key(joined), []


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
    (1,000,000) rows of third-party parquet no admin ever reads -- so they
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


def mosaic_minzoom(bbox: Sequence[float], *, floor: int = MOSAIC_QUADKEY_ZOOM) -> int:
    """The zoom whose WebMercator tile span most closely matches one
    item's own bbox span (task-17 brief: "``MOSAIC_MIN_ZOOM`` (from the
    items' resolution)") -- the only resolution proxy available from a
    query that reads an item's ``bbox`` and nothing about its raster
    itself (no pixel size, no shape). Clamped to never go below
    ``floor`` (serving any coarser than the index's own zoom would need
    the descendant-quadkey union this module and the engine do not
    implement) and never above ``rasters.MAX_RASTER_ZOOM``.

    ``floor`` defaults to ``MOSAIC_QUADKEY_ZOOM`` -- the global index zoom
    every mosaic used before task 6 -- so every call site that predates a
    per-record floor keeps its own behavior byte for byte. A caller that
    passes a record's own ``quadkey_zoom`` override instead raises the
    clamp for that one record only; the global constant never moves.
    """
    west, south, east, north = bbox
    span = max(east - west, north - south)
    if span <= 0:
        return floor
    zoom = round(math.log2(360.0 / span))
    return max(floor, min(MAX_RASTER_ZOOM, zoom))


def zoom_for_gsd(gsd: float | None, crs: str | None, latitude: float) -> int | None:
    """The WebMercator zoom at which a raster of ground sample distance
    ``gsd`` (in ``crs``'s own units) at ``latitude`` is read at its native
    resolution -- a mosaic's own ``maxzoom`` before clamping (#36 G3),
    and ``None`` for a missing or degenerate ``gsd`` (null, non-numeric,
    zero or negative), which is how ``mosaic_for`` keeps the previous
    default (``MAX_RASTER_ZOOM``) for a mirror that carries no usable
    resolution column at all.

    The formula itself is ``probe.zoom_from_gsd``, the one this package
    already derives a COG's ``maxzoom`` and a Zarr level's zoom with --
    with ``latitude`` passed, which an item mirror can supply and a COG
    header cannot (every row carries its own footprint). Latitude matters
    for a gsd in METRES, because a WebMercator tile's ground resolution
    is ``circumference · cos(latitude) / (256 · 2**zoom)``: 30 cm NAIP at
    38.6°N is fully resolved at z19, where a z19 pixel covers 23 cm, and
    #36's own table derives exactly that from
    ``156543.03 · cos(38.6°) / 2**z ≤ gsd``.

    For a gsd in DEGREES it deliberately does not: a degree of longitude
    and a WebMercator pixel shrink by the same cosine, so the answer is
    ``round(log2(360 / (256 · gsd)))`` at every latitude (review of #40 --
    ``zoom_from_gsd`` applies the factor to the degrees→metres conversion
    as well, where it cancels; the first cut applied it only once and so
    refused a real zoom of ``gwl-fcs30d``'s own pixels above ~60°).
    """
    if not isinstance(gsd, (int, float)) or isinstance(gsd, bool):
        return None
    if gsd <= 0 or gsd != gsd or gsd in (float("inf"), float("-inf")):
        return None
    return zoom_from_gsd(float(gsd), crs, latitude=latitude)


def mosaic_maxzoom(gsd_zoom: int | None, minzoom: int) -> int:
    """A mosaic's own ``maxzoom`` (#36 G3): the finest zoom any of its
    items resolves at (``gsd_zoom``, from ``zoom_for_gsd``), clamped the
    same way ``mosaic_minzoom`` clamps its own value -- never above
    ``rasters.MAX_RASTER_ZOOM``, and never below the record's own
    ``minzoom`` (a degenerately coarse items table would otherwise
    produce an empty zoom range, serving nothing at all where it used to
    serve its index zoom).

    ``gsd_zoom is None`` (no mirror column, or nothing usable in it)
    keeps the pre-#40 value, ``MAX_RASTER_ZOOM`` (22) -- "handle missing/
    degenerate gsd (keep current default)". Deriving the ceiling is what
    stops over-zoom reads (#36 G3: "z20-z22 are advertised and served,
    each one a real range read into a 30 cm COG for an 8x upsample --
    pure upstream egress for no information"), so a mosaic that cannot
    derive one is left exactly as it was rather than guessed at.
    """
    if gsd_zoom is None:
        return MAX_RASTER_ZOOM
    return max(minzoom, min(MAX_RASTER_ZOOM, gsd_zoom))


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
    more than a couple of ``MOSAIC_QUADKEY_ZOOM`` tiles wide).

    An item crossing the antimeridian is not handled HERE, and such an
    item never reaches this function: ``mosaic_for`` drops a row whose
    ``xmin > xmax`` with a counted warning before asking for its quadkeys,
    precisely because naively swapping the corners here indexed the item
    across the whole globe and poisoned every tile's first-wins composite.
    This docstring used to say no target collection had such items, which
    stopped being true when a fourth (the sentinel-2 quarterly mosaics)
    was added -- the collection whose Alaska/Aleutians items are exactly
    why that gate exists. Splitting such an item at the seam, rather than
    dropping it, is #109."""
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


#: Serializes the ``INSTALL``/``LOAD httpfs`` pair across the mosaic scan
#: pool (#50).
#:
#: **Measured twice, not defensive.** Both statements touch one shared
#: file -- ``~/.duckdb/extensions/{version}/{platform}/httpfs.
#: duckdb_extension.info`` -- and take a lock on it even when the
#: extension is already installed and the calls are otherwise no-ops. Run
#: from several threads at once, which is exactly what
#: ``manifest._in_pool`` does now, one of them loses that lock and raises
#: ``IOException: Could not set lock on file ... Conflicting lock is held
#: ...``. The first parallel run of this code failed 6 of 450 live
#: mirrors that way; guarding ``INSTALL`` alone cut it to 3, because
#: ``LOAD`` races the same file -- so the lock covers the pair.
#:
#: Each failure degrades to ``count_items``' "could not read item count",
#: which costs that collection its mosaic for the run: a silent, random
#: subset of the catalog, which is precisely the failure mode a parallel
#: rewrite must not introduce.
#:
#: The guarded section is the extension handshake only -- microseconds
#: once the extension is cached -- never the ``count(*)`` or the scan,
#: which are the round trips the pool exists to overlap.
_INSTALL_LOCK = threading.Lock()


def _connect(url: str) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect()
    if is_http_url(url):
        with _INSTALL_LOCK:
            connection.execute("INSTALL httpfs")
            connection.execute("LOAD httpfs")
    return connection


def _set_utc(connection: duckdb.DuckDBPyConnection) -> None:
    """Pin this connection's timestamp rendering to UTC.

    **Load-bearing, and measured.** A stac-geoparquet mirror writes its
    ``datetime``/``start_datetime`` as ``timestamp[us, tz=UTC]``, and
    DuckDB renders a ``TIMESTAMPTZ`` in the SESSION's time zone, which
    defaults to the machine's. Without this, ``CAST(ts AS VARCHAR)`` of
    ``2000-01-31T23:30:00Z`` reads ``2000-02-01 00:30:00+01`` on a
    machine in CET -- so the month label derived from it
    (``_MONTH_LABEL_LENGTH``) would be ``2000-02`` here and ``2000-01``
    on the CI runner, and a step label published in a URL would depend on
    where the sync ran.

    The cast itself is what every temporal query in this module and in
    ``temporal`` uses in place of a raw timestamp aggregate (DuckDB
    raises ``ModuleNotFoundError: pytz`` on one in this environment), so
    pinning the rendering is what makes those strings mean the same thing
    everywhere.

    A ``duckdb.Error`` here propagates to the caller's own guard, which
    turns it into that collection's warning: a label nobody can place in
    time is worse than no time axis at all.
    """
    connection.execute("SET TimeZone='UTC'")


def _coalesced_time(present: Sequence[str]) -> str:
    """``coalesce()`` over whichever of ``TEMPORAL_COLUMNS`` this mirror
    carries, rendered as text -- the one timestamp expression every
    step-label query here reads. ``present`` must be ``_present_columns``'
    answer and must not be empty."""
    columns = ", ".join(_quoted_ident(name) for name in present)
    return f"CAST(coalesce({columns}) AS VARCHAR)"


def _month_label_expr(present: Sequence[str]) -> str:
    """The step label for a STEPPED mosaic that falls back to the
    timestamp (no partition key column): the first ``_MONTH_LABEL_LENGTH``
    characters of ``_coalesced_time``, i.e. a month, in ``step_labels`` and
    ``series_steps`` alike -- both read the same coalesced timestamp, so
    the substring that names a month must be the same expression in both
    or the two could disagree about where a step's label falls."""
    return f"substr({_coalesced_time(present)}, 1, {_MONTH_LABEL_LENGTH})"


def _named_steps(labels: Sequence[Any]) -> str:
    """Up to ``_MAX_REPORTED_STEPS`` labels for one summary warning, each
    one clipped to ``_MAX_REPORTED_LABEL_CHARS``.

    Every caller reports labels that FAILED a check -- an illegal
    segment, a declared value that is not a string, a step with nothing
    placeable in it -- so each one is an arbitrary third-party string,
    and the warning it lands in is published in ``full.json``. Five
    unclipped ones are five times whatever the publisher wrote."""
    reported = ", ".join(_clipped(repr(label)) for label in labels[:_MAX_REPORTED_STEPS])
    return reported + (", ..." if len(labels) > _MAX_REPORTED_STEPS else "")


def _clipped(text: str) -> str:
    """``text`` cut to ``_MAX_REPORTED_LABEL_CHARS`` with an ellipsis
    marker, which is enough of a label for a publisher to recognise which
    of theirs it is."""
    if len(text) <= _MAX_REPORTED_LABEL_CHARS:
        return text
    return text[:_MAX_REPORTED_LABEL_CHARS] + "..."


def _present_columns(
    connection: duckdb.DuckDBPyConnection, url_literal: str, wanted: Sequence[str]
) -> tuple[str, ...]:
    """Whichever of ``wanted`` the items table actually has as a
    TOP-LEVEL column, in ``wanted``'s own order (#36 G3). A
    stac-geoparquet mirror flattens an item's properties to top-level
    columns, which is where ``gsd``/``proj:transform``/``proj:code``
    live when they are present at all -- and three of the four real
    mirrors measured for #36 are missing at least one of them, so
    naming a column that does not exist in the ``SELECT`` would turn
    every one of those collections' mosaics into a caught-but-fatal
    ``duckdb.Error``. Asked once per mosaic, against ``LIMIT 0`` (no
    rows read, no bytes beyond the parquet footer this scan already
    pays for)."""
    try:
        description = connection.execute(
            f"SELECT * FROM read_parquet({url_literal}) LIMIT 0"
        ).description
    except duckdb.Error:
        return ()
    present = {entry[0] for entry in (description or ())}
    return tuple(name for name in wanted if name in present)


def _row_gsd(
    gsd_value: object, transform_value: object, code_value: object
) -> tuple[float | None, str | None]:
    """One row's ``(ground sample distance, the CRS its units are in)``
    (#36 G3): STAC's own ``gsd`` first -- which the STAC spec defines in
    METRES regardless of the item's CRS, hence a ``None`` crs, so
    ``probe._gsd_in_meters`` leaves it alone -- else
    ``proj:transform[0]`` (a pixel width in the item's own CRS units)
    paired with ``proj:code``. ``(None, None)`` when neither is usable:
    a null, a non-numeric, or a ``proj:transform`` that is not a
    non-empty sequence."""
    if isinstance(gsd_value, (int, float)) and not isinstance(gsd_value, bool):
        return float(gsd_value), None
    if isinstance(transform_value, (list, tuple)) and transform_value:
        first = transform_value[0]
        if isinstance(first, (int, float)) and not isinstance(first, bool):
            code = code_value if isinstance(code_value, str) and code_value else None
            return abs(float(first)), code
    return None, None


def item_bases(
    collection_original: Mapping[str, Any], collection_href: str
) -> dict[str, str]:
    """``{item id: that item's own absolute directory}``, read from the
    collection's own ``rel="item"`` links.

    **Why this exists.** A STAC item's asset hrefs are relative to the
    ITEM, and the item mirror (``items.parquet``) does not say where the
    item is. The pre-existing code assumed the item sits one level below
    the collection -- ``{collection dir}/{item id}/`` -- which is true for
    many publishers and false for others, and when it is false every
    resolved href 404s and the mosaic quietly serves nothing.

    A static STAC collection lists one ``rel="item"`` link per item, and
    each names that item's own JSON. Resolved against the collection's
    href, its directory is exactly the base a relative asset href needs.
    This is read from ``original`` -- the collection JSON the crawl
    already holds -- so it costs no extra request and no extra byte of
    the item scan.

    Keyed by the item JSON's filename stem, which is the item id for every
    publisher measured. First link wins on a duplicate stem, so the result
    does not depend on link order beyond the document's own.

    Measured across all 472 registry mirrors on 2026-12-14: 414 carry
    absolute asset hrefs and never reach this at all; of the 58 that carry
    relative ones, 56 have ``rel="item"`` links, and resolving through
    them reproduces the old answer for all 37 that already worked while
    correcting all 19 that 404ed. The remaining 2 have no such links and
    no absolute base anywhere -- see ``_resolve_item_href``.
    """
    return {
        item_id: href.rsplit("/", 1)[0] + "/"
        for item_id, href in item_hrefs(collection_original, collection_href).items()
    }


def item_hrefs(
    collection_original: Mapping[str, Any], collection_href: str
) -> dict[str, str]:
    """``{item id: that item's own absolute JSON href}``, read from the
    collection's own ``rel="item"`` links -- ``item_bases``' own map
    before the directory is taken off each href.

    Detection needs the document itself, not its folder, for the one Item
    an ``overrides.yaml`` id names (``manifest._mosaic_targets``): that
    href is the only thing that says where the quarter's own mirror and
    overview are declared. Keyed by the item JSON's filename stem, first
    link wins on a duplicate -- every rule in ``item_bases``' docstring,
    because that function is now this one.
    """
    links = collection_original.get("links")
    if not isinstance(links, (list, tuple)):
        return {}
    hrefs: dict[str, str] = {}
    for link in links:
        if not isinstance(link, Mapping) or link.get("rel") != ITEM_LINK_REL:
            continue
        href = link.get("href")
        if not isinstance(href, str) or not href:
            continue
        absolute = urljoin(collection_href, href)
        name = absolute.rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0] if "." in name else name
        if not stem or stem in hrefs:
            continue
        hrefs[stem] = absolute
    return hrefs


def _has_scheme(href: str) -> bool:
    """Whether ``href`` names its own scheme, i.e. whether ``urljoin``
    would ignore any base given with it. Such an href needs no base and is
    never refused for lacking one -- it still faces the https/deny-host/
    allowlist gate in ``mosaic_for`` exactly as before."""
    return bool(urlsplit(href).scheme)


def _resolve_item_href(
    items_url: str,
    item_id: str,
    href: str,
    item_bases_by_id: Mapping[str, str] | None = None,
) -> str | None:
    """An item asset's own href resolved against that item's own
    directory, or ``None`` when it is relative and nothing says where the
    item is.

    ``item_bases_by_id`` is ``item_bases``' map for the collection this
    mirror belongs to:

    * **a mapping** -- authoritative. An href with its own scheme is
      returned as-is (it needs no base). A relative one is resolved
      against this item's own directory when the map names it, and
      otherwise returns ``None``: resolving it against a GUESSED base is
      what produced the silent 404s this function exists to stop, so a
      row whose item location is genuinely unknown is refused and
      reported rather than pointed at a URL nobody published.
    * **``None``** -- the caller has no collection context (a unit test, a
      one-off), so the pre-existing ``{collection dir}/{item id}/``
      convention applies and nothing is ever refused for lacking a base.
      The same precedent ``mosaic_for``'s own ``allowed_hosts=None``
      already sets, and for the same reason: such a caller is never
      silently emptied.

    Either way the RESOLVED href is what ``mosaic_for`` gates, so an
    absolute href in a hostile row still cannot escape the host rules by
    overriding ``urljoin``'s base.
    """
    if item_bases_by_id is None:
        legacy = items_url.rsplit("/", 1)[0] + "/"
        return urljoin(f"{legacy}{item_id}/", href)
    if _has_scheme(href):
        return href
    base = item_bases_by_id.get(item_id)
    if base is None:
        return None
    return urljoin(base, href)


def count_items(items_url: str) -> tuple[int | None, list[str]]:
    """How many rows the item mirror at ``items_url`` has, or ``(None,
    warnings)`` when it cannot be read (#50).

    Exactly the ``count(*)`` ``mosaic_for`` runs first, and nothing else --
    split out so the run can price every candidate BEFORE committing to
    building any of it (``admit_within_budget``). Measured against the
    live registry: 0.60 s per mirror, versus 1.2-3.7 s for a whole
    ``mosaic_for``, so pricing the full candidate set costs a small
    fraction of building it -- and because a mirror is priced once while
    several of its own ``item_assets`` keys may each be a candidate
    (measured: 3,158 candidates over 450 distinct mirrors), the caller
    caches it per URL and asks ~7x less often than it has candidates.

    A failure is this function's own documented ``None``, never an
    exception: ``_connect``'s ``INSTALL httpfs`` and the count itself are
    both inside the guard for the same reason ``mosaic_for`` puts them
    there -- auto-detection (#36 G2a) runs this for collections nobody
    opted in, so an unreachable or malformed third-party mirror must cost
    its own candidate and no more.

    **``Exception``, not ``duckdb.Error`` (review of #50, finding 1).**
    This runs inside ``manifest._in_pool``, a bare
    ``ThreadPoolExecutor.map`` with no ``guard.item_guard`` around the
    worker -- the serial path this replaced had one around every item.
    ``map`` re-raises a worker's exception in the CALLER, so anything not
    caught here (an ``OSError`` from the extension directory, a
    ``RecursionError`` or ``TypeError`` from a malformed footer, a
    ``MemoryError``) would propagate out of the pool and abort the whole
    of ``prepare_manifests`` -- precisely the "one publisher's bad mirror
    ends the run" failure this change exists to remove. ``guard``'s own
    rule applies for the same reason it does there: ``Exception`` is
    caught (``RecursionError`` included, which is the point for a
    maliciously nested document) while ``KeyboardInterrupt`` and
    ``SystemExit`` are ``BaseException`` and still stop a run.

    The warning names the exception's TYPE for a non-``duckdb`` failure
    rather than its message, the same convention ``guard.failure_warning``
    uses: a ``duckdb.Error``'s text is a parser/IO diagnostic worth
    showing, an arbitrary exception's may quote publisher bytes.
    """
    warnings: list[str] = []
    url_literal = _quoted_literal(items_url)
    try:
        connection = _connect(items_url)
        count = connection.execute(
            f"SELECT count(*) FROM read_parquet({url_literal})"
        ).fetchone()[0]
    except duckdb.Error as exc:
        warnings.append(f"mosaic for {items_url!r}: could not read item count: {exc}")
        return None, warnings
    except Exception as exc:  # noqa: BLE001 - see the docstring: no guard in the pool.
        logger.exception("unexpected error counting items for %s", items_url)
        warnings.append(
            f"mosaic for {items_url!r}: could not read item count: unexpected "
            f"{type(exc).__name__} while reading it"
        )
        return None, warnings
    return int(count), warnings


#: ``admit_within_budget``'s admission tiers, lowest admitted first (#50).
#: Not a style preference: measured. The first cut of the budget ordered
#: candidates smallest-first alone, and against the live registry that
#: admitted 937 ML training-chip mosaics and **deferred all three of the
#: collections this feature was built for** -- ``copernicus-dem``,
#: ``glc-fcs30d`` and ``gwl-fcs30d``, the ids ``overrides.yaml`` names
#: explicitly and the ones production serves today. A budget that retires
#: a live dataset to make room for a new auto-detected one is worse than
#: the timeout it replaced, so admission is tiered before it is sized.
#:
#: ``ADMIT_OPTED_IN``: an ``overrides.yaml`` ``mosaic: true`` id. An admin
#: typed it, so it outranks anything auto-detection proposed; this is the
#: tier that keeps the three collections above.
#: ``ADMIT_SERVING``: an id the PREVIOUS manifest already carries. It is
#: being served right now, and dropping it would retire a live tileset to
#: free budget for a new one. This also makes the admitted set STABLE
#: between runs: once a mosaic is in, it stays in, instead of the set
#: churning as mirrors grow and shrink.
#: ``ADMIT_NEW``: everything auto-detection proposed for the first time.
#: Fills whatever budget the two tiers above leave, smallest first.
ADMIT_OPTED_IN = 0
ADMIT_SERVING = 1
ADMIT_NEW = 2

#: The tiers the per-run budget does not charge or cap at all -- so the
#: budget is a **growth throttle**, never an eviction policy (#50).
#:
#: **Measured, and the reason this exists.** While this change was being
#: prepared, run 49298515164 finished in 36m12s -- just under the
#: 45-minute cap it had killed four runs at -- and published 1,283 mosaics.
#: Had the budget merely *preferred* a served mosaic, the very next run
#: would have priced those 1,283 at ~24.3M item rows, fitted ~930 of them
#: into a 2,000,000-item budget, and **retired roughly 350 mosaics
#: production had just started serving**. Raster records have no graceful
#: retirement (``manifest.evaluate_circuit_breaker`` counts TILESETS only,
#: and nothing carries an unbuilt mosaic forward), so those records would
#: simply vanish and ``publish --delete`` would remove their documents.
#:
#: A sync run must never drop a dataset it is already serving to make room
#: for -- or because of -- a newly auto-detected one. So the budget
#: governs only ``ADMIT_NEW``: what one run may ADD. An admin-opted or
#: already-served mosaic is built regardless, and growth past the budget
#: waits for the next run. ``MAX_MOSAIC_ITEMS`` still bounds any single
#: mosaic in every tier.
_BUDGET_EXEMPT_TIERS = frozenset({ADMIT_OPTED_IN, ADMIT_SERVING})


@dataclass(frozen=True, slots=True)
class BudgetCandidate:
    """One priced mosaic candidate, as ``admit_within_budget`` takes it
    (#50)."""

    #: The caller's own key for the candidate, passed through untouched
    #: (``manifest`` passes the mosaic raster id).
    key: str
    #: How many items its mirror holds (``count_items``) -- ``None`` when
    #: the count could not be read.
    item_count: int | None
    #: One of ``ADMIT_OPTED_IN``/``ADMIT_SERVING``/``ADMIT_NEW``.
    tier: int = ADMIT_NEW
    #: How many PASSES over that mirror building this candidate will make
    #: -- 1 for every plain mosaic and every time series (one scan), and
    #: for a STEPPED mosaic one per planned step plus one for the
    #: fall-through plain build, since each step is its own
    #: ``WHERE``-filtered scan of the same table (the temporal-raster
    #: design, task 3). The budget charges ``item_count * scan_count``:
    #: without this a 400-step mirror of a million rows would do 400
    #: scans the budget had priced as one.
    scan_count: int = 1
    #: The largest SINGLE mosaic this candidate will build, when its
    #: steps are separate TABLES and ``item_count`` is therefore their
    #: SUM (a partition-per-file catalog, R9). ``None`` -- every other
    #: candidate -- means ``item_count`` is itself one mosaic's worth.
    #: Only the ``MAX_MOSAIC_ITEMS`` ceiling reads this; the charge is
    #: always ``item_count``, which is what the run actually pays.
    largest_items: int | None = None
    #: What the PLAIN fall-back over this candidate's own MIRROR would
    #: cost, when that is not ``item_count`` -- again the
    #: partition-per-file case, whose ``item_count`` is the sum over
    #: separate step tables while the fall-back reads the one mirror.
    #: ``None`` -- every other candidate -- means ``item_count``. Read
    #: only by the degrade-to-plain rule below, and deliberately NOT
    #: ``largest_items``: the largest step need not be the mirror.
    plain_items: int | None = None


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    """``admit_within_budget``'s answer for one candidate (#50)."""

    key: str
    item_count: int | None
    #: Whether this run builds it.
    admitted: bool
    #: Admitted, but as a PLAIN mosaic only: its stepped build costs more
    #: than the whole run budget, so no run could ever afford it, while
    #: the one plain pass over its mirror fits. The caller drops the time
    #: axis for this candidate (``manifest._build_mosaics``).
    plain_only: bool = False


def admit_within_budget(
    priced: Sequence[BudgetCandidate],
    *,
    budget: int = MAX_MOSAIC_ITEMS_PER_RUN,
) -> tuple[list[BudgetDecision], list[str]]:
    """Which priced candidates this run builds, within ``budget`` total
    items, and one warning naming each one it defers (#50).

    Returns a decision per candidate **in ``priced``'s own order** (so the
    caller's deterministic key order survives) plus the deferral
    warnings.

    **The budget throttles GROWTH; it never evicts.**
    ``_BUDGET_EXEMPT_TIERS`` -- an ``overrides.yaml`` ``mosaic: true`` id,
    and any id the previous manifest already carries -- is built whatever
    the budget says, because a run must never retire a dataset it is
    already serving to make room for a newly auto-detected one. Only
    ``ADMIT_NEW`` is charged and capped: the budget is the most one run
    may ADD.

    **Admission order within that: smallest first, then key.** Smallest
    first maximizes how many distinct new datasets one budget admits and
    means a 5-item mosaic is never displaced by a 600,000-item one.
    ``key`` breaks every remaining tie, so two runs over the same registry
    admit the same set in the same order -- ``item_count`` is a measured
    property of the mirror, not of this process.

    **A candidate over ``MAX_MOSAIC_ITEMS`` is not admitted, not charged,
    and warned about HERE** (review of #50, finding 2). Not admitting it
    is right -- ``mosaic_for`` would refuse it anyway, so paying a scan to
    be told that, or charging the budget for items that will never be
    built, would both be wrong. But an earlier cut of this docstring said
    the refusal "is reported by ``mosaic_for``'s own refusal warning",
    which was simply false: ``mosaic_for`` only ever runs for an ADMITTED
    candidate, so refusing one here meant it was dropped in total silence
    -- the one thing #50's own rule for a cap forbids. The warning is
    emitted in this function instead, and still only once per candidate
    (never both this and a deferral line).

    **A candidate whose count could not be read is admitted and charged
    nothing.** There is nothing to price it with, and the alternative --
    deferring it -- would turn one transient mirror failure into a
    silently missing dataset. ``mosaic_for`` runs its own ``count(*)``
    and reports the failure itself.

    **A candidate is charged per PASS over its mirror**
    (``BudgetCandidate.scan_count``, task 3): ``item_count * scan_count``.
    A stepped mosaic reads the same table once per step, so pricing it as
    one scan would let a 400-step mirror do 400 of them against a budget
    that saw one. The ``MAX_MOSAIC_ITEMS`` refusal above deliberately
    stays on ONE MOSAIC's items -- that ceiling is about how many items
    one mosaic may hold, and a stepped mirror's steps each hold a
    fraction of the table, so inflating it there would refuse a
    collection no step of which is oversized at all. A candidate whose
    steps are separate TABLES says which number that is with
    ``largest_items``, since its ``item_count`` is their sum (R9).

    **A stepped charge past the WHOLE budget degrades to PLAIN rather
    than deferring forever** (task 3's deferred minor, R9). A charge over
    ``budget`` cannot fit any run -- every run gets the same budget -- so
    calling it "deferred to a later run" was untrue every run, and the
    collection was silently never served. When the single plain pass over
    the same mirror DOES fit, the candidate is admitted charged
    ``plain_items``, with ``plain_only`` set so the caller builds it
    without a time axis, and the warning says exactly that. BOTH stepped
    shapes reach this: one table scanned per step (charge over
    ``item_count``) and separate step tables (``item_count`` already their
    sum, charge equal to it) -- which is why the test is against
    ``plain_items`` and not against ``item_count``.
    """
    order = sorted(
        range(len(priced)),
        key=lambda i: (priced[i].tier, priced[i].item_count or 0, priced[i].key),
    )
    admitted: set[int] = set()
    plain_only: set[int] = set()
    spent = 0
    exempt_spent = 0
    exempt_count = 0
    deferred: list[tuple[str, int, int]] = []
    degraded: list[tuple[str, int, int, int]] = []
    oversized: list[tuple[str, int, bool]] = []
    for index in order:
        candidate = priced[index]
        count = candidate.item_count
        if count is None:
            admitted.add(index)
            continue
        # One MOSAIC's items, which is ``item_count`` for every candidate
        # whose steps share one table and ``largest_items`` for one whose
        # steps are separate tables.
        largest = count if candidate.largest_items is None else candidate.largest_items
        if largest > MAX_MOSAIC_ITEMS:
            oversized.append((candidate.key, largest, candidate.largest_items is not None))
            continue
        if candidate.tier in _BUDGET_EXEMPT_TIERS:
            # Exempt, not merely preferred: see _BUDGET_EXEMPT_TIERS.
            #
            # Exempt from the BUDGET, but not from the reckoning: its items
            # are still scanned every run, and the summary line below is the
            # one cost number the runbook teaches an operator to read.
            # Leaving exempt volume out of it under-reported real per-run
            # scan work by the whole of the largest record on the service
            # (review of #111 measured ~1.0M items/night for one exempt
            # band-group record alone), so it is tracked separately and
            # reported beside `spent` rather than added to it -- adding it
            # would change what the budget MEANS.
            exempt_spent += count * max(1, candidate.scan_count)
            exempt_count += 1
            admitted.add(index)
            continue
        # Per PASS over the mirror, not per mirror: a stepped mosaic
        # scans the same table once per step (``scan_count``).
        charge = count * max(1, candidate.scan_count)
        # What the PLAIN fall-back costs instead -- ``item_count`` when
        # the steps share this candidate's one mirror, and the mirror's
        # OWN count when they are separate tables and ``item_count`` is
        # their sum. Never ``largest_items``: the largest step need not
        # be the mirror, and it is the mirror the fall-back reads.
        plain_items = count if candidate.plain_items is None else candidate.plain_items
        degrade = charge > budget >= plain_items
        if degrade:
            charge = plain_items
        if spent + charge > budget:
            # Named with the charge it would really have made, degraded
            # or not: a deferral is about what this run could not fit.
            deferred.append((candidate.key, count, charge))
            continue
        spent += charge
        admitted.add(index)
        if degrade:
            plain_only.add(index)
            degraded.append(
                (
                    candidate.key,
                    count * max(1, candidate.scan_count),
                    plain_items,
                    max(1, candidate.scan_count),
                )
            )

    decisions = [
        BudgetDecision(
            key=candidate.key,
            item_count=candidate.item_count,
            admitted=index in admitted,
            plain_only=index in plain_only,
        )
        for index, candidate in enumerate(priced)
    ]
    warnings: list[str] = []
    # Finding 2: refused outright, not postponed -- so its own wording,
    # never a deferral line (it will not fit a LATER run either), and
    # never silence. In key order, like the deferral list below.
    for key, count, per_step in sorted(oversized):
        # Whose items: a candidate whose steps are separate tables is
        # refused on the LARGEST of them, and naming it "its {count}
        # items" would read as the whole collection's.
        whose = "its largest step's" if per_step else "its"
        warnings.append(
            f"mosaic {key!r} refused: {whose} {count} items exceed MAX_MOSAIC_ITEMS "
            f"({MAX_MOSAIC_ITEMS}); no later run will build it either"
        )
    # Admitted, so never a deferral line -- and named, because a
    # collection quietly losing its time axis is exactly the silence #50's
    # rule for a cap forbids.
    for key, full_charge, plain_items, scans in sorted(degraded):
        # Steps that are separate TABLES make one scan each, so naming a
        # scan count there would be noise; one table scanned N times is
        # the case where it is the whole explanation.
        passes = f" ({full_charge // scans} over {scans} scan(s))" if scans > 1 else ""
        warnings.append(
            f"mosaic {key!r} is served as ONE plain mosaic with no time axis: building "
            f"its steps would read {full_charge} items{passes}, past the whole run's "
            f"mosaic item budget ({budget}, MAX_MOSAIC_ITEMS_PER_RUN), which no later "
            f"run would fit either; the one pass over its whole mirror ({plain_items} "
            f"items) fits and is what was built"
        )
    if deferred:
        # Named individually, never as a bare count (#50's own rule for a
        # cap: "it silently defers datasets -- if used, log what was
        # deferred"), and in key order rather than admission order so the
        # list reads like the manifest does. ``guard``'s per-kind warning
        # ceiling bounds the list itself.
        for key, count, charge in sorted(deferred):
            # The charge is named only when it EXCEEDS the item count --
            # i.e. only for a stepped candidate, whose steps are each
            # their own scan of the same mirror. Otherwise this line stays
            # what every run has printed since #50. Strictly greater, not
            # merely different: a candidate degraded to plain above and
            # then deferred anyway carries ``charge == plain_items``,
            # BELOW its own count, and integer division printed that as
            # "over 0 scan(s)" (review finding M2). The degrade already
            # has a warning line of its own naming both numbers.
            scans = f" over {charge // count} scan(s)" if count and charge > count else ""
            warnings.append(
                f"mosaic {key!r} deferred to a later run: its {count} items{scans} do not fit "
                f"this run's remaining mosaic item budget ({spent} of "
                f"{budget} spent, MAX_MOSAIC_ITEMS_PER_RUN)"
            )
        exempt = (
            f"; {exempt_count} budget-exempt mosaic(s) scanned a further "
            f"{exempt_spent} items"
            if exempt_count
            else ""
        )
        warnings.append(
            f"mosaic item budget: {len(admitted)} mosaic(s) built with {spent} of "
            f"{budget} items; {len(deferred)} deferred{exempt}"
        )
    return decisions, warnings


def mosaic_for(
    items_url: str,
    asset_keys: Sequence[str],
    bbox: Sequence[float] | None,
    *,
    max_items: int = MAX_MOSAIC_ITEMS,
    denied_hosts: AbstractSet[str] = frozenset(),
    allowed_hosts: AbstractSet[str] | None = None,
    item_bases_by_id: Mapping[str, str] | None = None,
    step: str | None = None,
    step_column: str | None = None,
    quadkey_zoom: int = MOSAIC_QUADKEY_ZOOM,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Build one MosaicJSON-shaped document for ``asset_keys`` of every
    item in ``items_url``'s table (task-17 brief).

    ``quadkey_zoom`` (task-6 brief) is this record's OWN quadkey index
    floor, keyword-only and defaulting to the global
    ``MOSAIC_QUADKEY_ZOOM`` so every caller that predates it keeps today's
    document byte for byte. It becomes the document's own
    ``"quadkey_zoom"`` field (what the engine's ``resolve_hrefs`` reads to
    index and serve this one record -- never a global the engine assumes)
    and the floor ``mosaic_minzoom`` clamps this record's own ``minzoom``
    to. Raising it for one record never touches another's: the global
    constant this default comes from is never reassigned.

    ``asset_keys`` is a BAND GROUP in composite order (task-4 brief):
    one key for every mosaic that predates band groups, several for an
    ``overrides.yaml`` entry that names a group. There is no
    str-or-sequence polymorphism -- a single asset is the one-element
    sequence ``["visual"]``, so every call site says which it means.

    **One scan, never one per band.** The group becomes one href column
    per key on the ONE ``ORDER BY id`` scan this function already runs,
    in the declared order, so a three-band group costs exactly what a
    one-band mosaic costs.

    **Document shape.** A group of ONE key emits today's flat
    ``items: list[str]`` and no ``assets`` key at all -- byte for byte
    what the live mosaics already hold. A group of several emits
    ``items: {asset key: [href, ...]}``, equal-length parallel arrays
    keyed by the RAW asset key, plus a sibling ``assets`` naming the band
    order. ``tiles`` is identical in both: its integer indexes address
    the same position of EVERY band array at once.

    Returns ``(None, warnings)`` when the collection has more than
    ``max_items`` items (named in the one warning -- since #42 that
    ceiling is ``MAX_MOSAIC_ITEMS``' own tunable one, about what a sync
    run can afford, not about what one document can hold: the document
    the payload becomes is sharded by ``shard_mosaic``) or when nothing
    in the table carries a non-null href for the group at all (including
    a key not existing in the table's ``assets`` struct -- a
    ``duckdb.Error`` there is caught and turned into the same kind of
    warning, never raised).

    **Every band or none** (the design's intersection, applied at INDEX
    time). A row is written only when every key in the group resolves
    past the gates below AND its bbox satisfies ``xmin <= xmax``. A
    partial row cannot be written: a short band array would mis-align the
    shared ``tiles`` index, so one item's red would be served with
    another's green. Rows dropped for a missing band are counted per band
    and reported in ONE warning naming the band; rows dropped for an
    antimeridian bbox are counted and reported in ONE warning of their
    own. Never one warning per row -- a mirror can have up to
    ``max_items`` rows.

    **An antimeridian bbox is dropped, not clamped** (Review Focus 1).
    ``quadkeys_for_bbox`` is not written for ``xmin > xmax``: it swaps
    the two, which indexes the item across the whole globe and poisons
    the engine's first-wins composite for every tile in between. A row no
    honest index can place is better missing than wrong. A group of ONE
    key is gated the same way, since the same swap was always wrong.

    **Href gate (final review, I1).** Every resolved item href is checked
    with the SAME ``rasters._is_https``/``_denied_host_reason`` gate
    ``rasters.candidates()`` already applies to a collection-level COG/
    Zarr asset (``_cog_skip_reason``) -- a mosaicked collection's
    ``items.parquet`` is third-party publisher data, read here with no
    schema guarantee at all, so an item row naming an ``http://`` or
    metadata-service/denied-host href is skipped (never written to
    ``items``/``tiles``) rather than handed to GDAL at request time
    inside the Lambda. Sync-time, not request-time: one rule in one
    module, and it costs nothing on the serving path. EVERY band's href
    passes the same gate, and the first band to fail it drops the whole
    row (there is no half-admitted item), counted once in that gate's own
    total. Skipped rows are
    folded into ONE summary warning rather than one per row -- an
    attacker-controlled parquet can have up to ``max_items``
    (``MAX_MOSAIC_ITEMS``, 1,000,000) rows, and §8's "one item costs only
    itself" convention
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

    **Relative asset hrefs.** ``item_bases_by_id`` is ``item_bases``' map
    for this mirror's collection; see ``_resolve_item_href`` for what a
    mapping and a ``None`` each mean. A row whose asset href is relative
    and whose item location that map does not name is skipped rather than
    resolved against a guess, and the skipped rows are folded into ONE
    summary warning (the same one-warning-per-kind rule the host gates
    above follow, and for the same reason: a mirror can have up to
    ``max_items`` rows). That warning is the whole point of the change:
    such a collection used to build a document full of 404s and report
    nothing at all.

    **GSD-derived ``maxzoom`` (#36 G3).** The one scan below also reads
    whichever of ``gsd``/``proj:transform``/``proj:code`` the mirror
    actually carries (``_present_columns`` -- naming an absent column
    would fail the whole scan), and the document's ``maxzoom`` becomes
    ``mosaic_maxzoom`` of the finest zoom any SURVIVING row resolves at
    (``zoom_for_gsd``, at that row's own centre latitude) instead of a
    hardcoded ``MAX_RASTER_ZOOM``. A mirror with no usable resolution
    column anywhere keeps ``MAX_RASTER_ZOOM``, exactly as before. No
    extra query and no extra request: the columns ride along on the
    ``ORDER BY id`` scan this function already runs.

    **One time step** (the temporal-raster design's "What a temporal
    record carries"). ``step`` and ``step_column`` together restrict the
    scan to one partition value -- ``WHERE "quarter" = '2025.Q4'`` --
    which is how a ``STEPPED`` collection builds one complete spatial
    mosaic per step out of ONE mirror: the partition value is a COLUMN of
    the table this function was given, so no other file is fetched and
    nothing but the ``WHERE`` changes. The filter is applied to the
    ``count(*)`` as well as to the scan, so ``max_items`` prices the step
    actually being built rather than every step at once.

    ``step`` is publisher data and is quoted as a LITERAL
    (``_quoted_literal``), never interpolated: a value carrying a quote
    matches nothing and raises nothing. ``step_column`` is quoted as an
    IDENTIFIER, and it comes from the collection's own
    ``partition:keys``.

    ``step`` without ``step_column`` is REFUSED with a warning rather
    than silently ignored: ignoring it would publish every step's items
    as that one step's mosaic, which is a wrong document rather than a
    missing one. ``step_column`` without ``step`` filters nothing --
    there is no value to filter on -- and is the no-step path exactly.

    A document actually built is never checked against contracts.md §8's
    byte cap here -- that happens for free at write time, through the
    same bounded writer every other generated document already goes
    through (``documents.write_documents``): one oversized mosaic costs
    only its own write, exactly like one oversized tileset TileJSON.
    """
    warnings: list[str] = []
    url_literal = _quoted_literal(items_url)
    keys = tuple(asset_keys)
    # Named in every warning below, so an operator reading a failed run
    # can tell WHICH step of a 264-step collection failed. Empty when
    # there is no step, which keeps the no-step path's warnings byte for
    # byte what they were.
    step_note = f" step {step!r}" if step is not None else ""
    if not keys:
        warnings.append(f"mosaic for {items_url!r}{step_note} refused: no asset key to scan for")
        return None, warnings
    if len(set(keys)) != len(keys):
        # There is no honest document for a repeated key: ``items`` is
        # KEYED by the asset key, so the repeat collapses into one array
        # holding the same item twice, while ``assets`` claims two bands
        # -- contracts.md §8's arrays are parallel and equal in length,
        # and that shape is neither. Refused rather than de-duplicated:
        # dropping the repeat would silently publish a two-band group
        # under a three-band id.
        repeated = sorted({key for key in keys if keys.count(key) > 1})
        warnings.append(
            f"mosaic for {items_url!r} asset group {list(keys)!r}{step_note} refused: "
            f"asset key(s) {', '.join(repr(key) for key in repeated)} repeat, and a "
            "band group's href arrays are keyed by the asset key, so a repeat has no "
            "document shape at all"
        )
        return None, warnings
    # One key renders exactly as it did before band groups, so every
    # warning of a single-asset mosaic is byte for byte what it was; a
    # group says so and names its whole band order.
    asset_note = repr(keys[0]) if len(keys) == 1 else f"group {list(keys)!r}"
    if step is not None and step_column is None:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note} refused: a step "
            "needs the partition column to filter on (step_column); building it without "
            "one would publish every step's items as this step's mosaic"
        )
        return None, warnings
    where = ""
    if step is not None and step_column is not None:
        where = f"WHERE {_quoted_ident(step_column)} = {_quoted_literal(step)}"

    try:
        # #39: opening the connection is inside the guard too. Auto-
        # detection means this runs for collections nobody opted in, so
        # ``INSTALL httpfs`` failing (no extension repository reachable,
        # a read-only extension directory) must degrade to this
        # function's documented "(None, warnings)", never raise out of
        # it.
        connection = _connect(items_url)
        count = connection.execute(
            f"SELECT count(*) FROM read_parquet({url_literal}) {where}"
        ).fetchone()[0]
    except duckdb.Error as exc:
        warnings.append(f"mosaic for {items_url!r}: could not read item count: {exc}")
        return None, warnings

    if count > max_items:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note} refused: {count} items "
            f"exceeds MAX_MOSAIC_ITEMS ({max_items})"
        )
        return None, warnings

    # One href column per band, in the group's declared order, on the ONE
    # scan -- a three-band group is one query, never three.
    href_select = "".join(f", assets.{_quoted_ident(key)}.href" for key in keys)
    # #36 G3: whichever resolution columns this mirror actually has, added
    # to the ONE scan this module already runs (never a second query).
    gsd_columns = _present_columns(
        connection, url_literal, (GSD_COLUMN, PROJ_TRANSFORM_COLUMN, PROJ_CODE_COLUMN)
    )
    gsd_select = "".join(f", {_quoted_ident(name)}" for name in gsd_columns)
    # The row is ``id`` + four bbox columns (5) + one href per band, so
    # the resolution tail starts at ``5 + len(keys)`` -- it was a
    # hardcoded 6 when there was always exactly one href column.
    gsd_at = {name: 5 + len(keys) + offset for offset, name in enumerate(gsd_columns)}
    try:
        rows = connection.execute(
            f"""
            SELECT id, bbox.xmin, bbox.ymin, bbox.xmax,
                   bbox.ymax{href_select}{gsd_select}
            FROM read_parquet({url_literal})
            {where}
            ORDER BY id
            """
        ).fetchall()
    except duckdb.Error as exc:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: could not read "
            f"items table: {exc}"
        )
        return None, warnings

    # "items" + index-referencing "tiles" (module docstring): a grid
    # item's href is written out exactly once here, however many
    # quadkeys its bbox overlaps -- each quadkey's own list in "tiles"
    # repeats only this item's small integer position in "items", never
    # its href string again.
    #
    # One list per band, all of them the same length: a row either
    # appends to EVERY band's list or to none of them, which is what lets
    # one ``tiles`` index address the whole group.
    items_by_key: dict[str, list[str]] = {key: [] for key in keys}
    group_index: dict[tuple[str, ...], int] = {}
    tiles: dict[str, list[int]] = {}
    item_bbox: list[float] | None = None
    used = 0
    denied = 0
    not_allowed = 0
    unresolved = 0
    antimeridian = 0
    missing_band: dict[str, int] = dict.fromkeys(keys, 0)
    unresolved_example: str | None = None
    refused_hosts: set[str] = set()
    # #36 G3: the FINEST zoom any surviving row resolves at -- the finest
    # item is what the mosaic can genuinely show, so refusing above the
    # coarsest or the average would hide real pixels. Each row is
    # converted at its OWN centre latitude (``zoom_for_gsd``): a
    # collection spanning -60..80 has no single latitude, and the same
    # 30 m item resolves at z12 near the equator and z11 at 60°.
    gsd_zoom: int | None = None
    for row in rows:
        item_id, xmin, ymin, xmax, ymax = row[:5]
        row_hrefs = row[5 : 5 + len(keys)]
        if xmin is None or ymin is None or xmax is None or ymax is None or item_id is None:
            continue
        if all(href is None for href in row_hrefs):
            # Nothing of this group at all -- the pre-band-group "no href
            # for that asset" row, skipped in silence then and now, and
            # reported only by the "no item carries that asset" refusal
            # when EVERY row is like this.
            continue
        if any(href is None for href in row_hrefs):
            # Some bands, not all: the intersection drops it from every
            # band array, and says which band was missing. Unreachable
            # for a group of one, where "some" and "all" are the same
            # row -- so a single-asset mosaic's warnings are unchanged.
            for key, href in zip(keys, row_hrefs, strict=True):
                if href is None:
                    missing_band[key] += 1
            continue
        if float(xmin) > float(xmax):
            # Review Focus 1: an antimeridian-crossing bbox, which
            # ``quadkeys_for_bbox`` answers by swapping the two and
            # indexing the item across the globe. Dropped, never clamped.
            antimeridian += 1
            continue
        row_bbox = [float(xmin), float(ymin), float(xmax), float(ymax)]
        resolved_group: list[str] = []
        for href in row_hrefs:
            resolved = _resolve_item_href(items_url, item_id, href, item_bases_by_id)
            if resolved is None:
                # Relative, and nothing says where this item is. Counted,
                # not guessed -- see _resolve_item_href.
                unresolved += 1
                if unresolved_example is None:
                    unresolved_example = href
                break
            # I1 (final review): the one href path that bypassed
            # rasters._cog_skip_reason's own https/deny-host gate -- a
            # hostile or malformed items.parquet row (http://, a metadata-
            # service host, an absolute-URL override that defeats
            # urljoin's own resolution) is skipped here, never written to
            # items/tiles, never handed to GDAL at request time.
            if not _is_https(resolved) or _denied_host_reason(resolved, denied_hosts) is not None:
                denied += 1
                break
            # #36 "Host safety": the allowlist half of the same gate -- a
            # denylist cannot keep a million publisher-supplied rows from
            # naming a host nothing in the registry has ever served.
            if allowed_hosts is not None:
                host = _hostname(resolved)
                # ``host is None`` is reachable even here, where
                # ``_is_https`` has already passed (review of #39, finding
                # 5): that check is a scheme prefix test, so a row whose
                # resolved href is ``https:///a.tif`` -- no authority at
                # all, which ``urljoin`` preserves -- is https with NO
                # hostname. Refused like any other host outside the
                # allowlist, and deliberately not added to
                # ``refused_hosts``: there is no host to name, and an
                # empty string in that warning's own list would read as
                # one.
                if host is None or host not in allowed_hosts:
                    not_allowed += 1
                    if host is not None:
                        refused_hosts.add(host)
                    break
            resolved_group.append(resolved)
        if len(resolved_group) != len(keys):
            # One band failed a gate, so the whole row fails it: a
            # half-admitted item would mis-align every other band array.
            # Counted once, in that gate's own total, by the ``break``
            # above.
            continue
        # Only now, past EVERY gate (review of this PR, finding 1): this is
        # the first row the mosaic actually serves. It used to be latched
        # before the gates below, so a row that was then skipped -- for an
        # unresolvable relative href, a non-https or denied host, or a host
        # outside the allowlist -- still seeded the document's ``minzoom``
        # resolution proxy and its ``bounds`` fallback, and no surviving
        # row ever overwrote it. A mosaic could therefore take its zoom
        # floor from an item it does not contain.
        #
        # Still the FIRST surviving row's bbox rather than a union of all
        # of them: ``mosaic_minzoom`` reads it as ONE item's span, its only
        # proxy for item resolution, so a union would collapse every
        # mosaic to ``MOSAIC_QUADKEY_ZOOM``. (``bounds`` would arguably
        # prefer the union, but it is only reached when the collection
        # declares no extent of its own, and widening it is a document-
        # value change beyond this fix.)
        if item_bbox is None:
            item_bbox = row_bbox
        # De-duplicated on the whole GROUP, not on one band: two rows
        # sharing every band's href are the same item, and a row sharing
        # only its red band is not.
        group = tuple(resolved_group)
        index = group_index.get(group)
        if index is None:
            index = len(items_by_key[keys[0]])
            group_index[group] = index
            for key, band_href in zip(keys, group, strict=True):
                items_by_key[key].append(band_href)
        for quadkey_at_zoom in quadkeys_for_bbox(row_bbox, quadkey_zoom):
            tiles.setdefault(quadkey_at_zoom, []).append(index)
        used += 1
        # #36 G3, after every gate above: a row this mosaic does not
        # actually serve never raises its ceiling either.
        row_gsd, row_crs = _row_gsd(
            row[gsd_at[GSD_COLUMN]] if GSD_COLUMN in gsd_at else None,
            row[gsd_at[PROJ_TRANSFORM_COLUMN]] if PROJ_TRANSFORM_COLUMN in gsd_at else None,
            row[gsd_at[PROJ_CODE_COLUMN]] if PROJ_CODE_COLUMN in gsd_at else None,
        )
        row_zoom = zoom_for_gsd(row_gsd, row_crs, (row_bbox[1] + row_bbox[3]) / 2.0)
        if row_zoom is not None:
            gsd_zoom = row_zoom if gsd_zoom is None else max(gsd_zoom, row_zoom)

    if unresolved:
        # Named as the publisher-data problem it is, with the href that
        # could not be placed, and WITHOUT claiming a spec violation:
        # stac-geoparquet says of an asset href "Relative and absolute URI
        # are both allowed", so a relative one is legal and the missing
        # piece is the collection's own rel="item" links.
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: {unresolved} item href(s) "
            f"skipped -- relative (e.g. {unresolved_example!r}) with no resolvable "
            "base: the collection has no rel=\"item\" link naming the item's own "
            "location, so where the asset lives cannot be known. Relative hrefs are "
            "legal; publish the collection's item links, or absolute asset hrefs, to "
            "make this collection mosaicable"
        )
    if denied:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: {denied} item href(s) "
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
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: {not_allowed} item href(s) "
            f"skipped (host not in the mosaic host allowlist: {named}) -- "
            "add it under overrides.yaml's mosaic_hosts to allow it"
        )
    missing = {key: count for key, count in missing_band.items() if count}
    if missing:
        # ONE warning for the whole group, naming each band and its total
        # -- never one per row, and never one per band either: an
        # operator reading it wants to know which band the publisher
        # does not always ship.
        named_bands = ", ".join(f"{key!r} ({count})" for key, count in missing.items())
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: item(s) dropped "
            f"from every band because one band of the group has no href: {named_bands} "
            "-- a band group serves only items that carry every band, since a short "
            "band array would mis-align the shared tile index"
        )
    if antimeridian:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: {antimeridian} "
            "item(s) skipped -- the bbox crosses the antimeridian (xmin > xmax), which "
            "no quadkey index here can place without spanning the globe"
        )

    if used == 0 or item_bbox is None:
        warnings.append(
            f"mosaic for {items_url!r} asset {asset_note}{step_note}: no item carries "
            "that asset; skipped"
        )
        return None, warnings

    minzoom = mosaic_minzoom(item_bbox, floor=quadkey_zoom)
    document_bounds = list(bbox) if bbox else item_bbox
    document: dict[str, Any] = {
        "quadkey_zoom": quadkey_zoom,
        "minzoom": minzoom,
        "maxzoom": mosaic_maxzoom(gsd_zoom, minzoom),
        "bounds": document_bounds,
        # A group of one stays the flat array the 101 live mosaics hold,
        # with no ``assets`` key at all; a group of several becomes
        # parallel arrays plus the band order (contracts.md §8).
        "items": (
            items_by_key[keys[0]] if len(keys) == 1 else {key: items_by_key[key] for key in keys}
        ),
        "tiles": {quadkey_at_zoom: tiles[quadkey_at_zoom] for quadkey_at_zoom in sorted(tiles)},
        "item_count": used,
    }
    if len(keys) > 1:
        document["assets"] = list(keys)
    return document, warnings


def step_labels(
    items_url: str, *, partition_key: str | None, max_steps: int
) -> tuple[list[str], list[str]]:
    """``(labels oldest-first, warnings)`` -- the time steps the item
    table at ``items_url`` actually has (the temporal-raster design's
    "Step labels").

    **One table, one column.** ``items_url`` is the ONE mirror the record
    holds, and a partitioned collection's steps are a COLUMN of it, not
    other files: nothing here fetches a sibling partition. ``classify``
    cannot tell a whole-collection mirror from one partition's, so the
    caller owns passing the right URL and this reads whatever it is
    given.

    Where a label comes from, in order:

    1. ``partition_key``'s own value, when the collection declares the
       key and the table carries it (``quarter=2025.Q4`` -> ``2025.Q4``).
       The publisher's own name for the step is the best label there is,
       and it is the one their directory layout already publishes. A
       HIVE-partitioned mirror -- ``quarter=*/items.parquet``, which is
       the real Sentinel-2 shape -- carries the key as a column DuckDB
       derives from the path, so reading it as a column covers both a
       mirror that stores the key and one that only names it in a
       directory. That is also the mirror shape whose many timestamps
       ``temporal.classify`` judges per partition off this same column,
       which is what gets such a mirror here as ``STEPPED`` rather than
       declined as a scene archive. Against ONE partition's parquet the
       key is usually neither stored nor in the path, which is warned
       about and falls through to rule 2.
    2. ``datetime``/``start_datetime``/``end_datetime`` normalised to
       MONTH (``2000-01``), when no partition value exists. Month is the
       granularity the design fixes for a derived label.
    3. Neither available -> no labels, and a warning. A collection with
       no time column cannot have a time axis.

    **Oldest first** is the contract (``default_step`` is the LAST
    label), and it is ordered by the step's own earliest timestamp, never
    by the label's spelling: a publisher's partition names need not sort
    chronologically (``autumn`` before ``winter`` alphabetically, after
    it in a year). The label's own order is the tiebreak, and the only
    order available when the table carries no timestamp at all.

    Two classes of label are DROPPED with a warning rather than
    published:

    * one that is not already a legal path segment
      (``ids.is_valid_segment``, which is the one home of that character
      set: a segment is legal exactly when it is a fixed point of
      ``sanitize_segment``). A label is a URL segment
      (``/raster/{id}/{preset}/{step}/...``) and a WMTS ``<Value>``, and
      it is REFUSED rather than renamed: the renamed segment names a step
      the publisher's own data does not have, so a client reading the
      label back out of the TileJSON would ask for a step the engine
      cannot find, and the publisher would have no way to tell why.
      (``2025.Q4``, the headline case, is already legal.)
    * one with no row a mosaic could place -- every row's ``id`` or
      ``bbox`` NULL (REVIEW FOCUS 3). Advertising such a step would make
      the engine 404 on a step the TileJSON promised. A step whose rows
      exist but whose hrefs are all refused (the host allowlist) cannot
      be seen from here, which has no asset key: that step drops out
      where its own ``mosaic_for`` comes back ``None`` and no per-step
      payload is recorded.

    **``max_steps`` is a refusal, not a cap.** The group-by below reads
    one row per DISTINCT label, so it is as unbounded as the publisher's
    partition column -- and no count has been taken anywhere before it
    when the axis was DECLARED (``temporal.classify`` short-circuits on a
    declaration and issues no SQL). A table whose distinct-label count
    runs past ``_STEP_LABEL_CEILING_FACTOR`` times ``max_steps`` has no
    axis this service would serve anyway, so it is refused with a warning
    and ``([], warnings)`` -- no axis, a plain mosaic, never a crash. The
    probe that decides it is itself bounded only in what crosses into
    Python, not in memory: DuckDB plans the ``LIMIT`` around the
    ``DISTINCT`` as a ``STREAMING_LIMIT`` over a blocking
    ``HASH_GROUP_BY``, so the whole distinct set is materialised before
    the ``LIMIT`` ever cuts anything (measured ~1.2 GB peak RSS at 20M
    distinct labels). What the ``substr`` cut below actually buys is
    removing the unbounded label-LENGTH vector a raw column read would
    carry; the table's distinct-label count itself stays unbounded, and
    the guard accepts that -- a cheap pre-gate on it is future work.
    ``max_steps`` is passed in rather than read here for the reason
    ``manifest._capped_steps`` documents: every caller reads
    ``rasters.MAX_STEPS_PER_RASTER`` once per run at its own call site.

    Failure is a warning and ``([], warnings)``, never an exception, for
    the reason ``count_items`` documents: this runs inside the mosaic
    scan pool with no guard around the worker.
    """
    warnings: list[str] = []
    url_literal = _quoted_literal(items_url)
    try:
        connection = _connect(items_url)
        _set_utc(connection)
        present = _present_columns(connection, url_literal, TEMPORAL_COLUMNS)
        key = (
            _present_columns(connection, url_literal, (partition_key,))
            if partition_key is not None
            else ()
        )
        if not key and not present:
            return [], [
                f"steps for {items_url!r}: no time column "
                f"({', '.join(TEMPORAL_COLUMNS)}) and no partition column to take a "
                "step label from"
            ]
        if partition_key is not None and not key:
            # The collection declares the key and this table does not
            # carry it, so the labels below are derived from the
            # timestamp instead. Worth saying: against ONE partition's
            # own parquet that is a month label for what the publisher
            # calls a quarter, and the fix is to point this at the
            # collection's partition glob (where DuckDB exposes the hive
            # key as a column) rather than at one partition.
            warnings.append(
                f"steps for {items_url!r}: partition key {partition_key!r} is not a "
                "column of this table; step labels come from the timestamp instead"
            )
        label_select = (
            # Cut in SQL, never in Python: a partition value is a
            # third-party string of any length, it is read once per
            # distinct value, and it is reported in warnings that land in
            # ``full.json``. One character past the longest legal segment
            # (``ids.sanitize_segment``'s 200), so a label that needed
            # cutting still fails ``is_valid_segment`` below and is
            # dropped rather than served under a shortened name.
            f"substr(CAST({_quoted_ident(key[0])} AS VARCHAR), 1, {_MAX_STEP_LABEL_LENGTH})"
            if key
            else _month_label_expr(present)
        )
        # The cheap guard the group-by below cannot do for itself: it
        # reads one row per DISTINCT label, and nothing upstream has
        # counted anything (a DECLARED ``partition:strategy: temporal``
        # short-circuits ``temporal.classify``, so no inference
        # aggregate runs either). A label count a small multiple past
        # the cap cannot yield an axis this service would serve anyway
        # -- ``_capped_steps`` keeps the newest ``max_steps`` -- so the
        # whole table is refused here.
        #
        # ``LIMIT ceiling + 1`` around the DISTINCT, never
        # ``count(DISTINCT ...)``: either way DuckDB builds the whole
        # distinct set before a LIMIT on top of a DISTINCT cuts anything
        # -- the planner puts a blocking ``HASH_GROUP_BY`` under a
        # ``STREAMING_LIMIT``, so memory here stays linear in the
        # table's own distinct-label count, not in ``ceiling``. What the
        # LIMIT actually bounds is only what crosses into Python: at most
        # ``ceiling + 1`` labels of at most ``_MAX_STEP_LABEL_LENGTH``
        # characters come back from ``fetchone()``, so the answer is
        # "more than the ceiling" rather than a true total, which is all
        # the decision needs -- the guard accepts the in-DuckDB cost as
        # the price of not counting twice; a cheap pre-gate on distinct
        # count is future work. Same guard, same reason, as
        # ``mosaic_for``'s and ``series_steps``' own count refusals (the
        # 2026-12-30 OOM).
        ceiling = max_steps * _STEP_LABEL_CEILING_FACTOR
        probed_labels = int(
            connection.execute(
                f"""
                SELECT count(*) FROM (
                    SELECT DISTINCT {label_select}
                    FROM read_parquet({url_literal})
                    LIMIT {ceiling + 1}
                )
                """
            ).fetchone()[0]
        )
        if probed_labels > ceiling:
            return [], [
                *warnings,
                f"steps for {items_url!r}: more than {ceiling} distinct step label(s), "
                f"which is {_STEP_LABEL_CEILING_FACTOR}x MAX_STEPS_PER_RASTER "
                f"({max_steps}); the step labels are not read and the collection is "
                "served as a plain mosaic with no time axis",
            ]
        # The step's own earliest timestamp; the label itself when the
        # table carries no timestamp at all (a partition column alone).
        order_select = f"min({_coalesced_time(present)})" if present else label_select
        rows = connection.execute(
            f"""
            SELECT {label_select} AS label,
                   count(*) FILTER (
                       WHERE id IS NOT NULL
                         AND bbox.xmin IS NOT NULL AND bbox.ymin IS NOT NULL
                         AND bbox.xmax IS NOT NULL AND bbox.ymax IS NOT NULL
                   ) AS placeable,
                   {order_select} AS earliest
            FROM read_parquet({url_literal})
            GROUP BY label
            ORDER BY earliest NULLS LAST, label
            """
        ).fetchall()
    except duckdb.Error as exc:
        return [], [f"steps for {items_url!r}: could not read the step labels: {exc}"]
    except Exception as exc:  # noqa: BLE001 - no guard in the pool; see count_items.
        logger.exception("unexpected error reading step labels from %s", items_url)
        return [], [
            f"steps for {items_url!r}: could not read the step labels: unexpected "
            f"{type(exc).__name__} while reading it"
        ]

    labels: list[str] = []
    unlabelled = 0
    renamed: list[str] = []
    empty: list[str] = []
    for label, placeable, _earliest in rows:
        if not isinstance(label, str) or not label:
            # A NULL partition value or a NULL timestamp: a row that is
            # in no step at all. Counted, never guessed into one.
            unlabelled += 1
            continue
        if not is_valid_segment(label):
            renamed.append(label)
            continue
        if not placeable:
            empty.append(label)
            continue
        labels.append(label)

    if unlabelled:
        warnings.append(
            f"steps for {items_url!r}: {unlabelled} group(s) of rows carry no step "
            "label at all (a NULL partition value or timestamp) and are in no step"
        )
    if renamed:
        warnings.append(
            f"steps for {items_url!r}: step label(s) {_named_steps(renamed)} dropped -- "
            "a label is a URL path segment and these carry characters it cannot, so "
            "serving them would advertise a step under a name the data does not use"
        )
    if empty:
        warnings.append(
            f"steps for {items_url!r}: step label(s) {_named_steps(empty)} dropped -- "
            "no item in them carries both an id and a bbox, so the step has no mosaic "
            "to serve"
        )
    return labels, warnings


def series_steps(
    items_url: str,
    asset_key: str,
    *,
    max_items: int = MAX_MOSAIC_ITEMS,
    denied_hosts: AbstractSet[str] = frozenset(),
    allowed_hosts: AbstractSet[str] | None = None,
    item_bases_by_id: Mapping[str, str] | None = None,
    quadkey_zoom: int = MOSAIC_QUADKEY_ZOOM,
) -> tuple[dict[str, str], dict[str, Any], list[str]]:
    """``(label -> that step's own asset href, meta, warnings)`` for a
    ``temporal.Shape.SERIES`` -- one footprint, one item per step.

    **No quadkey index at all**, which is the design's headline saving:
    one item per step has nothing to index, and building one anyway is
    where 45.8 MB of ``openlandmap-ecodatacube`` document bytes went. The
    record points at the publisher's own COG per step, so each step's
    "mosaic" is one href.

    ``meta`` carries the document header that index would have carried --
    ``bounds``, ``minzoom``, ``maxzoom`` -- computed exactly as
    ``mosaic_for`` computes them (``mosaic_minzoom`` of the first
    surviving row's bbox, ``mosaic_maxzoom`` of the finest
    ``zoom_for_gsd`` any surviving row resolves at), from the same
    columns, in the same single scan. The record's own zoom range must
    not change just because the collection stopped paying for an index.
    ``{}`` when no step survives.

    ``quadkey_zoom`` (task 6 follow-up, controller ruling) is the SAME
    per-record floor ``mosaic_for`` takes -- never used to build an
    index here (there is none), only passed straight through as
    ``mosaic_minzoom``'s own ``floor``, so a target whose time shape
    happens to classify as SERIES advertises the identical ``minzoom`` a
    STEPPED or PLAIN build of the same override would. Defaulting to
    ``MOSAIC_QUADKEY_ZOOM`` keeps every pre-existing call site byte for
    byte.

    Labels are ``step_labels``' rule 2 -- the timestamp normalised to
    MONTH -- and face the same ``ids.is_valid_segment`` gate for the same
    reason. There is no partition value to prefer here: a collection with
    a temporal partition key classifies as ``STEPPED``, not ``SERIES``.
    The first item of a month wins, oldest first.

    **The same href gate as a mosaic** (``mosaic_for``'s I1). A series'
    per-step href becomes the record's own ``read_url``, so it reaches
    GDAL exactly as a mosaic item's does -- ``denied_hosts``,
    ``allowed_hosts`` and ``item_bases_by_id`` mean what they mean there,
    with the same defaults, and a refused row is folded into one summary
    warning rather than one per row.

    **``max_items`` is the same refusal ``mosaic_for`` makes, for the same
    reason, and it is not optional here.** This scan ``fetchall``s the
    whole table, and the path is reachable with no count taken anywhere
    before it: ``temporal.declared_shape`` short-circuits ``classify``
    with no SQL at all, so a publisher who DECLARES a temporal dimension
    on a 51-million-row mirror arrives here directly, and an INFERRED
    series only needs ``distinct_bbox == 1``. A series is *expected* to
    be one item per step -- a few hundred rows -- so a table over the
    ceiling is not a series at all, and reading it into memory is the
    2026-12-30 OOM again. Refused as ``({}, {}, [warning])``.
    """
    warnings: list[str] = []
    url_literal = _quoted_literal(items_url)
    asset_ident = _quoted_ident(asset_key)
    try:
        connection = _connect(items_url)
        _set_utc(connection)
        count = connection.execute(
            f"SELECT count(*) FROM read_parquet({url_literal})"
        ).fetchone()[0]
        if count > max_items:
            return (
                {},
                {},
                [
                    f"series for {items_url!r} asset {asset_key!r} refused: {count} items "
                    f"exceeds MAX_MOSAIC_ITEMS ({max_items}); a time series of single "
                    "rasters does not have that many items"
                ],
            )
        present = _present_columns(connection, url_literal, TEMPORAL_COLUMNS)
        if not present:
            return (
                {},
                {},
                [
                    f"series for {items_url!r} asset {asset_key!r}: no time column "
                    f"({', '.join(TEMPORAL_COLUMNS)}); it has no steps to serve"
                ],
            )
        gsd_columns = _present_columns(
            connection,
            url_literal,
            (GSD_COLUMN, PROJ_TRANSFORM_COLUMN, PROJ_CODE_COLUMN),
        )
        gsd_select = "".join(f", {_quoted_ident(name)}" for name in gsd_columns)
        gsd_at = {name: 8 + offset for offset, name in enumerate(gsd_columns)}
        rows = connection.execute(
            f"""
            SELECT id, bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax,
                   assets.{asset_ident}.href,
                   {_month_label_expr(present)} AS label,
                   {_coalesced_time(present)} AS step_at{gsd_select}
            FROM read_parquet({url_literal})
            ORDER BY step_at, id
            """
        ).fetchall()
    except duckdb.Error as exc:
        return {}, {}, [
            f"series for {items_url!r} asset {asset_key!r}: could not read items table: {exc}"
        ]
    except Exception as exc:  # noqa: BLE001 - no guard in the pool; see count_items.
        logger.exception("unexpected error reading the series at %s", items_url)
        return {}, {}, [
            f"series for {items_url!r} asset {asset_key!r}: could not read items table: "
            f"unexpected {type(exc).__name__} while reading it"
        ]

    steps: dict[str, str] = {}
    item_bbox: list[float] | None = None
    gsd_zoom: int | None = None
    denied = 0
    not_allowed = 0
    unresolved = 0
    renamed: list[str] = []
    collided: list[str] = []
    refused_hosts: set[str] = set()
    for row in rows:
        item_id, xmin, ymin, xmax, ymax, href, label = row[:7]
        if (
            href is None
            or item_id is None
            or label is None
            or xmin is None
            or ymin is None
            or xmax is None
            or ymax is None
        ):
            continue
        if not is_valid_segment(label):
            if label not in renamed:
                renamed.append(label)
            continue
        row_bbox = [float(xmin), float(ymin), float(xmax), float(ymax)]
        resolved = _resolve_item_href(items_url, item_id, href, item_bases_by_id)
        if resolved is None:
            unresolved += 1
            continue
        if not _is_https(resolved) or _denied_host_reason(resolved, denied_hosts) is not None:
            denied += 1
            continue
        if allowed_hosts is not None:
            host = _hostname(resolved)
            if host is None or host not in allowed_hosts:
                not_allowed += 1
                if host is not None:
                    refused_hosts.add(host)
                continue
        if label in steps:
            # More than one item in one month: not the SERIES shape, so
            # the oldest wins and the rest are named rather than silently
            # dropped -- a publisher whose series is finer than monthly
            # needs to know this is where their items went.
            if label not in collided:
                collided.append(label)
            continue
        steps[label] = resolved
        if item_bbox is None:
            item_bbox = row_bbox
        row_gsd, row_crs = _row_gsd(
            row[gsd_at[GSD_COLUMN]] if GSD_COLUMN in gsd_at else None,
            row[gsd_at[PROJ_TRANSFORM_COLUMN]] if PROJ_TRANSFORM_COLUMN in gsd_at else None,
            row[gsd_at[PROJ_CODE_COLUMN]] if PROJ_CODE_COLUMN in gsd_at else None,
        )
        row_zoom = zoom_for_gsd(row_gsd, row_crs, (row_bbox[1] + row_bbox[3]) / 2.0)
        if row_zoom is not None:
            gsd_zoom = row_zoom if gsd_zoom is None else max(gsd_zoom, row_zoom)

    if unresolved:
        warnings.append(
            f"series for {items_url!r} asset {asset_key!r}: {unresolved} step href(s) "
            "skipped -- relative with no resolvable base (see the collection's "
            'rel="item" links)'
        )
    if denied:
        warnings.append(
            f"series for {items_url!r} asset {asset_key!r}: {denied} step href(s) "
            "skipped (not https, or a denied host)"
        )
    if not_allowed:
        reported = sorted(refused_hosts)[:_MAX_REPORTED_HOSTS]
        suffix = ", ..." if len(refused_hosts) > _MAX_REPORTED_HOSTS else ""
        named = f"{', '.join(reported)}{suffix}" if reported else "no hostname at all"
        warnings.append(
            f"series for {items_url!r} asset {asset_key!r}: {not_allowed} step href(s) "
            f"skipped (host not in the mosaic host allowlist: {named}) -- "
            "add it under overrides.yaml's mosaic_hosts to allow it"
        )
    if renamed:
        warnings.append(
            f"series for {items_url!r} asset {asset_key!r}: step label(s) "
            f"{_named_steps(renamed)} dropped -- a label is a URL path segment and "
            "these carry characters it cannot"
        )
    if collided:
        warnings.append(
            f"series for {items_url!r} asset {asset_key!r}: step label(s) "
            f"{_named_steps(collided)} have more than one item; the oldest item of "
            "each serves that step and the rest are not served"
        )
    if not steps or item_bbox is None:
        warnings.append(
            f"series for {items_url!r} asset {asset_key!r}: no item carries that "
            "asset at a usable step; skipped"
        )
        return {}, {}, warnings

    minzoom = mosaic_minzoom(item_bbox, floor=quadkey_zoom)
    meta = {
        "bounds": item_bbox,
        "minzoom": minzoom,
        "maxzoom": mosaic_maxzoom(gsd_zoom, minzoom),
    }
    return steps, meta, warnings


def root_document_key(raster_id: str) -> str:
    """``raster/{raster ID}/mosaic.json`` -- the ROOT document's own
    site-bucket key, which is also the record's own ``read_url``
    (``documents.raster_mosaic_url`` returns the identical string; the
    engine derives every shard key from it)."""
    return f"raster/{raster_id}/mosaic.json"


def shard_document_key(raster_id: str, prefix: str) -> str:
    """``raster/{raster ID}/mosaic/{prefix}.json`` -- one shard's own
    site-bucket key (#42, #36 G5).

    Exactly ``root_document_key``'s own string with ``.json`` replaced by
    ``/{prefix}.json``, which is the derivation the ENGINE applies to the
    record's ``read_url`` at request time
    (``portolan_raster_data.mosaic.shard_url``) -- the two must agree
    character for character, so neither side ever learns a shard's
    location from anything but the root URL it already holds. A prefix is
    a quadkey prefix: base-4 digits only, so it needs no escaping in a
    key and no case convention (unlike ``lookup/{prefix}.json``'s hex)."""
    return f"raster/{raster_id}/mosaic/{prefix}.json"


def step_document_key(raster_id: str, step: str) -> str:
    """``raster/{raster ID}/{step}/mosaic.json`` -- one time step's own
    ROOT document key, which is that step's own ``read_url``.

    Exactly ``root_document_key`` of the raster id with the step as one
    more path segment, so a step's shards derive from it with
    ``shard_document_key`` on the same string -- the engine derives a
    shard's location from the root URL it already holds and from nothing
    else (``shard_document_key``), and a step is just another root. The
    step is sanitized before it ever gets here (``ids.is_valid_segment``), so
    it is a legal single URL segment."""
    return root_document_key(f"{raster_id}/{step}")


def _shards_at(
    items: Sequence[str] | Mapping[str, Sequence[str]],
    tiles: Mapping[str, Sequence[int]],
    prefix_len: int,
    quadkey_zoom: int = MOSAIC_QUADKEY_ZOOM,
    assets: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Every shard of one mosaic payload at ``prefix_len``, keyed by
    quadkey prefix (#42, #36 G5; task-5 brief for the band-group case).

    Each shard is self-contained: its own ``items`` holds only the hrefs
    its own quadkeys reference, and its ``tiles`` lists index into THAT
    list, not into the whole mosaic's. An href referenced from two
    shards' quadkeys is therefore written once per shard -- the price of
    the split, and small: a grid item's bbox overlaps few quadkeys, and
    shards are whole quadkey subtrees, so only an item straddling a
    subtree boundary pays it at all.

    ``items`` is polymorphic exactly as ``mosaic_for``'s own document is
    (contracts.md §8): a flat ``Sequence[str]`` for a single-asset
    mosaic, or a ``Mapping[str, Sequence[str]]`` of equal-length per-band
    arrays for a band group. The two cases share ONE index mapping --
    built from the whole band TUPLE at an index, never from one band
    alone -- so a shard's own per-band arrays stay parallel and every
    ``tiles`` entry re-points into them exactly as it re-points into the
    unsharded arrays: position ``i`` of every band array a shard carries
    is still one item's red/green/blue. The flat case is untouched by
    this: it is the same one-href-per-index mapping as before, in the
    same code path, so a single-asset mosaic shards byte for byte as it
    did before band groups existed.

    Deterministic: quadkeys are walked in sorted order, so a shard's own
    ``items`` order (and therefore every index in it) is a pure function
    of the payload, and within one quadkey the payload's own first-wins
    index order is preserved exactly -- the engine's
    ``MAX_MOSAIC_ITEMS_PER_TILE`` truncation sees the same first 8 items
    it saw before sharding.

    ``assets`` is ``shard_mosaic``'s own resolved band order (contracts.md
    §8), carried verbatim onto every shard this call creates that holds a
    band group -- never re-derived from one shard's own ``items`` dict,
    since a client holding only a shard has nowhere else to learn it."""
    # ``band_keys`` is either ``None`` (flat ``items``) or a non-empty
    # tuple: ``shard_mosaic`` never calls this with an empty-dict
    # ``items`` (its own gate returns unsharded, never reaching here, for
    # an empty or otherwise malformed band-group ``items``), so the
    # ``else: length = 0`` branch below is unreachable by construction --
    # kept only because a directly-called, hand-built ``items == {}``
    # must not raise ``IndexError`` on ``band_keys[0]``.
    band_keys = tuple(items) if isinstance(items, Mapping) else None
    if band_keys is None:
        length = len(items)
    elif band_keys:
        length = len(items[band_keys[0]])
    else:
        length = 0

    shards: dict[str, dict[str, Any]] = {}
    local_indices: dict[str, dict[Any, int]] = {}
    # Non-string keys and non-string hrefs are dropped rather than
    # carried: ``mosaic_for`` never writes either, the engine's own
    # ``hrefs_for_tile`` already refuses both, and this function runs
    # OUTSIDE ``write_documents``' per-document guard (``documents_for``
    # is called once, before the loop), so a carried-forward or
    # hand-written oddity must not be able to raise out of the whole
    # documents step.
    for key in sorted(k for k in tiles if isinstance(k, str)):
        prefix = key[:prefix_len]
        shard = shards.get(prefix)
        if shard is None:
            shard = {
                "quadkey_zoom": quadkey_zoom,
                "items": ({band_key: [] for band_key in band_keys} if band_keys else []),
                "tiles": {},
            }
            if band_keys and assets is not None:
                shard["assets"] = list(assets)
            shards[prefix] = shard
            local_indices[prefix] = {}
        index_map = local_indices[prefix]
        local: list[int] = []
        for index in tiles[key]:
            if not (isinstance(index, int) and 0 <= index < length):
                continue
            if band_keys:
                group = tuple(items[band_key][index] for band_key in band_keys)
                if not all(isinstance(href, str) for href in group):
                    continue
                dedup_key: Any = group
            else:
                href = items[index]
                if not isinstance(href, str):
                    continue
                dedup_key = href
            local_index = index_map.get(dedup_key)
            if local_index is None:
                if band_keys:
                    local_index = len(shard["items"][band_keys[0]])
                    for band_key, href in zip(band_keys, dedup_key, strict=True):
                        shard["items"][band_key].append(href)
                else:
                    local_index = len(shard["items"])
                    shard["items"].append(dedup_key)
                index_map[dedup_key] = local_index
            local.append(local_index)
        shard["tiles"][key] = local
    return shards


def _shard_bytes(shard: Mapping[str, Any]) -> int:
    """One shard's size exactly as ``documents.write_documents`` will
    measure it -- the same ``compact_json_body`` encoder, the same UTF-8
    byte count -- never an estimate, so ``shard_mosaic``'s choice is
    measured against the real cap rather than a model of it."""
    return len(compact_json_body(shard).encode("utf-8"))


def shard_mosaic(
    mosaic: Mapping[str, Any], *, target_bytes: int = MOSAIC_SHARD_TARGET_BYTES
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Split one built ``mosaic_for`` payload into its ROOT document and
    its quadkey-prefix shards (#42, #36 G5 Option A).

    ``prefix_len`` is chosen ADAPTIVELY and recorded in the root: the
    smallest length from 1 up to the payload's own ``quadkey_zoom`` whose
    largest shard fits ``target_bytes``, so a small mosaic publishes four
    shards and a national one publishes as many as it actually needs,
    with no catalog-specific tuning anywhere. The search measures each
    candidate with the real encoder (``_shard_bytes``) rather than
    estimating -- at most ``quadkey_zoom`` (8) passes over a payload the
    DuckDB scan that produced it already cost far more than, and the
    cheap case (one pass, a payload well under the target) is the common
    one.

    The last candidate (``prefix_len == quadkey_zoom``, one shard per
    indexed quadkey) is returned even if a shard is STILL over target:
    there is no finer split available, and refusing to publish is worse
    than publishing a shard the §8 writer will then measure against the
    real 8 MiB cap and warn about on its own (one quadkey whose item list
    alone exceeds the cap is a per-tile-selection problem --
    ``MOSAIC_QUADKEY_ZOOM``'s own note -- not one more shard can fix).

    **``items`` is polymorphic** (task-5 brief, contracts.md §8), exactly
    as ``mosaic_for`` builds it: a flat ``list[str]`` for a single-asset
    mosaic, carrying no ``assets`` key anywhere in the split output
    either (the 101 live mosaics regression constraint -- byte for byte
    what this function produced before band groups existed); or, for a
    band group, ``items`` is a ``dict[str, list[str]]`` of EQUAL-LENGTH
    per-band arrays, and the root, AND every shard that carries ``items``
    (never only the root), carries a sibling ``assets`` naming the band
    order -- a client holding one shard never needs the root to learn it.
    The root's own ``assets`` is the mosaic's declared order when present
    and non-empty, else ``items``' own key order (defensive only; every
    document ``mosaic_for`` builds always sets ``assets`` for a group of
    more than one key).

    A payload without a usable ``items``/``tiles`` pair (a malformed or
    hand-written record -- including a band group whose per-band arrays
    are not all the same length, which no honest ``tiles`` index could
    address) is returned unsharded: ``(dict(mosaic), {})``, exactly the
    pre-#42 single document, so nothing in the documents step can be made
    to raise by a shape this function did not expect.
    """
    items = mosaic.get("items")
    tiles = mosaic.get("tiles")
    if not isinstance(tiles, Mapping):
        return dict(mosaic), {}

    assets: list[str] | None = None
    if isinstance(items, Mapping):
        if (
            not items
            or not all(
                isinstance(key, str) and isinstance(value, list) for key, value in items.items()
            )
            or len({len(value) for value in items.values()}) != 1
        ):
            return dict(mosaic), {}
        # The mosaic's OWN declared order wins over ``items``' dict key
        # order (the ``list(items)`` fallback is defensive only -- every
        # document ``mosaic_for`` builds always sets ``assets``). The two
        # are never required to agree: every lookup below is by band key
        # NAME, never by position in the ``items`` dict, so a caller
        # whose ``items`` dict iterates in a different order than its own
        # declared ``assets`` still gets the declared order published,
        # correctly.
        declared = mosaic.get("assets")
        assets = list(declared) if isinstance(declared, list) and declared else list(items)
    elif not isinstance(items, list):
        return dict(mosaic), {}

    quadkey_zoom = mosaic.get("quadkey_zoom")
    if not isinstance(quadkey_zoom, int) or quadkey_zoom < 1:
        quadkey_zoom = MOSAIC_QUADKEY_ZOOM

    shards: dict[str, dict[str, Any]] = {}
    prefix_len = quadkey_zoom
    for candidate in range(1, quadkey_zoom + 1):
        shards = _shards_at(items, tiles, candidate, quadkey_zoom, assets=assets)
        prefix_len = candidate
        if candidate == quadkey_zoom:
            break
        if max((_shard_bytes(shard) for shard in shards.values()), default=0) <= target_bytes:
            break

    root: dict[str, Any] = {
        "quadkey_zoom": quadkey_zoom,
        "prefix_len": prefix_len,
        "minzoom": mosaic.get("minzoom"),
        "maxzoom": mosaic.get("maxzoom"),
        "bounds": mosaic.get("bounds"),
        "item_count": mosaic.get("item_count"),
        "shard_count": len(shards),
        "shards": sorted(shards),
    }
    if assets is not None:
        root["assets"] = assets
    return root, shards


def iter_documents_for(
    full: Mapping[str, Any],
) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Every mosaic document this run publishes, keyed by site-bucket key
    (contracts.md §8/§18), for every ``full["rasters"]`` record of kind
    ``cog-mosaic`` that carries a built ``mosaic`` payload
    (``manifest._attach_raster_mosaics`` attaches it before this ever
    runs) -- yielded ``(raster id, key, document)``, ONE PAYLOAD AT A
    TIME, in ``(raster id, step label, key)`` order (a plain record has
    one unlabelled payload, so that is ``(raster id, key)`` for every
    record this service published before time steps existed).

    Two kinds of key per record since #42 (#36 G5): the small root
    document at ``root_document_key`` -- which is the record's own
    ``read_url``, so the engine's first fetch is unchanged -- plus one
    shard per quadkey prefix at ``shard_document_key``. A record whose
    payload cannot be sharded (``shard_mosaic``'s malformed-input case)
    still publishes its single pre-#42 document at the root key alone.

    A TEMPORAL record publishes that same pair once per time step, one
    path segment deeper, and a pure time series publishes nothing at all
    -- see ``_mosaic_payloads``, which is the only place that branch
    lives.

    **Lazy per record, and that is the point** (the 2026-12-30 sync
    failure). This used to be ``documents_for``: one dict holding every
    root and every shard for the whole run, built before a single byte
    was written, while the manifest still held each record's own payload.
    Peak memory therefore scaled with the run's mosaic COUNT, not with
    its largest mosaic -- measured at 7.09 GB for one catalog's 1,000
    mosaics, against a 16 GB runner, when a newly registered catalog took
    the run from 1,376 mosaics to 2,556. Yielding per record lets the
    caller write each record's documents and let them go, so the step
    holds one record's index at a time.

    The raster id travels with each document so the caller can tell when
    a record is finished (the id changes) without re-parsing the key.

    Pure: reads ``full`` only, writes nothing -- ``documents.
    write_documents`` is what turns this into bytes, through the same
    bounded per-item writer every other generated document goes through
    (contracts.md §8), so an oversized shard is skipped with a warning
    there, never here, and one refused shard costs only itself."""
    rasters = full.get("rasters")
    if not isinstance(rasters, Mapping):
        return
    for raster_id in sorted(rasters):
        record = rasters[raster_id]
        if not isinstance(record, Mapping) or record.get("kind") != "cog-mosaic":
            continue
        for id_for_key, payload in _mosaic_payloads(raster_id, record):
            # One payload's documents at a time, for the same reason the
            # whole function is lazy: a 264-step record's steps are each
            # a whole global mosaic, so holding every step's sharded tree
            # before yielding the first would put the run right back
            # where the 2026-12-30 failure found it -- peak memory
            # scaling with a COUNT rather than with one index.
            root, shards = shard_mosaic(payload)
            documents = {root_document_key(id_for_key): root}
            for prefix, shard in shards.items():
                documents[shard_document_key(id_for_key, prefix)] = shard
            for key in sorted(documents):
                yield raster_id, key, documents[key]


def _mosaic_payloads(
    raster_id: str, record: Mapping[str, Any]
) -> list[tuple[str, Mapping[str, Any]]]:
    """``(the id every key of this payload derives from, the payload)``
    for each mosaic one record publishes -- one for a plain record, one
    PER STEP for a stepped one, none for a series.

    A stepped record carries ``step_mosaics`` -- ``{step label: the
    payload ``mosaic_for`` built for that step}`` -- in place of the
    single ``mosaic`` a plain record carries, and each step's keys derive
    from ``{raster id}/{step}``: its root is ``step_document_key`` and its
    shards are ``shard_document_key`` of the same string, so a step is
    exactly a plain record one path segment deeper and the engine's own
    root-to-shard derivation is unchanged. Steps are walked in label
    order, so a record's documents come out deterministically; the
    caller's sort over the whole record orders the keys themselves.

    ``step_mosaics`` WINS over ``mosaic`` when a record somehow carries
    both: the per-step documents are the ones a stepped record's
    ``read_url``s name, and publishing the whole-collection payload at
    the root as well would serve every step's items as the default step.

    A series carries neither -- its steps are the publisher's own COGs
    (``series_steps``), named by the record's ``step_urls`` -- so it
    publishes no mosaic document at all, which is the design's whole
    saving."""
    step_mosaics = record.get("step_mosaics")
    if isinstance(step_mosaics, Mapping):
        return [
            (f"{raster_id}/{step}", payload)
            for step, payload in sorted(step_mosaics.items())
            if isinstance(step, str) and step and isinstance(payload, Mapping)
        ]
    mosaic = record.get("mosaic")
    return [(raster_id, mosaic)] if isinstance(mosaic, Mapping) else []


def documents_for(full: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``iter_documents_for`` collected into one mapping, key to document.

    Every mosaic document at once, which is exactly what the documents
    step must NOT do (see ``iter_documents_for``) -- this stays for tests
    and for any caller that genuinely wants the whole set and knows it is
    small."""
    return {key: document for _raster_id, key, document in iter_documents_for(full)}
