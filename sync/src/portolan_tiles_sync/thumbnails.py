"""Mirror publishers' collection thumbnails (contracts.md §2
``/thumbnails/…`` route).

A Portolan collection usually publishes a small ``thumbnail.png`` beside its
``collection.json``, declared as a STAC asset with role ``thumbnail``. Many
publisher hosts serve it uncacheable (``data.source.coop`` sends
``cache-control: private, no-cache``), so a browser app listing N collections
pays N revalidation round-trips per page view. This stage mirrors the bytes
into the site bucket at sync time -- the same shape as ``styles.py`` for
style documents and ``basemaps/fetch-assets.sh`` for fonts and sprites: fetch
once per run through the one reviewed choke point, publish under our own key,
serve CDN-cached with the ``.png`` row's ``Cache-Control``
(``publish.headers_for_key``). Nothing is proxied at request time, so this
cannot be an open proxy: the only URLs ever fetched are thumbnail assets of
collections this run crawled from the registry + ``sources/`` allowlist.

Candidate selection is deliberately narrow: the collection's own ``assets``
entry whose roles include ``thumbnail`` and whose href ends in ``.png``
(the ``thumbnail`` asset key is preferred when several match). No sibling-URL
guessing: a collection that does not declare a thumbnail gets none, and costs
no request.

The fetch itself is ``styles.fetch_capped`` -- one GET, 10 s, 2 MB cap, no
redirects, behind ``urlsafety.ensure_safe_to_fetch`` -- so this module adds
no new outbound call site (``test_fetch_call_sites.py``). A fetched body must
additionally start with the PNG magic bytes, or it is rejected.

Failure semantics are per-collection and soft: a failed or rejected fetch
skips that one key with a warning and the run continues. The previously
published object then simply stays in the bucket (``publish`` only removes
keys under ``--delete``, which is guarded), so a transient publisher error
does not blank a thumbnail that was fine yesterday.
"""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx

from .models import Collection
from .probe import Limiter
from .styles import (
    assign_collection_paths,
    fetch_capped,
    previous_collection_paths,
)

logger = logging.getLogger(__name__)

#: Every valid PNG starts with these eight bytes (PNG spec §5.2). A body
#: without them is rejected whatever the publisher's Content-Type said.
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

#: One thumbnail per collection, and only a declared one -- so a run's
#: worst case is one GET per crawled collection, bounded by the crawl's own
#: collection budget. (The 2 MB byte cap rides along from
#: ``styles.fetch_capped``.)
THUMBNAIL_ASSET_KEY = "thumbnail"
THUMBNAIL_ROLE = "thumbnail"

#: The self-describing discovery document's site-bucket key (contracts.md
#: §2 ``/thumbnails/index``). Suffixless because a ``.json`` key would be
#: hoisted to the ``*.json`` behaviour, whose viewer-request function has
#: no ``/thumbnails`` route (and no byte headroom to gain one) -- the same
#: behaviour-order reasoning that made ``/raster/…/info`` suffixless. And
#: UNDER the prefix, never the bare key ``thumbnails``: S3 keys are flat,
#: but the sync job writes a local tree first, where a FILE named
#: ``thumbnails`` makes every ``thumbnails/…/thumbnail.png`` write fail
#: with NotADirectory -- the 2026-12-16 sync run lost all 3,302 thumbnail
#: keys to exactly that and tripped the too-many-skipped guard.
DISCOVERY_KEY = "thumbnails/index"

#: The service's public base URL, matching ``styles.PUBLIC_BASE``.
PUBLIC_BASE = "https://tiles.portolan-sdi.org"


@dataclass(frozen=True)
class ThumbnailCandidate:
    """One collection's declared thumbnail: the resolved URL to fetch and
    the identifiers its published key is built from."""

    catalog: str
    collection_id: str
    url: str


def thumbnail_candidate(collection: Collection) -> ThumbnailCandidate | None:
    """The collection's declared PNG thumbnail asset, or ``None``.

    Reads ``collection.original["assets"]`` (the raw STAC document the crawl
    kept): an asset qualifies when its roles include ``thumbnail`` and its
    href ends in ``.png`` (case-insensitive). The asset literally keyed
    ``thumbnail`` wins over other qualifying assets; ties beyond that break
    on sorted asset key, so the choice never depends on dict order.
    """
    assets = collection.original.get("assets")
    if not isinstance(assets, Mapping):
        return None
    qualifying: list[tuple[str, str]] = []
    for key, asset in sorted(assets.items(), key=lambda item: str(item[0])):
        if not isinstance(asset, Mapping):
            continue
        roles = asset.get("roles")
        if not isinstance(roles, Sequence) or isinstance(roles, str):
            continue
        if THUMBNAIL_ROLE not in [str(role) for role in roles]:
            continue
        href = asset.get("href")
        if not isinstance(href, str) or not href.strip():
            continue
        if not href.strip().lower().endswith(".png"):
            continue
        qualifying.append((str(key), href.strip()))
    if not qualifying:
        return None
    chosen = next(
        (pair for pair in qualifying if pair[0] == THUMBNAIL_ASSET_KEY), qualifying[0]
    )
    return ThumbnailCandidate(
        catalog=collection.catalog,
        collection_id=collection.id,
        url=urljoin(collection.href, chosen[1]),
    )


