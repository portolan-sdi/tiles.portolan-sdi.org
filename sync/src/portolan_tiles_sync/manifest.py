"""Build ``manifest/full.json`` and ``manifest/gateway.json`` (contracts.md §3, §6, §7).

``assemble_manifests`` is the pure core: given this run's candidates, any
probe outcomes, and the previous full manifest, it applies every status rule
(carry-forward on failure, the 3/7 fail-count thresholds, 30-day retirement,
the circuit breaker) and returns both manifests, with no I/O. ``prepare_manifests``
is the thin async orchestrator that crawls the registry, decides which
archives need a probe (the 7-day incremental rule), probes them, and calls
``assemble_manifests``. Callers write the files with ``write_manifest_json``,
after optionally filling ``styles``/``basemaps`` via ``set_styles``,
``set_basemaps`` and ``set_gateway_basemaps`` (later tasks; this task writes
them empty).
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from . import crawl, ids, pmtiles, sanitize, siteio
from . import probe as probe_mod
from . import sources as sources_mod
from .ids import NaturalKey
from .models import Catalog, Collection, TilesetCandidate
from .probe import ProbeOutcome
from .textio import read_text

#: Retirement rule (contracts.md §7).
RETIREMENT_PERIOD = timedelta(days=30)

#: Statuses a tileset may have in the full manifest (contracts.md §6/§7).
STATUSES = ("ok", "degraded", "unavailable", "retired")


# ---------------------------------------------------------------------------
# small, pure building blocks
# ---------------------------------------------------------------------------


def tile_type_to_kind(tile_type: str) -> str:
    """``vector`` for ``mvt``, ``raster`` for any image tile type (task brief)."""
    return "vector" if tile_type == "mvt" else "raster"


def header_dict(header: pmtiles.Header) -> dict[str, Any]:
    """The ``header`` object of a full-manifest tileset record (contracts.md §6)."""
    return {
        "tile_type": header.tile_type,
        "tile_compression": header.tile_compression,
        "minzoom": header.min_zoom,
        "maxzoom": header.max_zoom,
        "bounds": list(header.bounds),
        "center": list(header.center),
    }


def _status_for_fail_count(fail_count: int, *, fallback: str) -> str:
    """fail_count >= 7 -> unavailable, >= 3 -> degraded, else unchanged (contracts.md §7)."""
    if fail_count >= 7:
        return "unavailable"
    if fail_count >= 3:
        return "degraded"
    return fallback


def build_tileset_record(
    *,
    candidate: TilesetCandidate,
    previous: Mapping[str, Any] | None,
    probe: ProbeOutcome | None,
    now: str,
) -> dict[str, Any] | None:
    """Build this run's tileset record for one candidate present this run.

    ``probe`` is ``None`` when the archive was skipped under the 7-day
    incremental rule: every probe-derived field is then carried forward
    unchanged (including ``last_probed``), while the collection-level fields
    that come straight from the registry crawl are always refreshed.

    Returns ``None`` when ``previous`` is ``None`` and the probe failed: a
    tileset that has never been probed successfully is not written anywhere
    (contracts.md §7, literally). The caller (``assemble_manifests``) must
    turn that into a run-level warning instead of a tileset record, and must
    not reserve an ID for it.
    """
    first_seen = previous["first_seen"] if previous else now
    styles = list(previous["styles"]) if previous else []
    base = {
        "catalog": candidate.catalog,
        "collection_id": candidate.collection_id,
        "collection_href": candidate.collection_href,
        "title": candidate.title,
        "description": candidate.description,
        "default_layers": list(candidate.default_layers),
        "attribution": candidate.attribution,
        "license": candidate.license,
        "href": candidate.href,
        "first_seen": first_seen,
        "retired_since": None,
        "styles": styles,
    }

    if probe is None:
        if previous is None:
            raise ValueError("a tileset with no previous record must always be probed")
        return {
            **base,
            "kind": previous["kind"],
            "read_url": previous["read_url"],
            "version": previous["version"],
            "size": previous["size"],
            "etag": previous["etag"],
            "last_modified": previous["last_modified"],
            "header": previous["header"],
            "vector_layers": previous["vector_layers"],
            "status": previous["status"],
            "last_ok": previous["last_ok"],
            "last_probed": previous["last_probed"],
            "fail_count": previous["fail_count"],
            "fail_reason": previous["fail_reason"],
        }

    if probe.ok:
        return {
            **base,
            "kind": tile_type_to_kind(probe.header.tile_type),
            "read_url": probe.read_url,
            "version": probe.version,
            "size": probe.size,
            "etag": probe.etag,
            "last_modified": probe.last_modified,
            "header": header_dict(probe.header),
            "vector_layers": probe.vector_layers or [],
            "status": "ok",
            "last_ok": now,
            "last_probed": now,
            "fail_count": 0,
            "fail_reason": None,
        }

    # Failed probe. A tileset that has never succeeded (no previous record)
    # is not written at all (contracts.md §7); the caller emits a warning
    # instead. Otherwise, header/version/vector_layers never change on a
    # failure -- the previous good values carry forward, fail_count
    # increments (contracts.md §7).
    if previous is None:
        return None
    fail_count = previous["fail_count"] + 1
    return {
        **base,
        "kind": previous["kind"],
        "read_url": previous["read_url"],
        "version": previous["version"],
        "size": previous["size"],
        "etag": previous["etag"],
        "last_modified": previous["last_modified"],
        "header": previous["header"],
        "vector_layers": list(previous["vector_layers"]),
        "status": _status_for_fail_count(fail_count, fallback=previous["status"]),
        "last_ok": previous["last_ok"],
        "last_probed": now,
        "fail_count": fail_count,
        "fail_reason": probe.fail_reason,
    }


def retire_record(
    previous: Mapping[str, Any], *, now: str, now_dt: datetime
) -> dict[str, Any] | None:
    """A natural key absent from this run's inputs (contracts.md §7).

    Returns the updated record (status ``retired``, fields otherwise
    unchanged), or ``None`` once 30 days have passed since it was first
    missed -- the caller must then drop it from the manifest.
    """
    if previous["status"] == "retired":
        retired_since = datetime.fromisoformat(previous["retired_since"])
        if now_dt - retired_since >= RETIREMENT_PERIOD:
            return None
        return dict(previous)
    record = dict(previous)
    record["status"] = "retired"
    record["retired_since"] = now
    return record


def tileset_belongs_in_gateway(record: Mapping[str, Any]) -> bool:
    """contracts.md §7: served statuses, but never a tileset that never succeeded."""
    return record["status"] in STATUSES and record["last_ok"] is not None


def gateway_entry(record: Mapping[str, Any]) -> dict[str, Any]:
    """One ``vector``/``basemaps`` entry of gateway.json (contracts.md §3)."""
    header = record["header"]
    return {
        "u": record["read_url"],
        "v": record["version"],
        "t": header["tile_type"],
        "z": [header["minzoom"], header["maxzoom"]],
    }


def catalog_entry(catalog: Catalog, *, tileset_count: int) -> dict[str, Any]:
    """One entry of full.json's ``catalogs`` (contracts.md §6). ``catalog.source``
    is ``"registry"`` for everything crawl.py admits and ``"extra"`` for an
    admin ``sources/extra/`` catalog merged in by ``sources.py`` (Task 7)."""
    return {
        "title": catalog.title,
        "source": catalog.source,
        "catalog_url": catalog.href,
        "stac_valid": catalog.stac_valid,
        "tileset_count": tileset_count,
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# per-record budgets (review fix round 5, ruling 3)
#
# Every list inside a record is bounded on its own, but nothing bounded a
# record as a whole -- and the manifests bypass documents.py's per-document
# net entirely, since they are the authorities this job writes and must
# never be truncated. The reviewer measured a 201MB manifest/full.json from
# 200 hostile tilesets. So each record is bounded instead: when one does not
# fit, it is shrunk in a fixed order, from the least to the most valuable
# information it holds, and the run records one warning for it.
# ---------------------------------------------------------------------------

MAX_TILESET_RECORD_BYTES = 400_000
MAX_STYLE_RECORD_BYTES = 64_000
MAX_CATALOG_RECORD_BYTES = 16_000

#: A manifest this large is still written in full (it is the authority), but
#: the run says so (ruling 7).
MANIFEST_ADVISORY_BYTES = 64 * 1024 * 1024


def record_json_bytes(record: Mapping[str, Any]) -> int:
    """The serialized size of one record, in the measure the ceilings use."""
    return len(json.dumps(record, sort_keys=True))


def _member_bytes(key: str, value: Any) -> int:
    """How many bytes ``key: value`` takes inside an object as
    ``record_json_bytes`` encodes it, separators included."""
    return len(json.dumps(key)) + 2 + len(json.dumps(value, sort_keys=True)) + 2


def bound_tileset_record(
    tileset_id: str, record: dict[str, Any], *, limit: int = MAX_TILESET_RECORD_BYTES
) -> tuple[dict[str, Any], str | None]:
    """``record`` shrunk, if need be, to ``limit`` serialized bytes.

    The shrink order is fixed, so the same record always comes out the same
    way, and it gives up the least valuable information first: the
    ``fields`` maps of its vector layers (from the last layer backwards),
    then those layers' ``description``s, then whole layers from the end --
    keeping at least the layer ids that fit, since a layer id is what a
    client needs to render anything at all. TileJSON is generated from this
    record, so it inherits the bound.

    Returns ``(record, warning)``; the warning is ``None`` when nothing had
    to go.
    """
    size = record_json_bytes(record)
    if size <= limit:
        return record, None

    layers = [dict(layer) for layer in record.get("vector_layers") or []]
    dropped_fields = dropped_descriptions = dropped_layers = 0

    for layer in reversed(layers):
        if size <= limit:
            break
        if "fields" in layer:
            size -= _member_bytes("fields", layer.pop("fields"))
            dropped_fields += 1
    for layer in reversed(layers):
        if size <= limit:
            break
        if "description" in layer:
            size -= _member_bytes("description", layer.pop("description"))
            dropped_descriptions += 1

    shrunk = {**record, "vector_layers": layers}
    while size > limit and layers:
        layer = layers.pop()
        size -= len(json.dumps(layer, sort_keys=True)) + 2
        dropped_layers += 1
    # The subtractions above are exact for the members removed, but the
    # record is measured once more here so the bound holds even if some
    # other part of the record is what made it oversized.
    while record_json_bytes(shrunk) > limit and layers:
        layers.pop()
        dropped_layers += 1

    warning = (
        f"tileset {tileset_id!r}: record shrunk to fit {limit} bytes "
        f"({dropped_fields} field maps, {dropped_descriptions} layer descriptions "
        f"and {dropped_layers} layers dropped)"
    )
    return shrunk, warning


def bound_style_record(
    style_key: str, record: dict[str, Any], *, limit: int = MAX_STYLE_RECORD_BYTES
) -> tuple[dict[str, Any], str | None]:
    """``record`` shrunk to ``limit`` serialized bytes by cutting its
    ``notes`` from the end (ruling 3) -- everything else in a style record
    is what a client needs to find or skip the style."""
    if record_json_bytes(record) <= limit:
        return record, None
    notes = list(record.get("notes") or [])
    shrunk = {**record, "notes": notes}
    dropped = 0
    while record_json_bytes(shrunk) > limit and notes:
        notes.pop()
        dropped += 1
    warning = (
        f"style {style_key!r}: record shrunk to fit {limit} bytes "
        f"({dropped} notes dropped)"
    )
    return shrunk, warning


def bound_catalog_record(
    catalog_id: str, record: dict[str, Any], *, limit: int = MAX_CATALOG_RECORD_BYTES
) -> tuple[dict[str, Any], str | None]:
    """``record`` shrunk to ``limit`` serialized bytes (ruling 3): its
    ``warnings`` from the end first, then its ``title`` cut to whatever
    room is left -- never its id, URL, counts or ``stac_valid`` flag."""
    if record_json_bytes(record) <= limit:
        return record, None
    warnings_list = list(record.get("warnings") or [])
    shrunk = {**record, "warnings": warnings_list}
    dropped = 0
    while record_json_bytes(shrunk) > limit and warnings_list:
        warnings_list.pop()
        dropped += 1
    if record_json_bytes(shrunk) > limit and isinstance(shrunk.get("title"), str):
        over = record_json_bytes(shrunk) - limit
        title_room = max(sanitize.json_len(shrunk["title"]) - over, 0)
        shrunk["title"] = sanitize.cut_to_json_bytes(shrunk["title"], title_room)
    warning = (
        f"catalog {catalog_id!r}: record shrunk to fit {limit} bytes "
        f"({dropped} warnings dropped)"
    )
    return shrunk, warning


def oversized_manifest_warning(key: str, size: int) -> str | None:
    """A run-level warning when a written manifest is larger than
    ``MANIFEST_ADVISORY_BYTES`` (ruling 7). The manifests are never
    truncated -- ``gateway.json`` and ``full.json`` are the authorities for
    the gateway and for the next run -- so this reports rather than acts."""
    if size <= MANIFEST_ADVISORY_BYTES:
        return None
    return (
        f"{key} is {size} bytes, over the {MANIFEST_ADVISORY_BYTES}-byte advisory "
        "limit; it is written in full (a manifest is never truncated), but the "
        "registry's per-record bounds are worth a look"
    )


@dataclass(frozen=True, slots=True)
class BreakerResult:
    """Circuit breaker evaluation (contracts.md §7)."""

    tripped: bool
    changed_or_removed: int
    removed: int
    threshold: float


def evaluate_circuit_breaker(
    previous_tilesets: Mapping[str, Mapping[str, Any]],
    new_tilesets: Mapping[str, Mapping[str, Any]],
) -> BreakerResult:
    """Compare statuses/presence against the previous manifest (contracts.md §7).

    Never trips when there was no previous manifest (nothing to compare).
    """
    previous_total = len(previous_tilesets)
    if previous_total == 0:
        return BreakerResult(tripped=False, changed_or_removed=0, removed=0, threshold=0)

    removed = 0
    changed_or_removed = 0
    for tileset_id, previous_record in previous_tilesets.items():
        new_record = new_tilesets.get(tileset_id)
        if new_record is None:
            removed += 1
            changed_or_removed += 1
        elif new_record["status"] != previous_record["status"]:
            changed_or_removed += 1

    threshold = max(previous_total * 0.05, 20)
    tripped = changed_or_removed > threshold or removed > 200
    return BreakerResult(
        tripped=tripped, changed_or_removed=changed_or_removed, removed=removed, threshold=threshold
    )


def should_write(breaker: BreakerResult, *, force: bool) -> bool:
    """Whether the run may write its manifests (contracts.md §7: ``--force`` overrides)."""
    return force or not breaker.tripped


# ---------------------------------------------------------------------------
# styles / basemaps hooks for later tasks
# ---------------------------------------------------------------------------


def set_styles(full: dict[str, Any], styles: Mapping[str, dict[str, Any]]) -> None:
    """Replace full.json's ``styles`` section (contracts.md §6). Later tasks
    call this on the dict returned by ``assemble_manifests``/``prepare_manifests``
    before it is written, so the JSON is never re-parsed from disk.

    Each style record is bounded to ``MAX_STYLE_RECORD_BYTES`` on the way in
    (review fix round 5, ruling 3); a record that had to be shrunk appends a
    warning to ``full["warnings"]`` -- the same list ``PrepareResult.warnings``
    carries, so the run reports it."""
    bounded: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    for style_key, record in styles.items():
        bounded_record, warning = bound_style_record(style_key, dict(record))
        if warning is not None:
            notes.append(warning)
        bounded[style_key] = bounded_record
    full["styles"] = bounded
    if notes:
        run_warnings = full.get("warnings")
        if isinstance(run_warnings, list):
            run_warnings.extend(notes)


def set_basemaps(full: dict[str, Any], basemaps: Mapping[str, dict[str, Any]]) -> None:
    """Replace full.json's ``basemaps`` section (contracts.md §6)."""
    full["basemaps"] = dict(basemaps)


