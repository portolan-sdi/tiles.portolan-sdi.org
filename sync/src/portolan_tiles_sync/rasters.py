"""Raster-record discovery from registry STAC collections (task-3 brief,
``docs/contracts.md`` §18 as amended -- the any-depth collision rule, the
compact-preset key map, the kind-agnostic ``minzoom`` floor and the
suffixless ``/raster/.../info`` route are all §18, but this module's own
job is narrower than all of that: turning what ``crawl.py`` already finds
(``raster_assets``/``zarr_assets`` on ``models.Collection``) into
``RasterRecord``-shaped dicts, with every COG and Zarr href probed exactly
once through ``probe.probe_cog``/``probe.probe_zarr``.

Pure logic only, like ``ids.py``: no I/O. The probing itself happens in
``probe.py``, reusing its client, ``Limiter`` and wall-clock deadline --
this module never opens a connection. A later task serializes what
``records()`` returns into ``manifest/full.json``'s ``rasters`` section and
the compact ``manifest/raster.json`` (§18's own preset ladder and compact-
preset shape are that same later task's job too; this one carries the
*data* a raster record needs, not its presets).

``collisions()`` deliberately returns the excluded-ID set alongside the
warnings, not warnings alone -- see its own docstring for why that is a
documented departure from the task brief's literal ``-> list[str]``
signature.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from . import ids
from .models import AssetRef, Collection
from .probe import CogProbe, ProbeFailure, ZarrProbe

#: task-3 brief.
COG_TYPE_PREFIX = "image/tiff"
#: The STAC asset ``type`` parameter that marks a COG asset as already
#: known cloud-optimized (task-3 brief / contracts.md §18).
COG_PROFILE = "profile=cloud-optimized"
ZARR_TYPE_PREFIX = "application/vnd.zarr"
#: task-3 brief: truncation cap applied per catalog, across every
#: collection it owns (``cap_per_catalog``), mirroring contracts.md §6's
#: per-record budgets -- a cap on count, not bytes.
MAX_RASTERS_PER_CATALOG = 1000
#: Fallback ``maxzoom`` for the unexpected case where a COG probe found
#: no usable ``ModelPixelScaleTag`` at all (``probe.CogProbe.maxzoom is
#: None``) -- every real GDAL-written COG carries one, so this is a
#: last resort, not the computed value (fix round 1, I1: this used to
#: be a fixed ``maxzoom`` for every COG, and ``MAX_COMPUTED_ZOOM``'s
#: value, duplicated here -- see that constant's own docstring for why
#: it is duplicated rather than imported).
MAX_RASTER_ZOOM = 22

#: How many time steps one raster record may carry (the temporal-raster
#: design's "What a temporal record carries": the step list is bounded
#: like every other list in a manifest record). A cap on COUNT, not bytes,
#: exactly like ``MAX_RASTERS_PER_CATALOG`` above -- but it also bounds
#: WORK, since each step of a stepped mosaic is its own scan and its own
#: sharded document tree. ``openlandmap-ecodatacube``'s longest measured
#: series is 264 steps, so 400 leaves real headroom while refusing the
#: pathological case. Truncation keeps the NEWEST steps: a client asking
#: for no step gets ``default_step``, so the recent end is the end that
#: is actually served.
MAX_STEPS_PER_RASTER = 400

#: contracts.md §1 "Preset and asset-key grammar (phase 3)": an asset key
#: in a ``/raster`` path obeys the same character class as a preset id.
_ASSET_KEY_DISALLOWED = re.compile(r"[^A-Za-z0-9._~:@-]")
MAX_ASSET_KEY_LENGTH = 64


def sanitize_asset_key(key: str) -> str:
    """``key`` cut to the asset-key grammar (contracts.md §1): every
    character outside ``[A-Za-z0-9._~:@-]`` replaced by ``-``, then every
    run of adjacent dots collapsed to the same number of ``_``
    (``ids.collapse_dot_runs`` -- the asset-key grammar admits ``.``, same
    as a collection-path segment, so it needs the same "no substring
    ``..``" guard; a publisher's depth-band naming like ``b0cm..20cm``
    would otherwise sanitize to a raster ID the edge 404s on every
    request, contracts.md §1/§2), then cut to 64 characters (the last 9
    replaced by ``-`` plus 8 hex digits of the SHA-256 of the full
    sanitized key, mirroring ``ids.sanitize_segment``'s own truncation
    shape) when longer. An empty result becomes ``_``."""
    sanitized = _ASSET_KEY_DISALLOWED.sub("-", key)
    sanitized = ids.collapse_dot_runs(sanitized)
    if len(sanitized) > MAX_ASSET_KEY_LENGTH:
        digest = hashlib.sha256(sanitized.encode("utf-8")).hexdigest()[:8]
        sanitized = f"{sanitized[: MAX_ASSET_KEY_LENGTH - 9]}-{digest}"
    return sanitized or "_"


def raster_id(catalog: str, collection_path: str, asset_or_variable: str | None) -> str:
    """``{catalog}/{collection path}[/{asset or variable}]`` (contracts.md
    §18). ``collection_path`` is already-sanitized (``ids.collection_path``'s
    output); ``asset_or_variable`` is sanitized here, through
    ``sanitize_asset_key``, and omitted entirely when falsy -- the caller
    (``records``) decides whether a collection's raster candidates need it
    at all, exactly as ``ids._base_tileset_id`` decides whether a tileset
    ID needs an archive-stem segment."""
    base = f"{catalog}/{collection_path}"
    if not asset_or_variable:
        return base
    return f"{base}/{sanitize_asset_key(asset_or_variable)}"


def _bump_raster_id(rid: str, n: int) -> str:
    """Append ``-{n}`` to ``rid``'s last segment, re-sanitized through
    ``sanitize_asset_key`` (fix round 1, I3) -- mirrors
    ``ids._bump``'s shape for tileset-ID collisions, using this module's
    own asset-key grammar for the re-cut rather than ``ids.sanitize_segment``."""
    if "/" in rid:
        prefix, last = rid.rsplit("/", 1)
        return f"{prefix}/{sanitize_asset_key(f'{last}-{n}')}"
    return sanitize_asset_key(f"{rid}-{n}")


def raster_natural_key(candidate: RasterCandidate) -> ids.NaturalKey:
    """The ``(catalog, collection_id, href)`` key used for raster-ID
    stickiness (fix round 1, I3 ruling) -- the same shape as
    ``ids.natural_key`` uses for tileset IDs."""
    return (candidate.catalog, candidate.collection_id, candidate.href)


def assign_raster_ids(
    candidates: Sequence[RasterCandidate],
    previous: Mapping[ids.NaturalKey, str] | None = None,
) -> tuple[dict[ids.NaturalKey, str], list[str]]:
    """Assign a raster ID to every candidate for one run, sticky across
    runs exactly as ``ids.assign_tileset_ids`` is for tileset IDs (fix
    round 1, I3 ruling -- "raster IDs sticky via previous-manifest
    carry-forward mirroring tileset stickiness").

    - If ``previous`` has a candidate's natural key, its ID is reused
      unconditionally -- "the unsuffixed id stays with whichever asset
      held it previously", even when a sibling asset appears this run
      and the collection's own candidate count would otherwise change
      its desired form.
    - A candidate with no previous ID ("fresh") gets the ordinary
      desired ID: ``{catalog}/{collection path}`` when it is the only
      raster candidate in its collection *this run*, the asset-key-
      suffixed form otherwise ("new siblings get suffixed ids"). Since
      a STAC asset's own key is already unique within its collection,
      two fresh siblings' desired IDs can never collide with each
      other; a desired ID can still collide with one a sticky sibling
      already reused, or (in a pathological sanitization case) with
      another collection's ID entirely -- resolved the same way a
      tileset-ID collision is, by appending ``-2``, ``-3``, … via
      ``_bump_raster_id`` until the ID is free.
    """
    previous = previous or {}
    assigned: dict[ids.NaturalKey, str] = {}
    used: set[str] = set(previous.values())
    warnings: list[str] = []

    fresh: list[tuple[str, RasterCandidate]] = []
    for group in _group_by_collection(candidates).values():
        multi = len(group) > 1
        for candidate in group:
            key = raster_natural_key(candidate)
            if key in previous:
                assigned[key] = previous[key]
            else:
                path = ids.collection_path(candidate.collection_id)
                desired = raster_id(candidate.catalog, path, candidate.asset_key if multi else None)
                fresh.append((desired, candidate))

    fresh.sort(key=lambda item: (item[0], item[1].href, item[1].catalog, item[1].collection_id))

    for desired, candidate in fresh:
        key = raster_natural_key(candidate)
        candidate_id = desired
        n = 1
        while candidate_id in used:
            n += 1
            candidate_id = _bump_raster_id(desired, n)
        used.add(candidate_id)
        assigned[key] = candidate_id
        if candidate_id != desired:
            warnings.append(
                f"raster ID collision: natural key {key!r} wanted {desired!r}, "
                f"assigned {candidate_id!r}"
            )

    return assigned, warnings


@dataclass(frozen=True, slots=True)
class RasterCandidate:
    """One COG or Zarr asset worth probing (task-3 brief).

    The natural key for probe deduplication is simply ``href`` (one probe
    per distinct URL, however many collections/catalogs share it --
    task-3 brief: "the same store registered under two catalogs yields
    two records and one probe"); ``records()`` groups candidates by
    ``(catalog, collection_id)`` itself to decide each one's raster ID.
    """

    catalog: str
    collection_id: str
    collection_href: str
    asset_key: str
    href: str
    kind: str  # "cog" | "zarr"
    asset_type: str | None
    title: str | None
    description: str | None
    license: str | None
    #: ``models.Collection`` carries no attribution of its own (unlike
    #: ``TilesetCandidate``, whose attribution is computed from the STAC
    #: document's ``providers`` at crawl time) -- always ``None`` until a
    #: later task gives ``Collection`` the same field tilesets already
    #: have (task-3-report.md flags this).
    attribution: str | None
    #: True only for a plain ``image/tiff``-typed asset with no
    #: ``profile=cloud-optimized`` parameter (contracts.md §18): still
    #: probed, but kept only when ``probe_cog`` finds internal tiling and
    #: at least one overview level.
    needs_tiling_confirmation: bool = False


def _is_https(href: str) -> bool:
    return href.lower().startswith("https://")


def _is_icechunk_href(href: str) -> bool:
    """Whether ``href``'s last path segment is literally ``icechunk``
    (task-3 brief: "an Icechunk href (…/icechunk, 1 asset today)") --
    Icechunk stores are not yet supported by ``probe_zarr``."""
    path = urlsplit(href).path.rstrip("/")
    return path.rsplit("/", 1)[-1].lower() == "icechunk"


def _denied_host_reason(href: str, denied_hosts: AbstractSet[str]) -> str | None:
    """fix round 1, I2: ``denied_hosts`` is the lowercased hostname set
    from ``deny.yaml``'s own ``hosts`` entries (``sources.DenyRules``) --
    the same granularity ``sources.apply_deny`` already applies to a
    collection's ``tilesets``/``styles``, extended here to raster/Zarr
    assets, which it does not touch."""
    if not denied_hosts:
        return None
    hostname = (urlsplit(href).hostname or "").lower()
    if hostname in denied_hosts:
        return f"host {hostname!r} is denied (deny.yaml)"
    return None


def _cog_skip_reason(asset: AssetRef, denied_hosts: AbstractSet[str]) -> str | None:
    if not _is_https(asset.href):
        return "href is not https"
    return _denied_host_reason(asset.href, denied_hosts)


def _zarr_skip_reason(asset: AssetRef, denied_hosts: AbstractSet[str]) -> str | None:
    if not _is_https(asset.href):
        return "href is not https"
    if _is_icechunk_href(asset.href):
        return "an Icechunk store (not yet supported)"
    return _denied_host_reason(asset.href, denied_hosts)


def candidates(
    collection: Collection, *, denied_hosts: AbstractSet[str] = frozenset()
) -> tuple[list[RasterCandidate], list[str]]:
    """One candidate per COG asset and per Zarr asset of ``collection``
    (task-3 brief).

    ``sources.apply_deny`` already filters a whole denied catalog or
    collection before anything downstream ever sees it, so a denied
    collection's raster/Zarr assets are already gone by the time this
    function runs at all -- that half of "anything deny.yaml names" was
    always true for rasters too. ``denied_hosts`` closes the one real gap
    fix round 1 (I2) found: ``apply_deny``'s host-level denial only
    ever touched a surviving collection's ``tilesets``/``styles``,
    never its ``raster_assets``/``zarr_assets`` -- pass the same
    lowercased hostname set ``apply_deny`` used (``sources.DenyRules
    .hosts``) and a denied host's raster/Zarr assets are skipped here
    too, with a warning, exactly like every other skip reason below.
    """
    warnings: list[str] = []
    out: list[RasterCandidate] = []

    for asset in collection.raster_assets:
        reason = _cog_skip_reason(asset, denied_hosts)
        if reason is not None:
            warnings.append(
                f"collection {collection.catalog!r}/{collection.id!r}: COG asset "
                f"{asset.key!r} skipped ({reason})"
            )
            continue
        asset_type = asset.type or ""
        out.append(
            RasterCandidate(
                catalog=collection.catalog,
                collection_id=collection.id,
                collection_href=collection.href,
                asset_key=asset.key,
                href=asset.href,
                kind="cog",
                asset_type=asset.type,
                title=collection.title,
                description=collection.description,
                license=collection.license,
                attribution=None,
                needs_tiling_confirmation=COG_PROFILE not in asset_type,
            )
        )

    for asset in collection.zarr_assets:
        reason = _zarr_skip_reason(asset, denied_hosts)
        if reason is not None:
            warnings.append(
                f"collection {collection.catalog!r}/{collection.id!r}: Zarr asset "
                f"{asset.key!r} skipped ({reason})"
            )
            continue
        out.append(
            RasterCandidate(
                catalog=collection.catalog,
                collection_id=collection.id,
                collection_href=collection.href,
                asset_key=asset.key,
                href=asset.href,
                kind="zarr",
                asset_type=asset.type,
                title=collection.title,
                description=collection.description,
                license=collection.license,
                attribution=None,
                needs_tiling_confirmation=False,
            )
        )

    return out, warnings


def cap_per_catalog(
    all_candidates: Sequence[RasterCandidate],
) -> tuple[list[RasterCandidate], list[str]]:
    """Truncate each catalog's raster candidates at
    ``MAX_RASTERS_PER_CATALOG`` (task-3 brief), deterministically: every
    catalog's own candidates are sorted by ``(collection_id, asset_key,
    href)`` first, so which ones survive never depends on input order."""
    warnings: list[str] = []
    by_catalog: dict[str, list[RasterCandidate]] = defaultdict(list)
    for candidate in sorted(
        all_candidates, key=lambda c: (c.catalog, c.collection_id, c.asset_key, c.href)
    ):
        by_catalog[candidate.catalog].append(candidate)

    out: list[RasterCandidate] = []
    for catalog in sorted(by_catalog):
        group = by_catalog[catalog]
        if len(group) > MAX_RASTERS_PER_CATALOG:
            warnings.append(
                f"catalog {catalog!r} has {len(group)} raster candidates, over the "
                f"{MAX_RASTERS_PER_CATALOG}-candidate limit; the rest were dropped"
            )
            group = group[:MAX_RASTERS_PER_CATALOG]
        out.extend(group)
    return out, warnings


def _group_by_collection(
    candidates: Sequence[RasterCandidate],
) -> dict[tuple[str, str], list[RasterCandidate]]:
    groups: dict[tuple[str, str], list[RasterCandidate]] = defaultdict(list)
    for candidate in candidates:
        groups[(candidate.catalog, candidate.collection_id)].append(candidate)
    return groups


def _status_for_fail_count(fail_count: int) -> str:
    """contracts.md §7's thresholds, applied to rasters exactly as they
    apply to tilesets: ``fail_count >= 3`` -> ``degraded``, ``>= 7`` ->
    ``unavailable``."""
    if fail_count >= 7:
        return "unavailable"
    if fail_count >= 3:
        return "degraded"
    return "ok"


def _carry_forward_failure(
    rid: str, previous_record: Mapping[str, Any], fail_reason: str, *, now: str
) -> dict[str, Any]:
    """contracts.md §7: a failed probe never changes the previous good
    fields; only ``fail_count``, ``fail_reason``, ``last_probed`` and the
    derived ``status`` move."""
    record = dict(previous_record)
    fail_count = int(previous_record.get("fail_count") or 0) + 1
    record["fail_count"] = fail_count
    record["fail_reason"] = fail_reason
    record["last_probed"] = now
    record["status"] = _status_for_fail_count(fail_count)
    return record


def _build_record(
    candidate: RasterCandidate,
    probe: CogProbe | ZarrProbe,
    previous_record: Mapping[str, Any] | None,
    *,
    now: str,
) -> dict[str, Any]:
    first_seen = (previous_record or {}).get("first_seen") or now
    record: dict[str, Any] = {
        "catalog": candidate.catalog,
        "collection_id": candidate.collection_id,
        "collection_href": candidate.collection_href,
        "title": candidate.title,
        "description": candidate.description,
        "asset_key": candidate.asset_key,
        "variable": None,
        "href": candidate.href,
        "read_url": candidate.href,
        "attribution": candidate.attribution,
        "license": candidate.license,
        "status": "ok",
        "first_seen": first_seen,
        "last_ok": now,
        "last_probed": now,
        "fail_count": 0,
        "fail_reason": None,
        "warnings": [],
        # The time axis, seeded empty here and filled (for the one record
        # kind that can have one) by ``manifest._attach_raster_mosaics``
        # -- see ``mosaic_record`` for what the three fields mean. Seeded
        # rather than conditional so EVERY raster record answers "do you
        # have a time axis" with the same three keys, which is what lets
        # the compact serializer and the schema treat them uniformly.
        "steps": None,
        "default_step": None,
        "step_urls": None,
    }
    if isinstance(probe, CogProbe):
        # fix round 1, I1: maxzoom from the COG's real ground resolution
        # (``probe.zoom_from_gsd`` applied to its ``ModelPixelScaleTag``
        # in ``probe_cog`` itself); minzoom is that maxzoom's floor, one
        # zoom level coarser per overview -- contracts.md §18's own
        # "minzoom is a hard floor" framing, applied to a COG's overview
        # pyramid exactly as it already was to a Zarr store's levels
        # below. ``probe.maxzoom`` is only ``None`` when the COG carries
        # no pixel-scale tag at all (not expected from a real GDAL COG);
        # ``MAX_RASTER_ZOOM`` is a last-resort fallback for that case,
        # never the computed value.
        maxzoom = probe.maxzoom if probe.maxzoom is not None else MAX_RASTER_ZOOM
        record.update(
            kind="cog",
            crs=probe.crs,
            bounds=None,
            band_count=probe.band_count,
            dtype=probe.dtype,
            nodata=probe.nodata,
            overview_count=probe.overview_count,
            levels=None,
            minzoom=max(0, maxzoom - probe.overview_count),
            maxzoom=maxzoom,
        )
    else:
        levels = [
            {"path": lvl.path, "factor": lvl.factor, "zoom": lvl.zoom} for lvl in probe.levels
        ]
        zooms = [lvl["zoom"] for lvl in levels]
        record.update(
            kind="zarr",
            crs=probe.crs,
            bounds=list(probe.bounds) if probe.bounds is not None else None,
            band_count=None,
            dtype=None,
            nodata=None,
            overview_count=None,
            levels=levels,
            # contracts.md §18: minzoom is a hard floor, kind-agnostic --
            # the coarsest (smallest-zoom) level sets it, the finest sets
            # maxzoom, for Zarr exactly as an overview pyramid does for a COG.
            minzoom=min(zooms),
            maxzoom=max(zooms),
        )
    return record


def records(
    candidates: Sequence[RasterCandidate],
    probes: Mapping[str, CogProbe | ZarrProbe | ProbeFailure],
    previous: Mapping[str, Mapping[str, Any]],
    *,
    now: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Turn probed candidates into raster records, keyed by raster ID.

    Carry-forward and status rules identical to contracts.md §7's for
    tilesets, applied to rasters: a failed probe never changes a record's
    previous good fields, only its ``fail_count``/``fail_reason``/
    ``status``/``last_probed`` move, and a candidate that has never been
    probed successfully (no previous record either) is not written at
    all. Every failure is a warning, never an abort (contracts.md §8) --
    one bad COG costs only its own record, the rest of the batch is
    unaffected.

    ``probes`` is keyed by ``href`` (``probe.probe_cog``/``probe_zarr``'s
    own natural key), so two candidates sharing one store's href share
    one probe result -- "the same store registered under two catalogs
    yields two records and one probe" (task-3 brief).

    Raster IDs are sticky across runs (fix round 1, I3 ruling, via
    ``assign_raster_ids``): each candidate's natural key -- ``(catalog,
    collection_id, href)`` -- is recovered from ``previous``'s own
    stored ``catalog``/``collection_id``/``href`` fields, so a candidate
    whose href is unchanged keeps the same raster ID it had last run
    even if a sibling asset has newly appeared or disappeared in its
    collection.
    """
    warnings: list[str] = []
    out: dict[str, dict[str, Any]] = {}

    previous_natural_keys: dict[ids.NaturalKey, str] = {}
    for rid, previous_record in previous.items():
        if not isinstance(previous_record, Mapping):
            continue
        catalog = previous_record.get("catalog")
        collection_id = previous_record.get("collection_id")
        href = previous_record.get("href")
        if isinstance(catalog, str) and isinstance(collection_id, str) and isinstance(href, str):
            previous_natural_keys[(catalog, collection_id, href)] = rid

    assigned, id_warnings = assign_raster_ids(candidates, previous_natural_keys)
    warnings.extend(id_warnings)

    def _sort_key(candidate: RasterCandidate) -> str:
        return assigned[raster_natural_key(candidate)]

    for candidate in sorted(candidates, key=_sort_key):
        rid = assigned[raster_natural_key(candidate)]
        previous_record = previous.get(rid)
        probe = probes.get(candidate.href)

        if probe is None or isinstance(probe, ProbeFailure):
            fail_reason = (
                probe.fail_reason if isinstance(probe, ProbeFailure) else "no probe result"
            )
            warnings.append(f"raster {rid!r}: probe failed: {fail_reason}")
            if previous_record is None:
                # contracts.md §7: never probed successfully -> not
                # written anywhere.
                continue
            out[rid] = _carry_forward_failure(rid, previous_record, fail_reason, now=now)
            continue

        is_confirmed_cog = (
            isinstance(probe, CogProbe) and probe.has_internal_tiling and probe.overview_count >= 1
        )
        if candidate.needs_tiling_confirmation and not is_confirmed_cog:
            warnings.append(
                f"raster {rid!r}: plain GeoTIFF without the cloud-optimized profile "
                "lacks internal tiling and overviews; skipped"
            )
            continue

        out[rid] = _build_record(candidate, probe, previous_record, now=now)

    return out, warnings


#: contracts.md §18 preset ladder rung 4 (the classes-sidecar rung): the
#: one real sidecar sample Task 1 R6 measured had columns
#: ``Value``/``CLASSNAME``/``Red``/``Green``/``Blue`` -- §18 itself hedges
#: that this may vary once a fuller survey of the 512 sidecar assets runs.
#: What this module standardizes on, reported here per that hedge: the
#: same five names, matched case-insensitively, lowercased.
SIDECAR_COLUMNS = ("value", "classname", "red", "green", "blue")


def sidecar_column_map(column_names: Sequence[str]) -> dict[str, str] | None:
    """``{standard name: actual column name}`` for every one of
    ``SIDECAR_COLUMNS``, matched against ``column_names`` case-
    insensitively -- or ``None`` when any of the five is missing. Pure:
    reading a sidecar's actual column names (``duckdb``/``pyarrow``, both
    already in this package's dependency tree) is the caller's job; this
    only does the tolerant name matching, so it stays testable without
    any parquet file at all."""
    by_lower = {name.lower(): name for name in column_names}
    mapping = {standard: by_lower.get(standard) for standard in SIDECAR_COLUMNS}
    if any(actual is None for actual in mapping.values()):
        return None
    return mapping


def mosaic_record(
    *,
    catalog: str,
    collection_id: str,
    collection_href: str,
    asset_keys: Sequence[str],
    title: str | None,
    description: str | None,
    license: str | None,
    attribution: str | None,
    previous_record: Mapping[str, Any] | None,
    now: str,
) -> dict[str, Any]:
    """The non-mosaic-specific skeleton of a ``kind: "cog-mosaic"`` raster
    record (task-17 brief) -- everything ``_build_record`` already
    carries for a COG/Zarr record except the probe-derived fields
    (``crs``/``band_count``/``dtype``/``nodata``/``overview_count``/
    ``levels``), which a mosaic genuinely has none of: it is never one
    probed dataset, so those are always ``None``.

    ``mosaics.mosaic_for``'s own result fills in ``read_url``/
    ``bounds``/``minzoom``/``maxzoom``/``mosaic_minzoom``/``mosaic``
    afterward (``manifest._attach_raster_mosaics``), along with
    ``items_url``, and ``manifest._attach_mosaic_overviews`` fills in
    ``overview_href``/``overview_preset`` once the overview COG has been
    probed -- this function alone never touches ``items.parquet`` or any
    other I/O, the same discipline as every other function in this
    module.

    ``items_url`` starts ``None`` here and is the collection's own
    item-mirror URL once that caller has resolved it (contracts.md §6,
    issue #41): a mosaic's ``href`` is ``None`` by construction and its
    ``read_url`` is a private site-bucket key, so the mirror is the only
    URL a client can hold for one -- which makes it the record's own
    ``lookup.json`` ``by_raster_href`` key
    (``documents.raster_lookup_href``). Display- and discovery-only; it
    never reaches the compact ``manifest/raster.json``, which the engine
    resolves through ``read_url`` alone.

    ``mosaic_minzoom`` and ``overview_href``/``overview_preset`` are #36
    G3's own three fields. ``minzoom`` keeps its kind-agnostic §18
    meaning -- "the lowest zoom this record serves anything at" -- so it
    becomes 0 for a record that has an overview to render below the
    mosaic, while ``mosaic_minzoom`` is where the item index's own floor
    (and so the zoom the engine switches datasets at) lives. With no
    overview the two are equal and nothing about this record changes.

    ``asset_keys`` (task-7 brief) is the band order a group composites in
    (task-4 brief's ``mosaic_for``), one entry for every mosaic that
    predates band groups. The record's own ``"asset_key"`` is
    polymorphic, exactly as contracts.md §18 now documents it: a single
    key stays the bare ``str`` every one of the 101 live mosaics already
    has (``len(asset_keys) == 1``), and a real group becomes the ordered
    ``list[str]`` verbatim -- never re-sorted, never re-derived from the
    raster ID's own joined segment (``mosaics.band_group_segment`` is the
    one place that join happens)."""
    first_seen = (previous_record or {}).get("first_seen") or now
    keys = tuple(asset_keys)
    asset_key: str | list[str] = keys[0] if len(keys) == 1 else list(keys)
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": collection_href,
        "title": title,
        "description": description,
        "asset_key": asset_key,
        "variable": None,
        "href": None,
        "items_url": None,
        "attribution": attribution,
        "license": license,
        "status": "ok",
        "first_seen": first_seen,
        "last_ok": now,
        "last_probed": now,
        "fail_count": 0,
        "fail_reason": None,
        "warnings": [],
        "kind": "cog-mosaic",
        "crs": None,
        "bounds": None,
        "band_count": None,
        "dtype": None,
        "nodata": None,
        "overview_count": None,
        "levels": None,
        "minzoom": 0,
        "maxzoom": MAX_RASTER_ZOOM,
        "mosaic_minzoom": 0,
        "overview_href": None,
        "overview_preset": None,
        "presets": {},
        # The time axis (the temporal-raster design's "What a temporal
        # record carries"), seeded empty here and filled by
        # ``manifest._attach_raster_mosaics`` once the collection's shape
        # is known (``temporal.classify``):
        #
        # - ``steps``: the labels this record serves, OLDEST FIRST, capped
        #   at ``MAX_STEPS_PER_RASTER``. ``None`` means no time axis, which
        #   is every record this service published before steps existed.
        # - ``default_step``: the LAST of ``steps`` -- what a request with
        #   no step segment serves.
        # - ``step_urls``: ``{label: that step's own read URL}``, set ONLY
        #   for a time SERIES, whose per-step URLs are the publisher's own
        #   arbitrary COG hrefs and so cannot be derived from anything.
        #   ``None`` for a stepped mosaic, whose per-step document key IS
        #   derivable -- ``mosaics.step_document_key``, computed as though
        #   ``{raster id}/{step}`` were itself a plain record's whole id
        #   (NOT the record's own root with a segment appended: a stepped
        #   record publishes no document at its bare root key, R12).
        "steps": None,
        "default_step": None,
        "step_urls": None,
    }


