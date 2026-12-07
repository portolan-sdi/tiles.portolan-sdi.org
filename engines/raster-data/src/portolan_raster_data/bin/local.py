"""Task 7's local demo: a real tile of a real published COG, rendered on
this machine, with no AWS and no Docker.

``local.py`` is a thin CLI wrapper around task 6's ``load_config``/
``create_app`` -- it introduces no rendering logic of its own and reads
``manifest/raster.json``'s own compact shape (``docs/contracts.md`` §18)
exactly as ``ManifestStore`` always has. It differs from the production
Lambda entry point in exactly three ways, all about *this process's*
lifecycle, never about how a tile is rendered:

1. **Eager, synchronous load.** ``create_app``'s own ASGI lifespan loads
   the manifest once the server starts accepting connections; a local
   dev tool should instead fail fast, before it ever binds a port, so
   ``main()`` calls :func:`load_manifest_once` itself first.
2. **A hard exit on a manifest that never loads.** Production's
   ``ManifestStore`` deliberately never raises on a refresh failure --
   "last good copy wins" (``manifest.py``'s own docstring) -- because a
   long-lived Lambda already has a good copy from its last successful
   refresh. On the very first load there is no previous good copy to
   fall back to, so sitting there answering 503 forever would hide a
   typo'd ``--manifest`` rather than reporting it.
3. **A validated manifest source.** ``--manifest`` must be an
   ``https://`` URL or a local file (a bare path or an explicit
   ``file://`` URL) -- never ``http://``, ``s3://``, or anything else --
   checked before any I/O, in :func:`resolve_manifest_source`.

**Where the manifest itself comes from.** ``docs/contracts.md`` §18's
``manifest/raster.json`` is written by sync's raster serializer, which
does not exist yet (sync's own raster *records* and *presets* exist as
of task 3/4, per ``sync/src/portolan_tiles_sync/rasters.py`` and
``presets.py``, but nothing yet writes their compact §18 form to a
file). Rather than reimplement that ladder here a second time --
``raster-data`` must not depend on the ``sync`` package at all, per this
task's brief -- this demo instead ships one hand-built manifest,
``scripts/demo-manifest.json``, covering exactly the four live
collections ``scripts/local-tiles.sh`` renders. It was built once, by
hand, from the *live* registry (``https://registry.portolan-sdi.org/v0.1/
collections.parquet``) and the live STAC ``collection.json`` documents it
points at -- not fabricated -- and its own top-level ``"_note"`` records
exactly how (see that file). This is a deliberate, acknowledged
duplication of a document shape sync will one day generate
programmatically; §18 itself is the contract both sides must keep
honoring independently.

``--manifest`` happily accepts either that file, a different file in the
same shape, or an ``https://`` URL serving one -- ``local.py`` itself
knows nothing about which four collections the demo script happens to
use.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI

from portolan_raster_data.app import create_app
from portolan_raster_data.config import load_config

DEFAULT_PORT = 8080
DEFAULT_HOST = "127.0.0.1"

#: Schemes ``--manifest`` may use. Anything else (``http://``, ``s3://``,
#: ``ftp://``, ...) is refused in ``resolve_manifest_source`` before any
#: network or disk access -- this app reads over plain HTTPS or a local
#: file only, never anything else, matching ``gdalenv.py``'s own "no
#: credentials of any kind" rule one layer up.
_ALLOWED_SCHEMES = ("https", "file")


class ManifestSourceError(ValueError):
    """``--manifest`` named something other than an ``https://`` URL or a
    local file."""


def resolve_manifest_source(value: str) -> str:
    """Normalizes ``--manifest``'s value to a URL ``ManifestStore.fetch``
    (``manifest.fetch_url``) can open directly: an ``https://`` URL or an
    explicit ``file://`` URL unchanged, a bare local path turned into an
    absolute ``file://`` URL. Raises :class:`ManifestSourceError` for
    every other scheme -- checked here, before ``fetch_url`` ever runs,
    so a typo'd ``s3://`` or ``http://`` fails immediately with a clear
    message rather than as an obscure ``urllib`` error three calls deep.
    """
    scheme = urlsplit(value).scheme
    if scheme in _ALLOWED_SCHEMES:
        return value
    if scheme == "":
        return "file://" + str(Path(value).resolve())
    raise ManifestSourceError(
        f"--manifest must be an https:// URL or a local file, got {value!r} "
        f"(scheme {scheme!r})"
    )


def build_app(manifest_source: str, *, public_base: str | None = None) -> FastAPI:
    """``create_app(load_config(...))`` wired for ``manifest_source`` --
    never loaded yet (that is ``load_manifest_once``'s job): a bare
    ``TestClient``/request against the returned app answers 503 exactly
    as ``test_app.py``'s own ``test_503_before_the_manifest_has_loaded``
    expects, until something actually refreshes it.
    """
    source = resolve_manifest_source(manifest_source)
    env = {"RASTER_MANIFEST_URL": source}
    if public_base:
        env["PUBLIC_BASE"] = public_base
    return create_app(load_config(env))


def load_manifest_once(app: FastAPI) -> bool:
    """A single, synchronous refresh attempt, run on the calling thread
    -- never through the ASGI lifespan, which only ever runs once a real
    server (or a ``with TestClient(app) as client:`` context) is already
    up. Returns whether a manifest is now loaded."""
    app.state.manifest_store.refresh()
    return app.state.manifest_store.loaded


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="local.py",
        description=(
            "Serve /raster tiles locally from a manifest/raster.json-shaped "
            "document (docs/contracts.md §18) -- no AWS, no credentials."
        ),
    )
    parser.add_argument(
        "--manifest",
        required=True,
        help="path or https:// URL to a manifest/raster.json-shaped document",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    try:
        app = build_app(args.manifest)
    except ManifestSourceError as exc:
        print(f"local.py: {exc}", file=sys.stderr)
        return 2

    if not load_manifest_once(app):
        print(
            f"local.py: could not load a manifest from {args.manifest!r} "
            "-- see the logged warning above for why",
            file=sys.stderr,
        )
        return 1

    uvicorn.run(app, host=DEFAULT_HOST, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