def set_gateway_basemaps(gateway: dict[str, Any], basemaps: Mapping[str, dict[str, Any]]) -> None:
    """Replace gateway.json's ``basemaps`` section (contracts.md §3)."""
    gateway["basemaps"] = dict(basemaps)


# ---------------------------------------------------------------------------
# disk I/O
# ---------------------------------------------------------------------------


def manifest_json_bytes(data: Mapping[str, Any]) -> int:
    """The size of the manifest document ``write_manifest_json`` would write,
    measured with the writer's own encoder (review fix round 5, ruling 7)."""
    return len(siteio.json_body(data).encode("utf-8"))


def write_manifest_json(out_dir: Path, key: str, data: Mapping[str, Any]) -> Path:
    """Write ``data`` as ``out_dir/key`` with sorted keys and a trailing
    newline (task brief: stable diffs), through ``siteio.write_site_file``
    -- the one writer every part of the sync job must use (contracts.md §8,
    task-6 brief part A)."""
    return siteio.write_json(out_dir, key, data)


def load_previous_full(path: Path | None) -> dict[str, Any] | None:
    """The previous ``full.json``, or ``None`` when there isn't one."""
    if path is None or not Path(path).exists():
        return None
    return json.loads(Path(path).read_text())


def previous_ids_mapping(full: Mapping[str, Any] | None) -> dict[NaturalKey, str]:
    """Natural key -> tileset ID for every tileset in the previous manifest,
    including ``retired`` ones (their IDs stay reserved, contracts.md §1)."""
    if full is None:
        return {}
    return {
        (record["catalog"], record["collection_id"], record["href"]): tileset_id
        for tileset_id, record in full.get("tilesets", {}).items()
    }