def thumbnail_output_path(catalog: str, collection_path: str) -> str:
    """``thumbnails/{catalog}/{collection path}/thumbnail.png``
    (contracts.md §2). ``collection_path`` is the slot
    ``styles.assign_collection_paths`` gave this collection, so a
    collection's thumbnail and its styles always share a directory."""
    return posixpath.join("thumbnails", catalog, collection_path, "thumbnail.png")


def discovery_document() -> dict[str, Any]:
    """The JSON served at ``/thumbnails/index`` (contracts.md §2): what this
    endpoint is and how a client -- human or agent -- uses it without any
    other context. Static and deterministic (no per-run counts or listings,
    which would drift under ``--catalog`` partial runs); discovery of WHICH
    collections exist belongs to ``/index.json`` and the per-catalog
    indexes it links, and this document says so."""
    return {
        "schema": 1,
        "service": "tiles.portolan-sdi.org",
        "what": (
            "CDN-cached mirrors of Portolan collection thumbnails. Each is the "
            "publisher's own thumbnail.png (the STAC asset with role 'thumbnail' "
            "on the collection), fetched by the nightly sync and served here "
            "cacheable -- many publisher hosts serve the original uncacheable."
        ),
        "endpoint": (
            f"{PUBLIC_BASE}/thumbnails/{{catalog}}/{{collection_path}}/thumbnail.png"
        ),
        "how_to_fill_the_template": {
            "catalog": (
                "A catalog ID from the 'catalogs' list in "
                f"{PUBLIC_BASE}/index.json."
            ),
            "collection_path": (
                "The collection's path segments as published by this service: the "
                "same '{catalog}/{collection_path}' prefix that catalog's tileset "
                "IDs use in its index document "
                f"({PUBLIC_BASE}/catalogs/{{catalog}}/index.json), and the same "
                "directory the collection's styles are served under."
            ),
        },
        # The example must be a collection the live catalog actually
        # publishes: x-314maps/property-and-land/parcels is the tileset id
        # in https://tiles.portolan-sdi.org/catalogs/x-314maps/index.json.
        "example": (
            f"{PUBLIC_BASE}/thumbnails/x-314maps/property-and-land/parcels/thumbnail.png"
        ),
        "response": "image/png, Cache-Control: public, max-age=86400, CORS-enabled.",
        "a_404_means": (
            "The collection declares no PNG thumbnail asset, the path is not a "
            "collection this service publishes, or the sync has not run since "
            "the collection appeared."
        ),
        "freshness": "Mirrored on each sync run (nightly); not a live proxy.",
        "docs": (
            "https://github.com/portolan-sdi/tiles.portolan-sdi.org"
            "/blob/main/docs/contracts.md"
        ),
    }


async def build_thumbnails(
    *,
    collections: Sequence[Collection],
    previous_full: Mapping[str, Any] | None,
    client: httpx.AsyncClient,
    limiter: Limiter | None = None,
) -> tuple[dict[str, bytes], list[str]]:
    """Fetch every crawled collection's declared thumbnail concurrently.

    Returns ``({relative output path: PNG bytes}, warnings)``; performs no
    disk I/O itself. Candidates resolve under the shared ``Limiter`` (8 per
    host, 64 overall -- the same budget style and archive reads share) and
    results are processed in the fixed candidate order, so the output never
    depends on completion order. Collection-path slots are the sticky ones
    styles use (``previous_collection_paths``), so the published URL of a
    collection's thumbnail is stable run over run and always matches its
    styles' directory.
    """
    limiter = limiter or Limiter()
    warnings: list[str] = []

    paths, path_warnings = assign_collection_paths(
        collections, previous_collection_paths(previous_full)
    )
    warnings.extend(path_warnings)

    candidates: list[ThumbnailCandidate] = []
    for collection in collections:
        candidate = thumbnail_candidate(collection)
        if candidate is not None:
            candidates.append(candidate)

    results = await asyncio.gather(
        *(fetch_capped(client, candidate.url, limiter=limiter) for candidate in candidates),
        return_exceptions=True,
    )

    files: dict[str, bytes] = {
        # Written every run the stage itself runs, even when no collection
        # declares a thumbnail: the endpoint must describe itself either way.
        DISCOVERY_KEY: json.dumps(
            discovery_document(), indent=1, sort_keys=True
        ).encode("utf-8")
    }
    for candidate, result in zip(candidates, results, strict=True):
        label = f"{candidate.catalog}/{candidate.collection_id}"
        if isinstance(result, BaseException):
            if isinstance(result, (asyncio.CancelledError, KeyboardInterrupt)):
                raise result
            warnings.append(f"thumbnail {label}: {result}")
            continue
        if result.error is not None:
            warnings.append(f"thumbnail {label}: {result.error}")
            continue
        body = result.body or b""
        if not body.startswith(PNG_MAGIC):
            warnings.append(f"thumbnail {label}: not a PNG (magic bytes missing)")
            continue
        slot = paths.get((candidate.catalog, candidate.collection_id))
        if not slot:
            warnings.append(f"thumbnail {label}: no collection-path slot")
            continue
        files[thumbnail_output_path(candidate.catalog, slot)] = body

    for warning in warnings:
        logger.warning("%s", warning)
    return files, warnings
