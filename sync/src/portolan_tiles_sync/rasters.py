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
#: task-3 brief; also probe.py's own fallback single-level zoom for a
#: Zarr store with no multiscales and no explicit zoom attribute
#: (duplicated there rather than imported, to keep probe.py free of any
#: dependency on this module).
MAX_RASTER_ZOOM = 22

#: contracts.md §1 "Preset and asset-key grammar (phase 3)": an asset key
#: in a ``/raster`` path obeys the same character class as a preset id.
_ASSET_KEY_DISALLOWED = re.compile(r"[^A-Za-z0-9._~:@-]")
MAX_ASSET_KEY_LENGTH = 64


def sanitize_asset_key(key: str) -> str:
    """``key`` cut to the asset-key grammar (contracts.md §1): every
    character outside ``[A-Za-z0-9._~:@-]`` replaced by ``-``, cut to 64
    characters (the last 9 replaced by ``-`` plus 8 hex digits of the
    SHA-256 of the full sanitized key, mirroring ``ids.sanitize_segment``'s
    own truncation shape) when longer. An empty result becomes ``_``."""
    sanitized = _ASSET_KEY_DISALLOWED.sub("-", key)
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


def _cog_skip_reason(asset: AssetRef) -> str | None:
    if not _is_https(asset.href):
        return "href is not https"
    return None


def _zarr_skip_reason(asset: AssetRef) -> str | None:
    if not _is_https(asset.href):
        return "href is not https"
    if _is_icechunk_href(asset.href):
        return "an Icechunk store (not yet supported)"
    return None


def candidates(collection: Collection) -> tuple[list[RasterCandidate], list[str]]:
    """One candidate per COG asset and per Zarr asset of ``collection``
    (task-3 brief).

    Deny.yaml is **not** applied here: ``sources.apply_deny`` already
    filters a ``Collection``'s ``tilesets``/``styles`` before anything
    downstream of it ever sees a denied one, and a future orchestration
    change extending it to ``raster_assets``/``zarr_assets`` the same way
    is what will make "anything deny.yaml names" true for rasters too
    (task-3-report.md flags this as not yet wired). This function assumes
    its input already reflects that filtering, exactly as ``ids.py``'s
    own candidate-consuming functions assume ``apply_deny`` already ran.
    """
    warnings: list[str] = []
    out: list[RasterCandidate] = []

    for asset in collection.raster_assets:
        reason = _cog_skip_reason(asset)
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
        reason = _zarr_skip_reason(asset)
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
    }
    if isinstance(probe, CogProbe):
        # A real GSD-derived minzoom/maxzoom is a later task's job (no
        # test here asserts a specific COG zoom range): this is a simple,
        # deterministic placeholder -- one zoom level coarser per
        # overview -- documented in task-3-report.md as a follow-up.
        record.update(
            kind="cog",
            crs=probe.crs,
            bounds=None,
            band_count=probe.band_count,
            dtype=probe.dtype,
            nodata=probe.nodata,
            overview_count=probe.overview_count,
            levels=None,
            minzoom=max(0, MAX_RASTER_ZOOM - probe.overview_count),
            maxzoom=MAX_RASTER_ZOOM,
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
    """
    warnings: list[str] = []
    out: dict[str, dict[str, Any]] = {}

    for (catalog, collection_id), group in _group_by_collection(candidates).items():
        path = ids.collection_path(collection_id)
        multi = len(group) > 1
        for candidate in sorted(group, key=lambda c: c.asset_key):
            rid = raster_id(catalog, path, candidate.asset_key if multi else None)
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
                isinstance(probe, CogProbe)
                and probe.has_internal_tiling
                and probe.overview_count >= 1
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


def collisions(
    records: Mapping[str, Mapping[str, Any]], tileset_ids: AbstractSet[str]
) -> tuple[set[str], list[str]]:
    """contracts.md §18's two raster-ID collision rules (Review Focus 3).

    (a) raster-vs-raster: a raster ID that is also another raster
    record's ID plus one more segment -- the optional asset/variable
    segment makes two different manifest keys look alike. Both losers are
    excluded. (The sibling half of this rule -- "or whose last segment
    equals one of its own presets' ids" -- needs a record's ``presets``,
    which this task's records never populate; a later task that builds
    presets must extend this check, task-3-report.md flags it.)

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