def collisions(
    records: Mapping[str, Mapping[str, Any]], tileset_ids: AbstractSet[str]
) -> tuple[set[str], list[str]]:
    """contracts.md §18's two raster-ID collision rules (Review Focus 3).

    (a) raster-vs-raster: a raster ID that is also another raster
    record's ID plus one more segment -- the optional asset/variable
    segment makes two different manifest keys look alike -- both losers
    are excluded. A raster ID whose own last segment happens to equal one
    of its own presets' ids is NOT a collision (ledger ruling 2026-12-07
    (self-collision)): §17's two-lookup route resolution always resolves
    ``rid``'s own full id on lookup 1 before any shorter-prefix-plus-preset
    reading is even considered, and the three route shapes (tile vs
    tilejson vs info) keep that resolution unambiguous regardless of the
    coincidence -- so there is nothing to exclude here. Only the genuine
    two-record prefix case above ever excludes.

    (b) raster-vs-tileset: any raster ID whose full string equals any
    tileset ID's full string, at any segment depth -- the tileset always
    wins. ``tileset_ids`` is the real, already-assigned tileset-ID set
    (``ids.assign_tileset_ids``'s output), passed in rather than
    recomputed here, so this function stays pure and never has its own
    opinion about which tileset IDs are live.

    Returns ``(excluded, warnings)``: unlike the task brief's literal
    ``collisions(records) -> list[str]`` signature, the excluded-ID set
    is returned alongside the warnings, not left for a caller to recover
    by parsing warning text -- the brief's own wording ("both losers
    excluded") requires a caller to actually be able to exclude them, and
    a set of IDs is the only non-fragile way to hand that back. Neither
    input is mutated; the caller removes ``excluded`` from its own
    ``records`` mapping.
    """
    excluded: set[str] = set()
    warnings: list[str] = []
    ids_sorted = sorted(records)
    id_set = set(records)

    for rid in ids_sorted:
        if rid in tileset_ids:
            excluded.add(rid)
            warnings.append(
                f"raster ID {rid!r} collides with a tileset ID of the same string; "
                "the tileset wins, the raster record is excluded"
            )

    for rid in ids_sorted:
        if "/" not in rid:
            continue
        prefix = rid.rsplit("/", 1)[0]
        if prefix not in id_set:
            continue
        for loser, other in ((rid, prefix), (prefix, rid)):
            if loser not in excluded:
                excluded.add(loser)
                warnings.append(
                    f"raster ID {loser!r} collides with raster ID {other!r} (one is the "
                    "other plus one more segment); both are excluded"
                )

    return excluded, warnings