def read_registry_generated(catalogs_source: str) -> str | None:
    """The registry's own ``portolan_registry:generated`` timestamp (contracts.md §6)."""
    document = json.loads(read_text(catalogs_source))
    return document.get("portolan_registry:generated")


# ---------------------------------------------------------------------------
# the pure core
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PrepareResult:
    """The two manifests and their build summary, ready to write.

    ``collections`` (task 5) is this run's crawled collections -- the same
    ones ``candidates`` were built from -- so a caller can resolve styles
    (``styles.build_styles``) without re-crawling the registry.
    ``previous_full`` (fix round 1) is the previous manifest this run already
    loaded, so a caller doesn't read it from disk a second time. Both are
    empty/``None`` by default so existing callers that build a
    ``PrepareResult`` directly (tests, ``assemble_manifests`` call sites) are
    unaffected.
    """

    full: dict[str, Any]
    gateway: dict[str, Any]
    breaker: BreakerResult
    status_counts: dict[str, int]
    warnings: list[str]
    collections: Sequence[Collection] = ()
    previous_full: Mapping[str, Any] | None = None


def assemble_manifests(
    *,
    all_catalogs: Sequence[Catalog],
    candidates: Sequence[TilesetCandidate],
    previous_full: Mapping[str, Any] | None,
    outcomes: Mapping[str, ProbeOutcome],
    relevant_catalog_ids: set[str] | None,
    now: datetime,
    now_iso: str,
    crawl_warnings: Sequence[str],
    registry_generated: str | None,
    collections: Sequence[Collection] = (),
) -> PrepareResult:
    """Build both manifests from this run's inputs and probe outcomes.

    No I/O: everything needed is passed in. ``outcomes`` maps an archive href
    to its ``ProbeOutcome`` for every href actually probed this run; a
    candidate whose href is absent from it was skipped under the 7-day
    incremental rule, and its record carries its probe-derived fields
    forward unchanged.

    ``relevant_catalog_ids`` is ``None`` for a full run (every previous
    tileset is subject to retirement when its natural key disappears).  When
    it is a set (``--catalog``, for development), a previous tileset whose
    catalog is outside it is left completely untouched -- neither retired
    nor recomputed -- so a partial run never starts retiring the rest of the
    registry.
    """
    previous_tilesets: Mapping[str, Any] = (previous_full or {}).get("tilesets", {})
    previous_map = previous_ids_mapping(previous_full)
    assigned, collision_warnings = ids.assign_tileset_ids(candidates, previous_map)

    new_tilesets: dict[str, dict[str, Any]] = {}
    never_succeeded_warnings: list[str] = []
    bounded_input_warnings: list[str] = []
    for candidate in candidates:
        key = ids.natural_key(candidate)
        tileset_id = assigned[key]
        previous_record = previous_tilesets.get(tileset_id)
        probe_outcome = outcomes.get(candidate.href)
        record = build_tileset_record(
            candidate=candidate, previous=previous_record, probe=probe_outcome, now=now_iso
        )
        if record is None:
            # Never probed successfully (contracts.md §7): not written
            # anywhere, and its ID is not reserved -- just a warning.
            reason = probe_outcome.fail_reason if probe_outcome else "not probed"
            never_succeeded_warnings.append(
                f"tileset for natural key {key!r} would be {tileset_id!r} but has "
                f"never been probed successfully (latest failure: {reason}); not written"
            )
            continue
        record, record_warning = bound_tileset_record(tileset_id, record)
        if record_warning is not None:
            bounded_input_warnings.append(record_warning)
        new_tilesets[tileset_id] = record
        # Review fix round 3, item 1b: a nonzero vector_layers_dropped is a
        # note on an otherwise-successful probe (sanitize.bounded_vector_layers
        # rejected some entries at the input boundary), never a failure.
        if probe_outcome is not None and probe_outcome.vector_layers_dropped:
            bounded_input_warnings.append(
                f"tileset {tileset_id!r}: {probe_outcome.vector_layers_dropped} "
                "vector_layers items (layers or field entries) dropped or cut "
                "by bounded_vector_layers"
            )

    for tileset_id, previous_record in previous_tilesets.items():
        if tileset_id in new_tilesets:
            continue
        previous_catalog = previous_record["catalog"]
        if relevant_catalog_ids is not None and previous_catalog not in relevant_catalog_ids:
            carried, carried_warning = bound_tileset_record(tileset_id, dict(previous_record))
            if carried_warning is not None:
                bounded_input_warnings.append(carried_warning)
            new_tilesets[tileset_id] = carried
            continue
        retired = retire_record(previous_record, now=now_iso, now_dt=now)
        if retired is not None:
            retired, retired_warning = bound_tileset_record(tileset_id, retired)
            if retired_warning is not None:
                bounded_input_warnings.append(retired_warning)
            new_tilesets[tileset_id] = retired

    catalogs_out: dict[str, dict[str, Any]] = {}
    for catalog in all_catalogs:
        if relevant_catalog_ids is not None and catalog.id not in relevant_catalog_ids:
            continue
        tileset_count = sum(
            1 for record in new_tilesets.values() if record["catalog"] == catalog.id
        )
        bounded_catalog, catalog_warning = bound_catalog_record(
            catalog.id, catalog_entry(catalog, tileset_count=tileset_count)
        )
        if catalog_warning is not None:
            bounded_input_warnings.append(catalog_warning)
        catalogs_out[catalog.id] = bounded_catalog
    for catalog_id, entry in (previous_full or {}).get("catalogs", {}).items():
        if catalog_id in catalogs_out:
            continue
        bounded_catalog, catalog_warning = bound_catalog_record(catalog_id, dict(entry))
        if catalog_warning is not None:
            bounded_input_warnings.append(catalog_warning)
        catalogs_out[catalog_id] = bounded_catalog

    warnings = [
        *crawl_warnings,
        *collision_warnings,
        *never_succeeded_warnings,
        *bounded_input_warnings,
    ]
    full = {
        "schema": 1,
        "generated": now_iso,
        "registry_generated": registry_generated,
        "catalogs": catalogs_out,
        "tilesets": new_tilesets,
        "styles": {},
        "basemaps": {},
        "warnings": warnings,
    }
    gateway = {
        "schema": 1,
        "generated": now_iso,
        "vector": {
            tileset_id: gateway_entry(record)
            for tileset_id, record in new_tilesets.items()
            if tileset_belongs_in_gateway(record)
        },
        "basemaps": {},
    }
    breaker = evaluate_circuit_breaker(previous_tilesets, new_tilesets)
    status_counts = dict(Counter(record["status"] for record in new_tilesets.values()))
    return PrepareResult(
        full=full,
        gateway=gateway,
        breaker=breaker,
        status_counts=status_counts,
        warnings=warnings,
        collections=collections,
        previous_full=previous_full,
    )


