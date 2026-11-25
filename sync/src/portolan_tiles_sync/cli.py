"""``portolan-tiles-sync`` command-line entry point.

Task 4 adds the ``build`` command; later tasks add more. ``build`` writes a
directory tree whose relative paths equal site-bucket keys (contracts.md §2):
right now, only ``manifest/full.json`` and ``manifest/gateway.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import manifest
from . import probe as probe_mod

DEFAULT_REGISTRY_PARQUET = "https://registry.portolan-sdi.org/v0.1/collections.parquet"
DEFAULT_REGISTRY_CATALOGS = "https://registry.portolan-sdi.org/v0.1/catalogs.json"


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
        "--probe-deadline",
        dest="probe_deadline_seconds",
        type=float,
        default=probe_mod.DEFAULT_PROBE_DEADLINE_SECONDS,
    )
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


async def _run_build(args: argparse.Namespace) -> int:
    now = datetime.now(UTC)
    catalog_filter = set(args.catalogs) if args.catalogs else None
    result = await manifest.prepare_manifests(
        registry_parquet=args.registry_parquet,
        registry_catalogs=args.registry_catalogs,
        previous_path=args.previous,
        catalog_filter=catalog_filter,
        full_probe=args.full_probe,
        probe_deadline_seconds=args.probe_deadline_seconds,
        now=now,
    )

    can_write = manifest.should_write(result.breaker, force=args.force)
    if can_write:
        manifest.write_manifest_json(args.out / "manifest" / "full.json", result.full)
        manifest.write_manifest_json(args.out / "manifest" / "gateway.json", result.gateway)

    print(_summarize(result))
    if not can_write:
        print("Circuit breaker tripped; nothing written. Pass --force to override.")
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if args.command == "build":
        return asyncio.run(_run_build(args))
    parser.error(f"unknown command {args.command!r}")
    return 2  # pragma: no cover - argparse.error() raises SystemExit


if __name__ == "__main__":
    sys.exit(main())
