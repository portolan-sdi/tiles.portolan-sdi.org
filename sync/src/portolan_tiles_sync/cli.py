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
import sys
from datetime import UTC, datetime
from pathlib import Path

import boto3
import httpx

from . import basemaps as basemaps_mod
from . import documents as documents_mod
from . import manifest, siteio
from . import pages as pages_mod
from . import probe as probe_mod
from . import publish as publish_mod
from . import sources as sources_mod
from . import styles as styles_mod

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
    build.add_argument("--full-probe", dest="full_probe", action="store_true")
    build.add_argument("--force", action="store_true")
    build.add_argument(
        "--skip-styles",
        dest="skip_styles",
        action="store_true",
        help="Skip style resolution (for tests and development)",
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
        help="Skip resolving Protomaps/Overture basemaps (for tests; no network)",
    )
    build.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_DIR,
        help="Admin allowlist directory (task 7); a missing directory is not an error",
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

    return parser


def _summarize(result: manifest.PrepareResult) -> str:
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
    if result.warnings:
        lines.append(f"Warnings ({len(result.warnings)}):")
        lines.extend(f"  - {warning}" for warning in result.warnings)
    return "\n".join(lines)


def _copy_basemap_styles(out: Path, *, styles_dir: Path = basemaps_mod.DEFAULT_STYLES_DIR) -> None:
    """Copy the committed ``basemaps/styles/*.json`` into the build output
    (contracts.md §2 ``/basemaps/styles/{name}.json``). Unconditional: these
    are static, checked-in documents, never derived from a probe, so they are
    copied whether or not ``--skip-basemaps``/the basemap resolution ran.

    Every byte goes through ``siteio.write_site_file`` (fix round 5, ruling
    B): it is the one writer allowed to put bytes into the output tree, so a
    committed style whose filename would traverse out of ``basemaps/styles/``
    is refused there rather than copied by ``shutil``.
    """
    if not styles_dir.is_dir():
        return
    for style_path in sorted(styles_dir.glob("*.json")):
        siteio.write_site_file(
            out, f"basemaps/styles/{style_path.name}", style_path.read_bytes()
        )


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


async def _run_build(args: argparse.Namespace) -> int:
    now = datetime.now(UTC)
    now_iso = now.isoformat()
    catalog_filter = set(args.catalogs) if args.catalogs else None
    basemaps_result: basemaps_mod.BasemapsResult

    # Build order (fix round 5, ruling D): prepare manifests (registry +
    # sources) -> basemaps -> styles -> write manifests -> documents ->
    # pages. basemaps runs before styles and before anything is written,
    # because full.json's ``basemaps`` section is what documents.py and
    # pages.py read for the landing page's basemap links.
    async with httpx.AsyncClient(follow_redirects=False) as client:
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
        )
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

        can_write = manifest.should_write(result.breaker, force=args.force)

        style_files: dict[str, bytes] = {}
        if can_write and not args.skip_styles:
            style_files = await styles_mod.build_styles(
                collections=result.collections,
                full=result.full,
                previous_full=result.previous_full,
                client=client,
            )

    documents: documents_mod.DocumentsWritten | None = None
    rendered_pages: pages_mod.PagesWritten | None = None

    manifest_warnings: list[str] = []
    if can_write:
        for set_name, document in basemaps_result.tilejson.items():
            siteio.write_json(args.out, f"basemaps/{set_name}.json", document)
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
        for relative_path, body in style_files.items():
            siteio.write_site_file(args.out, relative_path, body)
        try:
            documents = documents_mod.write_documents(
                out_dir=args.out, full=result.full, gateway=result.gateway
            )
        except documents_mod.DocumentTooLargeError as exc:
            # Review fix round 5, ruling 6: a site without its lookup.json or
            # index.json is worse than no new site at all, so the run stops
            # here -- before any page is rendered -- and says why.
            print(_summarize(result))
            print(f"Documents step failed: {exc}")
            print("Nothing was written for this step; the published site is unchanged.")
            return 4
        if not args.skip_pages:
            rendered_pages = pages_mod.write_pages(out_dir=args.out, full=result.full)
    _copy_basemap_styles(args.out)

    print(_summarize(result))
    styles_summary = _summarize_styles(result.full.get("styles", {}))
    if styles_summary is not None:
        print(styles_summary)
    # Review fix round 4: a document refused for its size (or truncated) is
    # a run-level warning, printed with the rest -- never a failed run.
    if manifest_warnings:
        print(f"Manifest warnings ({len(manifest_warnings)}):")
        for warning in manifest_warnings:
            print(f"  - {warning}")
    if documents is not None and documents.warnings:
        print(f"Document warnings ({len(documents.warnings)}):")
        for warning in documents.warnings:
            print(f"  - {warning}")
    if rendered_pages is not None and rendered_pages.warnings:
        print(f"Page warnings ({len(rendered_pages.warnings)}):")
        for warning in rendered_pages.warnings:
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
    if result.errors:
        lines.append(f"Errors ({len(result.errors)}):")
        lines.extend(f"  - {error}" for error in result.errors)
    return "\n".join(lines)


def _run_publish(args: argparse.Namespace) -> int:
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
        now=datetime.now(UTC),
    )
    print(_summarize_publish(result))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if args.command == "build":
        return asyncio.run(_run_build(args))
    if args.command == "validate-sources":
        return asyncio.run(_run_validate_sources(args))
    if args.command == "publish":
        return _run_publish(args)
    parser.error(f"unknown command {args.command!r}")
    return 2  # pragma: no cover - argparse.error() raises SystemExit


if __name__ == "__main__":
    sys.exit(main())
