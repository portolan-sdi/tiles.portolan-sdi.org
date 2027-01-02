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

import dataclasses
import functools
import json
import logging
import os
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin as _urljoin
from urllib.parse import urlsplit

import duckdb
import httpx
import jsonschema

from . import crawl, guard, ids, pmtiles, sanitize, siteio, stages
from . import mosaics as mosaics_mod
from . import presets as presets_mod
from . import probe as probe_mod
from . import rasters as rasters_mod
from . import sourcecoop as sourcecoop_mod
from . import sources as sources_mod
from . import temporal as temporal_mod
from .ids import NaturalKey
from .models import AssetRef, Catalog, Collection, TilesetCandidate
from .probe import ProbeOutcome
from .textio import is_http_url, read_text

logger = logging.getLogger(__name__)

#: Retirement rule (contracts.md §7).
RETIREMENT_PERIOD = timedelta(days=30)

#: Statuses a tileset may have in the full manifest (contracts.md §6/§7).
STATUSES = ("ok", "degraded", "unavailable", "retired")


# ---------------------------------------------------------------------------
# small, pure building blocks
# ---------------------------------------------------------------------------


def iso_z(moment: datetime) -> str:
    """``2026-11-25T04:31:07Z`` -- the timestamp form every ``generated``
    field in contracts.md uses (§3, §6, §8), with whole seconds and the
    ``Z`` suffix.

    ``datetime.isoformat()`` writes ``2026-11-25T04:31:07.123456+00:00``
    instead, which is a different string for the same instant: it churns
    ``lookup.json``/``index.json`` on every run and does not match what
    the contracts show the gateway reading (task-13 brief D5). The gateway
    keeps ``generated`` as an opaque string
    (``engines/pmtiles-gateway/src/manifest.rs``), so both forms stay
    readable by it; this is the one this job writes.

    A naive datetime is treated as UTC; an aware one is converted.
    """
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def version_shaped_tileset_ids(gateway: Mapping[str, Any]) -> list[str]:
    """Every tileset ID in ``gateway["vector"]`` whose final segment matches
    the version-token shape, sorted (contracts.md §1/§2, PR #19 review
    finding 2).

    ``ids._avoid_numeric_triplet`` already keeps ``assign_tileset_ids`` from
    ever producing one of these going forward -- this is the sync-time hard
    check that fails the build outright if one still reaches the manifest
    being published (e.g. a sticky ID assigned before that rule existed),
    so the gateway's version-candidate-wins heuristic (contracts.md §2)
    stays STRUCTURALLY safe rather than merely safe by convention: a live
    tileset whose own final segment looks like a version token could
    otherwise be shadowed by a sibling tileset's versioned URL, making the
    two indistinguishable to the gateway."""
    return sorted(
        tileset_id
        for tileset_id in gateway.get("vector", {})
        if ids.is_version_shaped_final_segment(tileset_id)
    )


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


