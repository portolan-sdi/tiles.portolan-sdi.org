"""``portolan-tiles-sync`` command-line entry point.

Task 4 adds the ``build`` command; later tasks add more. ``build`` writes a
directory tree whose relative paths equal site-bucket keys (contracts.md §2):
``manifest/full.json``, ``manifest/gateway.json``, and (task 8, unless
``--skip-basemaps``) the basemap TileJSON documents and the committed
``basemaps/styles/*.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import httpx
from botocore.config import Config as BotoConfig

from . import basemaps as basemaps_mod
from . import documents as documents_mod
from . import guard, manifest, siteio, stages
from . import pages as pages_mod
from . import probe as probe_mod
from . import publish as publish_mod
from . import regionprobe as regionprobe_mod
from . import routing as routing_mod
from . import routing_table as routing_table_mod
from . import sources as sources_mod
from . import styles as styles_mod
from . import thumbnails as thumbnails_mod
from . import usagestats as usagestats_mod

logger = logging.getLogger(__name__)

DEFAULT_SOURCES_DIR = Path("sources")

DEFAULT_REGISTRY_PARQUET = "https://registry.portolan-sdi.org/v0.1/collections.parquet"
DEFAULT_REGISTRY_CATALOGS = "https://registry.portolan-sdi.org/v0.1/catalogs.json"
DEFAULT_BASEMAPS_CONFIG = Path("sources/basemaps.yaml")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="portolan-tiles-sync")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser(
        "build", help="Probe PMTiles archives and write manifest/full.json + manifest/gateway.json"
    )
    build.add_argument("--out", required=True, type=Path, help="Site directory to write into")
    build.add_argument(
        "--registry-parquet", dest="registry_parquet", default=DEFAULT_REGISTRY_PARQUET
    )
    build.add_argument(
        "--registry-catalogs", dest="registry_catalogs", default=DEFAULT_REGISTRY_CATALOGS
    )
    build.add_argument("--previous", type=Path, default=None, help="Previous manifest/full.json")
    build.add_argument(
        "--catalog",
        dest="catalogs",
        action="append",
        default=None,
        help="Limit the run to this catalog (repeatable; for development)",
    )
    build.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Empty --out before building. Only allowed when it is empty or holds a "
            "previous build (a manifest/full.json); refuses anything else."
        ),
    )
    build.add_argument("--full-probe", dest="full_probe", action="store_true")
    build.add_argument(
        "--no-freshness-check",
        dest="no_freshness_check",
        action="store_true",
        help=(
            "Restore pre-freshness-check behaviour: an archive the 7-day "
            "incremental rule would skip is carried forward with no HEAD "
            "request at all (for emergencies and tests)."
        ),
    )
    build.add_argument("--force", action="store_true")
    build.add_argument(
        "--skip-styles",
        dest="skip_styles",
        action="store_true",
        help="Skip style resolution (for tests and development)",
    )
    build.add_argument(
        "--skip-thumbnails",
        dest="skip_thumbnails",
        action="store_true",
        help="Skip collection-thumbnail mirroring (for tests and development)",
    )
    build.add_argument(
        "--skip-pages",
        dest="skip_pages",
        action="store_true",
        help="Skip HTML page generation (for tests and development)",
    )
    build.add_argument(
        "--probe-deadline",
        dest="probe_deadline_seconds",
        type=float,
        default=probe_mod.DEFAULT_PROBE_DEADLINE_SECONDS,
    )
    build.add_argument(
        "--basemaps-config",
        dest="basemaps_config",
        type=Path,
        default=DEFAULT_BASEMAPS_CONFIG,
        help="Admin allowlist for the service's own basemaps (sources/basemaps.yaml)",
    )
    build.add_argument(
        "--skip-basemaps",
        dest="skip_basemaps",
        action="store_true",
        help="Skip resolving the service's own vector basemaps (for tests; no network)",
    )
    build.add_argument(
        "--skip-compat",
        dest="skip_compat",
        action="store_true",
        help=(
            "Skip generating the WMTS and OGC API - Tiles documents "
            "(for tests and development)"
        ),
    )
    build.add_argument(
        "--skip-raster",
        dest="skip_raster",
        action="store_true",
        help=(
            "Skip generating manifest/raster.json and every per-preset raster "
            "TileJSON (for tests and development); mirrors --skip-compat exactly"
        ),
    )
    build.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_DIR,
        help="Admin allowlist directory (task 7); a missing directory is not an error",
    )
    build.add_argument(
        "--gateway-regions",
        dest="gateway_regions",
        default=None,
        help=(
            "Comma-separated gatewayRegions list, home region first "
            "(e.g. us-west-2,eu-central-1). Unset (the default): the region-probe "
            "routing step is skipped entirely -- no gateway_routing in full.json, "
            "no manifest/routing.json."
        ),
    )
    build.add_argument(
        "--skip-routing",
        dest="skip_routing",
        action="store_true",
        help="Skip the region-probe routing step even if --gateway-regions is set",
    )

    validate_sources = subparsers.add_parser(
        "validate-sources",
        help="Validate sources/ (schema + ID rules) and optionally probe its URLs",
    )
    validate_sources.add_argument("--sources", type=Path, default=DEFAULT_SOURCES_DIR)
    validate_sources.add_argument(
        "--probe",
        action="store_true",
        help="Also print a reachability report for every href/catalog_url in sources/",
    )

    publish = subparsers.add_parser(
        "publish",
        help="Upload the built site tree to the site bucket and invalidate CloudFront",
    )
    publish.add_argument("--site", required=True, type=Path, help="Built site directory to publish")
    publish.add_argument("--bucket", required=True, help="Site bucket name")
    publish.add_argument("--distribution", default=None, help="CloudFront distribution ID")
    publish.add_argument("--dry-run", dest="dry_run", action="store_true")
    publish.add_argument("--delete", action="store_true")
    publish.add_argument("--force", action="store_true")
    publish.add_argument(
        "--allow-partial",
        dest="allow_partial",
        action="store_true",
        help=(
            "Publish a tree whose manifest/full.json says 'partial', or that is "
            "missing one of the documents a client needs. Never combines with "
            "--delete: a partial tree must not delete what it does not contain."
        ),
    )
    publish.add_argument(
        "--kvs-arn",
        dest="kvs_arn",
        default=None,
        help=(
            "ARN of the CloudFront KeyValueStore to publish manifest/routing.json "
            "into (multi-region gateway plan, Task 10). Unset (the default): the "
            "routing-table publish step is skipped entirely. Run only after the "
            "site publish above has already exited 0; this step's own failure "
            "never changes that exit code (contracts.md §11/§12, spec D2/D5)."
        ),
    )
    publish.add_argument(
        "--force-routing",
        dest="force_routing",
        action="store_true",
        help=(
            "Override the routing table's refusal to delete more than half of "
            "its entries in one run (fix round 1, I1). Independent of --force, "
            "which only governs the site publish's own object-delete guard -- "
            "the two guard unrelated things and never affect each other."
        ),
    )

    stats = subparsers.add_parser(
        "stats",
        help=(
            "Aggregate CloudFront access logs into stats/ documents and "
            "publish them to the site bucket (usage-stats spec)"
        ),
    )
    stats.add_argument(
        "--log-bucket", required=True, help="S3 bucket holding CloudFront standard access logs"
    )
    stats.add_argument(
        "--bucket", required=True, help="Site bucket to publish stats/ documents into"
    )
    stats.add_argument(
        "--distribution",
        default=None,
        help="CloudFront distribution ID (optional; invalidates /stats/* when stats change)",
    )
    stats.add_argument(
        "--log-prefix", dest="log_prefix", default=usagestats_mod.DEFAULT_LOG_PREFIX
    )
    stats.add_argument(
        "--retention-days",
        dest="retention_days",
        type=int,
        default=usagestats_mod.RETENTION_DAYS,
    )
    stats.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help=(
            "Path to a locally-built manifest/full.json (e.g. build/site/manifest/full.json, "
            "same job as this run's build step). Its tileset ids bound the known-tileset-id "
            "filter (review finding 1): a vector-tile request whose id is not in this set "
            "still counts toward summary totals but never gets its own stats/datasets.json "
            "row or map.json cell attribution. Omit to disable filtering."
        ),
    )

    return parser


def _summarize(result: manifest.PrepareResult, *, routing_line: str | None = None) -> str:
    lines = ["Tileset status counts:"]
    for status in manifest.STATUSES:
        count = result.status_counts.get(status, 0)
        if count:
            lines.append(f"  {status}: {count}")
    breaker = result.breaker
    lines.append(
        f"Circuit breaker: changed_or_removed={breaker.changed_or_removed} "
        f"removed={breaker.removed} threshold={breaker.threshold:.0f} tripped={breaker.tripped}"
    )
    freshness = result.freshness
    lines.append(
        f"Freshness checks: unchanged={freshness.unchanged} changed={freshness.changed} "
        f"inconclusive_or_failed={freshness.inconclusive_or_failed} "
        f"not_completed_before_deadline={freshness.not_completed}"
    )
    # Source Cooperative mirror-lookup brief, item 4: counts only -- never
    # an exception message, response body, or anything else from the API.
    source_coop = result.source_coop
    lines.append(
        f"Source Cooperative direct reads: api={source_coop.api} "
        f"legacy_guess={source_coop.legacy_guess} proxy={source_coop.proxy} "
        f"lookup_failures={source_coop.lookup_failures}"
    )
    # Review fix round 1, minor 2: the routing step's own summary line,
    # right after Freshness checks -- same spot, same key=value style.
    if routing_line is not None:
        lines.append(routing_line)
    if result.warnings:
        lines.append(f"Warnings ({len(result.warnings)}):")
        lines.extend(f"  - {warning}" for warning in result.warnings)
    return "\n".join(lines)


def _copy_basemap_styles(
    out: Path,
    *,
    styles_dir: Path = basemaps_mod.DEFAULT_STYLES_DIR,
    warnings: list[str] | None = None,
    skipped: list[str] | None = None,
) -> list[str]:
    """Copy the committed ``basemaps/styles/*.json`` into the build output
    (contracts.md §2 ``/basemaps/styles/{name}.json``). Unconditional: these
    are static, checked-in documents, never derived from a probe, so they are
    copied whether or not ``--skip-basemaps``/the basemap resolution ran.

    Every byte goes through ``siteio.write_site_file`` (fix round 5, ruling
    B): it is the one writer allowed to put bytes into the output tree, so a
    committed style whose filename would traverse out of ``basemaps/styles/``
    is refused there rather than copied by ``shutil``.

    Returns the site-bucket keys actually written, so the caller can add
    them to ``write_written`` (review D3): without this, these keys counted
    toward neither side of contracts.md §6's 1%-skipped-keys denominator
    (``intended_total``), silently understating it.
    """
    if not styles_dir.is_dir():
        return []
    collected = warnings if warnings is not None else []
    collected_skipped = skipped if skipped is not None else []
    written: list[str] = []
    counts: dict[str, int] = {}
    for style_path in sorted(styles_dir.glob("*.json")):
        # contracts.md §8: a committed style whose filename the writer
        # refuses costs that one file, not the run.
        key = f"basemaps/styles/{style_path.name}"
        with guard.item_guard(
            "basemap style file",
            style_path.name,
            collected,
            skipped=collected_skipped,
            key=key,
            counts=counts,
        ):
            siteio.write_site_file(out, key, style_path.read_bytes())
            written.append(key)
    guard.finish_counts(counts, collected)
    return written


def _copy_basemap_tokenmaps(
    out: Path,
    *,
    tokenmaps_dir: Path = pages_mod.DEFAULT_TOKENMAPS_DIR,
    warnings: list[str] | None = None,
    skipped: list[str] | None = None,
) -> list[str]:
    """Copy the committed ``basemaps/tokenmaps/*.json`` into the build output
    as ``assets/tokenmap-{name}.json`` -- the map ``/basemaps/customize/``
    fetches to learn where in a style document each of its ~80 colour tokens
    actually lands (``pages.TOKENMAP_ASSET_TEMPLATE``).

    FLAT, and prefixed, on purpose: ``edge/viewer-request.js``'s
    ``routeAssets`` serves ``/assets/{file}`` for SINGLE-segment names only,
    so an ``assets/tokenmaps/{name}.json`` would 404 in production however
    correct it looked in the local tree.

    Same contract as ``_copy_basemap_styles`` otherwise: unconditional (these
    are static, checked-in documents, never derived from a probe), every byte
    through ``siteio.write_site_file``, and one file's failure costs that file
    rather than the run. A filename that is not a plain
    ``[A-Za-z0-9._-]`` stem is skipped with a warning rather than crashing the
    build or being rewritten into something safe-looking: it would become a
    served path, and there is no safe way to serve a name like that.
    """
    if not tokenmaps_dir.is_dir():
        return []
    collected = warnings if warnings is not None else []
    collected_skipped = skipped if skipped is not None else []
    written: list[str] = []
    counts: dict[str, int] = {}
    for token_path in sorted(tokenmaps_dir.glob("*.json")):
        stem = token_path.stem
        if not pages_mod.BASEMAP_STYLE_NAME_RE.fullmatch(stem):
            collected.append(
                f"basemap token map {token_path.name!r} does not have a route-safe "
                "style name as its filename stem; it is not copied, so "
                "/basemaps/customize/ will fall back to colour editing being "
                "unavailable for that style"
            )
            continue
        key = pages_mod.TOKENMAP_ASSET_TEMPLATE.format(name=stem).lstrip("/")
        with guard.item_guard(
            "basemap token map file",
            token_path.name,
            collected,
            skipped=collected_skipped,
            key=key,
            counts=counts,
        ):
            siteio.write_site_file(out, key, token_path.read_bytes())
            written.append(key)
    guard.finish_counts(counts, collected)
    return written


def _summarize_styles(styles: dict) -> str | None:
    """A ``Style status counts:`` block, or ``None`` when there is nothing
    to report (fix round 1: never print an empty header)."""
    if not styles:
        return None
    counts: dict[str, int] = {}
    for record in styles.values():
        counts[record["result"]] = counts.get(record["result"], 0) + 1
    lines = ["Style status counts:"]
    for status in ("ok", "ok_with_notes", "rejected"):
        count = counts.get(status, 0)
        if count:
            lines.append(f"  {status}: {count}")
    return "\n".join(lines)


def _prepare_out_dir(out: Path, *, overwrite: bool) -> str | None:
    """Make ``out`` fit to build into, or say why it is not (contracts.md §6).

    An empty or missing directory is fine. A non-empty one is refused: its
    stale files would mix with this run's, and the tree ``publish`` then
    sees would describe a site that was never built in one piece.
    ``--overwrite`` empties it, but only when it holds a previous build of
    this job -- so pointing ``--out`` at a home directory by mistake
    deletes nothing.

    Returns ``None`` when the directory is ready, else the message to print.
    """
    if siteio.is_empty(out):
        return None
    if not overwrite:
        return (
            f"refusing to build into {out}: it is not empty. A build must produce a "
            "complete tree, and stale files from a previous run would be published "
            "alongside this one's. Remove it, point --out somewhere else, or pass "
            "--overwrite to empty it (which only works on a previous build)."
        )
    if not siteio.looks_like_a_previous_build(out):
        return (
            f"refusing to empty {out}: it is not empty and does not look like a "
            f"previous build (no {siteio.PREVIOUS_BUILD_MARKER}). --overwrite only "
            "empties a directory this job wrote."
        )
    try:
        siteio.empty_site_dir(out)
    except (OSError, ValueError) as exc:
        return f"could not empty {out}: {exc}"
    return None


def _parse_gateway_regions(value: str | None) -> list[str]:
    """``--gateway-regions us-west-2,eu-central-1`` -> ``["us-west-2",
    "eu-central-1"]``, home region first. ``None``, empty, or all-blank ->
    ``[]`` -- the routing step is off (default: unset)."""
    if not value:
        return []
    return [region.strip() for region in value.split(",") if region.strip()]


#: Review fix round 1, I1: regions are invoked sequentially (never in
#: parallel, the plan's own constraint), so a hung region must not be able
#: to stall the build for minutes on the SDK's own defaults. Final fix
#: wave, I1: ``regionprobe.probe_regions`` now sends an explicit
#: ``deadline_ms`` of 25000 on every invoke (``regionprobe.PROBE_DEADLINE_MS``,
#: the top of contracts.md §10's clamp range); ``read_timeout=40`` stays
#: comfortably above that (plus margin) so a slow-but-answering invocation
#: is not cut off client-side before the Lambda itself would give up,
#: while ``connect_timeout=5`` and a bounded retry count still bound a
#: hung TCP/TLS handshake. The relation between the two is asserted in
#: ``test_cli_routing.py::test_lambda_client_read_timeout_exceeds_the_probe_deadline_with_margin``
#: so they cannot silently drift apart.
_LAMBDA_CLIENT_CONFIG = BotoConfig(
    connect_timeout=5,
    read_timeout=40,
    retries={"max_attempts": 2, "mode": "standard"},
)


def _lambda_client_factory(region: str) -> Any:
    """Build the region-scoped Lambda client ``regionprobe.probe_regions``
    invokes (contracts.md §10) -- the one AWS call the routing step makes,
    following the same pattern as ``publish``'s ``boto3.client("s3")``/
    ``boto3.client("cloudfront")``. Tests monkeypatch this function
    directly (the CLI's injection seam) instead of touching AWS."""
    return boto3.client("lambda", region_name=region, config=_LAMBDA_CLIENT_CONFIG)


class _RoutingStepFailed(Exception):
    """Raised internally within ``_apply_gateway_routing`` when there is
    nothing this run can decide from: no region reported a usable
    measurement, or no storage group had one anywhere. Caught by that
    function's own carry-forward path -- the same path any other exception
    raised during the step takes (Review Focus 5 / plan Global Constraints:
    a probe failure never fails the build and never loses an assignment)."""


#: Review fix round 1, minor 2: a fixed, greppable marker logged
#: alongside the exception's own class whenever the routing step's
#: catch-all fires, so an operator (or an alert on this string) can tell a
#: genuinely expected operational failure (``_RoutingStepFailed`` -- no
#: region reported, or an AccessDenied) apart from an unexpected one (any
#: other exception class, almost certainly a bug) without either one ever
#: failing the build.
_ROUTING_STEP_FAILURE_MARKER = "GATEWAY_ROUTING_STEP_FAILED"


def _routing_summary_line(
    *,
    regions_reported: int,
    regions_total: int,
    groups: int,
    moved: int,
    pending: int,
    carried_forward: bool,
) -> str:
    """The one-line build summary for the routing step (Review fix round 1,
    minor 2), in the same ``key=value`` style as the existing ``Freshness
    checks: …`` line: ``carried_forward=yes`` means this run could not
    measure at all (a failure, an AccessDenied, or a partial build) and
    republished the previous assignment unchanged instead."""
    return (
        f"Gateway routing: regions_reported={regions_reported}/{regions_total} "
        f"groups={groups} moved={moved} pending={pending} "
        f"carried_forward={'yes' if carried_forward else 'no'}"
    )


def _pending_count(groups: Mapping[str, Mapping[str, Any]]) -> int:
    """How many carried-forward groups have a ``pending_region`` set."""
    return sum(1 for record in groups.values() if record.get("pending_region") is not None)


def _carried_forward_routing(
    previous_full: Mapping[str, Any] | None, *, regions: Sequence[str]
) -> tuple[dict[str, Any], dict[str, routing_mod.GroupAssignment]]:
    """The ``gateway_routing`` state and per-group assignments to publish
    when this run's routing step failed outright: the previous run's
    groups, unchanged -- never rebuilt from this run's (failed or absent)
    measurement. ``({"schema": 1, "measured": "", "regions": [...],
    "groups": {}}, {})`` when there is no previous state to carry at all
    (e.g. the very first run)."""
    previous_groups, _warnings = routing_mod.previous_routing_groups(previous_full)
    section = (previous_full or {}).get("gateway_routing")
    measured = ""
    if isinstance(section, Mapping) and isinstance(section.get("measured"), str):
        measured = section["measured"]
    state = {
        "schema": 1,
        "measured": measured,
        "regions": list(regions),
        "groups": previous_groups,
    }
    assignments = {
        group: routing_mod.GroupAssignment(
            region=record["region"],
            pending_region=record["pending_region"],
            pending_runs=record["pending_runs"],
            reason=record["reason"],
        )
        for group, record in previous_groups.items()
    }
    return state, assignments


def _write_carried_forward_routing(
    *,
    result: manifest.PrepareResult,
    out: Path,
    now_iso: str,
    regions: Sequence[str],
    warnings: list[str],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Carry the previous ``gateway_routing`` forward into ``result.full``
    unchanged, and regenerate ``manifest/routing.json`` from those carried
    assignments against the CURRENT gateway's keys (so a tileset added or
    removed since the carried state was measured is reflected in the
    table, even though no new measurement happened). Shared by a partial
    run (which never measures at all) and a measuring run whose step
    failed outright (Review Focus 5) -- the outcome is the same either
    way: nothing new was decided, so nothing changes. Returns
    ``(gateway_routing state, desired routing.json keys)``.
    """
    home_region = regions[0]
    carried_state, carried_assignments = _carried_forward_routing(
        result.previous_full, regions=regions
    )
    manifest.set_gateway_routing(result.full, carried_state)
    keys_by_group = routing_mod.gateway_keys_by_group(result.gateway)
    desired, collision_warnings = routing_mod.desired_routing_keys(
        keys_by_group=keys_by_group, assignments=carried_assignments, home_region=home_region
    )
    warnings.extend(collision_warnings)
    document = routing_mod.routing_document(desired, generated_iso=now_iso)
    with guard.item_guard("gateway routing document", "manifest/routing.json", warnings):
        siteio.write_json(out, "manifest/routing.json", document)
    return carried_state, desired


def _apply_gateway_routing(
    *,
    result: manifest.PrepareResult,
    out: Path,
    now_iso: str,
    regions: Sequence[str],
    client_factory: Callable[[str], Any],
    warnings: list[str],
) -> str:
    """Measure every configured region, decide each storage group's
    assignment, and write ``gateway_routing`` into ``result.full`` plus
    ``manifest/routing.json`` into the output tree (contracts.md §6/§11/
    §12, spec D4, multi-region gateway plan Task 9).

    Never raises and never affects anything else this run writes (Review
    Focus 5 / plan Global Constraints: "the site publish is never
    affected"). Any failure of the whole step -- an exception anywhere
    below (including an AccessDenied from a role not yet permitted to
    invoke the probes -- indistinguishable here from any other region
    failure), no region reporting a usable measurement, or no storage
    group having one -- carries the previous ``gateway_routing`` forward
    unchanged (``_write_carried_forward_routing``) with one warning, and
    the run's exit code is unaffected either way. Returns the one summary
    line to print.
    """
    home_region = regions[0]
    previous_groups, previous_warnings = routing_mod.previous_routing_groups(result.previous_full)
    warnings.extend(previous_warnings)
    #: Captured as soon as the probe actually runs, so the summary line in
    #: the except branch below still reflects real transport-level
    #: reporting even when the step ultimately fails for a different
    #: reason (e.g. every group under-covered) -- 0 when probing never
    #: got that far at all.
    regions_reported_count = 0

    try:
        members_by_group = routing_mod.group_members(result.gateway)
        keys_by_group = routing_mod.gateway_keys_by_group(result.gateway)

        probe_result = regionprobe_mod.probe_regions(
            members_by_group=members_by_group,
            regions=regions,
            client_factory=client_factory,
        )
        regions_reported_count = len(probe_result.regions_reported)
        warnings.extend(probe_result.warnings)

        # A catalog with nothing to route yet is a trivial success, not a
        # failure: only raise when there WAS something to measure and this
        # run could not measure it.
        if members_by_group and not probe_result.regions_reported:
            raise _RoutingStepFailed("no region reported a usable measurement this run")
        if members_by_group and not probe_result.medians_by_group:
            raise _RoutingStepFailed(
                "no storage group had a usable measurement from any region this run"
            )

        assignments = {
            group: routing_mod.assign_group(
                medians=probe_result.medians_by_group.get(group, {}),
                previous=previous_groups.get(group),
                home_region=home_region,
                configured_regions=regions,
            )
            for group in members_by_group
        }

        state = routing_mod.routing_state(
            assignments=assignments,
            medians_by_group=probe_result.medians_by_group,
            keys_by_group=keys_by_group,
            samples_by_group=probe_result.samples_by_group,
            regions=regions,
            measured_iso=now_iso,
        )
        desired, collision_warnings = routing_mod.desired_routing_keys(
            keys_by_group=keys_by_group, assignments=assignments, home_region=home_region
        )
        warnings.extend(collision_warnings)
        warnings.extend(routing_mod.routing_size_warnings(desired))

        manifest.set_gateway_routing(result.full, state)
        document = routing_mod.routing_document(desired, generated_iso=now_iso)
        with guard.item_guard("gateway routing document", "manifest/routing.json", warnings):
            siteio.write_json(out, "manifest/routing.json", document)

        moved = sum(
            1
            for group, assignment in assignments.items()
            if group in previous_groups and previous_groups[group]["region"] != assignment.region
        )
        pending = sum(
            1 for assignment in assignments.values() if assignment.pending_region is not None
        )
        return _routing_summary_line(
            regions_reported=regions_reported_count,
            regions_total=len(regions),
            groups=len(assignments),
            moved=moved,
            pending=pending,
            carried_forward=False,
        )
    except Exception as exc:  # noqa: BLE001 - a routing failure must never fail the build
        # Review fix round 1, minor 2 / round 2: a fixed marker plus the
        # exception's own class (never its message or a traceback -- both
        # are public: this warning reaches manifest/full.json and a CI
        # workflow log, and a botocore ClientError's message routinely
        # carries the account id, role ARN and function ARN), so an
        # operator (or an alert on this string) can still tell an expected
        # operational failure (_RoutingStepFailed) apart from an
        # unexpected one, without either one ever failing the build or
        # leaking account-specific detail. ``logger.error`` (not
        # ``.exception``) deliberately omits the traceback.
        logger.error("%s exc_type=%s", _ROUTING_STEP_FAILURE_MARKER, type(exc).__name__)
        warnings.append(
            "gateway_routing: routing step failed this run "
            f"({regionprobe_mod.describe_exception_safely(exc)}); carrying the previous "
            "assignment forward for every group"
        )
        carried_state, desired = _write_carried_forward_routing(
            result=result, out=out, now_iso=now_iso, regions=regions, warnings=warnings
        )
        return _routing_summary_line(
            regions_reported=regions_reported_count,
            regions_total=len(regions),
            groups=len(carried_state["groups"]),
            moved=0,
            pending=_pending_count(carried_state["groups"]),
            carried_forward=True,
        )


async def _run_build(args: argparse.Namespace) -> int:
    message = _prepare_out_dir(args.out, overwrite=args.overwrite)
    if message is not None:
        print(message)
        # contracts.md §6 / fix round 2, M4: exit 6 is "output directory not
        # empty", distinct from exit 2 (circuit breaker tripped) -- the two
        # used to share code 2, so sync.yml's step summary could not tell
        # them apart.
        return 6

    now = datetime.now(UTC)
    # contracts.md §3/§6/§8: the '…Z' whole-second form (task-13 D5).
    now_iso = manifest.iso_z(now)
    catalog_filter = set(args.catalogs) if args.catalogs else None
    gateway_regions = _parse_gateway_regions(args.gateway_regions)
    basemaps_result: basemaps_mod.BasemapsResult

    # Build order (fix round 5, ruling D): prepare manifests (registry +
    # sources) -> basemaps -> styles -> write manifests -> documents ->
    # pages. basemaps runs before styles and before anything is written,
    # because full.json's ``basemaps`` section is what documents.py and
    # pages.py read for the landing page's basemap links.
    async with httpx.AsyncClient(follow_redirects=False) as client:
        try:
            with stages.stage("prepare manifests"):
                result = await manifest.prepare_manifests(
                    registry_parquet=args.registry_parquet,
                    registry_catalogs=args.registry_catalogs,
                    previous_path=args.previous,
                    catalog_filter=catalog_filter,
                    full_probe=args.full_probe,
                    probe_deadline_seconds=args.probe_deadline_seconds,
                    now=now,
                    client=client,
                    sources_dir=args.sources,
                    no_freshness_check=args.no_freshness_check,
                )
        except manifest.UnusablePreviousManifestError as exc:
            # contracts.md §6 / fix round 2, M3: a previous manifest that
            # cannot be parsed, or whose root is not an object, is a clean
            # error -- never treated as "no previous manifest" (which would
            # silently discard every sticky ID and retired_ids reservation).
            # Nothing has been written to --out at this point.
            print(f"Previous manifest unusable: {exc}")
            print(
                "Nothing was written. Fix or remove the --previous manifest and "
                "try again; it is never treated as absent."
            )
            return 3
        except manifest.RegistryUnreadableError as exc:
            # review I2: textio.read_text's https-only, timeout, size-cap
            # and redirect checks, or a malformed catalogs.json, raise this
            # (naming the URL). One clear line and a non-zero exit, never a
            # traceback. Nothing has been written to --out at this point.
            print(f"Registry could not be read: {exc}")
            return 1
        # PR #19 review, finding 2: a sync-time hard check, independent of
        # (and in addition to) ids.py's own guard against ever ASSIGNING
        # one of these -- a tileset ID reaching here with a version-token-
        # shaped final segment would make the gateway's versioned-route
        # disambiguation (contracts.md §2) structurally ambiguous. Checked
        # before anything at all is written to --out, so a bad manifest
        # never gets even a partial build on disk.
        bad_ids = manifest.version_shaped_tileset_ids(result.gateway)
        if bad_ids:
            print(
                "Refusing to build: "
                f"{len(bad_ids)} tileset id(s) have a version-shaped final "
                f"segment (matches ^[0-9a-f]{{12}}$), which would make the "
                "gateway's versioned-route disambiguation ambiguous: "
                + ", ".join(bad_ids)
            )
            print("Nothing was written. This is a bug in ID assignment; fix it and rebuild.")
            return 7
        # The previous manifest this run already loaded (fix round 1, item
        # 11 of task 6): never read from disk a second time.
        previous_full = result.previous_full
        if not args.skip_basemaps:
            config, config_errors = basemaps_mod.load_basemaps_config_guarded(
                args.basemaps_config
            )
            if config_errors:
                # A malformed admin allowlist must not change what is
                # published: the previous basemaps are carried forward
                # untouched and every error is a run warning, never a
                # traceback and never an aborted build.
                basemaps_result = basemaps_mod.carry_forward_basemaps(
                    previous_full, warnings=config_errors
                )
            else:
                basemaps_result = await basemaps_mod.resolve_basemaps(
                    config, previous_full=previous_full, client=client, now_iso=now_iso
                )
        else:
            # --skip-basemaps only skips the network-touching resolution
            # step (loading sources/basemaps.yaml and probing): whatever
            # basemaps a previous manifest already published must still be
            # carried forward, not erased, so a skip run never regresses
            # the live site (review finding).
            basemaps_result = basemaps_mod.carry_forward_basemaps(previous_full)

        manifest.set_basemaps(result.full, basemaps_result.full_basemaps)
        manifest.set_gateway_basemaps(result.gateway, basemaps_result.gateway_basemaps)
        # result.warnings is the very list already aliased into
        # result.full["warnings"] (manifest.assemble_manifests builds it
        # that way); extending it here surfaces basemap warnings in both
        # the printed summary below and the written full.json.
        result.warnings.extend(basemaps_result.warnings)

        # contracts.md §6 / task-13 brief B2: the manifest says so itself
        # when the run was limited or incomplete on purpose, and ``publish``
        # refuses such a tree unless ``--allow-partial`` is given.
        manifest.mark_partial(
            result.full,
            partial=bool(
                catalog_filter
                or args.skip_styles
                or args.skip_thumbnails
                or args.skip_basemaps
                or args.skip_pages
                or args.skip_compat
                or args.skip_raster
            ),
        )

        can_write = manifest.should_write(result.breaker, force=args.force)

        style_files: dict[str, bytes] = {}
        if can_write and not args.skip_styles:
            with stages.stage("styles", collections=len(result.collections)) as style_fields:
                style_files = await styles_mod.build_styles(
                    collections=result.collections,
                    full=result.full,
                    previous_full=result.previous_full,
                    client=client,
                    # contracts.md §6: with ``--catalog``, the style records
                    # of the catalogs this run did not process are carried
                    # forward from the previous manifest, exactly as their
                    # tileset records are.
                    carry_styles=manifest.previous_styles_outside(
                        result.previous_full, catalog_filter
                    ),
                )
                style_fields["files"] = len(style_files)
        elif can_write:
            # ``--skip-styles`` processed none of them, so every previous
            # style record is carried forward (contracts.md §6) rather than
            # erased from the manifest.
            manifest.set_styles(
                result.full, manifest.all_previous_styles(result.previous_full)
            )

        thumbnail_files: dict[str, bytes] = {}
        thumbnail_warnings: list[str] = []
        if can_write and not args.skip_thumbnails:
            # contracts.md §2 ``/thumbnails/…``: mirror each crawled
            # collection's declared thumbnail.png into the site tree, so
            # the CDN serves it cacheable whatever the publisher's own
            # host sends. Soft-fail per collection, like styles.
            with stages.stage(
                "thumbnails", collections=len(result.collections)
            ) as thumbnail_fields:
                thumbnail_files, thumbnail_warnings = await thumbnails_mod.build_thumbnails(
                    collections=result.collections,
                    previous_full=result.previous_full,
                    client=client,
                )
                thumbnail_fields["files"] = len(thumbnail_files)
                thumbnail_fields["warnings"] = len(thumbnail_warnings)

    documents: documents_mod.DocumentsWritten | None = None
    rendered_pages: pages_mod.PagesWritten | None = None
    routing_summary: str | None = None

    manifest_warnings: list[str] = []
    write_warnings: list[str] = []
    #: contracts.md §6, fix round 2 M2: keys this run INTENDED to write
    #: (across every guarded write step) and could not, and how many it
    #: successfully wrote in those same steps -- the two numbers behind
    #: ``full["skipped"]``/``skipped_count`` and the too-many-skipped
    #: threshold below.
    write_skipped: list[str] = []
    write_written: list[str] = []
    if can_write:
        basemap_tilejson_counts: dict[str, int] = {}
        for set_name, document in basemaps_result.tilejson.items():
            # contracts.md §8: one basemap document never aborts the run.
            key = f"basemaps/{set_name}.json"
            with guard.item_guard(
                "basemap TileJSON",
                set_name,
                write_warnings,
                skipped=write_skipped,
                key=key,
                counts=basemap_tilejson_counts,
            ):
                siteio.write_json(args.out, key, document)
                write_written.append(key)
        guard.finish_counts(basemap_tilejson_counts, write_warnings)

        style_file_counts: dict[str, int] = {}
        for relative_path, body in style_files.items():
            # contracts.md §8: "any site-bucket key the writer refuses is
            # skipped with a warning and the run continues".
            with guard.item_guard(
                "style file",
                relative_path,
                write_warnings,
                skipped=write_skipped,
                key=relative_path,
                counts=style_file_counts,
            ):
                siteio.write_site_file(args.out, relative_path, body)
                write_written.append(relative_path)
        guard.finish_counts(style_file_counts, write_warnings)

        write_warnings.extend(thumbnail_warnings)
        thumbnail_file_counts: dict[str, int] = {}
        for relative_path, body in thumbnail_files.items():
            # contracts.md §8: "any site-bucket key the writer refuses is
            # skipped with a warning and the run continues".
            with guard.item_guard(
                "thumbnail file",
                relative_path,
                write_warnings,
                skipped=write_skipped,
                key=relative_path,
                counts=thumbnail_file_counts,
            ):
                siteio.write_site_file(args.out, relative_path, body)
                write_written.append(relative_path)
        guard.finish_counts(thumbnail_file_counts, write_warnings)

        # task-13 brief B1: with ``--catalog`` the documents and pages
        # describe only the named catalogs -- the manifests still carry
        # every catalog, including the ones this run left untouched.
        if catalog_filter is not None:
            document_full, document_gateway = manifest.catalog_subset(
                result.full, result.gateway, catalog_filter
            )
        else:
            document_full, document_gateway = result.full, result.gateway
        try:
            with stages.stage(
                "documents", rasters=len(document_full.get("rasters") or {})
            ) as document_fields:
                documents = documents_mod.write_documents(
                    out_dir=args.out,
                    full=document_full,
                    gateway=document_gateway,
                    skip_compat=args.skip_compat,
                    skip_raster=args.skip_raster,
                )
                document_fields["keys"] = len(documents.keys)
        except documents_mod.DocumentTooLargeError as exc:
            # Review fix round 5, ruling 6: a site without its lookup.json or
            # index.json is worse than no new site at all, so the run stops
            # here -- before any page is rendered -- and says why.
            print(_summarize(result))
            print(f"Documents step failed: {exc}")
            print("Nothing was written for this step; the published site is unchanged.")
            print(
                "The output tree is incomplete (a document that must always be "
                "written -- lookup.json, index.json or manifest/raster.json -- "
                "is missing) and must not be published; publish refuses it "
                "mechanically."
            )
            return 4
        if not args.skip_pages:
            rendered_pages = pages_mod.write_pages(out_dir=args.out, full=document_full)
        # contracts.md §7 / task-13 brief B4: the breaker's "writes nothing"
        # covers the committed basemap styles too -- they used to be copied
        # unconditionally, leaving a tripped run with a part-written tree.
        write_written.extend(
            _copy_basemap_styles(args.out, warnings=write_warnings, skipped=write_skipped)
        )
        write_written.extend(
            _copy_basemap_tokenmaps(args.out, warnings=write_warnings, skipped=write_skipped)
        )

        # contracts.md §6, fix round 2 M2: every guard warning from the
        # write steps reaches full.json["warnings"] (it used to be only
        # printed), and "skipped"/"skipped_count" name the keys this run
        # could not write. ``result.warnings`` is the very list object
        # aliased into ``result.full["warnings"]``.
        result.warnings.extend(write_warnings)
        if documents is not None:
            result.warnings.extend(documents.warnings)
            write_written.extend(documents.keys)
        if rendered_pages is not None:
            result.warnings.extend(rendered_pages.warnings)
            write_written.extend(rendered_pages.keys)
        all_skipped = [
            *write_skipped,
            *(documents.skipped if documents is not None else []),
            *(rendered_pages.skipped if rendered_pages is not None else []),
        ]
        manifest.set_skipped(result.full, all_skipped)
        # task-15 review round 2, F2: a catalog whose wmts/ogc BUILD
        # failed this run (as opposed to a single key's write, already
        # covered by ``all_skipped`` above) is named here so ``publish``
        # can keep its whole wmts/ogc key prefix out of deletion
        # candidates.
        manifest.set_incomplete_compat_catalogs(
            result.full,
            documents.incomplete_compat_catalogs
            if documents is not None
            else {"wmts": [], "ogc": []},
        )
        intended_total = len(write_written) + len(all_skipped)
        if manifest.too_many_skipped(len(all_skipped), intended_total):
            # ``_summarize`` already shows every merged warning (above); the
            # manifests are not written -- this run's skipped keys and
            # warnings describe a tree that must not be published.
            print(_summarize(result))
            print(
                f"Too many keys skipped ({len(all_skipped)} of {intended_total} "
                "this run set out to write); the manifests were not written. "
                "Fix the underlying failures above and rebuild."
            )
            return 5

        # Multi-region gateway plan, Task 9 (contracts.md §6/§11/§12): off
        # unless explicitly enabled via --gateway-regions (the GitHub
        # Actions role cannot invoke the probes yet -- that permission
        # arrives in a later task), and skippable on its own via
        # --skip-routing. Runs after documents/pages (so
        # ``write_written``/``all_skipped`` above are unaffected by it) and
        # before the manifests are written below (so ``gateway_routing``
        # reaches the ``full.json`` this run writes).
        if gateway_regions and not args.skip_routing:
            if result.full.get("partial"):
                # A partial run (--catalog/--skip-styles/--skip-basemaps/
                # --skip-pages) never measures: ``result.gateway``
                # describes only part of the catalog this run, which must
                # never move a group that simply wasn't processed. The
                # previous assignment is carried forward untouched, same
                # as a measuring run whose step failed outright.
                carried_state, _desired = _write_carried_forward_routing(
                    result=result,
                    out=args.out,
                    now_iso=now_iso,
                    regions=gateway_regions,
                    warnings=result.warnings,
                )
                routing_summary = _routing_summary_line(
                    regions_reported=0,
                    regions_total=len(gateway_regions),
                    groups=len(carried_state["groups"]),
                    moved=0,
                    pending=_pending_count(carried_state["groups"]),
                    carried_forward=True,
                )
            else:
                routing_summary = _apply_gateway_routing(
                    result=result,
                    out=args.out,
                    now_iso=now_iso,
                    regions=gateway_regions,
                    client_factory=_lambda_client_factory,
                    warnings=result.warnings,
                )

        # contracts.md §6: "writes the two ``manifest/`` files last, after
        # every style, document and page has been written. A run that stops
        # early therefore leaves no manifest and cannot be published."
        # Before this, ``manifest/full.json`` promised documents that had
        # not been written yet, and a crash in between left a tree
        # ``publish`` would accept.
        for key, document in (
            ("manifest/full.json", result.full),
            ("manifest/gateway.json", result.gateway),
        ):
            manifest.write_manifest_json(args.out, key, document)
            # Review fix round 5, ruling 7: a manifest is the authority for
            # the gateway and for the next run, so it is always written
            # whole; an outsized one is reported, never truncated.
            warning = manifest.oversized_manifest_warning(
                key, manifest.manifest_json_bytes(document)
            )
            if warning is not None:
                manifest_warnings.append(warning)

    print(_summarize(result, routing_line=routing_summary))
    styles_summary = _summarize_styles(result.full.get("styles", {}))
    if styles_summary is not None:
        print(styles_summary)
    # contracts.md §6, fix round 2 M2: write/document/page warnings are now
    # merged into ``result.warnings`` above (before the manifests are
    # written, so they also land in full.json["warnings"]), and
    # ``_summarize`` already printed them as part of "Warnings (N):" --
    # printing them again here would duplicate every line.
    if result.full.get("skipped_count"):
        print(
            f"Skipped keys: {result.full['skipped_count']} "
            f"({len(result.full.get('skipped', []))} shown in the manifest)"
        )
    if manifest_warnings:
        print(f"Manifest warnings ({len(manifest_warnings)}):")
        for warning in manifest_warnings:
            print(f"  - {warning}")
    if not can_write:
        print("Circuit breaker tripped; nothing written. Pass --force to override.")
        return 2
    return 0


async def _run_validate_sources(args: argparse.Namespace) -> int:
    loaded = sources_mod.load_sources_dir(args.sources)
    # sources/basemaps.yaml belongs to the basemaps step, which owns its
    # schema; load_sources_dir deliberately ignores the file, so its errors
    # are collected here and printed alongside the other sources files'
    # (fix round 5, ruling C). A missing file is not an error: a deployment
    # without the service's own basemaps is legal.
    basemaps_path = args.sources / "basemaps.yaml"
    basemaps_errors: list[str] = []
    if basemaps_path.is_file():
        _config, basemaps_errors = basemaps_mod.load_basemaps_config_guarded(basemaps_path)
    errors = [*loaded.schema_errors, *loaded.id_errors, *basemaps_errors]
    if errors:
        print(f"Errors ({len(errors)}):")
        for error in errors:
            print(f"  - {error}")
    else:
        print("No schema or ID errors.")

    if args.probe:
        urls = sources_mod.collect_probe_urls(loaded)
        async with httpx.AsyncClient(follow_redirects=False) as client:
            rows = [await sources_mod.probe_url_for_report(client, url) for url in urls]
        print()
        print(sources_mod.render_probe_report(rows))

    # Exit code reflects schema/ID errors only (task brief): a URL that
    # fails to probe never fails the run.
    return 1 if errors else 0


def _kvs_client_factory() -> Any:
    """Build the ``cloudfront-keyvaluestore`` client ``routing_table.
    publish_routing_table`` calls (contracts.md §11, Task 10) -- the same
    dependency-injection seam as ``_lambda_client_factory``/``run_publish``'s
    own ``s3_client``/``cloudfront_client``. No region: the data-plane API
    is addressed by the store's ARN (spike A3), matching the existing
    unqualified ``boto3.client("cloudfront")`` above."""
    return boto3.client("cloudfront-keyvaluestore")


def _summarize_routing_publish(result: routing_table_mod.RoutingPublishResult) -> str:
    lines = [f"{'Dry run' if result.dry_run else ''} Gateway routing table publish:".strip()]
    lines.append(f"  puts: {result.applied_puts}  deletes: {result.applied_deletes}")
    lines.append(f"  batches: {result.batches}")
    if result.warnings:
        lines.append(f"  Warnings ({len(result.warnings)}):")
        lines.extend(f"    - {warning}" for warning in result.warnings)
    if result.errors:
        lines.append(f"  Errors ({len(result.errors)}):")
        lines.extend(f"    - {error}" for error in result.errors)
    return "\n".join(lines)


def _summarize_publish(result: publish_mod.PublishResult) -> str:
    lines = [f"{'Dry run' if result.dry_run else 'Publish'} summary:"]
    if result.fallback_index:
        lines.append("  published index missing/unreadable; treated every local file as changed")
    lines.append(f"  uploads: {len(result.uploaded)}")
    lines.extend(f"    - {key}" for key in result.uploaded[:20])
    lines.append(f"  deletes: {len(result.deleted)}")
    lines.extend(f"    - {key}" for key in result.deleted[:20])
    if result.delete_guard_refused:
        lines.append("  delete guard refused: deletions would exceed 10% of the index; use --force")
    if result.invalidation_paths:
        lines.append(f"  invalidation paths: {result.invalidation_paths}")
        if result.invalidation_created:
            lines.append("  invalidation created")
        elif result.invalidation_skipped_cap:
            lines.append("  invalidation skipped: monthly cap (800 paths) would be exceeded")
    if result.warnings:
        lines.append(f"Warnings ({len(result.warnings)}):")
        lines.extend(f"  - {warning}" for warning in result.warnings)
    if result.errors:
        lines.append(f"Errors ({len(result.errors)}):")
        lines.extend(f"  - {error}" for error in result.errors)
    return "\n".join(lines)


def _run_publish(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.allow_partial and args.delete:
        # task-13 brief B3: a usage error, not a runtime refusal -- the two
        # flags are contradictory, and a tree that describes part of the
        # service must never be the authority for what to remove from the
        # bucket.
        parser.error("--allow-partial cannot be combined with --delete")

    # fix round 1: the completeness check runs BEFORE any AWS client is
    # constructed. Building one reads the environment, the config files and
    # the credential chain -- work (and failure modes) a refused tree has
    # no business triggering.
    if not args.allow_partial:
        reasons = publish_mod.incomplete_tree_reasons(args.site)
        if reasons:
            print(
                "refusing to publish an incomplete tree: "
                + "; ".join(reasons)
                + ". Rebuild without --catalog/--skip-* flags, or pass "
                "--allow-partial to publish it anyway (it cannot be combined "
                "with --delete)."
            )
            return 1

    s3_client = boto3.client("s3")
    cloudfront_client = boto3.client("cloudfront") if args.distribution else None
    result, exit_code = publish_mod.run_publish(
        site_dir=args.site,
        bucket=args.bucket,
        s3_client=s3_client,
        distribution_id=args.distribution,
        cloudfront_client=cloudfront_client,
        dry_run=args.dry_run,
        delete=args.delete,
        force=args.force,
        allow_partial=args.allow_partial,
        now=datetime.now(UTC),
    )
    print(_summarize_publish(result))

    # Multi-region gateway plan, Task 10 (contracts.md §11/§12; spec D2/D5):
    # off unless --kvs-arn is given, and run only after run_publish's own
    # exit code is 0 -- this step's outcome is printed but never changes
    # the exit code returned below, even on failure (D2: the routing table
    # is only an optimisation; the site publish it followed already
    # succeeded and must never be undone by this). The client is built
    # lazily, inside publish_routing_table's own guard (fix round 1, C1):
    # passing the factory itself, never calling it here, means a failure
    # building the client is reported like any other AWS failure instead
    # of an uncaught exception from this function.
    if args.kvs_arn and exit_code == 0:
        routing_result = routing_table_mod.publish_routing_table(
            site_dir=args.site,
            kvs_arn=args.kvs_arn,
            kvs_client_factory=_kvs_client_factory,
            dry_run=args.dry_run,
            # fix round 1, I1: a separate flag from --force, which only
            # governs run_publish's own object-delete guard above.
            force_routing=args.force_routing,
        )
        print(_summarize_routing_publish(routing_result))

    return exit_code


def _summarize_stats(result: usagestats_mod.StatsPublishResult) -> str:
    lines = ["Usage-stats publish summary:"]
    lines.append(f"  uploaded: {len(result.uploaded)}")
    lines.extend(f"    - {key}" for key in result.uploaded)
    if result.invalidation_paths:
        lines.append(f"  invalidation paths: {result.invalidation_paths}")
        if result.invalidation_created:
            lines.append("  invalidation created")
        elif result.invalidation_skipped_cap:
            lines.append("  invalidation skipped: monthly cap (800 paths) would be exceeded")
    if result.warnings:
        lines.append(f"Warnings ({len(result.warnings)}):")
        lines.extend(f"  - {warning}" for warning in result.warnings)
    return "\n".join(lines)


def _run_stats(args: argparse.Namespace) -> int:
    """Read ``--log-bucket``'s CloudFront access logs, build the four
    ``stats/*.json`` documents, and publish them to ``--bucket`` (usage-
    stats spec). Off by default in the workflow (``STATS_ENABLED``);
    invoked here unconditionally once called."""
    # Review finding 3: argparse's `required=True` only guarantees the
    # flag was passed, not that it is non-empty -- the workflow passes
    # `"$STATS_LOG_BUCKET"` quoted, so an unset repository variable
    # becomes a well-formed but empty argument here, which would
    # otherwise reach boto3 as an invalid bucket name with a confusing
    # botocore error. Caught up front, before any AWS client is built.
    if not args.log_bucket:
        print(
            "usage-stats step failed: --log-bucket is empty (the STATS_LOG_BUCKET "
            "repository variable is likely unset); nothing was read or published this run"
        )
        return 1
    s3_client = boto3.client("s3")
    cloudfront_client = boto3.client("cloudfront") if args.distribution else None
    now = datetime.now(UTC)
    try:
        known_tileset_ids = None
        if args.manifest is not None:
            # Review finding 1: the sync job's own build step already
            # wrote manifest/full.json locally (same job, this command
            # always runs after `build`/`publish`); its "tilesets" keys
            # are the known-good ids to filter attacker-controlled
            # cs-uri-stem values against. Reuses manifest.py's own reader
            # (same shape, same "unreadable raises" semantics) rather than
            # a second ad hoc JSON loader.
            full = manifest.load_previous_full(args.manifest)
            if full is not None:
                known_tileset_ids = set(full.get("tilesets", {}) or {})
        documents = usagestats_mod.run_stats(
            s3_client,
            args.log_bucket,
            now=now,
            prefix=args.log_prefix,
            retention_days=args.retention_days,
            known_tileset_ids=known_tileset_ids,
        )
        result = usagestats_mod.publish_stats_documents(
            s3_client,
            args.bucket,
            documents,
            cloudfront_client=cloudfront_client,
            distribution_id=args.distribution,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001 - never let a raw exception reach the public CI log
        # Same pattern as _apply_gateway_routing's own failure path: a
        # botocore ClientError's message routinely carries the account id
        # and role/function ARNs, and this reaches a public workflow log,
        # so only the exception's class name (plus a validated AWS error
        # code) is ever reported -- never its message, never a traceback
        # (logger.error, not .exception). Nothing is published this run:
        # a failure reading logs must never still upload whatever (if
        # anything) was built from a partial read.
        logger.error("usage-stats step failed exc_type=%s", type(exc).__name__)
        print(
            "usage-stats step failed "
            f"({regionprobe_mod.describe_exception_safely(exc)}); nothing was published this run"
        )
        return 1
    print(_summarize_stats(result))
    # A document skipped for its size is a warning, never a fatal error
    # (mirrors documents._write_bounded) -- but if nothing at all was
    # uploaded, something is wrong enough to fail the step.
    return 1 if not result.uploaded else 0


#: The log level ``main`` configures when the environment says nothing
#: (#50). INFO, not WARNING: the stage lines ``stages.stage`` emits are
#: the whole point -- a run killed by ``sync.yml``'s ``timeout-minutes``
#: used to leave no trace of which step it died in, because nothing in
#: this package ever installed a handler and ``logging``'s own last-resort
#: one only passes WARNING and above. ``PORTOLAN_SYNC_LOG_LEVEL`` is the
#: override (``DEBUG`` while developing, ``WARNING`` to get the old quiet
#: behaviour back).
DEFAULT_LOG_LEVEL = "INFO"
LOG_LEVEL_ENV = "PORTOLAN_SYNC_LOG_LEVEL"


def _configure_logging() -> None:
    """Install one stderr handler at ``DEFAULT_LOG_LEVEL`` (#50).

    ``force=False`` (the ``basicConfig`` default) means this is a no-op
    when the root logger already has a handler, so an embedding caller's
    own logging configuration always wins and the test suite's
    ``caplog``/``capsys`` behaviour is unchanged.

    **stderr, not stdout, and why that matters here.** Python
    block-buffers stdout when it is a pipe (an 8 KiB buffer -- which is
    why every ``print`` in this module vanished from the runs the job
    timeout cancelled) but line-buffers stderr. Logging to stderr means
    stage lines reach the CI log as they happen even if nothing sets
    ``PYTHONUNBUFFERED``; ``sync.yml`` sets it anyway, so the ``print``
    summaries are live too.
    """
    level = os.environ.get(LOG_LEVEL_ENV, DEFAULT_LOG_LEVEL).strip() or DEFAULT_LOG_LEVEL
    logging.basicConfig(
        level=logging.getLevelNamesMapping().get(level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    _configure_logging()
    if args.command == "build":
        return asyncio.run(_run_build(args))
    if args.command == "validate-sources":
        return asyncio.run(_run_validate_sources(args))
    if args.command == "publish":
        return _run_publish(args, parser)
    if args.command == "stats":
        return _run_stats(args)
    parser.error(f"unknown command {args.command!r}")
    return 2  # pragma: no cover - argparse.error() raises SystemExit


if __name__ == "__main__":
    sys.exit(main())