# ---------------------------------------------------------------------------
# async orchestration
# ---------------------------------------------------------------------------


async def prepare_manifests(
    *,
    registry_parquet: str,
    registry_catalogs: str,
    previous_path: Path | None,
    catalog_filter: set[str] | None,
    full_probe: bool,
    probe_deadline_seconds: float = probe_mod.DEFAULT_PROBE_DEADLINE_SECONDS,
    now: datetime,
    client: httpx.AsyncClient | None = None,
    sources_dir: Path | None = None,
) -> PrepareResult:
    """Crawl the registry, merge the admin allowlist, probe what needs
    probing, and assemble both manifests.

    ``client`` lets tests and ``--catalog`` development runs inject an
    ``httpx.AsyncClient`` (e.g. over a ``MockTransport``); when omitted, a
    real client is created and closed around the merge/probing step.
    ``sources_dir`` (task 7) is where ``sources.merge_sources`` reads
    ``sources/deny.yaml``, ``sources/overrides.yaml`` and
    ``sources/extra/*.yaml``; when ``None`` (the default) ``sources/`` is
    never touched and behaviour is unchanged from before task 7.
    """
    all_catalogs, collections, crawl_warnings = crawl.crawl(registry_parquet, registry_catalogs)

    previous_full = load_previous_full(previous_path)
    previous_tilesets = (previous_full or {}).get("tilesets", {})
    previous_map = previous_ids_mapping(previous_full)

    now_iso = now.isoformat()
    registry_generated = read_registry_generated(registry_catalogs)

    async def _run(active_client: httpx.AsyncClient) -> PrepareResult:
        # Shared with apply_overrides below (fix round 1, item 7): the run
        # must have exactly one Limiter, not a second one implicitly
        # constructed for the overrides' own probing.
        limiter = probe_mod.Limiter()

        run_catalogs = all_catalogs
        run_collections = collections
        sources_overrides = sources_mod.EMPTY_OVERRIDES
        sources_warnings: list[str] = []
        denied_hosts: frozenset[str] = frozenset()
        if sources_dir is not None:
            merged = await sources_mod.merge_sources(
                sources_dir,
                run_catalogs,
                run_collections,
                client=active_client,
                previous_map=previous_map,
            )
            run_catalogs = merged.all_catalogs
            run_collections = merged.collections
            sources_overrides = merged.overrides
            sources_warnings = merged.warnings
            denied_hosts = merged.denied_hosts

        if catalog_filter is not None:
            run_collections = [c for c in run_collections if c.catalog in catalog_filter]
        candidates = [tileset for collection in run_collections for tileset in collection.tilesets]

        assigned, _ = ids.assign_tileset_ids(candidates, previous_map)
        hrefs_to_probe: set[str] = set()
        for candidate in candidates:
            previous_record = previous_tilesets.get(assigned[ids.natural_key(candidate)])
            if previous_record is None or probe_mod.needs_probe(
                previous_status=previous_record["status"],
                previous_last_probed=previous_record["last_probed"],
                now=now,
                full_probe=full_probe,
            ):
                hrefs_to_probe.add(candidate.href)

        outcomes = await probe_mod.probe_many(
            active_client,
            sorted(hrefs_to_probe),
            limiter=limiter,
            deadline_seconds=probe_deadline_seconds,
        )
        result = assemble_manifests(
            all_catalogs=run_catalogs,
            candidates=candidates,
            previous_full=previous_full,
            outcomes=outcomes,
            relevant_catalog_ids=catalog_filter,
            now=now,
            now_iso=now_iso,
            crawl_warnings=[*crawl_warnings, *sources_warnings],
            registry_generated=registry_generated,
            collections=collections,
        )

        if sources_overrides.tilesets:
            new_full, new_gateway, override_warnings = await sources_mod.apply_overrides(
                result.full,
                result.gateway,
                sources_overrides,
                client=active_client,
                limiter=limiter,
                denied_hosts=denied_hosts,
            )
            result = replace(
                result,
                full=new_full,
                gateway=new_gateway,
                warnings=[*result.warnings, *override_warnings],
            )
        return result

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(follow_redirects=False) as owned_client:
        return await _run(owned_client)