def _shrink_warning(
    subject: str, record: Mapping[str, Any], limit: int, detail: str
) -> str:
    """The one warning shape all three ``bound_*_record`` functions use
    (task-13 brief C6): a record that now fits says it was shrunk to fit; a
    record that is *still* over says so, and by how many bytes -- it used
    to claim "shrunk to fit" either way, which is exactly the case an
    operator most needs to see."""
    size = record_json_bytes(record)
    if size <= limit:
        return f"{subject}: record shrunk to fit {limit} bytes ({detail})"
    return (
        f"{subject}: record shrunk ({detail}) but is STILL {size} bytes, "
        f"over the {limit}-byte budget by {size - limit} bytes"
    )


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

    # task-13 brief C6: a record that never had ``vector_layers`` must not
    # gain an empty one here -- it would be a field the archive's metadata
    # never offered, invented by the bounding step.
    shrunk = dict(record)
    if "vector_layers" in record:
        shrunk["vector_layers"] = layers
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

    warning = _shrink_warning(
        f"tileset {tileset_id!r}",
        shrunk,
        limit,
        f"{dropped_fields} field maps, {dropped_descriptions} layer descriptions "
        f"and {dropped_layers} layers dropped",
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
    warning = _shrink_warning(
        f"style {style_key!r}", shrunk, limit, f"{dropped} notes dropped"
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
    warning = _shrink_warning(
        f"catalog {catalog_id!r}", shrunk, limit, f"{dropped} warnings dropped"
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


def mark_partial(full: dict[str, Any], *, partial: bool) -> None:
    """Set full.json's ``partial`` flag (contracts.md §6): ``true`` when the
    run was limited or incomplete on purpose (``--catalog``,
    ``--skip-styles``, ``--skip-basemaps``, ``--skip-pages``). ``publish``
    refuses such a tree unless ``--allow-partial`` is given."""
    full["partial"] = bool(partial)


#: contracts.md §6, fix round 2 M2: how many ``skipped`` keys the written
#: manifest shows in full, with the true total in ``skipped_count``.
MAX_SKIPPED_KEYS_SHOWN = 1_000

#: Threshold past which the run fails rather than publishing a tree
#: missing too much of itself (contracts.md §6): more than 50 skipped
#: keys, or more than 1% of the keys the run set out to write.
SKIPPED_KEYS_ABSOLUTE_THRESHOLD = 50
SKIPPED_KEYS_FRACTION_THRESHOLD = 0.01


def set_skipped(full: dict[str, Any], skipped: Sequence[str]) -> None:
    """Fill in full.json's ``skipped`` (capped at
    ``MAX_SKIPPED_KEYS_SHOWN``) and ``skipped_count`` (the true total)
    from every site-bucket key the write phase could not write
    (contracts.md §6)."""
    full["skipped"] = list(skipped[:MAX_SKIPPED_KEYS_SHOWN])
    full["skipped_count"] = len(skipped)


def set_incomplete_compat_catalogs(
    full: dict[str, Any], incomplete: Mapping[str, Sequence[str]]
) -> None:
    """Fill in full.json's ``incomplete_compat_catalogs`` (contracts.md
    §6, task-15 review round 2 F2): ``{"wmts": [...], "ogc": [...]}``,
    the catalogs whose compat-document BUILD (not a single key's write,
    which is already covered by ``skipped``) raised and was caught this
    run. ``publish`` reads this to keep that catalog's whole
    ``wmts/``/``ogc/`` key prefix out of deletion candidates -- there is
    no exact previously-written key list for a catalog-level BUILD
    failure to name in ``skipped`` instead."""
    full["incomplete_compat_catalogs"] = {
        "wmts": sorted(incomplete.get("wmts", [])),
        "ogc": sorted(incomplete.get("ogc", [])),
    }


def too_many_skipped(skipped_count: int, intended_total: int) -> bool:
    """Whether the run must fail without writing its manifests
    (contracts.md §6): more than ``SKIPPED_KEYS_ABSOLUTE_THRESHOLD`` keys
    skipped, or more than ``SKIPPED_KEYS_FRACTION_THRESHOLD`` of the keys
    the run set out to write (successfully written + skipped)."""
    if skipped_count > SKIPPED_KEYS_ABSOLUTE_THRESHOLD:
        return True
    if intended_total <= 0:
        return False
    return (skipped_count / intended_total) > SKIPPED_KEYS_FRACTION_THRESHOLD


def catalog_subset(
    full: Mapping[str, Any], gateway: Mapping[str, Any], catalog_ids: set[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(full, gateway)`` narrowed to ``catalog_ids`` -- what a
    ``--catalog`` run's documents and pages are built from (task-13 brief
    B1), while the *written* manifests keep every catalog (including the
    ones carried forward untouched from the previous run, so a limited run
    never retires the rest of the registry).

    Pure: the inputs are not modified. Catalog entries, tileset records
    (by their ``catalog`` field), style records (by the first segment of
    their key, which is the catalog -- contracts.md §6) and gateway
    ``vector`` entries (by the tilesets that survived) are all filtered
    together, so ``lookup.json``, ``index.json``, every TileJSON, every
    catalog index and every page describe exactly the named catalogs and
    nothing else.
    """
    tilesets = {
        tileset_id: record
        for tileset_id, record in (full.get("tilesets") or {}).items()
        if record.get("catalog") in catalog_ids
    }
    catalogs = {
        catalog_id: entry
        for catalog_id, entry in (full.get("catalogs") or {}).items()
        if catalog_id in catalog_ids
    }
    styles = {
        style_key: record
        for style_key, record in (full.get("styles") or {}).items()
        if style_key.split("/", 1)[0] in catalog_ids
    }
    subset_full = {**full, "catalogs": catalogs, "tilesets": tilesets, "styles": styles}
    subset_gateway = {
        **gateway,
        "vector": {
            tileset_id: entry
            for tileset_id, entry in (gateway.get("vector") or {}).items()
            if tileset_id in tilesets
        },
    }
    return subset_full, subset_gateway


def set_basemaps(full: dict[str, Any], basemaps: Mapping[str, dict[str, Any]]) -> None:
    """Replace full.json's ``basemaps`` section (contracts.md §6)."""
    full["basemaps"] = dict(basemaps)


def set_gateway_basemaps(gateway: dict[str, Any], basemaps: Mapping[str, dict[str, Any]]) -> None:
    """Replace gateway.json's ``basemaps`` section (contracts.md §3)."""
    gateway["basemaps"] = dict(basemaps)


def set_gateway_routing(full: dict[str, Any], state: Mapping[str, Any] | None) -> None:
    """Replace full.json's ``gateway_routing`` section (contracts.md §6,
    task 9), or remove it entirely when ``state`` is ``None`` -- the field
    is optional (an older manifest, or a run with the routing step off,
    still validates without it)."""
    if state is None:
        full.pop("gateway_routing", None)
        return
    full["gateway_routing"] = dict(state)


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


class UnusablePreviousManifestError(RuntimeError):
    """The previous manifest cannot be parsed, or its root is not an object
    (contracts.md §6: "A previous manifest that cannot be parsed, or is
    not an object, is an error: the run stops before writing anything").

    Never treated as "no previous manifest" -- that would silently discard
    every sticky tileset ID and every ``retired_ids`` reservation. ``cli.py``
    catches this and exits 3 with a clean message naming the path and the
    reason, before anything is written."""


class RegistryUnreadableError(RuntimeError):
    """The registry (``--registry-parquet``/``--registry-catalogs``) could
    not be fetched or parsed (review I2).

    ``textio.read_text``'s https-only, timeout, size-cap and redirect
    checks, and malformed JSON, each raise a plain ``OSError``/
    ``ValueError`` naming the URL; ``prepare_manifests`` wraps the one it
    gets fetching ``catalogs.json`` in this type instead, so ``cli.py`` can
    map exactly this failure to one exit code without also catching an
    unrelated ``OSError``/``ValueError`` from elsewhere in the same
    function. Nothing is written to ``--out`` when this is raised."""


def load_previous_full(path: Path | None) -> dict[str, Any] | None:
    """The previous ``full.json``, or ``None`` when there isn't one.

    ``None`` means "the path was not given, or nothing exists there" --
    the ordinary "first run" case. A path that DOES exist but cannot be
    read or parsed raises ``UnusablePreviousManifestError`` instead (fix
    round 2, M3): that is not the same thing as "no previous manifest".
    """
    if path is None or not Path(path).exists():
        return None
    try:
        text = Path(path).read_text()
    except OSError as exc:
        raise UnusablePreviousManifestError(
            f"previous manifest {path} could not be read: {exc}"
        ) from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise UnusablePreviousManifestError(
            f"previous manifest {path} is not valid JSON: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# F1 (fix round 2): per-record shape checks for a previous manifest.
#
# "Idempotent, already checked" is not the same as "already dropped" --
# fix round 1's ``checked_previous_full`` re-checked every KEY (a tileset
# ID, a style key, a catalog ID) against contracts.md §1, but admitted
# every VALUE unchanged. A previous tileset record whose ``header`` is
# ``{}``, whose ``href`` is a dict (unhashable, so ``previous_ids_mapping``
# and ``documents.build_lookup``'s ``by_href`` both raise), a catalog entry
# that is a string or ``None``, a record missing ``status``/``last_probed``
# -- every one of these had a legal KEY and an illegal VALUE, and aborted
# the whole run the moment some *other* per-item loop touched it (most of
# those loops are themselves guarded, but a malformed record could still
# reach one that assumes its previous input is well-shaped, e.g. the
# gateway map or ``build_lookup``, since they trust records this step
# already certified).
#
# The fix is the SAME shape reused in three places already (the written
# manifest's own schema, this read-back check, and the test suite's own
# validation of what ``assemble_manifests`` writes): ``schema/manifest-full
# .schema.json``'s ``$defs`` -- one small table per record kind, not
# scattered ``isinstance`` calls. A basemap entry is NOT re-validated here:
# ``basemaps.normalize_previous_entry`` already is the single boundary for
# a previous basemap entry (every field re-derived from validated
# primitives into a brand-new dict), called before any basemap entry is
# used for anything, so it already fully covers this finding for that
# record kind.
# ---------------------------------------------------------------------------

_SCHEMA_DIR = Path(__file__).resolve().parents[3] / "schema"


@functools.cache
def _full_manifest_schema() -> dict[str, Any]:
    return json.loads((_SCHEMA_DIR / "manifest-full.schema.json").read_text())


@functools.cache
def _record_validator(def_name: str) -> jsonschema.Draft7Validator:
    """A validator for exactly one ``$defs`` entry of
    ``manifest-full.schema.json``, with that schema's own ``$defs``
    embedded alongside it so an internal ``$ref`` (the ``tileset`` def's
    ``header``) still resolves without a separate resolver."""
    full = _full_manifest_schema()
    sub_schema = {**full["$defs"][def_name], "$defs": full["$defs"]}
    return jsonschema.Draft7Validator(sub_schema)


#: Fields of each record kind that must additionally be a parseable
#: timestamp when present and non-``None`` -- the JSON Schema above only
#: checks "is this a string or null", not "does it parse"
#: (contracts.md §6 shape check: "timestamps parseable").
_TIMESTAMP_FIELDS: dict[str, tuple[str, ...]] = {
    "tileset": ("first_seen", "last_ok", "last_probed", "retired_since"),
    "retired_id": ("removed",),
}


def _parseable_timestamp(value: Any) -> bool:
    """``True`` for ``None`` or a parseable, timezone-AWARE ISO timestamp.

    A naive timestamp (no UTC offset) parses fine but cannot be subtracted
    from the aware ``now`` used throughout this job (``probe.needs_probe``,
    ``retire_record``, ``basemaps._within_grace``) without raising
    ``TypeError`` -- so it is treated the same as any other shape failure
    here: the record is dropped with a warning instead of reaching that
    arithmetic (review I4).
    """
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def record_shape_errors(def_name: str, record: Any) -> list[str]:
    """Every way ``record`` fails the contracts.md §6 shape for record kind
    ``def_name`` ("tileset", "style", "catalog" or "retired_id"): the
    schema's required members, primitive types and ranges, plus every
    listed field being a parseable timestamp. ``[]`` means every
    downstream per-item loop may read this record by key without a crash.

    Never include ``record`` itself, or any value from it, in the return
    -- a caller that turns this into a warning must only ever name the
    SECTION and a sanitized KEY, never raw publisher-controlled content.
    """
    if not isinstance(record, Mapping):
        return [f"not an object (a {type(record).__name__})"]
    validator = _record_validator(def_name)
    errors = [
        f"{'/'.join(map(str, error.path)) or '<root>'}: schema"
        for error in validator.iter_errors(record)
    ]
    for field in _TIMESTAMP_FIELDS.get(def_name, ()):
        if field in record and not _parseable_timestamp(record[field]):
            errors.append(f"{field}: not a parseable timestamp")
    return errors


def checked_previous_full(
    previous_full: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """A previous manifest with every identifier re-checked against §1
    (contracts.md §6: "Catalog IDs, tileset IDs and style keys read from a
    previous manifest are re-checked against §1 before they are carried
    forward; an entry that fails is dropped with a warning").

    A previous manifest is an input like any other. One bad entry -- from a
    build before a rule was tightened, from a hand-edited file, from
    another tool -- used to be re-admitted unchecked, and a catalog ID that
    is not a legal path segment then reached ``siteio`` and aborted the
    run, every run, until someone deleted the object by hand.

    Idempotent: the second call over its own output drops nothing and warns
    about nothing, so cleaning twice is harmless. A section that is not an
    object at all is treated as empty, with a warning -- but the manifest's
    own ROOT not being an object (a JSON array, a string, ...) is not a
    warning: it raises ``UnusablePreviousManifestError`` (contracts.md §6,
    fix round 2 M3), since that previous manifest is unusable, not merely
    missing a section.
    """
    if previous_full is None:
        return None, []
    if not isinstance(previous_full, Mapping):
        raise UnusablePreviousManifestError(
            f"previous manifest root is a {type(previous_full).__name__}, not an object"
        )
    warnings: list[str] = []
    checked = dict(previous_full)

    def _section(name: str) -> dict[str, Any]:
        section = previous_full.get(name)
        if section is None:
            return {}
        if not isinstance(section, Mapping):
            warnings.append(
                f"previous manifest: its {name!r} section is not an object "
                f"(a {type(section).__name__}); treated as empty"
            )
            return {}
        return dict(section)

    def _keep(
        name: str,
        keys: Mapping[str, Any],
        predicate: Any,
        *,
        shape: str | None = None,
    ) -> dict[str, Any]:
        """Keep an entry only when its KEY matches the §1 identifier rules
        AND (fix round 2, F1) its VALUE matches the §6 shape for record
        kind ``shape`` -- a legal key with an illegal value (``header: {}``,
        ``href`` a dict, a catalog entry that is a string, a record missing
        ``status``) used to be re-admitted unchecked and crashed whichever
        per-item loop touched it next. The warning never echoes the value,
        only the section name and a sanitized key."""
        kept: dict[str, Any] = {}
        for key, value in keys.items():
            if not predicate(key):
                warnings.append(
                    f"previous manifest: {name} {guard.item_hint(key)!r} does not "
                    "match the identifier rules (contracts.md §1); dropped"
                )
                continue
            if shape is not None and record_shape_errors(shape, value):
                warnings.append(
                    f"previous manifest: {name} {guard.item_hint(key)!r} has an "
                    "invalid record shape (contracts.md §6); dropped"
                )
                continue
            kept[key] = value
        return kept

    checked["catalogs"] = _keep(
        "catalog id",
        _section("catalogs"),
        ids.is_valid_published_catalog_id,
        shape="catalog",
    )
    checked["tilesets"] = _keep(
        "tileset id", _section("tilesets"), ids.is_valid_id_path, shape="tileset"
    )
    checked["styles"] = _keep(
        "style key",
        _section("styles"),
        lambda key: ids.is_valid_id_path(key, min_segments=3),
        shape="style",
    )
    if "retired_ids" in previous_full:
        checked["retired_ids"] = _keep(
            "retired tileset id",
            _section("retired_ids"),
            ids.is_valid_id_path,
            shape="retired_id",
        )
    return checked, warnings


def retired_ids_mapping(full: Mapping[str, Any] | None) -> dict[NaturalKey, str]:
    """Natural key -> tileset ID for every ID in ``retired_ids``
    (contracts.md §1 "Suffixes and reserved IDs", §6).

    These are IDs that have been published and whose record has since been
    removed. They stay reserved for ever -- a client may still hold one in
    a cache, and handing it to a different archive would serve the wrong
    data under a URL someone already trusts -- and the same natural key
    reappearing gets its ID back.
    """
    if full is None:
        return {}
    retired = full.get("retired_ids")
    if not isinstance(retired, Mapping):
        return {}
    mapping: dict[NaturalKey, str] = {}
    for tileset_id, entry in retired.items():
        if not isinstance(entry, Mapping):
            continue
        catalog = entry.get("catalog")
        collection_id = entry.get("collection_id")
        href = entry.get("href")
        if all(isinstance(value, str) for value in (catalog, collection_id, href)):
            mapping[(catalog, collection_id, href)] = tileset_id
    return mapping


def previous_styles_outside(
    previous_full: Mapping[str, Any] | None, catalog_filter: set[str] | None
) -> dict[str, dict[str, Any]]:
    """The previous manifest's style records for catalogs OUTSIDE
    ``catalog_filter`` (contracts.md §6: "A limited run carries forward,
    from the previous manifest, the style records and basemap entries it
    did not process, exactly as tileset records are carried").

    ``None`` (a full run) carries nothing: every catalog was processed, and
    a style whose collection has vanished from the registry should vanish
    with it.
    """
    if previous_full is None or catalog_filter is None:
        return {}
    previous = previous_full.get("styles")
    if not isinstance(previous, Mapping):
        return {}
    return {
        key: dict(record)
        for key, record in previous.items()
        if isinstance(key, str) and key.split("/", 1)[0] not in catalog_filter
    }


def all_previous_styles(previous_full: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Every previous style record -- what a ``--skip-styles`` run carries
    forward, since it processed none of them (contracts.md §6)."""
    if previous_full is None:
        return {}
    previous = previous_full.get("styles")
    if not isinstance(previous, Mapping):
        return {}
    return {key: dict(record) for key, record in previous.items()}


def previous_ids_mapping(full: Mapping[str, Any] | None) -> dict[NaturalKey, str]:
    """Natural key -> tileset ID for every tileset in the previous manifest,
    including ``retired`` ones (their IDs stay reserved, contracts.md §1)."""
    if full is None:
        return {}
    return {
        (record["catalog"], record["collection_id"], record["href"]): tileset_id
        for tileset_id, record in full.get("tilesets", {}).items()
    }


def read_registry_generated(catalogs_document: Mapping[str, Any]) -> str | None:
    """The registry's own ``portolan_registry:generated`` timestamp (contracts.md §6).

    Takes an already-fetched ``catalogs.json`` document (review I2: this
    and ``crawl.load_catalog_links`` used to each fetch the same URL
    independently, once each, every run) rather than fetching it itself."""
    return catalogs_document.get("portolan_registry:generated")


# ---------------------------------------------------------------------------
# N1 (fix round 2, contracts.md §1): "An ID follows its collection's
# archive when the file moves or is renamed."
# ---------------------------------------------------------------------------


def _archive_filename(href: str) -> str:
    """The last URL path segment of an archive URL -- contracts.md §1's
    "archive file name" for the takeover "moved" rule. Raw, never
    sanitized: this comparison must be exact, not identifier-shaped."""
    return urlsplit(href).path.rsplit("/", 1)[-1]


@dataclass(frozen=True, slots=True)
class TakeoverResolution:
    """What ``resolve_takeovers`` decided (contracts.md §1 "An ID follows
    its collection's archive when the file moves or is renamed").

    ``confirmed``: a fresh natural key -> ``(old tileset id, old natural
    key)``, meant to replace the OLD key's entry in ``previous_map`` with
    the new one before ``ids.assign_tileset_ids`` runs (the old key must
    be REMOVED, not merely left alongside the new one, or ``previous_map``
    would map two distinct natural keys to the same ID, which
    ``assign_tileset_ids`` correctly treats as corrupt input) -- only once
    the candidate's OWN probe this run has already succeeded (fix round 2
    ruling: "the previous header belongs to a different file", so a
    failed probe must never borrow it).

    ``pending``: ``{old tileset id: (new natural key, new href)}`` for a
    takeover that was structurally identified (moved/replaced) but whose
    new URL has not yet probed successfully. The caller must carry that
    old LIVE record forward completely UNCHANGED (never retired, never
    reprobed -- it is no longer a current candidate) until the takeover
    is confirmed on some later run. A structurally-identified takeover
    from ``retired_ids`` that is not yet confirmed needs no such entry:
    there is no live record to preserve, and the ID simply stays retired.
    """

    confirmed: dict[NaturalKey, tuple[str, NaturalKey]]
    pending: dict[str, tuple[NaturalKey, str]]
    warnings: list[str]


def resolve_takeovers(
    candidates: Sequence[TilesetCandidate],
    *,
    live_map: Mapping[NaturalKey, str],
    retired_map: Mapping[NaturalKey, str],
    outcomes: Mapping[str, ProbeOutcome],
) -> TakeoverResolution:
    """contracts.md §1: after exact natural-key matches (handled by
    ordinary stickiness before this function is ever consulted), a fresh
    key -- no previous ID of its own -- takes over an UNMATCHED previous
    record's ID, in this order, within one ``(catalog, collection id)``
    group:

    (a) *moved* -- the previous record's archive file name (the last URL
        path segment) equals the fresh key's, and exactly one such
        unmatched previous record and one such unmatched fresh key exist
        in the group;
    (b) *replaced* -- the collection has exactly one archive THIS run,
        and exactly one unmatched previous record (live or retired) in
        the group.

    "Unmatched" means no CURRENT candidate's natural key equals it
    exactly. Deterministic and order-independent: every decision is a
    pure function of per-group COUNTS (never of iteration order), and
    each group is decided independently of every other.

    The same two rules apply to ``retired_map`` entries -- giving an ID
    back from ``retired_ids`` exactly as a live takeover would.
    """
    previous_map = {**live_map, **retired_map}
    candidate_keys = {ids.natural_key(c) for c in candidates}
    archives_per_group: dict[tuple[str, str], int] = Counter(
        (c.catalog, c.collection_id) for c in candidates
    )

    #: (catalog, collection_id) -> [(natural_key, tileset_id, source), ...]
    #: for every previous record no current candidate matched exactly.
    unmatched_previous: dict[tuple[str, str], list[tuple[NaturalKey, str, str]]] = defaultdict(
        list
    )
    for key, tileset_id in live_map.items():
        if key not in candidate_keys:
            unmatched_previous[(key[0], key[1])].append((key, tileset_id, "live"))
    for key, tileset_id in retired_map.items():
        if key not in candidate_keys:
            unmatched_previous[(key[0], key[1])].append((key, tileset_id, "retired"))

    #: (catalog, collection_id) -> [natural_key, ...] for a candidate with
    #: no sticky previous ID of its own.
    fresh_by_group: dict[tuple[str, str], list[NaturalKey]] = defaultdict(list)
    for candidate in candidates:
        key = ids.natural_key(candidate)
        if key not in previous_map:
            fresh_by_group[(candidate.catalog, candidate.collection_id)].append(key)

    #: new natural key -> (old natural key, old tileset id, source)
    structural: dict[NaturalKey, tuple[NaturalKey, str, str]] = {}
    for group in set(unmatched_previous) | set(fresh_by_group):
        unmatched = unmatched_previous.get(group, [])
        fresh = fresh_by_group.get(group, [])
        if not unmatched or not fresh:
            continue
        chosen: tuple[NaturalKey, str, str, NaturalKey] | None = None
        if len(unmatched) == 1 and len(fresh) == 1:
            old_key, old_id, source = unmatched[0]
            new_key = fresh[0]
            if _archive_filename(old_key[2]) == _archive_filename(new_key[2]):
                chosen = (old_key, old_id, source, new_key)
        if chosen is None and archives_per_group[group] == 1 and len(unmatched) == 1:
            old_key, old_id, source = unmatched[0]
            new_key = fresh[0]
            chosen = (old_key, old_id, source, new_key)
        if chosen is not None:
            old_key, old_id, source, new_key = chosen
            structural[new_key] = (old_key, old_id, source)

    confirmed: dict[NaturalKey, tuple[str, NaturalKey]] = {}
    pending: dict[str, tuple[NaturalKey, str]] = {}
    warnings: list[str] = []
    for new_key, (old_key, old_id, source) in structural.items():
        probe_outcome = outcomes.get(new_key[2])
        if probe_outcome is not None and probe_outcome.ok:
            confirmed[new_key] = (old_id, old_key)
            warnings.append(
                f"tileset takeover: {old_key!r} (archive {old_key[2]!r}) -> "
                f"{new_key!r} (archive {new_key[2]!r}) keeps id {old_id!r}"
            )
        elif source == "live":
            pending[old_id] = (new_key, new_key[2])
            warnings.append(
                f"tileset takeover not performed: id {old_id!r} (archive "
                f"{old_key[2]!r}) would move to archive {new_key[2]!r}, but its "
                "probe has not yet succeeded; kept unchanged at its old archive"
            )
        else:
            warnings.append(
                f"tileset takeover not performed: retired id {old_id!r} "
                f"(archive {old_key[2]!r}) would move to archive {new_key[2]!r}, "
                "but its probe has not yet succeeded; stays retired"
            )
    return TakeoverResolution(confirmed=confirmed, pending=pending, warnings=warnings)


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

    ``freshness`` (stale-archive brief) is the run's freshness-check counts;
    it defaults to an all-zero ``FreshnessSummary`` for the same reason --
    ``assemble_manifests`` itself never probes anything, so only
    ``prepare_manifests`` ever has a real one to report.

    ``source_coop`` (Source Cooperative mirror-lookup brief) is this run's
    direct-read counts; same default-empty reasoning as ``freshness``.
    """

    full: dict[str, Any]
    gateway: dict[str, Any]
    breaker: BreakerResult
    status_counts: dict[str, int]
    warnings: list[str]
    collections: Sequence[Collection] = ()
    previous_full: Mapping[str, Any] | None = None
    freshness: probe_mod.FreshnessSummary = probe_mod.FreshnessSummary()
    source_coop: probe_mod.SourceCoopSummary = probe_mod.SourceCoopSummary()


def _add_tileset_record(
    *,
    tileset_id: str,
    candidate: TilesetCandidate,
    previous_record: Mapping[str, Any] | None,
    probe_outcome: ProbeOutcome | None,
    now_iso: str,
    new_tilesets: dict[str, dict[str, Any]],
    never_succeeded_warnings: list[str],
    bounded_input_warnings: list[str],
) -> None:
    """One candidate's record, added to ``new_tilesets``.

    Extracted so ``guard.item_guard`` can wrap exactly one item's work
    (contracts.md §8): a failure here costs this tileset, not the run.
    """
    record = build_tileset_record(
        candidate=candidate, previous=previous_record, probe=probe_outcome, now=now_iso
    )
    if record is None:
        # Defensive: ``assignable`` already excluded every candidate
        # ``build_tileset_record`` refuses, so this is only reachable for a
        # candidate whose previous record exists but was itself never
        # successful. Still a warning, never a silent drop.
        reason = probe_outcome.fail_reason if probe_outcome else "not probed"
        never_succeeded_warnings.append(
            f"tileset {tileset_id!r} has never been probed successfully "
            f"(latest failure: {reason}); not written"
        )
        return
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


def _carry_or_retire(
    *,
    tileset_id: str,
    previous_record: Mapping[str, Any],
    relevant_catalog_ids: set[str] | None,
    now: datetime,
    now_iso: str,
    new_tilesets: dict[str, dict[str, Any]],
    bounded_input_warnings: list[str],
    removed_ids: dict[str, dict[str, Any]],
    pending_takeover: tuple[NaturalKey, str] | None = None,
) -> None:
    """One previous tileset carried forward or retired (contracts.md §7),
    extracted for the same reason as ``_add_tileset_record``.

    When the 30 days are up and the record goes, its ID is recorded in
    ``removed_ids`` so it can move to ``retired_ids`` and stay reserved
    for ever (contracts.md §1 "Suffixes and reserved IDs").

    ``pending_takeover`` (fix round 2, N1): a structurally-identified
    takeover whose new URL has not yet probed successfully. The record
    must stay EXACTLY as it was -- not retired, not reprobed -- until the
    takeover is confirmed; checked first, ahead of the ``--catalog``
    carry-forward branch, since it applies regardless of that filter.
    """
    if pending_takeover is not None:
        # The warning (naming both archives) was already recorded by
        # ``resolve_takeovers``; here the record is simply left alone.
        carried, carried_warning = bound_tileset_record(tileset_id, dict(previous_record))
        if carried_warning is not None:
            bounded_input_warnings.append(carried_warning)
        new_tilesets[tileset_id] = carried
        return
    previous_catalog = previous_record["catalog"]
    if relevant_catalog_ids is not None and previous_catalog not in relevant_catalog_ids:
        carried, carried_warning = bound_tileset_record(tileset_id, dict(previous_record))
        if carried_warning is not None:
            bounded_input_warnings.append(carried_warning)
        new_tilesets[tileset_id] = carried
        return
    retired = retire_record(previous_record, now=now_iso, now_dt=now)
    if retired is not None:
        retired, retired_warning = bound_tileset_record(tileset_id, retired)
        if retired_warning is not None:
            bounded_input_warnings.append(retired_warning)
        new_tilesets[tileset_id] = retired
        return
    removed_ids[tileset_id] = {
        "catalog": previous_record["catalog"],
        "collection_id": previous_record["collection_id"],
        "href": previous_record["href"],
        "removed": now_iso,
    }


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
    # contracts.md §6: a previous manifest's own identifiers are re-checked
    # before anything is carried forward (fix round 1, I11). Idempotent, so
    # a caller that already cleaned it pays nothing and warns nothing.
    previous_full, previous_warnings = checked_previous_full(previous_full)
    previous_tilesets: Mapping[str, Any] = (previous_full or {}).get("tilesets", {})
    live_map = previous_ids_mapping(previous_full)
    # contracts.md §1: a retired ID is reserved for ever, and returns to the
    # same natural key. Seeding ``previous_map`` with it does both at once:
    # ``assign_tileset_ids`` reserves every value and reuses the ID for a
    # candidate whose natural key matches. A retired entry whose ID a live
    # record now holds is corrupt input and is ignored (the live record wins).
    retired_map = {
        key: tileset_id
        for key, tileset_id in retired_ids_mapping(previous_full).items()
        if tileset_id not in set(live_map.values()) and key not in live_map
    }
    previous_map = {**live_map, **retired_map}
    # contracts.md §1, fix round 2 N1: a fresh key with no sticky ID of its
    # own may take over an UNMATCHED previous record's ID when the file
    # moved or was replaced -- but only once ITS OWN probe this run has
    # succeeded (the previous header belongs to a different file). A
    # structurally-identified-but-not-yet-confirmed takeover's old LIVE
    # record must be carried forward completely unchanged (``takeover.
    # pending``, consumed by ``_carry_or_retire`` below) rather than
    # retired, since it is not really "gone" -- it is waiting.
    takeover = resolve_takeovers(
        candidates, live_map=live_map, retired_map=retired_map, outcomes=outcomes
    )
    for new_key, (old_id, old_key) in takeover.confirmed.items():
        # The OLD key's entry must be REMOVED, not left alongside the new
        # one -- two distinct natural keys mapping to the same ID is
        # exactly what ``assign_tileset_ids`` treats as corrupt input.
        previous_map.pop(old_key, None)
        previous_map[new_key] = old_id
    # task-13 brief D1 / contracts.md §7: IDs are assigned among the sticky
    # previous IDs and the candidates that either probed successfully this
    # run or already have a previous record. A brand-new candidate whose
    # first probe failed is not written anywhere, so it must not take part
    # in collision resolution either -- it used to be able to take the ID a
    # succeeding candidate wanted and leave that one on a permanent ``-2``,
    # since every assigned ID is sticky for ever.
    never_succeeded_warnings: list[str] = []
    assignable: set[NaturalKey] = set()
    archives_per_collection = Counter(
        (candidate.catalog, candidate.collection_id) for candidate in candidates
    )
    for candidate in candidates:
        key = ids.natural_key(candidate)
        probe_outcome = outcomes.get(candidate.href)
        if key in previous_map or (probe_outcome is not None and probe_outcome.ok):
            assignable.add(key)
        else:
            reason = probe_outcome.fail_reason if probe_outcome else "not probed"
            desired = ids.desired_tileset_id(
                candidate,
                multi_archive=archives_per_collection[
                    (candidate.catalog, candidate.collection_id)
                ]
                > 1,
            )
            never_succeeded_warnings.append(
                f"tileset for natural key {key!r} would be {desired!r} but has never "
                f"been probed successfully (latest failure: {reason}); not written, and "
                "it takes no part in ID collision resolution"
            )

    assigned, collision_warnings = ids.assign_tileset_ids(
        candidates, previous_map, assignable=assignable
    )

    new_tilesets: dict[str, dict[str, Any]] = {}
    bounded_input_warnings: list[str] = []
    #: IDs whose record is removed this run (contracts.md §1): they move to
    #: ``retired_ids``.
    removed_ids: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = ids.natural_key(candidate)
        if key not in assigned:
            continue
        tileset_id = assigned[key]
        # contracts.md §8: one archive's probe result never aborts the run.
        with guard.item_guard("tileset", tileset_id, bounded_input_warnings):
            _add_tileset_record(
                tileset_id=tileset_id,
                candidate=candidate,
                previous_record=previous_tilesets.get(tileset_id),
                probe_outcome=outcomes.get(candidate.href),
                now_iso=now_iso,
                new_tilesets=new_tilesets,
                never_succeeded_warnings=never_succeeded_warnings,
                bounded_input_warnings=bounded_input_warnings,
            )

    for tileset_id, previous_record in previous_tilesets.items():
        if tileset_id in new_tilesets:
            continue
        with guard.item_guard(
            "carried-forward tileset", tileset_id, bounded_input_warnings
        ):
            _carry_or_retire(
                tileset_id=tileset_id,
                previous_record=previous_record,
                relevant_catalog_ids=relevant_catalog_ids,
                now=now,
                now_iso=now_iso,
                new_tilesets=new_tilesets,
                bounded_input_warnings=bounded_input_warnings,
                removed_ids=removed_ids,
                pending_takeover=takeover.pending.get(tileset_id),
            )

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
        *previous_warnings,
        *takeover.warnings,
        *collision_warnings,
        *never_succeeded_warnings,
        *bounded_input_warnings,
    ]
    # contracts.md §6: ``retired_ids`` carries forward every reservation,
    # gains the IDs whose records were removed this run, and loses any whose
    # natural key came back (it has a live record again).
    # M6 (fix round 2): built with the SAME filter ``retired_map`` seeded
    # itself with above (``tileset_id not in set(live_map.values())``) --
    # not a deletion keyed on one exact natural-key match. A previous
    # ``retired_ids`` entry whose ID already collides with a LIVE tileset
    # (contradictory input: hand-edited, or from an older, buggier build)
    # is excluded here on the same basis it was excluded from ever
    # reserving anything; the old exact-match-only deletion left such an
    # entry with no natural key that could ever trigger its removal, so it
    # was carried forward forever. ``new_tilesets`` is this run's own
    # authoritative live set, which also covers the ordinary case (a
    # retired natural key reappearing removes its own entry) without a
    # separate check.
    retired_ids: dict[str, dict[str, Any]] = {
        tileset_id: dict(entry)
        for tileset_id, entry in (
            (previous_full or {}).get("retired_ids") or {}
        ).items()
        if isinstance(entry, Mapping) and tileset_id not in new_tilesets
    }
    retired_ids.update(removed_ids)

    full = {
        "schema": 1,
        "generated": now_iso,
        "registry_generated": registry_generated,
        "catalogs": catalogs_out,
        "tilesets": new_tilesets,
        "styles": {},
        "retired_ids": retired_ids,
        "basemaps": {},
        # contracts.md §6: ``true`` when the run was limited or incomplete
        # on purpose. ``assemble_manifests`` itself never knows which CLI
        # flags were used, so it writes the honest default and ``cli.py``
        # raises it (``mark_partial``) for ``--catalog``/``--skip-*``.
        "partial": False,
        "warnings": warnings,
        # contracts.md §6, fix round 2 M2: site-bucket keys this run
        # INTENDED to write and could not. ``assemble_manifests`` itself
        # never writes anything, so it starts empty; ``cli.py``'s write
        # phase (documents/pages/style files/basemap files) fills these in
        # -- through ``set_skipped`` -- before the manifests are written.
        "skipped": [],
        "skipped_count": 0,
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


def _still_on_source_coop_proxy(previous_record: Mapping[str, Any]) -> bool:
    """Source Cooperative mirror-lookup brief, item 3: ``True`` when
    ``previous_record``'s ``read_url`` still starts with the Source
    Cooperative proxy prefix -- this run forces a full probe for it
    (overriding the 7-day incremental rule) so it can pick up a direct URL
    now instead of waiting out the week.

    A tileset already on a direct URL (``read_url`` rewritten to an S3
    URL on an earlier run) has a ``read_url`` that does NOT start with the
    proxy prefix, so this is ``False`` for it -- it is never forced, only
    ever probed on the ordinary 7-day/freshness-check cadence like any
    other archive (task brief: "must not cause re-probes of tilesets
    already on a direct URL").
    """
    read_url = previous_record.get("read_url")
    return isinstance(read_url, str) and read_url.startswith(sourcecoop_mod.SOURCE_COOP_PREFIX)


#: Review round 1, item 3: an operator off-switch. Set (``1``/``true``,
#: case-insensitively) as a workflow/repository environment variable to
#: restore exactly the pre-feature behaviour -- not merely "don't call the
#: API", but also "don't force a full probe ahead of the 7-day rule either"
#: (``_still_on_source_coop_proxy`` below is skipped too), since forcing a
#: probe whose whole point is to try the now-disabled lookup would have no
#: effect beyond spending an extra full probe every run, forever.
_NO_SOURCECOOP_LOOKUP_ENV = "PORTOLAN_SYNC_NO_SOURCECOOP_LOOKUP"


def _sourcecoop_lookup_disabled() -> bool:
    """Read fresh every call (never cached) so a test's ``monkeypatch.setenv``/
    ``delenv`` always takes effect."""
    return os.environ.get(_NO_SOURCECOOP_LOOKUP_ENV, "").strip().lower() in ("1", "true")


# ---------------------------------------------------------------------------
# rasters (task 15b): build full["rasters"] from crawled collections
# ---------------------------------------------------------------------------


def _collect_raster_candidates(
    collections: Sequence[Collection], *, denied_hosts: frozenset[str]
) -> tuple[list[rasters_mod.RasterCandidate], list[str]]:
    """``rasters.candidates()`` + ``cap_per_catalog()`` over every crawled
    collection -- the discovery half of task 15b, mirroring the plain
    list-comprehension ``tilesets`` candidates are already gathered with
    just above, in ``prepare_manifests``."""
    all_candidates: list[rasters_mod.RasterCandidate] = []
    warnings: list[str] = []
    for collection in collections:
        collection_candidates, candidate_warnings = rasters_mod.candidates(
            collection, denied_hosts=denied_hosts
        )
        all_candidates.extend(collection_candidates)
        warnings.extend(candidate_warnings)
    capped, cap_warnings = rasters_mod.cap_per_catalog(all_candidates)
    warnings.extend(cap_warnings)
    return capped, warnings


def _read_classes_sidecar_rows(url: str) -> list[presets_mod.SidecarRow]:
    """duckdb + ``rasters.sidecar_column_map`` reads one ``*.classes.
    parquet`` sidecar (task 15b; flagged as the integration task's job by
    task-4-report.md). Mirrors ``crawl.load_collection_rows``'s own
    httpfs-for-https pattern exactly: ``httpfs`` is only installed and
    loaded for an HTTPS source, so a local fixture needs no network.

    Returns ``[]`` (rather than raising) when the sidecar's columns don't
    match ``rasters.SIDECAR_COLUMNS`` -- the same "missing sidecar" outcome
    ``presets.from_classes_sidecar`` already treats as "fall through to
    the next rung," so a malformed sidecar costs this one rung, never the
    record.
    """
    connection = duckdb.connect()
    if is_http_url(url):
        connection.execute("INSTALL httpfs")
        connection.execute("LOAD httpfs")
    escaped_url = url.replace("'", "''")
    result = connection.execute(f"SELECT * FROM read_parquet('{escaped_url}')")
    columns = [column[0] for column in result.description]
    column_map = rasters_mod.sidecar_column_map(columns)
    if column_map is None:
        return []
    select = ", ".join(f'"{column_map[name]}"' for name in rasters_mod.SIDECAR_COLUMNS)
    rows = connection.execute(
        f"SELECT {select} FROM read_parquet('{escaped_url}') ORDER BY 1"
    ).fetchall()
    return [tuple(row) for row in rows]


#: task-17 brief: a stand-in ``CogProbe`` for a ``cog-mosaic`` record's
#: own pass through the preset ladder (``_attach_raster_presets``) --
#: ``band_count=0``/``dtype=""`` can never match ``presets.from_rgb``'s
#: ``band_count in {3, 4}`` or ``presets.from_statistics``'s
#: ``band_count == 1`` checks, so only the probe-independent rungs
#: (override, renders, classes, classes_sidecar) ever fire for a mosaic
#: -- correct, since "band count"/"dtype" mean nothing for a document
#: that blends many items' own, individually unprobed COGs.
_NEUTRAL_MOSAIC_PROBE = probe_mod.CogProbe(
    band_count=0,
    dtype="",
    nodata=None,
    crs=None,
    overview_count=0,
    tile_width=None,
    tile_height=None,
    has_internal_tiling=False,
    maxzoom=None,
)


@dataclass(frozen=True, slots=True)
class _MosaicProbeHrefs:
    """What ``_attach_raster_mosaics`` leaves for the one extra probe
    batch after it (``prepare_manifests``), keyed by raster ID in both
    cases.

    ``representatives``: the mosaic's own representative item COG (#36
    G2b -- the first href of the built ``mosaic.json``'s ``items``),
    whose probe stands in for the mosaic in the preset ladder.
    ``overviews``: the collection's own ``overview``-role COG (#36 G3),
    whose probe decides whether it can serve below the mosaic's floor
    and with which preset (``_attach_mosaic_overviews``).
    ``step_overviews``: issue #108 -- for a STEPPED item-level mosaic,
    each NON-default step's own overview href, keyed raster id -> step
    label. Probed in the same batch and for the same reason: a URL
    published into the compact record's ``o.s`` that cannot be opened
    would be a 502 at request time, and R10(b)'s whole principle is that
    a missing fallback beats a wrong one."""

    representatives: dict[str, str]
    overviews: dict[str, str]
    step_overviews: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)

    def hrefs(self) -> set[str]:
        return {
            *self.representatives.values(),
            *self.overviews.values(),
            *(href for per_step in self.step_overviews.values() for href in per_step.values()),
        }


@dataclass(frozen=True, slots=True)
class _MosaicTarget:
    """One mosaic this run intends to build, whatever proposed it."""

    raster_id: str
    collection: Collection
    #: The RAW STAC asset keys the items table is scanned for, in the band
    #: order they composite in (first entry -> band 1 -> red). Exactly one
    #: entry for every mosaic that predates band groups (task-3 brief);
    #: several only for an ``overrides.yaml`` entry whose ``assets:``
    #: names a group. The raster ID's own last segment is
    #: ``mosaics.band_group_segment``'s answer for these keys, which is
    #: not always the same string (``rasters.sanitize_asset_key``).
    asset_keys: tuple[str, ...]
    #: ``"collection"`` (auto-detected from the collection's own
    #: metadata, #36 G2a) or ``"overrides.yaml"`` (the escape hatch) --
    #: warning text only.
    source: str
    #: The Item id an item-level override named, or ``None`` for a
    #: collection-level mosaic (task-3 brief). A collection whose real
    #: unit of publication is a period declares each period's own mirror
    #: on that period's Item; such an id reads
    #: ``{catalog}/{collection path}/{item id}/mosaic/{asset segment}``.
    item_id: str | None = None
    #: The ABSOLUTE items-table url this target scans, when the target
    #: itself resolved one -- an item-level target's own Item mirror
    #: (``mosaics.item_mirror_assets``), which is not the collection's.
    #: ``None`` for every collection-level target, which resolves the
    #: collection's own mirror in ``_attach_raster_mosaics`` phase 1 as
    #: before.
    items_href: str | None = None
    #: The ABSOLUTE overview-COG url the SAME Item declares (role
    #: ``overview`` plus an ``image/tiff`` type, ``mosaics.
    #: item_mirror_assets``), or ``None`` -- for a collection-level
    #: target always ``None``, which leaves
    #: ``_attach_mosaic_overviews``' existing collection-level resolution
    #: untouched. Carried here rather than recomputed so attaching a
    #: per-item overview (a later task) costs no second fetch of an Item
    #: document detection has already read (controller ruling on the
    #: task-3 report's concern 1).
    overview_href: str | None = None
    #: ``overrides.yaml``'s ``quadkey_zoom``, verbatim, for every
    #: override-built target; ``None`` otherwise. Nothing reads it yet --
    #: a later task threads it into the mosaic build (controller ruling,
    #: task-3 brief).
    quadkey_zoom: int | None = None

    @property
    def asset_key(self) -> str:
        """The FIRST of ``asset_keys`` -- every call site that predates
        band groups reads one asset key and means this one (the group's
        red band, or the only band there is)."""
        return self.asset_keys[0]


def _fetch_item_document(item_href: str) -> Mapping[str, Any]:
    """One Item document, through the same https-only, timeout, size-cap
    and redirect-refusing reader the crawl itself uses
    (``textio.read_text``). ``_mosaic_targets``' default ``fetch_item``:
    called for the Item ids an ``overrides.yaml`` entry names and for
    nothing else, so a run with no item-level override makes no request
    at all."""
    return json.loads(read_text(item_href))


#: §18's own raster-ID segment bound, the one ``rasters.
#: sanitize_asset_key`` already enforces on an asset segment, applied to
#: an override's ITEM segment too (review finding 1). ``ids.
#: is_valid_segment`` alone allows 200 characters -- §1's bound for a
#: collection-path segment, which is not this one.
_MAX_ID_SEGMENT_LENGTH = rasters_mod.MAX_ASSET_KEY_LENGTH


class _ItemDocuments:
    """Every Item document and ``rel="item"`` link map ONE
    ``_mosaic_targets`` call needs, each read at most once (review
    finding 3).

    Two band groups on the same quarter are two raster ids and one Item:
    without this the document was fetched once per id. A FAILURE is
    memoized too, so a 404 on a quarter three overrides name costs one
    request -- each id still gets its own warning, because each id is
    skipped on its own.

    Deliberately per call, not per process: a later run must re-read a
    document the publisher may have changed.
    """

    __slots__ = ("_documents", "_fetch", "_links")

    def __init__(self, fetch_item: Callable[[str], Mapping[str, Any]]) -> None:
        self._fetch = fetch_item
        self._links: dict[str, dict[str, str]] = {}
        self._documents: dict[str, Any] = {}

    def href_for(self, collection: Collection, item_id: str) -> str | None:
        """That Item's own absolute JSON href, from the collection JSON
        the crawl already holds -- no request, ever."""
        links = self._links.get(collection.href)
        if links is None:
            links = mosaics_mod.item_hrefs(collection.original, collection.href)
            self._links[collection.href] = links
        return links.get(item_id)

    def document(self, item_href: str) -> Any:
        """The Item document at ``item_href``, or the exception reading it
        raised -- the caller reports that rather than re-raising it
        (contracts.md §8)."""
        if item_href not in self._documents:
            try:
                self._documents[item_href] = self._fetch(item_href)
            except Exception as error:  # noqa: BLE001 -- reported, never raised
                self._documents[item_href] = error
        return self._documents[item_href]


#: Band-group widths a tile renderer can actually serve: 1 degenerates to an
#: ordinary single-asset mosaic, 3 is RGB and 4 is RGBA. 2 and 5-or-more are
#: refused -- the same rule `presets._UNSERVABLE_BAND_COUNTS` applies to a
#: single asset's declared band count (review of #111).
_SERVABLE_BAND_GROUP_WIDTHS = frozenset({1, 3, 4})


def _override_band_group_keys(
    raster_id: str,
    asset_segment: str,
    collection: Collection,
    entry: sources_mod.RasterOverrideEntry,
    warnings: list[str],
) -> tuple[str, ...] | None:
    """The RAW asset keys ``raster_id`` scans, or ``None`` (warned) when
    the override's own ``assets:`` cannot be honoured.

    With no ``assets:`` the id's last segment IS the key, exactly as
    before band groups. With one, every key is checked against the
    collection's declared ``item_assets`` FIRST (``band_group_segment``'s
    own collision and length guards run on the pre-sanitize join and
    cannot tell a typo from a band), then the group must synthesize
    precisely the segment the id already carries -- a mismatch would
    publish the group's tiles at a path the override author never wrote.
    """
    if entry.assets is None:
        return (asset_segment,)
    if len(entry.assets) not in _SERVABLE_BAND_GROUP_WIDTHS:
        # The schema refuses this too; this arm is what names the raster id
        # when a hand-edited file slips past, and it is the reason a width
        # is checked at all (review of #111). A two-band stack has no
        # renderable meaning: `render_image(add_mask=True)` appends the mask
        # as a third channel, so such a group served 200 OK with the MASK
        # painted into blue and no alpha -- silently, with no warning and no
        # 204. `presets._UNSERVABLE_BAND_COUNTS` has always refused a
        # two-band SINGLE asset for the same reason; the band-group path had
        # no equivalent until now.
        warnings.append(
            f"overrides.yaml: mosaic raster id {raster_id!r}: assets "
            f"{list(entry.assets)!r} declares {len(entry.assets)} band(s), which no "
            f"renderer can serve (servable widths are "
            f"{', '.join(str(n) for n in sorted(_SERVABLE_BAND_GROUP_WIDTHS))}); "
            "band group dropped"
        )
        return None
    repeated = sorted({key for key in entry.assets if list(entry.assets).count(key) > 1})
    if repeated:
        # A repeat is a typo, never a band order: a group's href arrays
        # are KEYED by the asset key (contracts.md §8), so the same key
        # twice is one array of twice the items under an ``assets`` list
        # claiming two bands. ``mosaic_for`` refuses it too, but reported
        # here the warning can name the raster id that carries the typo.
        warnings.append(
            f"overrides.yaml: mosaic raster id {raster_id!r}: asset(s) "
            f"{', '.join(repr(key) for key in repeated)} repeat in assets "
            f"{list(entry.assets)!r}; band group dropped"
        )
        return None
    declared = collection.original.get("item_assets")
    declared_keys = set(declared) if isinstance(declared, Mapping) else set()
    missing = [key for key in entry.assets if key not in declared_keys]
    if missing:
        warnings.append(
            f"overrides.yaml: mosaic raster id {raster_id!r} names asset(s) "
            f"{missing!r} that collection {collection.catalog!r}/{collection.id!r} "
            "does not declare in item_assets; band group dropped"
        )
        return None
    segment, group_warnings = mosaics_mod.band_group_segment(entry.assets, declared_keys)
    warnings.extend(
        f"overrides.yaml: mosaic raster id {raster_id!r}: {warning}"
        for warning in group_warnings
    )
    if segment is None:
        return None
    if segment != asset_segment:
        warnings.append(
            f"overrides.yaml: mosaic raster id {raster_id!r}: assets "
            f"{list(entry.assets)!r} synthesize the segment {segment!r}, not the id's "
            f"own last segment {asset_segment!r}; band group dropped"
        )
        return None
    return tuple(entry.assets)


def _override_mosaic_target(
    override_id: str,
    entry: sources_mod.RasterOverrideEntry,
    by_prefix: Mapping[str, Collection],
    *,
    items: _ItemDocuments,
    warnings: list[str],
) -> _MosaicTarget | None:
    """The target one ``mosaic: true`` override proposes, or ``None``
    (warned) when its id names nothing this run can build.

    Two id forms, tried in this order (contracts.md §18):

    1. ``{catalog}/{collection path}/mosaic/{asset segment}`` -- the
       collection-level escape hatch, unchanged since task 17: the
       collection's own mirror is scanned for the id's last segment;
    2. ``{catalog}/{collection path}/{item id}/mosaic/{asset segment}``
       -- the item-level form (task-3 brief). The collection's own
       ``rel="item"`` links say where that Item is, its document is read
       (once per Item per run, whatever it is named by --
       ``_ItemDocuments``), and the mirror it declares
       (``mosaics.item_mirror_assets``) is what the target scans -- never
       the collection's, which for this shape holds a different quarter
       or nothing at all.

    The longest matching prefix wins the second form, so a collection
    whose path is a prefix of another's cannot silently claim its ids.
    """
    for prefix, collection in by_prefix.items():
        marker = f"{prefix}/mosaic/"
        if override_id.startswith(marker) and "/" not in override_id[len(marker) :]:
            asset_segment = override_id[len(marker) :]
            if not asset_segment:
                break
            asset_keys = _override_band_group_keys(
                override_id, asset_segment, collection, entry, warnings
            )
            if asset_keys is None:
                return None
            return _MosaicTarget(
                raster_id=override_id,
                collection=collection,
                asset_keys=asset_keys,
                source="overrides.yaml",
                quadkey_zoom=entry.quadkey_zoom,
            )

    for prefix in sorted(by_prefix, key=lambda prefix: (-len(prefix), prefix)):
        if not override_id.startswith(f"{prefix}/"):
            continue
        item_id, separator, asset_segment = override_id[len(prefix) + 1 :].partition("/mosaic/")
        if not separator or not item_id or not asset_segment:
            continue
        if "/" in item_id or "/" in asset_segment:
            continue
        collection = by_prefix[prefix]
        # §1/§18's own segment grammar, on the segment that reaches the
        # raster ID and therefore every URL the catalog index advertises
        # (review finding 1). ``mosaics.item_hrefs`` keys by the item
        # JSON's filename STEM, so a hive-named ``quarter=2025.Q4.json``
        # yields the stem ``quarter=2025`` -- an override author copying
        # the publisher's own stems would otherwise publish a record whose
        # segment carries ``=``, and the edge refuses every one of its
        # URLs before origin is consulted. Checked before the link lookup
        # and the fetch: no request is worth making for an id that cannot
        # be served.
        if not ids.is_valid_segment(item_id) or len(item_id) > _MAX_ID_SEGMENT_LENGTH:
            warnings.append(
                f"overrides.yaml: mosaic raster id {override_id!r} names item "
                f"{item_id!r}, which is not a legal raster-ID segment "
                f"(§18's [A-Za-z0-9._~:@-] grammar, at most "
                f"{_MAX_ID_SEGMENT_LENGTH} characters); skipped"
            )
            return None
        asset_keys = _override_band_group_keys(
            override_id, asset_segment, collection, entry, warnings
        )
        if asset_keys is None:
            return None
        item_href = items.href_for(collection, item_id)
        if item_href is None:
            warnings.append(
                f"overrides.yaml: mosaic raster id {override_id!r} names item "
                f"{item_id!r}, which collection {collection.catalog!r}/"
                f"{collection.id!r} does not link (rel=item); skipped"
            )
            return None
        # contracts.md §8: this is a publisher-supplied document fetched
        # over the network, so one unreachable or malformed Item costs its
        # own id and nothing else.
        document = items.document(item_href)
        if isinstance(document, Exception):
            warnings.append(
                f"overrides.yaml: mosaic raster id {override_id!r}: could not read "
                f"item {item_href!r}: {document}; skipped"
            )
            return None
        if not isinstance(document, Mapping):
            warnings.append(
                f"overrides.yaml: mosaic raster id {override_id!r}: item "
                f"{item_href!r} is not a STAC Item document; skipped"
            )
            return None
        items_href, overview_href = mosaics_mod.item_mirror_assets(document, item_href)
        if items_href is None:
            warnings.append(
                f"overrides.yaml: mosaic raster id {override_id!r}: item "
                f"{item_href!r} carries no item-mirror asset (role collection-mirror, "
                "or key geoparquet-items/items/quads/data with the parquet type); "
                "skipped"
            )
            return None
        return _MosaicTarget(
            raster_id=override_id,
            collection=collection,
            asset_keys=asset_keys,
            source="overrides.yaml",
            item_id=item_id,
            items_href=items_href,
            overview_href=overview_href,
            quadkey_zoom=entry.quadkey_zoom,
        )

    warnings.append(
        f"overrides.yaml: mosaic raster id {override_id!r} names no known "
        "collection's items asset; skipped"
    )
    return None


def _mosaic_targets(
    run_collections: Sequence[Collection],
    raster_overrides: Mapping[str, sources_mod.RasterOverrideEntry],
    *,
    warnings: list[str],
    fetch_item: Callable[[str], Mapping[str, Any]] = _fetch_item_document,
) -> list[_MosaicTarget]:
    """Every mosaic this run should build, in raster-ID order (#36 G2a).

    Two proposers, one suppressor:

    - **the collection itself** -- ``mosaics.candidates_for`` crossed
      with ``{catalog}/{collection path}/mosaic/{asset key}``, for every
      collection this run crawled. This is the auto-detection #39 adds:
      no entry in ``sources/`` of any kind is needed for a collection
      that already carries the item mirror and COG ``item_assets`` the
      spec mandates;
    - **``overrides.yaml``'s ``mosaic: true``** -- the escape hatch,
      unchanged from task 17: an id naming a collection whose own
      metadata auto-detection cannot read (a mirror with neither the
      role nor a known key, ``item_assets`` with no media types) is
      still built, exactly as it was before #39. Since the task-3 brief
      such an id may also name ONE Item --
      ``{catalog}/{collection path}/{item id}/mosaic/{asset segment}`` --
      for a collection that declares each period's own mirror on that
      period's Item rather than on itself; see
      ``_override_mosaic_target``. ``fetch_item`` reads those documents,
      once per Item however many ids name it, and is called for nothing
      else: a run whose overrides name no Item makes no item request at
      all;
    - **``overrides.yaml``'s ``mosaic: false``** -- suppresses one id,
      whichever proposer found it. A suppressor that matches nothing
      this run is reported, the same way ``sources.apply_deny`` reports
      a deny entry that matches no tileset.

    Nothing here is ever dropped silently (review of #39, finding 1). Two
    distinct ``item_assets`` keys can sanitize to the same raster-ID
    segment -- ``rasters.sanitize_asset_key`` replaces every character
    outside §1's grammar with ``-``, so ``my data`` and ``my-data`` are
    one segment (case is NOT folded, so ``Data`` and ``data`` are two;
    an over-long key's truncation suffix hashes its whole sanitized form,
    so two of those collide only when that form is identical) -- and two
    collection ids can likewise sanitize to one ``ids.collection_path``.
    Either way the FIRST in ``(catalog, collection id, asset key)`` order
    wins the id, and the loser gets its own warning naming both sides,
    exactly as a capped or suppressed candidate does. Keeping the first,
    rather than refusing both, is the call ``rasters.assign_raster_ids``
    already makes for a colliding raster ID: one served mosaic beats
    none, and the warning says which asset key is NOT being served.
    """
    targets: dict[str, _MosaicTarget] = {}

    for collection in sorted(run_collections, key=lambda c: (c.catalog, c.id)):
        # contracts.md §8: detection reads a publisher-supplied STAC
        # document, so one hostile or malformed ``original`` costs its own
        # collection's candidates, never the run's.
        item_hint = f"{collection.catalog}/{collection.id}"
        with guard.item_guard("mosaic detection", item_hint, warnings):
            prefix = f"{collection.catalog}/{ids.collection_path(collection.id)}"
            for candidate in mosaics_mod.candidates_for(collection.original):
                asset_segment = rasters_mod.sanitize_asset_key(candidate.asset_key)
                raster_id = f"{prefix}/mosaic/{asset_segment}"
                existing = targets.get(raster_id)
                if existing is not None:
                    warnings.append(
                        f"mosaic raster id {raster_id!r}: collection "
                        f"{collection.catalog!r}/{collection.id!r} item asset "
                        f"{candidate.asset_key!r} sanitizes to the id already claimed by "
                        f"{existing.collection.catalog!r}/{existing.collection.id!r} item "
                        f"asset {existing.asset_key!r}; only the latter is mosaiced"
                    )
                    continue
                targets[raster_id] = _MosaicTarget(
                    raster_id=raster_id,
                    collection=collection,
                    asset_keys=(candidate.asset_key,),
                    source="collection",
                )

    by_prefix: dict[str, Collection] = {
        f"{collection.catalog}/{ids.collection_path(collection.id)}": collection
        for collection in run_collections
    }
    items = _ItemDocuments(fetch_item)
    for override_id in sorted(
        override_id for override_id, entry in raster_overrides.items() if entry.mosaic is True
    ):
        if override_id in targets:
            continue
        target = _override_mosaic_target(
            override_id,
            raster_overrides[override_id],
            by_prefix,
            items=items,
            warnings=warnings,
        )
        if target is not None:
            targets[override_id] = target

    for override_id in sorted(
        override_id for override_id, entry in raster_overrides.items() if entry.mosaic is False
    ):
        if targets.pop(override_id, None) is None:
            warnings.append(
                f"overrides.yaml: mosaic raster id {override_id!r} is suppressed "
                "(mosaic: false) but nothing proposed it this run"
            )

    return [targets[raster_id] for raster_id in sorted(targets)]


@dataclass(frozen=True, slots=True)
class _MosaicOutcome:
    """One mosaic target's outcome as a worker hands it back -- its
    warnings, any exception the worker caught (re-raised inside
    ``guard.item_guard`` on the sequential side, so a failure costs
    exactly one mosaic and produces exactly the warning it produced
    inline), and whichever ONE of the three shapes
    ``_build_one_mosaic`` resolved the collection to:

    - a PLAIN mosaic: ``document`` alone, today's behaviour unchanged;
    - a STEPPED one: ``step_mosaics`` (``{label: that step's payload}``)
      plus ``steps``;
    - a time SERIES: ``step_urls`` (``{label: the publisher's own COG}``)
      plus ``steps`` and ``series_meta``.

    All three empty means no record at all -- ``mosaic_for``'s own
    documented refusals, or a scene archive this service declines.
    """

    document: dict[str, Any] | None = None
    step_mosaics: dict[str, dict[str, Any]] | None = None
    steps: list[str] | None = None
    step_urls: dict[str, str] | None = None
    series_meta: dict[str, Any] | None = None
    warnings: list[str] = dataclasses.field(default_factory=list)
    failure: Exception | None = None

    def item_count(self) -> int | None:
        """What the build log reports -- the payload's own
        ``item_count`` for a plain mosaic, the sum over the steps for a
        stepped one, the step count for a series."""
        if self.step_mosaics is not None:
            return sum(
                int(payload.get("item_count") or 0) for payload in self.step_mosaics.values()
            )
        if self.step_urls is not None:
            return len(self.step_urls)
        return (self.document or {}).get("item_count")


def _capped_steps(
    labels: Sequence[str], items_url: str, *, max_steps: int
) -> tuple[list[str], list[str]]:
    """``labels`` truncated to ``max_steps``, keeping the NEWEST
    (``labels`` is oldest-first, so that is its tail), with one warning
    naming what was dropped.

    ``max_steps`` is passed in rather than read here so that every caller
    reads ``rasters.MAX_STEPS_PER_RASTER`` once per run at its own call
    site -- a module attribute bound as a default argument would be bound
    once at import instead, which is both wrong for a constant meant to
    be the single source of truth and untestable."""
    cap = max_steps
    if len(labels) <= cap:
        return list(labels), []
    kept = list(labels[-cap:])
    return kept, [
        f"steps for {items_url!r}: {len(labels)} step(s) exceeds MAX_STEPS_PER_RASTER "
        f"({cap}); the {cap} most recent are served and the older ones are not "
        f"(oldest kept: {kept[0]!r})"
    ]


@dataclass(frozen=True, slots=True)
class _TimeAxisPlan:
    """What ONE collection's mirror looks like in time, decided BEFORE
    the item budget is spent (the temporal-raster design, task 3).

    Planned ahead of admission for one reason: a stepped mosaic reads its
    mirror once per step, and the budget cannot charge for passes it does
    not know about (``mosaics.BudgetCandidate.scan_count``). ``labels``
    is therefore derived here, where the count of them is what prices the
    candidate, and the build phase re-derives nothing.

    ``labels`` is meaningful for ``STEPPED`` alone: a ``SERIES`` makes one
    pass whatever its step count (``series_steps`` is a single scan), and
    a ``PLAIN`` mirror has no steps at all -- so neither pays for a
    label query here.
    """

    shape: temporal_mod.Shape
    #: The partition column a step filters on -- ``None`` unless STEPPED,
    #: and unused when ``step_urls`` is set (there the table IS the step).
    step_column: str | None = None
    #: Derived step labels, oldest first, already capped. STEPPED only.
    labels: tuple[str, ...] = ()
    #: ``{label: that step's OWN items URL}`` for a partition-per-file
    #: catalog, whose steps are separate tables rather than values of one
    #: column (``temporal.step_url_overrides``, R9). ``None`` -- every
    #: other plan -- means the steps are filtered out of ``items_url``
    #: itself. Keyed by exactly ``labels``.
    step_urls: Mapping[str, str] | None = None
    warnings: tuple[str, ...] = ()

    @property
    def scan_count(self) -> int:
        """Passes over the MIRROR the build will make -- one per planned
        step PLUS one, since a stepped build whose every step refuses
        falls through to a whole-mirror mosaic (``_build_one_mosaic``'s
        fall-through 2), and that scan is as real as the others.

        One for a ``step_urls`` plan, whatever its step count: those steps
        read their OWN tables once each, and each is priced as the mirror
        it is (``_count_mirrors`` over every step URL). Inflating that by
        the step count would charge the sum of the partitions once per
        partition (R9's charging hand-off)."""
        if self.step_urls is not None:
            return 1
        return len(self.labels) + 1 if self.labels else 1

    def mirror_urls(self) -> tuple[str, ...]:
        """Every per-step table this plan's build will READ -- the
        separate parquet files of a partition-per-file catalog, which the
        pricing phase has to see because each is a whole table of its own.
        ``()`` for every other plan, whose steps are filters over one
        mirror rather than tables.

        This INCLUDES the mirror the plan was planned for, and that
        inclusion is load-bearing rather than incidental: the mirror holds
        one of the partitions, so its own label is always in the axis and
        its own URL always in ``step_urls``. ``_priced`` relies on exactly
        that when it sets ``plain_items = counts.get(items_url)`` -- the
        mirror is priced here along with its siblings, so the
        degrade-to-plain fall-back has a count to read without a pricing
        pass of its own. Returning only the OTHER tables would leave
        ``plain_items`` ``None`` on every partition-per-file candidate."""
        return tuple((self.step_urls or {}).values())


def _plan_time_axis(
    collection: Collection, items_url: str, *, max_steps: int
) -> _TimeAxisPlan:
    """``temporal.classify`` for one collection's mirror, plus the step
    labels when (and only when) it answers ``STEPPED``.

    Pure decision, no document built: this runs in its own parallel phase
    over each DISTINCT (collection, mirror) pair, not per candidate --
    several of one collection's ``item_assets`` keys are each their own
    candidate against one ``items.parquet`` (up to 9 measured), and the
    time shape of a mirror does not depend on which asset key will be
    mosaicked from it. Same reasoning, and same ~7x saving, as
    ``_count_mirrors`` pricing per URL rather than per candidate.

    A ``STEPPED`` mirror's labels come from ONE of two places, and
    ``temporal.step_url_overrides`` is asked first: a catalog that
    publishes one parquet PER partition has its steps in other FILES,
    which no query over this one can see (R9). Only when that answers
    with fewer than two steps are the labels a column of the mirror
    itself (``mosaics.step_labels``).
    """
    warnings: list[str] = []
    shape, classify_warnings = temporal_mod.classify(items_url, collection.original)
    warnings.extend(classify_warnings)
    if shape is temporal_mod.Shape.SCENES:
        # The design's stated non-goal, made executable: declined here,
        # once per collection, rather than once per candidate asset key.
        warnings.append(
            f"collection {collection.catalog!r}/{collection.id!r} is a scene archive "
            "(many footprints at many timestamps within a single temporal partition of "
            f"{items_url!r}, not one complete view per partition), so no "
            "mosaic is built for it: there is no single correct composite of overlapping "
            "scenes at different dates, and first-wins would publish an arbitrary "
            "patchwork. Scene search belongs to a client reading the collection's own "
            "STAC-GeoParquet"
        )
    if shape is not temporal_mod.Shape.STEPPED:
        return _TimeAxisPlan(shape=shape, warnings=tuple(warnings))

    keys = temporal_mod.step_partition_keys(collection.original)
    step_column = keys[0] if keys else None
    if len(keys) > 1:
        warnings.append(
            f"collection {collection.catalog!r}/{collection.id!r} declares "
            f"{len(keys)} temporal partition keys; {step_column!r} is the step axis "
            "and the rest are not served as one"
        )
    # A partition-per-file catalog FIRST, because its steps are other
    # tables and no query over this one can see them (R9): the mirror is
    # one partition's parquet, so ``step_labels`` below would find one
    # label or none and the axis would never extend past the quarter the
    # mirror happens to hold. Pure string work on the URL and the
    # declaration -- no scan -- so asking first costs nothing.
    #
    # It takes over only for an axis of TWO OR MORE steps. One step is no
    # axis (the single-step rule), and leaving that case to the column
    # path below keeps a mirror that really does carry the partition
    # column -- a hive GLOB over every partition at once, which also
    # carries a ``<key>=`` segment in its path -- behaving exactly as it
    # does today.
    url_steps, url_warnings = temporal_mod.step_url_overrides(items_url, collection.original)
    warnings.extend(url_warnings)
    if url_steps is not None and len(url_steps) > 1:
        labels, cap_warnings = _capped_steps(list(url_steps), items_url, max_steps=max_steps)
        warnings.extend(cap_warnings)
        return _TimeAxisPlan(
            shape=shape,
            labels=tuple(labels),
            step_urls={label: url_steps[label] for label in labels},
            warnings=tuple(warnings),
        )

    labels: list[str] = []
    if step_column is not None:
        labels, label_warnings = mosaics_mod.step_labels(
            items_url, partition_key=step_column, max_steps=max_steps
        )
        warnings.extend(label_warnings)
        if len(labels) > 1:
            labels, cap_warnings = _capped_steps(labels, items_url, max_steps=max_steps)
            warnings.extend(cap_warnings)
        elif labels:
            warnings.append(
                f"steps for {items_url!r}: only one step label ({labels[0]!r}) was "
                "derived, which is no time axis at all; served as a plain mosaic instead"
            )
            labels = []
    return _TimeAxisPlan(
        shape=shape,
        step_column=step_column,
        labels=tuple(labels),
        warnings=tuple(warnings),
    )


def _plan_key(collection: Collection, items_url: str) -> str:
    """The de-duplication key ``_plan_time_axes`` pools over -- one plan
    per (collection, mirror), since ``_in_pool`` keys are strings. The
    collection is part of it because a plan reads the collection's own
    declared metadata (``cube:dimensions``, ``partition:keys``), not the
    mirror alone."""
    return f"{collection.catalog}\n{collection.id}\n{items_url}"


def _plan_time_axes(
    resolved: Sequence[tuple[_MosaicTarget, str, list[float] | None, int]],
) -> dict[str, _TimeAxisPlan]:
    """One ``_TimeAxisPlan`` per distinct (collection, mirror) among
    ``resolved``, built in parallel and keyed by ``_plan_key``."""
    by_key: dict[str, tuple[Collection, str]] = {}
    for target, items_url, _bbox, _tier in resolved:
        by_key.setdefault(_plan_key(target.collection, items_url), (target.collection, items_url))

    max_steps = rasters_mod.MAX_STEPS_PER_RASTER

    def one(key: str) -> _TimeAxisPlan:
        collection, items_url = by_key[key]
        try:
            return _plan_time_axis(collection, items_url, max_steps=max_steps)
        except Exception as exc:  # noqa: BLE001 - see below.
            # ``_in_pool`` has no guard around a worker, and this one
            # reads publisher-supplied STAC metadata: contracts.md §8's
            # rule is that one malformed collection costs its own time
            # axis and nothing more, never the run. ``classify`` and
            # ``step_labels`` already answer with warnings rather than
            # raising, so this is the belt to their braces.
            logger.exception("unexpected error planning the time axis of %s", items_url)
            return _TimeAxisPlan(
                shape=temporal_mod.Shape.PLAIN,
                warnings=(
                    f"collection {collection.catalog!r}/{collection.id!r}: could not "
                    f"decide the time shape of {items_url!r} (unexpected "
                    f"{type(exc).__name__}); served as a plain mosaic",
                ),
            )

    return _in_pool(sorted(by_key), one, workers=mosaics_mod.MOSAIC_SCAN_WORKERS)


def _build_one_mosaic(
    target: _MosaicTarget,
    items_url: str,
    bbox: list[float] | None,
    plan: _TimeAxisPlan,
    *,
    denied_hosts: frozenset[str],
    allowed_item_hosts: frozenset[str] | None,
) -> _MosaicOutcome:
    """Build ONE target to the shape ``_plan_time_axis`` already decided
    for its mirror (the temporal-raster design, task 3) -- the whole of a
    worker's document-building work, so phase 4 stays a pure application
    of the result.

    The plan's four shapes land as:

    - ``SCENES`` -- declined outright: no record, no documents, one
      warning naming the collection. The design's stated non-goal made
      executable; see the warning itself for why a first-wins composite
      of overlapping scenes is worse than no layer.
    - ``STEPPED`` -- one complete spatial mosaic per partition value.
      Either built from the ONE mirror by filtering on the partition
      column (``mosaic_for(step=..., step_column=...)``, whose column is
      ``temporal.step_partition_keys``' first answer -- the one home of
      "a temporal partition key, and only a temporal one"), or, when the
      catalog publishes one parquet PER partition, built from each step's
      OWN table with no filter at all (``plan.step_urls``, R9): there the
      table IS the step, and a declared label whose partition does not
      exist simply fails to build and drops out below.
    - ``SERIES`` -- one item per step, so no quadkey index at all
      (``series_steps``): the record points at the publisher's own COG
      per step.
    - ``PLAIN`` -- exactly what this function did before any of this.

    **Two deliberate fall-throughs to the plain path**, both of which
    keep a working layer where a strict reading would lose one:

    1. An axis of exactly ONE step is not an axis. A one-step record
       would advertise a time dimension a client can only ask one
       question of, and the 622 one-item ``openlandmap-ecodatacube``
       collections are exactly that case -- they keep today's single
       mosaic, which is their only raster layer. (For a stepped mirror
       that is settled in the plan, which reports no labels at all for a
       single-label axis; for a series it is settled here, since a
       series' step count is only known once its one scan has run.)
    2. A ``STEPPED`` verdict whose steps ALL failed to build. The live
       case this guards is Task 2's finding 4: against ONE partition's
       own parquet the declared partition key is usually not a column at
       all, so every ``mosaic_for(step=...)`` refuses -- and refusing the
       collection too would turn a mosaic this service serves today into
       nothing. The labels and the failures are both warned about, and
       the record falls back to the whole-mirror mosaic -- the pass the
       plan's own ``scan_count`` reserved budget for.
    """
    collection = target.collection
    original = collection.original
    # The same three gates ``mosaic_for`` has always been given here, and
    # ``series_steps`` takes them with the same meanings (task-2 hand-off
    # 2): a series' per-step href becomes the record's own ``read_url``,
    # so it reaches GDAL exactly as a mosaic item's does and must be
    # gated exactly as hard.
    gates: dict[str, Any] = {
        "denied_hosts": denied_hosts,
        "allowed_hosts": allowed_item_hosts,
        # Where each item actually lives, from the collection's own
        # rel="item" links: a relative asset href resolved against a
        # GUESSED base is what made colombia-earthquake-2026-08-10
        # publish a mosaic of 404s in silence. Read from ``original``,
        # already in hand, so this costs no request.
        "item_bases_by_id": mosaics_mod.item_bases(original, collection.href),
        # Read per run rather than left to the callee's default, which is
        # bound once at import time (the item budget's own call site
        # states the same rule).
        "max_items": mosaics_mod.MAX_MOSAIC_ITEMS,
    }
    # Task 6: this target's own quadkey floor, carried verbatim from
    # ``overrides.yaml`` (``_MosaicTarget.quadkey_zoom``) since task 3 but
    # never read until now. ``None`` (every auto-detected target, and any
    # override that does not set one) means the global default -- not
    # passed to ``series_steps`` via ``gates`` above, since a SERIES shape
    # builds no quadkey index at all (its own docstring) and has no such
    # keyword.
    quadkey_zoom = (
        target.quadkey_zoom if target.quadkey_zoom is not None else mosaics_mod.MOSAIC_QUADKEY_ZOOM
    )
    # The plan's own warnings are reported once per (collection, mirror)
    # by the planning phase itself, never here: one plan serves every
    # candidate asset key of that mirror, so repeating them per candidate
    # would print the same line up to nine times.
    warnings: list[str] = []
    shape = plan.shape

    if shape is temporal_mod.Shape.SCENES:
        # Declined, and said so where the plan was made (once per
        # collection, not once per asset key).
        return _MosaicOutcome(warnings=warnings)

    if shape is temporal_mod.Shape.SERIES:
        step_urls, meta, series_warnings = mosaics_mod.series_steps(
            items_url, target.asset_key, **gates, quadkey_zoom=quadkey_zoom
        )
        warnings.extend(series_warnings)
        labels = list(step_urls)
        if len(labels) > 1:
            labels, cap_warnings = _capped_steps(
                labels, items_url, max_steps=rasters_mod.MAX_STEPS_PER_RASTER
            )
            warnings.extend(cap_warnings)
            return _MosaicOutcome(
                steps=labels,
                step_urls={label: step_urls[label] for label in labels},
                series_meta=meta,
                warnings=warnings,
            )
        if labels:
            warnings.append(
                f"series for {items_url!r} asset {target.asset_key!r}: only one step "
                f"({labels[0]!r}) survived, which is no time axis at all; served as a "
                "plain mosaic instead"
            )

    elif shape is temporal_mod.Shape.STEPPED:
        labels = list(plan.labels)
        step_column = plan.step_column
        if labels and (plan.step_urls is not None or step_column is not None):
            step_mosaics: dict[str, dict[str, Any]] = {}
            for label in labels:
                # Two ways a step is a step, and the plan already chose:
                # its own TABLE (a partition-per-file catalog -- no
                # filter, because the table IS the step), or a value of
                # one column of the one mirror.
                if plan.step_urls is not None:
                    step_url, step_filter = plan.step_urls[label], {}
                else:
                    step_url = items_url
                    step_filter = {"step": label, "step_column": step_column}
                payload, step_warnings = mosaics_mod.mosaic_for(
                    step_url,
                    target.asset_keys,
                    bbox,
                    **step_filter,
                    **gates,
                    quadkey_zoom=quadkey_zoom,
                )
                warnings.extend(step_warnings)
                if payload is not None:
                    step_mosaics[label] = payload
            # task-2 hand-off 3, the other half of REVIEW FOCUS 3: the
            # record's ``steps`` are the steps that actually BUILT, in the
            # label order, never the derived labels themselves --
            # ``step_labels`` cannot see a step whose every href the host
            # allowlist refused, and advertising it would 404 on a step
            # the TileJSON promised.
            built = [label for label in labels if label in step_mosaics]
            if built:
                if len(built) < len(labels):
                    dropped = [label for label in labels if label not in step_mosaics]
                    warnings.append(
                        f"steps for {items_url!r}: step label(s) "
                        f"{', '.join(repr(label) for label in dropped[:5])}"
                        f"{', ...' if len(dropped) > 5 else ''} have no mosaic and are "
                        "not served (see the refusal(s) above)"
                    )
                return _MosaicOutcome(
                    step_mosaics=step_mosaics, steps=built, warnings=warnings
                )
            warnings.append(
                f"steps for {items_url!r}: none of the {len(labels)} step(s) could be "
                "built, so the collection is served as one plain mosaic over the whole "
                "mirror instead"
            )

    document, build_warnings = mosaics_mod.mosaic_for(
        items_url, target.asset_keys, bbox, **gates, quadkey_zoom=quadkey_zoom
    )
    warnings.extend(build_warnings)
    return _MosaicOutcome(document=document, warnings=warnings)


def _in_pool(keys: Sequence[str], work: Callable[[str], Any], *, workers: int) -> dict[str, Any]:
    """Run ``work`` over ``keys`` in a bounded thread pool, keyed by
    ``keys`` (#50).

    A thread pool, not ``asyncio``: the work is ``duckdb``'s own
    synchronous ``httpfs`` reads, which hold no event loop and release
    the GIL while they wait on the socket -- so the pool buys the same
    near-linear latency overlap the probe batches get from
    ``probe.Limiter`` (measured 15.7x over 450 live mirrors at
    ``MOSAIC_SCAN_WORKERS``) without a second I/O model inside
    ``mosaic_for``.

    ``work`` must not touch shared state: nothing it returns is applied
    here, and every caller merges the results sequentially afterwards, so
    the manifest never depends on scheduling order. One worker is used
    for a single key so a one-mosaic run (every test fixture) stays
    single-threaded and deterministic to debug.
    """
    if len(keys) <= 1:
        return {key: work(key) for key in keys}
    with ThreadPoolExecutor(max_workers=min(workers, len(keys))) as pool:
        return dict(zip(keys, pool.map(work, keys), strict=True))


def _opted_in_mosaic(
    raster_overrides: Mapping[str, sources_mod.RasterOverrideEntry], raster_id: str
) -> bool:
    """Whether ``overrides.yaml`` opts this mosaic id in explicitly
    (``mosaic: true``) -- ``mosaics.ADMIT_OPTED_IN``'s own test (#50)."""
    entry = raster_overrides.get(raster_id)
    return entry is not None and entry.mosaic is True


def _count_mirrors(
    mirror_urls: Sequence[str], *, warnings: list[str]
) -> tuple[dict[str, int | None], frozenset[str]]:
    """``({items URL: row count or None}, the warning texts emitted)`` for
    every distinct candidate mirror, read in parallel (#50).

    Keyed by URL rather than by raster id on purpose: several of one
    collection's ``item_assets`` keys are each their own candidate while
    sharing one mirror (measured live: 3,158 candidates over 450 distinct
    mirrors, and one FTW collection contributes 9 candidates against a
    single ``items.parquet``), so pricing per URL asks ~7x fewer
    questions than pricing per candidate.

    The second return value is what the caller needs to keep a failed
    mirror from being reported twice (review of #50, finding 5): an
    unpriced candidate is admitted anyway, ``mosaic_for`` retries the same
    ``count(*)``, and an identical second failure would otherwise print
    the identical line again -- once per candidate sharing that mirror.
    """
    results: dict[str, int | None] = {}
    emitted: set[str] = set()
    counted = _in_pool(
        mirror_urls, mosaics_mod.count_items, workers=mosaics_mod.MOSAIC_SCAN_WORKERS
    )
    for url in mirror_urls:
        count, count_warnings = counted[url]
        results[url] = count
        warnings.extend(count_warnings)
        emitted.update(count_warnings)
        logger.info("mosaic mirror priced url=%s items=%s", url, count)
    return results, frozenset(emitted)


def _build_mosaics(
    admitted: Sequence[tuple[_MosaicTarget, str, list[float] | None]],
    *,
    denied_hosts: frozenset[str],
    allowed_item_hosts: frozenset[str] | None,
    plans: Mapping[str, _TimeAxisPlan] | None = None,
    plain_only: frozenset[str] = frozenset(),
) -> dict[str, _MosaicOutcome]:
    """Build every admitted mosaic in parallel, keyed by raster id (#50).

    Nothing is applied here -- ``_attach_raster_mosaics``' own sequential
    phase does that in target order. An exception is caught and returned
    rather than propagated: it is re-raised inside that phase's
    ``guard.item_guard``, which is what keeps one publisher's malformed
    mirror costing one mosaic instead of the pool (and the run).

    ``plans`` is ``_plan_time_axes``' answer, keyed by ``_plan_key``:
    the time shape each mirror was ADMITTED as, so no worker re-derives
    one and the build makes exactly the passes the budget was charged
    for. A missing plan means ``PLAIN`` -- today's single mosaic.

    ``plain_only`` names the raster ids the budget admitted WITHOUT their
    time axis, because no run's whole budget could pay for the stepped
    build (``mosaics.admit_within_budget``). The plan is not consulted for
    those: they make the one plain pass the budget was charged for.
    """
    by_id = {target.raster_id: (target, items_url, bbox) for target, items_url, bbox in admitted}
    plans = plans or {}
    plain = _TimeAxisPlan(shape=temporal_mod.Shape.PLAIN)

    def one(raster_id: str) -> _MosaicOutcome:
        target, items_url, bbox = by_id[raster_id]
        plan = (
            plain
            if raster_id in plain_only
            else plans.get(_plan_key(target.collection, items_url), plain)
        )
        started = time.monotonic()
        try:
            outcome = _build_one_mosaic(
                target,
                items_url,
                bbox,
                plan,
                denied_hosts=denied_hosts,
                allowed_item_hosts=allowed_item_hosts,
            )
        except Exception as exc:  # noqa: BLE001 - re-raised under item_guard.
            return _MosaicOutcome(failure=exc)
        # Per-collection timing at INFO (#50): the line that would have
        # told the cancelled runs which collection the build was inside.
        logger.info(
            "mosaic built id=%s catalog=%s asset=%s steps=%s items=%s elapsed=%.1fs",
            raster_id,
            target.collection.catalog,
            target.asset_key,
            len(outcome.steps) if outcome.steps is not None else 0,
            outcome.item_count(),
            time.monotonic() - started,
        )
        return outcome

    return _in_pool(sorted(by_id), one, workers=mosaics_mod.MOSAIC_SCAN_WORKERS)


def _default_step_overview(
    collection: Collection,
    default_step: str,
    items: _ItemDocuments,
    raster_id: str,
    warnings: list[str],
) -> str | None:
    """The DEFAULT step's own overview href for a STEPPED item-level
    mosaic whose axis has moved past the override's own anchor Item
    (task-11 review, IMPORTANT 1): a step-less request always renders
    the default step's own pixels (contracts.md R10(a)), so the overview
    served below this record's floor must be that SAME Item's, never
    the override's anchor -- which the axis may have moved past (a
    newer quarter declared since, or the anchor's own build failing so
    ``steps[-1]`` lands elsewhere). Serving the anchor's overview here
    would be exactly the stale-pixels-under-a-200 failure R10 exists to
    prevent.

    ``None`` (no overview at all, each case warned) when the default
    step names no linked Item, that Item cannot be read, or it declares
    no overview -- a missing fallback is always safer than a mismatched
    one. Reads at most one further Item document (memoized by ``items``
    across every raster id sharing a default step this run)."""
    default_href = items.href_for(collection, default_step)
    if default_href is None:
        warnings.append(
            f"mosaic {raster_id!r}: default step {default_step!r} is not a linked Item "
            "(rel=item); the record's overview is suppressed rather than serving a stale "
            "quarter's pixels"
        )
        return None
    document = items.document(default_href)
    if isinstance(document, Exception):
        warnings.append(
            f"mosaic {raster_id!r}: could not read default step {default_step!r}'s own "
            f"item {default_href!r}: {document}; the record's overview is suppressed"
        )
        return None
    if not isinstance(document, Mapping):
        warnings.append(
            f"mosaic {raster_id!r}: default step {default_step!r}'s own item "
            f"{default_href!r} is not a STAC Item document; the record's overview is "
            "suppressed"
        )
        return None
    _, overview_href = mosaics_mod.item_mirror_assets(document, default_href)
    if overview_href is None:
        warnings.append(
            f"mosaic {raster_id!r}: default step {default_step!r}'s own item declares no "
            "overview; the record's overview is suppressed rather than serving a stale "
            "quarter's pixels"
        )
    return overview_href


def _non_default_step_overviews(
    collection: Collection,
    steps: Sequence[str],
    default_step: str,
    items: _ItemDocuments,
    raster_id: str,
    warnings: list[str],
) -> dict[str, str]:
    """Every NON-default step's own overview href, keyed by step label
    (issue #108) -- the per-step half of R10(b), which the compact
    record publishes as ``o.s``.

    The default step is deliberately absent: ``o.u`` is already its
    answer, and the engine only ever looks ``o.s`` up for a step that is
    not the default (``app._overview_target``). Resolution is exactly
    ``_default_step_overview``'s -- that step's own linked Item, that
    Item's own ``overview``-role asset -- so the pixels a stepped
    request gets below the floor are that step's, never another date's.

    **Warnings are aggregated, never per step.** A step with no usable
    overview simply has no entry, which costs that step its fallback and
    nothing else; the per-record warnings ``_default_step_overview``
    writes are for the DEFAULT step, whose absence costs the whole
    record its fallback. A quarterly collection nine years deep would
    otherwise spend the whole of ``guard.MAX_WARNINGS_PER_KIND`` saying
    the same sentence 36 times, burying the default-step half it exists
    to surface. So: at most one line, naming the steps.

    That line COUNTS THE THREE CAUSES SEPARATELY (review of PR #117).
    ``_default_step_overview`` writes three differently-worded warnings
    here for a reason: a step that is not linked at all, a step whose
    Item could not be READ, and a step whose Item honestly declares no
    overview mean different things to an operator -- the middle one may
    be a transient fetch or auth failure worth chasing, the last is
    simply what the publisher's data says. Folding all three into "declare
    no readable overview" would let a read failure masquerade as benign
    absence, 35 steps at a time. One line, three counts."""
    resolved: dict[str, str] = {}
    unlinked: list[str] = []
    unreadable: list[str] = []
    no_overview: list[str] = []
    for step in steps:
        if step == default_step:
            continue
        item_href = items.href_for(collection, step)
        if item_href is None:
            unlinked.append(step)
            continue
        # A read FAILURE is an ``Exception``, never a ``Mapping``, so one
        # check covers both it and a document that is not a STAC Item.
        document = items.document(item_href)
        if not isinstance(document, Mapping):
            unreadable.append(step)
            continue
        _, overview_href = mosaics_mod.item_mirror_assets(document, item_href)
        if overview_href is None:
            no_overview.append(step)
            continue
        resolved[step] = overview_href
    clauses = [
        (f"{len(unlinked)} not linked as Items (rel=item)", unlinked),
        (f"{len(unreadable)} whose own Item could not be read", unreadable),
        (f"{len(no_overview)} whose own Item declares no overview", no_overview),
    ]
    present = [(text, labels) for text, labels in clauses if labels]
    if present:
        detail = "; ".join(f"{text}: {', '.join(labels)}" for text, labels in present)
        total = sum(len(labels) for _, labels in present)
        warnings.append(
            f"mosaic {raster_id!r}: {total} of {len(steps)} step(s) have no usable "
            f"overview of their own -- {detail}; those steps answer 204 below the "
            "record's item floor rather than another date's pixels"
        )
    return resolved


def _attach_raster_mosaics(
    raster_records: dict[str, dict[str, Any]],
    *,
    run_collections: Sequence[Collection],
    raster_overrides: Mapping[str, sources_mod.RasterOverrideEntry],
    previous_rasters: Mapping[str, Mapping[str, Any]],
    now: str,
    warnings: list[str],
    denied_hosts: frozenset[str] = frozenset(),
    allowed_item_hosts: frozenset[str] | None = None,
) -> _MosaicProbeHrefs:
    """Item-level COG mosaics (task-17 brief, as amended by #39/#36 G2a).
    Every target ``_mosaic_targets`` proposes -- auto-detected from a
    collection's own item mirror and COG ``item_assets``, or named by an
    ``overrides.yaml`` ``mosaic: true`` escape hatch -- gets its own
    ``kind: "cog-mosaic"`` record at
    ``{catalog}/{collection path}/mosaic/{asset key}``, built from that
    collection's own items-table asset (``mosaics.items_asset_href``) --
    mutates ``raster_records`` in place, adding one entry per mosaic.

    Both of those last two clauses have an exception since the task-3
    brief: an ITEM-level override id reads
    ``{catalog}/{collection path}/{item id}/mosaic/{asset segment}``, and
    such a target arrives carrying the items-table url it will scan
    (``_MosaicTarget.items_href``, that Item's own mirror), so phase 1
    resolves the collection's mirror only for the targets that did not
    bring one.

    Returns the two href maps the one extra probe batch after this needs
    (``_MosaicProbeHrefs``): the representative item COG per mosaic (#36
    G2b) and the collection's own overview COG per mosaic (#36 G3). Only
    ids actually built appear in either.

    **Gates** (every one of them already load-bearing elsewhere, none
    mosaic-specific): ``mosaics.MAX_MOSAIC_ITEMS`` refuses an oversized
    items table inside ``mosaic_for``; ``deny.yaml``'s catalogs/
    collections are gone from ``run_collections`` before this runs and
    its ``hosts`` are the ``denied_hosts`` gate on each resolved item
    href; ``allowed_item_hosts`` is #36's allowlist half of that gate;
    ``rasters.MAX_RASTERS_PER_CATALOG`` caps how many raster records one
    catalog may own, counting the ordinary probed records already in
    ``raster_records`` -- auto-detection means a single catalog can now
    propose far more mosaics than an admin ever typed by hand, so the
    same per-catalog ceiling ``rasters.cap_per_catalog`` applies to
    collection-level assets applies here too.

    The literal ``"mosaic"`` segment between the collection path and the
    asset key is deliberate, not decorative (live verification against
    ``copernicus-dem/glo-30-2024-1`` caught this): that collection also
    has its own ordinary, non-mosaic raster candidate (its top-level
    ``overview`` COG), which -- being its collection's only such
    candidate -- gets the BARE id ``{catalog}/{collection path}`` with no
    asset-key segment at all (``rasters.assign_raster_ids``'s own "sole
    candidate" rule). Without the extra segment, a mosaic id like
    ``{catalog}/{collection path}/dem`` is exactly that bare id plus ONE
    more segment -- precisely the ambiguity ``rasters.collisions()``
    rule (a) exists to catch, and it DOES (both records get excluded).
    ``{catalog}/{collection path}/mosaic/{asset key}`` is the bare id
    plus TWO segments, so it never triggers that rule, while still
    colliding (correctly) with any OTHER raster id that happens to be
    named literally ``.../mosaic`` or ``.../mosaic/{same asset key}``.

    A mosaic raster ID colliding with an ordinary raster or tileset ID is
    not resolved specially here -- ``rasters.collisions()`` (called by
    the caller right after this) already treats every raster ID the same
    way regardless of ``kind``.

    **The time axis** (the temporal-raster design) is decided per target
    inside the build pool, by ``_build_one_mosaic``; this function's
    phase 4 only applies what it decided. Three record shapes come back
    instead of one, and each is applied whole:

    - a PLAIN mosaic -- one ``mosaic`` payload at the record's own root
      document key, exactly as before;
    - a STEPPED one -- one payload per step in ``step_mosaics``, ``steps``
      and ``default_step`` on the record, and a ``read_url`` naming the
      DEFAULT step's own root document (``mosaics.step_document_key``),
      which is a published document while the record's bare root is not;
    - a time SERIES -- no payload at all (its steps are the publisher's
      own COGs, in ``step_urls``), so the record becomes a ``kind: "cog"``
      one whose ``href``/``read_url`` are the newest step.

    The step/preset collision check is NOT here: the presets do not exist
    yet (see ``_refuse_colliding_step_axes``).
    """
    with stages.stage("mosaic detection", collections=len(run_collections)) as detect_fields:
        targets = _mosaic_targets(run_collections, raster_overrides, warnings=warnings)
        detect_fields["targets"] = len(targets)
    probe_hrefs = _MosaicProbeHrefs(representatives={}, overviews={})
    if not targets:
        return probe_hrefs
    # Task-11 review, IMPORTANT 1: a separate cache from ``_mosaic_targets``'
    # own (detection-time) one -- this one is read only in phase 4, only
    # for a stepped item-level mosaic whose default step has moved past
    # its override's own anchor Item, which is rare enough that sharing
    # the cache across the two call sites buys nothing.
    default_step_items = _ItemDocuments(_fetch_item_document)

    # Deferred import (styles.py imports manifest.py at module level, and
    # documents.py imports styles.py for PUBLIC_BASE at module level too
    # -- importing documents.py back here at module load time would be a
    # real cycle; by call time every module involved is already fully
    # loaded).
    from . import documents as documents_mod

    # rasters.MAX_RASTERS_PER_CATALOG, counting what this catalog already
    # owns: the cap is per catalog across every kind of raster record,
    # exactly as ``rasters.cap_per_catalog`` applies it to candidates.
    per_catalog: Counter[str] = Counter(
        record["catalog"]
        for record in raster_records.values()
        if isinstance(record.get("catalog"), str)
    )
    capped_catalogs: set[str] = set()

    # ---- Phase 1 (sequential, no network): resolve each target's mirror
    # URL and its admission tier, so the networked phases below only ever
    # see work this run would actually keep. The per-catalog cap is
    # applied in phase 1b, once every tier is known.
    #
    # **The cap counts ATTEMPTS, not completed builds** (#50, the one
    # deliberate behaviour narrowing here). Before, it was incremented
    # after a mosaic built successfully, which meant a catalog whose
    # candidates failed kept trying further ones -- affordable when the
    # candidate set was ``overrides.yaml``'s seven ids, and not when
    # auto-detection proposes 3,158 and each attempt is a networked scan.
    # The cap's purpose is bounding one catalog's share of the run; a
    # catalog at the ceiling may now end a run with slightly fewer than
    # ``MAX_RASTERS_PER_CATALOG`` records if some of its mirrors failed,
    # which is conservative in the same direction the cap already points.
    resolved: list[tuple[_MosaicTarget, str, list[float] | None, int]] = []
    for target in targets:
        raster_id = target.raster_id
        with guard.item_guard("raster mosaic", raster_id, warnings):
            collection = target.collection

            # An item-level target resolved its own mirror already -- the
            # Item's, not the collection's (task-3 brief): for that shape
            # the collection holds a different period's table, or none.
            items_url = target.items_href
            if items_url is None:
                items_href = mosaics_mod.items_asset_href(collection.original)
                if items_href is None:
                    warnings.append(
                        f"{target.source}: mosaic raster id {raster_id!r}: collection "
                        f"{collection.catalog!r}/{collection.id!r} has no items-table asset "
                        "(role collection-mirror, or key geoparquet-items/items/quads); skipped"
                    )
                    continue
                items_url = _urljoin(collection.href, items_href)

            # Refused BEFORE the scan is paid for when no preset rung can
            # possibly match (#36 G2b follow-up). ftw-global-data-2e's nine
            # year collections each scanned 14,593 item rows, built a
            # mosaic, and earned nothing -- contracts.md §18: "no presets,
            # no tiles, no TileJSON, no WMTS layer and no OGC collection".
            # Metadata alone and deliberately conservative, so wrong
            # metadata costs a build rather than a servable mosaic; see
            # ``presets.no_rung_can_match``. A classes sidecar is honoured,
            # and so is a real preset override -- ladder rung 1.
            #
            # ``has_override`` is a NON-EMPTY ``presets`` override and
            # nothing else (review of this PR, finding 3). It used to also
            # accept ``mosaic: true`` and an empty ``presets: {}``, neither
            # of which supplies a single preset: ``mosaic: true`` opts an id
            # into being BUILT and says nothing about rendering it, and
            # ``presets.from_override({})`` returns ``{}``. Both therefore
            # bought a full scan and still served nothing -- the silence
            # this change exists to remove. An admin who wants this mosaic
            # built must say how to draw it, and the warning below names
            # that remedy with the exact override key.
            override_entry = raster_overrides.get(raster_id)
            unservable = presets_mod.no_rung_can_match(
                collection.original,
                target.asset_key,
                has_override=override_entry is not None and bool(override_entry.presets),
                has_sidecar=probe_mod.classes_sidecar_url(collection) is not None,
            )
            if unservable is not None:
                warnings.append(
                    f"mosaic raster id {raster_id!r}: collection "
                    f"{collection.catalog!r}/{collection.id!r} asset "
                    f"{target.asset_key!r} {unservable}; not built (it could earn no "
                    f"preset, so it would serve nothing) -- to build it anyway, give it "
                    f"a preset under overrides.yaml rasters.{raster_id}.presets"
                )
                continue
            resolved.append(
                (
                    target,
                    items_url,
                    mosaics_mod.collection_bbox(collection.original),
                    # The tier the budget (and, just below, the per-catalog
                    # cap) admits by: an admin-opted id
                    # (``overrides.yaml``'s ``mosaic: true``) outranks
                    # everything, then any id the previous manifest already
                    # carries -- the same ``previous`` the rest of this
                    # module reads for sticky ids and carry-forward, used
                    # here for the same reason: what is already being
                    # served wins.
                    #
                    # Read from ``raster_overrides``, NOT from
                    # ``target.source`` (measured: the first cut used
                    # ``source`` and the three opted-in collections were
                    # still deferred). ``_mosaic_targets`` records
                    # ``source="overrides.yaml"`` only for an id auto-
                    # detection did NOT already propose -- and all seven
                    # real ``mosaic: true`` ids ARE auto-detected since
                    # #46, so every one of them carries
                    # ``source="collection"``. What matters here is
                    # whether an admin opted the id in, whichever proposer
                    # won the id.
                    mosaics_mod.ADMIT_OPTED_IN
                    if _opted_in_mosaic(raster_overrides, target.raster_id)
                    else mosaics_mod.ADMIT_SERVING
                    if target.raster_id in previous_rasters
                    else mosaics_mod.ADMIT_NEW,
                )
            )

    # ---- Phase 1b (sequential, no network): spend each catalog's
    # ``MAX_RASTERS_PER_CATALOG`` quota in TIER order, not raster-ID order
    # (review of #50, finding 3).
    #
    # The cap used to be charged in the loop above, which walks targets in
    # raster-ID order -- so a catalog with more than ``MAX_RASTERS_PER_
    # CATALOG`` alphabetically-early ``ADMIT_NEW`` candidates exhausted its
    # own quota before an opted-in or already-served mosaic later in the
    # alphabet was even looked at, silently bypassing the exemption
    # ``mosaics._BUDGET_EXEMPT_TIERS`` exists to guarantee. An
    # ``overrides.yaml`` ``mosaic: true`` id could be dropped by a quota
    # spent entirely on candidates nobody asked for.
    #
    # Spending the quota in ``(tier, raster id)`` order fixes that at the
    # source: every exempt-tier candidate of a catalog claims its quota
    # before any new one does, and the cap still bounds the catalog to the
    # same number of records. Deterministic for the same reason the budget
    # is -- ``tier`` is a function of the overrides and the previous
    # manifest, and the raster ID breaks every tie.
    capped_ids: set[str] = set()
    for target, _items_url, _bbox, _tier in sorted(
        resolved, key=lambda entry: (entry[3], entry[0].raster_id)
    ):
        catalog = target.collection.catalog
        if per_catalog[catalog] >= rasters_mod.MAX_RASTERS_PER_CATALOG:
            if catalog not in capped_catalogs:
                capped_catalogs.add(catalog)
                warnings.append(
                    f"catalog {catalog!r} is at the "
                    f"{rasters_mod.MAX_RASTERS_PER_CATALOG}-raster limit; its remaining "
                    "mosaic candidates were dropped"
                )
            continue
        per_catalog[catalog] += 1
        capped_ids.add(target.raster_id)
    # Back to target order, which everything downstream relies on.
    resolved = [entry for entry in resolved if entry[0].raster_id in capped_ids]

    # ---- Phase 2 (parallel): what SHAPE in time each distinct
    # (collection, mirror) has, and -- when that is STEPPED -- its step
    # labels (the temporal-raster design, task 3). Before pricing and
    # admission, not after, for two reasons: a stepped build reads its
    # mirror once per step and the budget below has to charge for passes
    # rather than for mirrors (a 400-step mirror priced as one scan would
    # do 400 the budget never saw), and a partition-per-file catalog's
    # steps are OTHER TABLES whose own URLs this phase is what derives
    # (R9) -- so pricing cannot know what to price until it has run.
    # Deduplicated per (collection, mirror) for the same reason the
    # pricing below is deduplicated per URL. No scan depends on a count,
    # so nothing is lost by planning first.
    with stages.stage("mosaic time axes", candidates=len(resolved)) as plan_fields:
        plans = _plan_time_axes(resolved)
        plan_fields["mirrors"] = len(plans)
        plan_fields["stepped"] = sum(1 for plan in plans.values() if plan.labels)
    # Once per plan, in plan-key order: one plan serves every candidate
    # asset key of its mirror, so these are collection-level facts and
    # repeating them per candidate would print each up to nine times.
    for key in sorted(plans):
        warnings.extend(plans[key].warnings)
    # A SCENES candidate builds NOTHING (``_build_one_mosaic`` returns an
    # empty outcome for it, and the decline is already warned about from
    # the plan above), so it drops out of the candidate set HERE -- before
    # pricing. Otherwise its mirror was counted with a ``count(*)`` over a
    # possibly-huge third-party table, and that count was charged against
    # ``MAX_MOSAIC_ITEMS_PER_RUN``, where it could defer a candidate that
    # would really have been built. Both costs for a build that was never
    # going to happen (review finding I4).
    resolved = [
        entry
        for entry in resolved
        if plans[_plan_key(entry[0].collection, entry[1])].shape
        is not temporal_mod.Shape.SCENES
    ]

    # ---- Phase 2b (parallel): price every distinct mirror -- and every
    # per-step table a plan derived, each of which is a whole table this
    # run will read -- then admit what fits the run's own item budget.
    # Both halves exist because auto-detection made the candidate set the
    # registry's rather than ``overrides.yaml``'s -- see
    # ``mosaics.MAX_MOSAIC_ITEMS_PER_RUN`` for the measurement.
    mirror_urls = sorted(
        {items_url for _, items_url, _, _ in resolved}
        | {url for plan in plans.values() for url in plan.mirror_urls()}
    )
    with stages.stage("mosaic pricing", mirrors=len(mirror_urls), candidates=len(resolved)):
        counts, priced_warnings = _count_mirrors(mirror_urls, warnings=warnings)

    def _priced(target: _MosaicTarget, items_url: str, tier: int) -> mosaics_mod.BudgetCandidate:
        """One candidate's price. A partition-per-file plan's steps are
        separate tables, so what the run pays is their SUM, while the
        ``MAX_MOSAIC_ITEMS`` ceiling stays about ONE of them
        (``largest_items``) -- 36 quarters of 29,738 items each is a
        million items the run really does read, and not one oversized
        mosaic -- and the degrade-to-plain rule stays about the MIRROR
        this candidate would fall back to (``plain_items``), which is one
        of those tables but not necessarily the largest."""
        plan = plans[_plan_key(target.collection, items_url)]
        step_urls = plan.mirror_urls()
        if not step_urls:
            return mosaics_mod.BudgetCandidate(
                key=target.raster_id,
                item_count=counts.get(items_url),
                tier=tier,
                # Every pass this candidate will make over its mirror.
                scan_count=plan.scan_count,
            )
        # A step whose table could not be priced is already warned about
        # and is charged nothing; it is the per-step build that reports
        # the 404, and the step then drops out of the axis there.
        known = [counts[url] for url in step_urls if counts.get(url) is not None]
        return mosaics_mod.BudgetCandidate(
            key=target.raster_id,
            item_count=sum(known) if known else None,
            largest_items=max(known) if known else None,
            # The mirror is one of those step tables (its own partition is
            # always in the axis), and it is the table the plain
            # fall-back would read.
            plain_items=counts.get(items_url),
            tier=tier,
            scan_count=1,
        )

    decisions, budget_warnings = mosaics_mod.admit_within_budget(
        [_priced(target, items_url, tier) for target, items_url, _, tier in resolved],
        # Read here, not left to ``admit_within_budget``'s own default: a
        # default argument is bound once at def time, so the module
        # attribute is the single source of truth only if the call site
        # reads it per run (which is also what lets a test narrow it).
        budget=mosaics_mod.MAX_MOSAIC_ITEMS_PER_RUN,
    )
    warnings.extend(budget_warnings)
    admitted = [
        (target, items_url, bbox)
        for (target, items_url, bbox, _tier), decision in zip(resolved, decisions, strict=True)
        if decision.admitted
    ]
    # Admitted, but with its time axis dropped: its stepped build costs
    # more than any run's whole budget (``admit_within_budget``, which
    # says so in a warning of its own). Per RASTER ID rather than per
    # plan, because the charge is a candidate's -- two asset keys of one
    # mirror are priced separately.
    plain_only = frozenset(
        decision.key for decision in decisions if decision.admitted and decision.plain_only
    )

    # ---- Phase 3 (parallel): build every admitted mosaic. Pure network
    # latency (measured 15.7x at MOSAIC_SCAN_WORKERS), so the pool is what
    # keeps the whole stage in minutes instead of the ~53 it took
    # serially.
    with stages.stage(
        "mosaic build", admitted=len(admitted), deferred=len(resolved) - len(admitted)
    ):
        # Per-catalog counts at INFO before the work, so a cancelled run's
        # log still says which catalogs this stage was about to scan and
        # how much each was going to cost (#50).
        #
        # ``items`` is summed over each catalog's DISTINCT mirrors (review
        # of #50, finding 4): several of one collection's ``item_assets``
        # keys are each their own candidate against ONE ``items.parquet``
        # -- 9 of them for an FTW collection -- so summing per target
        # counted the same rows up to 9 times and reported an item total
        # far larger than the catalog actually has.
        by_catalog: Counter[str] = Counter(target.collection.catalog for target, _, _ in admitted)
        catalog_mirrors: dict[str, set[str]] = defaultdict(set)
        for target, items_url, _bbox in admitted:
            catalog_mirrors[target.collection.catalog].add(items_url)
        for catalog, count in sorted(by_catalog.items()):
            logger.info(
                "mosaic build catalog=%s mosaics=%d mirrors=%d items=%d",
                catalog,
                count,
                len(catalog_mirrors[catalog]),
                sum(counts.get(url) or 0 for url in catalog_mirrors[catalog]),
            )
        outcomes = _build_mosaics(
            admitted,
            denied_hosts=denied_hosts,
            allowed_item_hosts=allowed_item_hosts,
            plans=plans,
            plain_only=plain_only,
        )

    # ---- Phase 4 (sequential, target order): apply the results. Every
    # mutation of ``raster_records``/``probe_hrefs``/``warnings`` happens
    # here, in the same deterministic order the single loop used before,
    # so the manifest this produces does not depend on how the pool
    # scheduled anything.
    for target, items_url, _bbox in admitted:
        raster_id = target.raster_id
        with guard.item_guard("raster mosaic", raster_id, warnings):
            collection = target.collection
            outcome = outcomes[raster_id]
            # Finding 5: a candidate whose mirror could not be PRICED is
            # admitted free of charge (``admit_within_budget``) and
            # ``mosaic_for`` then re-runs the same ``count(*)`` -- a
            # deliberate retry, since a transient failure should not cost
            # a dataset. When it fails the same way again it produces the
            # byte-identical "could not read item count" line the pricing
            # stage already emitted, so that one repeat is dropped here
            # rather than printed twice per candidate sharing the mirror.
            warnings.extend(
                f"mosaic {raster_id!r}: {warning}"
                for warning in outcome.warnings
                if warning not in priced_warnings
            )
            if outcome.failure is not None:
                # Raised inside the guard, so a build that blew up in a
                # worker produces exactly the warning and the logged
                # traceback it would have produced inline.
                raise outcome.failure
            mosaic_doc = outcome.document
            if (
                mosaic_doc is None
                and outcome.step_mosaics is None
                and outcome.step_urls is None
            ):
                # Nothing built: ``mosaic_for``'s own refusals, or a scene
                # archive this service declines outright (both already
                # warned about above).
                continue

            previous_record = previous_rasters.get(raster_id)
            record = rasters_mod.mosaic_record(
                catalog=collection.catalog,
                collection_id=collection.id,
                collection_href=collection.href,
                asset_keys=target.asset_keys,
                title=collection.title,
                description=collection.description,
                license=collection.license,
                attribution=None,
                previous_record=(
                    previous_record if isinstance(previous_record, Mapping) else None
                ),
                now=now,
            )
            # issue #41: the item-mirror URL is the only href a client can
            # hold for a mosaic (its own ``href`` is None, its ``read_url``
            # a private site-bucket key), so it is this record's
            # ``lookup.json`` ``by_raster_href`` key -- stored here, where
            # it has just been resolved, rather than re-derived from the
            # collection by every reader (contracts.md §6, §8). Inside the
            # one ``targets`` loop, so an AUTO-DETECTED mosaic (#36 G2a)
            # is keyed into the lookup exactly like an override-opted one.
            record["items_url"] = items_url
            if outcome.steps is not None:
                record["steps"] = outcome.steps
                # The design's own contract: oldest first, so the LAST
                # label is what a request carrying no step serves.
                record["default_step"] = outcome.steps[-1]

            if outcome.step_urls is not None:
                # ---- A time SERIES. The record is a plain ``kind:
                # "cog"`` one pointed at the publisher's own newest COG:
                # a no-step URL then renders the newest step through the
                # existing COG path with no engine special-casing, and
                # the engine's step swap only ever REPLACES that URL.
                # ``href`` is that same COG, which is what lets the
                # ordinary preset ladder (and ``lookup.json``'s
                # ``by_raster_href``) treat it exactly like any other
                # collection-level COG -- it is one, at one instant.
                default_href = outcome.step_urls[record["default_step"]]
                record["kind"] = "cog"
                record["href"] = default_href
                record["read_url"] = default_href
                record["step_urls"] = outcome.step_urls
                meta = outcome.series_meta or {}
                record["bounds"] = meta.get("bounds")
                record["minzoom"] = meta["minzoom"]
                record["maxzoom"] = meta["maxzoom"]
                # The three MOSAIC-only fields are REMOVED, not nulled --
                # §6's own rule for them on a non-mosaic record ("absent
                # from every cog/zarr record rather than written null
                # there — a reader asks kind first"). A series has no item
                # index, so there is no "zoom the engine switches datasets
                # at", and no overview fallback below it:
                # ``_attach_mosaic_overviews`` only ever visits a
                # ``cog-mosaic`` record, so a ``mosaic_minzoom`` left here
                # would be a floor nothing honours on a record whose own
                # ``minzoom`` already is one. ``items_url`` DOES stay --
                # §6 states that one exception, and a later task keys it
                # into ``lookup.json`` beside the record's own ``href``.
                for mosaic_only in ("mosaic_minzoom", "overview_href", "overview_preset"):
                    record.pop(mosaic_only, None)
                raster_records[raster_id] = record
                # Probed with the mosaic batch (``_MosaicProbeHrefs``) so
                # the ladder sees this record's real band count -- its
                # ``href`` is an item COG, which no collection-level
                # candidate scan ever proposed.
                probe_hrefs.representatives[raster_id] = default_href
                continue

            if outcome.step_mosaics is not None:
                # ---- A STEPPED mosaic: one payload per step, and the
                # record reads the default step's own root document.
                # ``step_urls`` stays ``None`` -- every step's key is
                # derivable from the raster id and the label
                # (``mosaics.step_document_key``), so listing them would
                # be the same strings twice.
                record["step_mosaics"] = outcome.step_mosaics
                default_doc = outcome.step_mosaics[record["default_step"]]
                record["read_url"] = mosaics_mod.step_document_key(
                    raster_id, record["default_step"]
                )
                record["bounds"] = default_doc.get("bounds")
                # Over EVERY step, not just the default one: the record's
                # advertised zoom range has to cover every step it serves
                # (in practice one grid, so these agree).
                payloads = [outcome.step_mosaics[step] for step in outcome.steps]
                record["minzoom"] = min(payload["minzoom"] for payload in payloads)
                record["maxzoom"] = max(payload["maxzoom"] for payload in payloads)
                record["mosaic_minzoom"] = record["minzoom"]
                mosaic_doc = default_doc
            else:
                record["read_url"] = documents_mod.raster_mosaic_url(raster_id)
                record["bounds"] = mosaic_doc.get("bounds")
                record["minzoom"] = mosaic_doc["minzoom"]
                record["maxzoom"] = mosaic_doc["maxzoom"]
                # #36 G3: the item index's own floor, kept apart from
                # ``minzoom`` because an overview fallback moves
                # ``minzoom`` to 0 while the zoom the engine switches
                # datasets at stays here (``rasters.mosaic_record``'s own
                # docstring).
                record["mosaic_minzoom"] = mosaic_doc["minzoom"]
                record["mosaic"] = mosaic_doc
            raster_records[raster_id] = record
            # (``per_catalog`` is charged in phase 1 now, before any
            # network: see the cap note there.)
            # #36 G2b: the representative item COG the preset ladder
            # probes -- "the first href in the built mosaic.json's
            # items", which is the id-sorted scan's own first surviving
            # row, so it is as deterministic as the document itself. For
            # a stepped record that is the DEFAULT step's own first item,
            # for the same reason the record's bounds come from it: the
            # newest step is the one a no-step request renders.
            items = mosaic_doc.get("items")
            if isinstance(items, list) and items and isinstance(items[0], str):
                probe_hrefs.representatives[raster_id] = items[0]
            elif isinstance(items, Mapping) and items:
                # A band group: ``items`` is ``{band key: [href, ...]}``,
                # never a flat list, so the check above never matches --
                # the representative here is the FIRST BAND's first
                # href, in the mosaic DOCUMENT's own declared band order
                # (its ``assets`` key, set by ``mosaics.mosaic_for``
                # whenever there is more than one band -- never the
                # record's ``asset_keys``, which is the override's own
                # spelling and may not even agree on order). A group of
                # exactly one key never reaches this branch: ``mosaic_for``
                # keeps ``items`` a flat list for that case (the 101 live
                # mosaics' own byte-for-byte shape), which the branch
                # above already handles.
                band_order = mosaic_doc.get("assets")
                band_keys = (
                    band_order if isinstance(band_order, list) and band_order else list(items)
                )
                first_hrefs = items.get(band_keys[0]) if band_keys else None
                if (
                    isinstance(first_hrefs, list)
                    and first_hrefs
                    and isinstance(first_hrefs[0], str)
                ):
                    probe_hrefs.representatives[raster_id] = first_hrefs[0]
            # #36 G3: the overview COG, gated exactly like a
            # collection-level COG asset -- ``rasters._cog_skip_reason``
            # itself, not a copy of its two checks, so an ``http://`` or
            # ``deny.yaml``-denied overview is refused here rather than
            # handed to GDAL at request time. The mosaic host ALLOWlist is
            # not applied: an overview href comes from a STAC document
            # this run already read (the collection's own, or -- task-11
            # brief -- the target's own Item for an item-level mosaic),
            # which ``mosaics.item_host_allowlist`` reads to BUILD that
            # allowlist, so it is a member by construction either way.
            #
            # An item-level target (``target.item_id is not None``)
            # carries its OWN overview href, already resolved absolute
            # against that Item's own url by ``mosaics.item_mirror_assets``
            # at detection time (``_resolve_override_target``) -- never
            # the collection's ``overview_asset_href``, which for a
            # collection whose real unit of publication is a period names
            # at most the NEWEST period's overview, not this record's own.
            #
            # But ONLY when that anchor Item is still the DEFAULT step
            # (task-11 review, IMPORTANT 1): the record's own
            # ``default_step`` is ``outcome.steps[-1]``, which moves
            # with the publisher, while ``target.overview_href`` is
            # frozen to whichever Item the override happened to name.
            # Once the two diverge -- a newer quarter declared since, or
            # the anchor's own build failing this run so ``steps[-1]``
            # lands on a different one -- a step-less request renders
            # the default step's pixels (R10(a)) and its overview fallback
            # must match, so it is re-resolved from the default step's
            # OWN Item rather than reused from the anchor.
            if target.item_id is not None:
                default_step = record.get("default_step")
                if outcome.steps is not None and default_step != target.item_id:
                    resolved_overview = _default_step_overview(
                        collection, default_step, default_step_items, raster_id, warnings
                    )
                else:
                    resolved_overview = target.overview_href
            else:
                overview_href = mosaics_mod.overview_asset_href(collection.original)
                resolved_overview = (
                    _urljoin(collection.href, overview_href) if overview_href is not None else None
                )
            if resolved_overview is not None:
                skip_reason = rasters_mod._cog_skip_reason(
                    AssetRef(key="overview", href=resolved_overview, type=None), denied_hosts
                )
                if skip_reason is not None:
                    warnings.append(
                        f"mosaic {raster_id!r}: overview asset skipped ({skip_reason}); "
                        "the record keeps its hard minzoom floor"
                    )
                else:
                    probe_hrefs.overviews[raster_id] = resolved_overview

            # Issue #108: the same resolution, for every OTHER step of a
            # stepped item-level mosaic -- each step's own Item declares
            # its own overview, and until this task only the default
            # step's was ever read, so every other step 204ed below the
            # floor. Item-level only: a collection-level mosaic has one
            # collection-level overview by construction, which is what
            # §18's "One overview per collection" is about. Each href
            # goes through the SAME ``_cog_skip_reason`` gate the default
            # one does, then into the probe batch -- publishing an
            # unopenable URL into ``o.s`` would be a 502 at request time.
            if target.item_id is not None and outcome.steps is not None:
                per_step = _non_default_step_overviews(
                    collection,
                    outcome.steps,
                    record["default_step"],
                    default_step_items,
                    raster_id,
                    warnings,
                )
                admitted = {
                    step: href
                    for step, href in per_step.items()
                    if rasters_mod._cog_skip_reason(
                        AssetRef(key="overview", href=href, type=None), denied_hosts
                    )
                    is None
                }
                if len(admitted) != len(per_step):
                    warnings.append(
                        f"mosaic {raster_id!r}: "
                        f"{len(per_step) - len(admitted)} per-step overview asset(s) "
                        "skipped (refused host or scheme); those steps keep the hard "
                        "minzoom floor"
                    )
                if admitted:
                    probe_hrefs.step_overviews[raster_id] = admitted

    return probe_hrefs


def _attach_mosaic_overviews(
    raster_records: dict[str, dict[str, Any]],
    *,
    probe_hrefs: _MosaicProbeHrefs,
    raster_probes: Mapping[str, probe_mod.CogProbe | probe_mod.ZarrProbe | probe_mod.ProbeFailure],
    warnings: list[str],
) -> None:
    """The below-``minzoom`` overview fallback (#36 G3, contracts.md
    §17/§18): record the collection's own ``overview``-role COG on each
    ``cog-mosaic`` record that has one, decide which preset params it
    renders with, and drop that record's ``minzoom`` to 0 -- which is
    what turns a mosaic into one XYZ URL spanning z0 to native
    resolution. Mutates ``raster_records`` in place.

    **Three gates, every one of them a reason to keep §17's hard floor
    instead** (a record with no ``overview_href`` keeps exactly the
    pre-#40 behaviour: 204 below its own ``minzoom``):

    1. the overview's own probe must have SUCCEEDED -- an unreachable or
       unparseable overview is a warning, never a 502 at request time;
    2. it must be a real cloud-optimized COG (internal tiling AND at
       least one overview level, ``rasters.records``' own
       ``is_confirmed_cog`` rule): the whole point of this dataset is
       being read at z0-z8, and a pyramid-less GeoTIFF read there is the
       whole-file fetch §17 exists to never issue;
    3. its bands must be renderable under this record's presets -- the
       rule below.

    **The overview preset rule (the band-mismatch question #40 asks).**
    An overview is NOT the same raster as the items it stands in for:
    measured live (2026-12-14), ``gwl-fcs30d``'s items are single-band
    uint8 classification COGs while its ``overview-2022.tif`` is a
    4-band uint8 RGBA rendering of them in EPSG:3857 -- so this
    record's own ``classes`` preset (a 256-entry colormap on band 1)
    applied to that overview would render its red channel through a
    land-cover palette. So:

    - **same shape, same preset.** When the overview's probe reports the
      same ``band_count``, ``dtype`` AND ``nodata`` as the mosaic's
      representative item COG, every preset parameter (``bidx``,
      ``rescale``, ``colormap``, ``nodata``) means the same thing on
      both datasets, and the engine renders the overview with whichever
      preset the request named. No per-record preset is stored
      (``overview_preset`` stays ``None``), so a colormapped DEM or
      land-cover mosaic looks the same above and below the switch zoom.
    - **different shape, neutral treatment.** Otherwise the record
      carries ONE neutral preset derived from the overview's OWN probe
      through the ladder's existing ``rgb`` rung
      (``presets.from_rgb`` -- ``natural``, ``bidx [1, 2, 3]``, for a
      3-/4-band 8-bit overview, which is what a ``visual``-roled
      overview is), and the engine renders every preset's below-floor
      tile with that instead. A 4-band overview's own alpha band is
      never read as a fourth tile band, exactly as §18 point 5 already
      says for any other RGB dataset.
    - **neither.** An overview that is neither band-compatible nor
      RGB-renderable (a single-band float overview of a 3-band mosaic,
      say) gets no fallback at all: the hard floor stands, with a
      warning naming both band counts.

    Deciding this once per record at sync time, rather than per request,
    is deliberate: the engine must never choose render parameters from a
    dataset's own properties (§17 -- "a named preset, never a query
    string"), and it cannot know an overview's band count without
    opening it anyway.

    **Per-step overviews (issue #108).** A STEPPED item-level mosaic
    arrives here with each NON-default step's own overview href already
    resolved and probed (``probe_hrefs.step_overviews``). Gates 1 and 2
    above are applied per step -- an unprobeable or pyramid-less one gets
    no entry, aggregated into one warning rather than one per step -- and
    the survivors land on ``record["step_overview_hrefs"]``, which
    ``documents._compact_overview`` publishes as ``o.s``. Gate 3 has no
    per-step half: ``overview_preset`` is one decision per record, taken
    from the default step's overview above.

    An overview is a COLLECTION-level asset, so every one of a
    collection's per-asset-key mosaics shares the same one -- see
    contracts.md §18 ("One overview per collection, not per asset key")
    for what that means for ``copernicus-dem``'s five-asset collection
    specifically, and why it is accepted rather than guessed around.
    """
    for raster_id in sorted(probe_hrefs.overviews):
        record = raster_records.get(raster_id)
        if record is None or record.get("kind") != "cog-mosaic":
            continue
        if record.get("fail_reason") is not None:
            continue
        with guard.item_guard("mosaic overview", raster_id, warnings):
            href = probe_hrefs.overviews[raster_id]
            overview_probe = raster_probes.get(href)
            if not isinstance(overview_probe, probe_mod.CogProbe):
                warnings.append(
                    f"mosaic {raster_id!r}: overview COG could not be probed; the record "
                    "keeps its hard minzoom floor"
                )
                continue
            if not (overview_probe.has_internal_tiling and overview_probe.overview_count >= 1):
                warnings.append(
                    f"mosaic {raster_id!r}: overview COG has no internal tiling or no "
                    "overview level; not used below minzoom (a z0 read of it would fetch "
                    "the whole file)"
                )
                continue

            representative_probe = raster_probes.get(
                probe_hrefs.representatives.get(raster_id) or ""
            )
            # Band count, dtype AND nodata (review of #40 for the last
            # one): a preset's own ``nodata`` override -- whether it came
            # from a ``renders`` entry or from the classes rung -- is a
            # PIXEL VALUE, so reusing it on an overview whose own nodata
            # differs would either punch holes in real data or paint
            # nodata as data. All three probes are already in hand here,
            # so this costs nothing.
            same_shape = (
                isinstance(representative_probe, probe_mod.CogProbe)
                and representative_probe.band_count == overview_probe.band_count
                and representative_probe.dtype == overview_probe.dtype
                and representative_probe.nodata == overview_probe.nodata
            )
            overview_preset: dict[str, Any] | None = None
            if not same_shape:
                neutral = presets_mod.from_rgb(overview_probe)
                preset = neutral.get("natural")
                if preset is None:
                    item_bands = (
                        representative_probe.band_count
                        if isinstance(representative_probe, probe_mod.CogProbe)
                        else None
                    )
                    warnings.append(
                        f"mosaic {raster_id!r}: overview COG "
                        f"({overview_probe.band_count} band(s), {overview_probe.dtype!r}) "
                        f"does not match the items ({item_bands} band(s)) and is not "
                        "RGB-renderable; not used below minzoom"
                    )
                    continue
                overview_preset = dataclasses.asdict(preset)

            record["overview_href"] = href
            record["overview_preset"] = overview_preset
            # Issue #108: the NON-default steps' own overviews, through
            # gates 1 and 2 above applied per step -- an unprobeable or
            # pyramid-less per-step overview gets no entry, exactly as it
            # would cost the default step its whole fallback. Gate 3 is
            # NOT re-run: ``overview_preset`` is one decision per record
            # (``o.p`` has no per-step half), taken from the default
            # overview above, and a publisher who renders one quarter's
            # overview differently from the next is a case this contract
            # does not model.
            per_step = probe_hrefs.step_overviews.get(raster_id) or {}
            step_hrefs: dict[str, str] = {}
            # Gate 4, and the one that makes R10(b)'s promise true rather
            # than merely intended (review of PR #117): a per-step href
            # is only that step's OWN pixels if it is distinct. A
            # publisher whose Items each declare a RELATIVE
            # ``overview.tif`` while sitting as flat sibling JSON -- an
            # ordinary STAC layout -- resolves every step to one
            # identical URL, and nothing upstream of here notices,
            # because each step did resolve its own Item's own asset.
            # Publishing that map would answer every quarter below the
            # floor with ONE date's pixels under a confident 200: the
            # exact stale-pixels failure R10 exists to prevent, and
            # worse than the 204 it replaces. So an href that repeats
            # another step's, or that IS the default step's own
            # ``overview_href`` (one known date's pixels), is refused and
            # that step keeps its 204.
            seen_hrefs: dict[str, str] = {}
            shared: list[str] = []
            for step in sorted(per_step):
                step_href = per_step[step]
                step_probe = raster_probes.get(step_href)
                if not isinstance(step_probe, probe_mod.CogProbe):
                    continue
                if not (step_probe.has_internal_tiling and step_probe.overview_count >= 1):
                    continue
                if step_href == href or step_href in seen_hrefs:
                    shared.append(step)
                    continue
                seen_hrefs[step_href] = step
                step_hrefs[step] = step_href
            if shared:
                warnings.append(
                    f"mosaic {raster_id!r}: {len(shared)} step(s) resolve an overview "
                    f"another step or the default step already claims "
                    f"({', '.join(shared)}); one COG cannot be two dates' own pixels, so "
                    "those steps answer 204 below the record's item floor rather than "
                    "another date's pixels"
                )
            unusable = sorted(set(per_step) - set(step_hrefs) - set(shared))
            if unusable:
                warnings.append(
                    f"mosaic {raster_id!r}: {len(unusable)} per-step overview COG(s) "
                    f"could not be probed or carry no pyramid ({', '.join(unusable)}); "
                    "those steps keep the hard minzoom floor"
                )
            record["step_overview_hrefs"] = step_hrefs
            # §18's kind-agnostic "minzoom is the lowest zoom this record
            # serves": with an overview behind it, that is 0, and every
            # document built from this record (its TileJSON, its WMTS
            # TileMatrixLimits, its OGC collection) says so.
            record["minzoom"] = 0


def log_raster_record_invariant(
    raster_records: Mapping[str, Mapping[str, Any]],
) -> list[tuple[str, int, int]]:
    """Log, per catalog, how many raster records this run BUILT against
    how many of them a document will actually be written for -- and return
    the same rows, so a test can assert on them (#36 G2b follow-up).

    A record with no preset is not an error and is not dropped:
    contracts.md §18 reads an empty ``presets`` as "no presets, no tiles,
    no TileJSON, no WMTS layer and no OGC collection", and
    ``documents.py`` duly lists it on the catalog page as unrenderable
    with the reason. What was missing was any way to SEE that from a run:
    ``ftw-global-data-2e`` logged "mosaic built ... items=14593" nine
    times, published, and served nothing, with the whole gap invisible
    between the two stages.

    So the gap itself is the log line. Catalogs where built == written are
    reported at INFO; a catalog where they differ is reported at WARNING,
    which is the level a run's own log is read at.

    The WARNING splits the gap by kind, because only one half is findable
    in a run's warnings (review of this PR, finding 1). A ``cog-mosaic``
    record that earns nothing gets its own run-level warning in
    ``_attach_raster_presets``; a plain COG or Zarr record's reason lands
    only in ``record["warnings"]``, which reaches the catalog page and
    nothing else. An earlier cut of this message sent the reader to "this
    run's mosaic/preset warnings" for both, which for the plain half was a
    pointer to something that was never written. Deliberately NOT fixed by
    warning per plain record: a run carries hundreds of preset-less
    collection-level records as a matter of course (they are what
    ``documents.py``'s ``rasters_unrenderable`` list is FOR), so that would
    spend the whole of ``guard.MAX_WARNINGS_PER_KIND`` on a steady state
    and bury the mosaic half it was meant to surface.
    """
    built: Counter[str] = Counter()
    written: Counter[str] = Counter()
    unwritten_mosaics: Counter[str] = Counter()
    for record in raster_records.values():
        catalog = record.get("catalog")
        if not isinstance(catalog, str):
            continue
        built[catalog] += 1
        if record.get("presets"):
            written[catalog] += 1
        elif record.get("kind") == "cog-mosaic":
            # The literal, as ``documents.py``'s own raster serialization
            # and ``rasters.mosaic_record`` both spell it.
            unwritten_mosaics[catalog] += 1
    rows = [(catalog, built[catalog], written[catalog]) for catalog in sorted(built)]
    for catalog, built_count, written_count in rows:
        if built_count == written_count:
            logger.info(
                "raster records catalog=%s built=%d written=%d", catalog, built_count, written_count
            )
        else:
            gap = built_count - written_count
            mosaic_gap = unwritten_mosaics[catalog]
            logger.warning(
                "raster records catalog=%s built=%d written=%d -- %d record(s) earned no "
                "preset and will serve nothing (contracts.md 18): %d mosaic(s), named in "
                "this run's own warnings, and %d other record(s), listed with their reason "
                "on the catalog page",
                catalog,
                built_count,
                written_count,
                gap,
                mosaic_gap,
                gap - mosaic_gap,
            )
    return rows


def _attach_raster_presets(
    raster_records: dict[str, dict[str, Any]],
    *,
    collection_by_key: Mapping[tuple[str, str], Collection],
    raster_probes: Mapping[str, probe_mod.CogProbe | probe_mod.ZarrProbe | probe_mod.ProbeFailure],
    raster_overrides: Mapping[str, sources_mod.RasterOverrideEntry],
    warnings: list[str],
    mosaic_representatives: Mapping[str, str] | None = None,
) -> None:
    """Apply ``overrides.yaml``'s ``title``/``attribution`` (fix round 1,
    I2) and run the preset ladder
    (``presets.presets_for``/``zarr_presets_for``) over every raster
    record this run actually (re-)probed successfully, mutating each
    record in place -- the shape ``documents.py``'s raster serialization
    already expects (task 15b).

    ``title``/``attribution`` always replace the record's display fields,
    the same role they play for a tileset's ``OverrideEntry``
    (``sources.apply_overrides``) -- applied regardless of probe outcome,
    since neither depends on fresh probe data, unlike presets below.

    A record carried forward on a failed probe (``fail_reason`` set) keeps
    whatever ``presets`` it already had from its last successful run --
    recomputing from no fresh probe data would be wrong, not just wasted
    work. Each ladder's "no rung matched: ..." reasons (``presets.py``'s
    second return value) land in the record's own ``warnings`` list,
    which is exactly where ``documents._raster_unrenderable_reason`` reads
    them from (contracts.md §8: one bad record's ladder never aborts the
    run -- ``guard.item_guard`` wraps each record).

    ``mosaic_representatives`` (``{raster ID: item href}``, from
    ``_attach_raster_mosaics``) is #36 G2b: the ONE representative item
    COG whose probe stands in for a ``cog-mosaic`` record's own
    (non-existent) probe, so the ladder's probe-shaped rungs can fire for
    a mosaic too. Its probe is looked up in ``raster_probes`` by that
    href like any other; a missing or failed one falls back to
    ``_NEUTRAL_MOSAIC_PROBE``, exactly the pre-#39 behaviour.
    """
    mosaic_representatives = mosaic_representatives or {}
    sidecar_rows_by_collection: dict[tuple[str, str], list[presets_mod.SidecarRow]] = {}
    # One representative-probe warning per COLLECTION, not per raster id:
    # auto-detection proposes a mosaic per COG-typed ``item_assets`` key,
    # up to 9 for one collection, and they all share the same mirror and
    # the same reason for failing. See the warning itself below.
    reported_representatives: set[tuple[object, object]] = set()

    def _sidecar_rows_for(collection: Collection | None) -> list[presets_mod.SidecarRow] | None:
        if collection is None:
            return None
        key = (collection.catalog, collection.id)
        if key in sidecar_rows_by_collection:
            return sidecar_rows_by_collection[key]
        url = probe_mod.classes_sidecar_url(collection)
        rows = _read_classes_sidecar_rows(url) if url is not None else []
        sidecar_rows_by_collection[key] = rows
        return rows

    for raster_id, record in raster_records.items():
        override_entry = raster_overrides.get(raster_id)
        if override_entry is not None:
            if override_entry.title is not None:
                record["title"] = override_entry.title
            if override_entry.attribution is not None:
                record["attribution"] = override_entry.attribution
        if record.get("fail_reason") is not None:
            continue

        if record.get("kind") == "cog-mosaic":
            # task-17 brief: a mosaic record is never one probed dataset,
            # so there is no ``raster_probes`` entry keyed by its (``None``)
            # ``href`` to gate on. #36 G2b: it is keyed by the mosaic's own
            # representative item href instead -- "the first href in the
            # built mosaic.json's items" -- so the probe-shaped rungs
            # (rgb/statistics, §18 points 5/6) can fire for a mosaic of
            # plain RGB imagery, which carries no ``renders``,
            # ``classification:classes`` or sidecar for the earlier rungs
            # to read and would otherwise serve nothing at all. One item
            # is assumed representative of a uniform scene grid; an
            # ``overrides.yaml`` preset still outranks whatever it finds
            # (the ladder's rung 1).
            with guard.item_guard("raster presets", raster_id, warnings):
                collection = collection_by_key.get(
                    (record.get("catalog"), record.get("collection_id"))
                )
                original = collection.original if collection is not None else {}
                override = override_entry.presets if override_entry is not None else None
                sidecar_rows = _sidecar_rows_for(collection)
                representative_href = mosaic_representatives.get(raster_id)
                representative_probe = (
                    raster_probes.get(representative_href)
                    if representative_href is not None
                    else None
                )
                mosaic_probe = (
                    representative_probe
                    if isinstance(representative_probe, probe_mod.CogProbe)
                    else _NEUTRAL_MOSAIC_PROBE
                )
                # The step that used to be invisible. A representative item
                # that 404s leaves this falling back to
                # ``_NEUTRAL_MOSAIC_PROBE``, which usually yields no preset,
                # which leaves the record unservable -- and until now the
                # only trace anywhere was an INFO-level httpx line naming a
                # URL, with nothing saying which collection it belonged to
                # or that a mosaic had been lost. Warned once per
                # collection, naming the url and the probe's own reason
                # (which carries the status, e.g. "unexpected status 404").
                if representative_href is not None and not isinstance(
                    representative_probe, probe_mod.CogProbe
                ):
                    collection_key = (record.get("catalog"), record.get("collection_id"))
                    if collection_key not in reported_representatives:
                        reported_representatives.add(collection_key)
                        reason = (
                            representative_probe.fail_reason
                            if isinstance(representative_probe, probe_mod.ProbeFailure)
                            else "not probed this run"
                        )
                        warnings.append(
                            f"mosaic {raster_id!r}: representative item "
                            f"{representative_href!r} could not be probed ({reason}); "
                            "the preset ladder falls back to a neutral probe, so this "
                            "collection's mosaic(s) may end up with no preset and serve "
                            "nothing"
                        )
                found_presets, reasons = presets_mod.presets_for(
                    original,
                    mosaic_probe,
                    override,
                    asset_key=record.get("asset_key"),
                    sidecar_rows=sidecar_rows,
                )
                record["presets"] = {
                    preset_id: dataclasses.asdict(preset)
                    for preset_id, preset in found_presets.items()
                }
                # A BUILT mosaic that earns nothing (#36 G2b follow-up).
                # contracts.md §18 is explicit that no matching rung means
                # "no presets, no tiles, no TileJSON, no WMTS layer and no
                # OGC collection", and the catalog page already says which
                # field is missing -- but that reason lived ONLY on the
                # record, so an operator reading a run's warnings saw
                # nothing while nine ftw-global-data-2e year collections,
                # 14,593 items scanned each, produced no servable record
                # at all. The scan has already been paid for by the time
                # this is known, so the warning is the whole remedy here;
                # ``mosaics.unservable_asset_reason`` is what stops the
                # NEXT run paying for it again.
                if not found_presets:
                    # A temporal record carries its payloads per step
                    # (``step_mosaics``) and no whole-collection
                    # ``mosaic``, so the count is summed over the steps --
                    # this line's whole job is telling an operator how
                    # much scanning earned nothing.
                    payloads = record.get("step_mosaics")
                    item_count = (
                        sum(int((p or {}).get("item_count") or 0) for p in payloads.values())
                        if isinstance(payloads, Mapping)
                        else (record.get("mosaic") or {}).get("item_count")
                    )
                    warnings.append(
                        f"mosaic {raster_id!r}: built "
                        f"{item_count} item(s) but "
                        f"earned no preset, so it serves nothing "
                        f"(asset {record.get('asset_key')!r}: "
                        f"{'; '.join(reasons) if reasons else 'no reason recorded'})"
                    )
                existing_warnings = record.get("warnings")
                record["warnings"] = [
                    *(existing_warnings if isinstance(existing_warnings, list) else []),
                    *reasons,
                ]
            continue

        with guard.item_guard("raster presets", raster_id, warnings):
            probe = raster_probes.get(record.get("href"))
            if not isinstance(probe, (probe_mod.CogProbe, probe_mod.ZarrProbe)):
                continue
            collection = collection_by_key.get((record.get("catalog"), record.get("collection_id")))
            original = collection.original if collection is not None else {}
            override = override_entry.presets if override_entry is not None else None
            asset_key = record.get("asset_key")

            if isinstance(probe, probe_mod.CogProbe):
                sidecar_rows = _sidecar_rows_for(collection)
                found_presets, reasons = presets_mod.presets_for(
                    original,
                    probe,
                    override,
                    asset_key=asset_key,
                    sidecar_rows=sidecar_rows,
                )
            else:
                # task 15c, Bug 1: ``_build_record`` only ever writes
                # ``"variable": None`` -- the ladder itself resolves the
                # real variable name (``presets.zarr_variable``) purely
                # to compute presets, but until now never wrote it back
                # onto the record, so ``manifest/raster.json``'s compact
                # ``"v"`` key was always omitted and
                # ``XarrayReader(variable=None, ...)`` raised for every
                # Zarr tile. Resolved once here and reused for both the
                # record's own field and the ladder's own ``variable``
                # hint, so they can never disagree.
                record["variable"] = presets_mod.zarr_variable(original, asset_key=asset_key)
                if record["variable"] is None and len(probe.data_vars) == 1:
                    # Rollout 2026-12-08 (FTW features): no STAC-visible
                    # ``cube:variables``, but the store's own consolidated
                    # metadata names exactly one data variable -- that IS
                    # the name the engine must open, and without it every
                    # override-only preset 502s at render time
                    # (``XarrayReader(variable=None)``). Only the
                    # unambiguous single-variable case; two or more still
                    # legitimately omit "v".
                    record["variable"] = probe.data_vars[0]
                found_presets, reasons = presets_mod.zarr_presets_for(
                    original, probe, override, variable=record["variable"], asset_key=asset_key
                )
            record["presets"] = {
                preset_id: dataclasses.asdict(preset) for preset_id, preset in found_presets.items()
            }
            existing_warnings = record.get("warnings")
            record["warnings"] = [
                *(existing_warnings if isinstance(existing_warnings, list) else []),
                *reasons,
            ]


def _refuse_colliding_step_axes(
    raster_records: dict[str, dict[str, Any]], *, warnings: list[str]
) -> None:
    """Refuse the WHOLE time axis of any record one of whose step labels
    is also one of its own preset ids (REVIEW FOCUS 1), collapsing it to
    the plain record it would have been without a time axis. Mutates
    ``raster_records`` in place.

    A step and a preset occupy the same URL position
    (``/raster/{id}/{preset}/{step}/{z}/{x}/{y}.png`` is parsed from the
    right, so whether a segment is a preset or a step is decided by
    segment COUNT against the record): a label equal to a preset id makes
    some requests ambiguous and others not, which is a half-addressable
    layer -- the one outcome worse than no time axis. So the axis goes,
    not the colliding label: dropping just the label would leave a
    publisher's own partition silently unservable, and keeping it would
    leave the ambiguity. A collision is a publisher naming error, and the
    warning names both sides of it.

    **Why this is its own pass, after ``_attach_raster_presets``.** The
    two halves of the collision are decided in different phases: the axis
    comes from ``_attach_raster_mosaics`` (which cannot know the presets
    -- the ladder has not run, and for a mosaic it depends on a probe
    batch that only exists because that function named a representative
    item), while ``presets`` is written by the ladder afterwards. This is
    the first point at which BOTH are known, which is the only place the
    check can honestly live.

    Collapsing keeps the record SERVING, at its newest step, which is
    exactly what it would have served with no time axis at all: the
    default step's own payload becomes the plain ``mosaic`` at the
    record's root document key (a series' newest step is already its
    ``read_url``, so it needs nothing), and no per-step document is
    published for an axis nothing advertises.
    """
    for raster_id, record in raster_records.items():
        steps = record.get("steps")
        if not isinstance(steps, list) or not steps:
            continue
        presets = record.get("presets")
        preset_ids = set(presets) if isinstance(presets, Mapping) else set()
        collisions = [step for step in steps if step in preset_ids]
        if not collisions:
            continue
        warnings.append(
            f"raster {raster_id!r}: step label(s) "
            f"{', '.join(repr(step) for step in collisions)} are also preset id(s) of "
            "the same record, which would make a step and a preset the same URL "
            "segment; the whole time axis is refused and the record serves its most "
            f"recent step ({steps[-1]!r}) alone"
        )
        default_step = record.get("default_step")
        step_mosaics = record.pop("step_mosaics", None)
        if isinstance(step_mosaics, Mapping) and isinstance(default_step, str):
            payload = step_mosaics.get(default_step)
            if payload is not None:
                record["mosaic"] = payload
                # ``documents.raster_mosaic_url``'s own string -- that
                # function returns ``root_document_key`` verbatim, and
                # this module cannot import ``documents`` at load time
                # (see ``_attach_raster_mosaics``' deferred import).
                record["read_url"] = mosaics_mod.root_document_key(raster_id)
                # The zoom range goes back to the ONE payload that
                # survives: it was the min/max over every step, and a
                # record must not advertise a range its only document
                # cannot serve. ``minzoom`` keeps the overview fallback's
                # own 0 when ``_attach_mosaic_overviews`` (which ran
                # before this) found one -- that is #36 G3's rule, and
                # only ``mosaic_minzoom`` is the index's own floor.
                # Only when the payload HAS one (review finding P3-l). A
                # record's ``bounds`` is either a list (every mosaic path
                # sets one from its own payload) or ``None`` from the
                # start (a plain COG record, which
                # ``documents.DEFAULT_RASTER_BOUNDS`` exists to cover).
                # Writing ``None`` from a payload that simply carries no
                # bounds would turn the first case into the second for no
                # reason, so keep what the record already had.
                payload_bounds = payload.get("bounds")
                if payload_bounds is not None:
                    record["bounds"] = payload_bounds
                record["maxzoom"] = payload["maxzoom"]
                record["mosaic_minzoom"] = payload["minzoom"]
                if record.get("overview_href") is None:
                    record["minzoom"] = payload["minzoom"]
        record["steps"] = None
        record["default_step"] = None
        record["step_urls"] = None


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
    no_freshness_check: bool = False,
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

    ``no_freshness_check`` (stale-archive brief, point 4) restores exactly
    the previous behaviour: every archive the 7-day rule would skip is
    simply carried forward, with no ``HEAD`` ever sent for it. Ignored
    when ``full_probe`` is set -- that already probes everything, so there
    is nothing left to freshness-check.
    """
    # review I2: fetch catalogs.json once and share it with crawl.crawl,
    # instead of crawl.load_catalog_links and read_registry_generated each
    # fetching the same URL independently, every run. Wrapped in
    # RegistryUnreadableError so cli.py can map exactly this failure to one
    # exit code and a clean message, never a traceback (textio.read_text's
    # https-only/timeout/size-cap/redirect checks, and malformed JSON, each
    # raise a plain OSError/ValueError naming the URL).
    try:
        with stages.stage("registry crawl") as crawl_fields:
            catalogs_document = crawl.fetch_catalogs_document(registry_catalogs)
            all_catalogs, collections, crawl_warnings = crawl.crawl(
                registry_parquet, registry_catalogs, catalogs_document=catalogs_document
            )
            crawl_fields["catalogs"] = len(all_catalogs)
            crawl_fields["collections"] = len(collections)
    except (OSError, ValueError) as exc:
        raise RegistryUnreadableError(str(exc)) from exc

    previous_full, previous_check_warnings = checked_previous_full(
        load_previous_full(previous_path)
    )
    previous_tilesets = (previous_full or {}).get("tilesets", {})
    previous_map = previous_ids_mapping(previous_full)

    now_iso = iso_z(now)
    registry_generated = read_registry_generated(catalogs_document)

    async def _run(active_client: httpx.AsyncClient) -> PrepareResult:
        # Shared with apply_overrides below (fix round 1, item 7): the run
        # must have exactly one Limiter, not a second one implicitly
        # constructed for the overrides' own probing.
        limiter = probe_mod.Limiter()
        # Source Cooperative mirror-lookup brief: one lookup (one
        # connections-list fetch, one product fetch per distinct
        # account/product) shared across every probe this run, the same
        # way ``limiter`` is. The operator off-switch
        # (``_sourcecoop_lookup_disabled``) makes this ``None`` -- exactly
        # the pre-feature behaviour, both here and in the must_probe loop
        # below.
        lookup_disabled = _sourcecoop_lookup_disabled()
        mirror_lookup = None if lookup_disabled else sourcecoop_mod.SourceCoopLookup(active_client)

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

        # #36 "Host safety", #39: the mosaic item-href allowlist is derived
        # from the WHOLE crawl, never from the ``--catalog`` subset below --
        # a partial build must publish the same mosaic documents a full one
        # would, and a narrower allowlist would silently drop item hrefs a
        # full run keeps (task-13 brief B1's own "a partial build never
        # degrades what it does publish" rule).
        all_crawled_collections = list(run_collections)
        if catalog_filter is not None:
            run_collections = [c for c in run_collections if c.catalog in catalog_filter]
        candidates = [tileset for collection in run_collections for tileset in collection.tilesets]

        assigned, _ = ids.assign_tileset_ids(candidates, previous_map)
        # stale-archive brief: every candidate is either in must_probe (the
        # unchanged 7-day rule: never probed, previous status not `ok`,
        # probed 7+ days ago, or --full-probe) or, when it would otherwise
        # just be skipped, a freshness-check candidate -- one HEAD compared
        # against its previous record's stored validators, cheaper than a
        # full probe, so a replaced archive is still noticed this run.
        # Deduplicated by href (contracts.md §1: one archive URL can back
        # several collections' tilesets) so a shared archive gets at most
        # one HEAD and never both a HEAD and a redundant full probe.
        must_probe_hrefs: set[str] = set()
        freshness_records: dict[str, Mapping[str, Any]] = {}
        for candidate in candidates:
            previous_record = previous_tilesets.get(assigned[ids.natural_key(candidate)])
            if (
                previous_record is None
                or probe_mod.needs_probe(
                    previous_status=previous_record["status"],
                    previous_last_probed=previous_record["last_probed"],
                    now=now,
                    full_probe=full_probe,
                )
                or (not lookup_disabled and _still_on_source_coop_proxy(previous_record))
            ):
                must_probe_hrefs.add(candidate.href)
            elif not no_freshness_check:
                freshness_records.setdefault(candidate.href, previous_record)

        freshness_candidates = [
            probe_mod.FreshnessItem(
                href=href,
                stored_etag=previous_record.get("etag"),
                stored_last_modified=previous_record.get("last_modified"),
                stored_size=previous_record.get("size"),
            )
            for href, previous_record in freshness_records.items()
            if href not in must_probe_hrefs
        ]

        # task 15b: raster discovery + probing, sharing this run's one
        # ``limiter`` and ``probe_deadline_seconds`` budget with tilesets
        # (fix round 1, item 7's "exactly one Limiter" rule applies here
        # too). Unlike tilesets, every raster candidate is probed every
        # run -- ``rasters.records()`` has no 7-day incremental-skip
        # concept, so inventing one here would just inflate ``fail_count``
        # for every candidate this run didn't bother re-probing.
        raster_candidates, raster_candidate_warnings = _collect_raster_candidates(
            run_collections, denied_hosts=denied_hosts
        )
        with stages.stage("raster probes", candidates=len(raster_candidates)):
            raster_probes = await probe_mod.probe_many_rasters(
                active_client,
                {candidate.href: candidate.kind for candidate in raster_candidates},
                limiter=limiter,
                deadline_seconds=probe_deadline_seconds,
            )

        with stages.stage(
            "tileset probes",
            must_probe=len(must_probe_hrefs),
            freshness=len(freshness_candidates),
        ):
            outcomes, freshness = await probe_mod.probe_with_freshness_checks(
                active_client,
                must_probe=sorted(must_probe_hrefs),
                freshness_candidates=freshness_candidates,
                limiter=limiter,
                deadline_seconds=probe_deadline_seconds,
                mirror_lookup=mirror_lookup,
            )
        source_coop_summary = probe_mod.summarize_source_coop_outcomes(
            outcomes,
            lookup_failures=mirror_lookup.lookup_failures if mirror_lookup is not None else 0,
        )
        result = assemble_manifests(
            all_catalogs=run_catalogs,
            candidates=candidates,
            previous_full=previous_full,
            outcomes=outcomes,
            relevant_catalog_ids=catalog_filter,
            now=now,
            now_iso=now_iso,
            crawl_warnings=[*crawl_warnings, *previous_check_warnings, *sources_warnings],
            registry_generated=registry_generated,
            # task-13 brief B1: ``run_collections``, not the whole crawl.
            # ``PrepareResult.collections`` is what ``styles.build_styles``
            # iterates, so passing the unfiltered list made
            # ``build --catalog x`` fetch and reject every other catalog's
            # ~9,800 styles and write their records into full.json.
            collections=run_collections,
        )
        result = replace(result, freshness=freshness, source_coop=source_coop_summary)

        # task 15b: build full["rasters"] -- carry-forward (sticky ids) via
        # ``previous_full``'s own ``rasters`` the same way tilesets read
        # ``previous_tilesets`` above; collisions checked against the REAL,
        # already-assigned tileset-ID set (contracts.md §18, "both
        # directions": raster-vs-raster AND raster-vs-tileset).
        previous_rasters = (previous_full or {}).get("rasters") or {}
        raster_records, raster_record_warnings = rasters_mod.records(
            raster_candidates, raster_probes, previous_rasters, now=now_iso
        )
        if catalog_filter is not None:
            # task-13 brief B1's rule, applied to rasters: a ``--catalog``
            # run never crawls another catalog's collections, so its
            # raster candidates never appear above either -- carry every
            # other catalog's previous raster record forward unchanged,
            # exactly as tilesets/styles already do, rather than silently
            # dropping it from this run's full.json.
            for rid, previous_record in previous_rasters.items():
                if (
                    isinstance(previous_record, Mapping)
                    and previous_record.get("catalog") not in catalog_filter
                ):
                    raster_records.setdefault(rid, dict(previous_record))
        collection_by_key = {(c.catalog, c.id): c for c in run_collections}
        raster_mosaic_warnings: list[str] = []
        # #36 "Host safety": a mosaic's item hrefs come from third-party
        # parquet no admin reads, so they are restricted to the hosts the
        # registry's own catalog entries already use, plus whatever
        # ``overrides.yaml``'s ``mosaic_hosts`` adds -- an ALLOWlist,
        # alongside (never instead of) ``deny.yaml``'s denylist.
        #
        # Both arguments are the WHOLE crawl, never the ``--catalog``
        # subset (review of #39, finding 2). ``run_collections`` is
        # narrowed by ``catalog_filter`` above, so the allowlist reads the
        # ``all_crawled_collections`` snapshot taken before that;
        # ``run_catalogs`` needs no snapshot, and that is an invariant
        # worth stating rather than a coincidence: it is assigned exactly
        # twice in this function -- the registry crawl's own
        # ``all_catalogs``, then ``merge_sources``' ``all_catalogs``
        # (registry + ``sources/extra``, with ``deny.yaml``'s catalogs
        # removed, which SHOULD narrow this allowlist) -- and
        # ``catalog_filter`` is never applied to it, here or anywhere
        # below. Keep it that way: filtering it would make a partial build
        # refuse item hrefs a full build keeps.
        allowed_item_hosts = mosaics_mod.item_host_allowlist(
            run_catalogs,
            all_crawled_collections,
            extra_hosts=sources_overrides.mosaic_hosts,
        )
        mosaic_probe_hrefs_by_id = _attach_raster_mosaics(
            raster_records,
            run_collections=run_collections,
            raster_overrides=sources_overrides.rasters,
            previous_rasters=previous_rasters,
            now=now_iso,
            warnings=raster_mosaic_warnings,
            denied_hosts=denied_hosts,
            allowed_item_hosts=allowed_item_hosts,
        )
        # #36 G2b/G3: one ranged header read per mosaic for the one item
        # COG that stands in for the whole mosaic in the preset ladder,
        # and one for the collection's own overview COG (the
        # below-minzoom fallback dataset, whose band count decides which
        # preset it renders with). Neither can join the raster probe
        # batch above -- the mosaic document naming the representative
        # href does not exist until ``_attach_raster_mosaics`` has run --
        # so they share one batch, on the same ``limiter`` and
        # wall-clock budget as every other probe this run (fix round 1,
        # item 7's "exactly one Limiter" rule).
        #
        # An href this run ALREADY probed as a collection-level raster
        # candidate is never re-probed here, and never overwrites that
        # result below (review of #39, finding 3): the batch's ``"cog"``
        # kind is a hardcoded assumption about an item asset, so letting
        # it replace a real ``zarr`` probe of the same href would both
        # cost a redundant request and downgrade what the ladder sees.
        mosaic_probe_hrefs = sorted(mosaic_probe_hrefs_by_id.hrefs() - set(raster_probes))
        mosaic_probes: dict[
            str, probe_mod.CogProbe | probe_mod.ZarrProbe | probe_mod.ProbeFailure
        ] = {}
        if mosaic_probe_hrefs:
            with stages.stage("mosaic probes", hrefs=len(mosaic_probe_hrefs)):
                mosaic_probes = await probe_mod.probe_many_rasters(
                    active_client,
                    {href: "cog" for href in mosaic_probe_hrefs},
                    limiter=limiter,
                    deadline_seconds=probe_deadline_seconds,
                )
        # raster_probes last: a collection-level probe of the same href
        # always wins over the mosaic batch's own (finding 3). A
        # collection's overview COG is routinely ALSO its own ordinary
        # raster candidate (``copernicus-dem``/``glc-fcs30d``/
        # ``gwl-fcs30d`` all serve one as a ``kind: "cog"`` record), so
        # for #36 G3 that is the common case, not a corner: the overview
        # is probed once per run however many records read it.
        all_raster_probes = {**mosaic_probes, **raster_probes}
        raster_preset_warnings: list[str] = []
        _attach_mosaic_overviews(
            raster_records,
            probe_hrefs=mosaic_probe_hrefs_by_id,
            raster_probes=all_raster_probes,
            warnings=raster_mosaic_warnings,
        )
        _attach_raster_presets(
            raster_records,
            collection_by_key=collection_by_key,
            raster_probes=all_raster_probes,
            raster_overrides=sources_overrides.rasters,
            warnings=raster_preset_warnings,
            mosaic_representatives=mosaic_probe_hrefs_by_id.representatives,
        )
        # The first point at which a record's time axis AND its preset ids
        # are both known, which is why the step/preset collision check
        # cannot live where either is set (see the function itself).
        _refuse_colliding_step_axes(raster_records, warnings=raster_preset_warnings)
        tileset_ids = set(result.full.get("tilesets") or {})
        excluded_raster_ids, collision_warnings = rasters_mod.collisions(
            raster_records, tileset_ids
        )
        for excluded_id in excluded_raster_ids:
            raster_records.pop(excluded_id, None)
        # Ruling R14: a record whose COMPACT form would blow
        # ``MAX_RASTER_RECORD_BYTES`` loses steps from the oldest end here,
        # on the FULL record -- before full.json, TileJSON, WMTS and OGC are
        # all written from it -- rather than being skipped from
        # manifest/raster.json alone while those four go on advertising it.
        #
        # Imported HERE, not at module scope: ``styles`` imports this
        # module and ``documents`` imports ``styles``, so a top-level
        # ``from . import documents`` closes that loop and breaks every
        # import of ``basemaps``.
        from . import documents as documents_mod

        raster_trim_warnings: list[str] = []
        documents_mod.trim_raster_time_axes(raster_records, warnings=raster_trim_warnings)
        # After the collision pop, not before (review of this PR, finding
        # 2): a record Task 3's collision detector removes is not written
        # either, so counting it as written while it is on its way out
        # would hide the one gap this log exists to show.
        log_raster_record_invariant(raster_records)
        result = replace(
            result,
            full={**result.full, "rasters": raster_records},
            warnings=[
                *result.warnings,
                *raster_candidate_warnings,
                *raster_record_warnings,
                *raster_mosaic_warnings,
                *raster_preset_warnings,
                *raster_trim_warnings,
                *collision_warnings,
            ],
        )

        if sources_overrides.tilesets:
            new_full, new_gateway, override_warnings = await sources_mod.apply_overrides(
                result.full,
                result.gateway,
                sources_overrides,
                client=active_client,
                limiter=limiter,
                denied_hosts=denied_hosts,
                mirror_lookup=mirror_lookup,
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
