"""Upload the built site tree to the site bucket and invalidate CloudFront
(contracts.md §2, §9; task-9 brief).

Change detection uses a published-hash index stored at ``manifest/published.json``
(``{"schema":1,"objects":{"<key>":"<sha256 hex>"}}``) rather than a
``ListObjectsV2`` + ``HeadObject`` sweep: one ``GetObject`` tells us every
key's hash in a single request, instead of one ``ListObjectsV2`` page plus a
``HeadObject`` per candidate object (thousands, at this service's scale).
When the index is missing or unreadable we fall back to treating every local
file as changed (so nothing is silently skipped), and -- because an unreadable
index tells us nothing about *extra* objects in the bucket -- build the
deletion candidate set from a paginated ``ListObjectsV2`` instead of ever
guessing deletions from a missing index.

Upload order: every ordinary object first (bounded concurrency), then
deletions (if ``--delete``), then ``manifest/full.json``, then
``manifest/raster.json``, then ``manifest/published.json`` (this run's new
index), then ``manifest/gateway.json`` last -- so a manifest is never visible
before the documents it references, and a failure at any point stops before
the manifest objects are written. ``manifest/raster.json`` is in that late
phase for exactly the gateway manifest's reason (adversarial review P3-e):
it names every raster document raster-data then fetches -- mosaic shards,
per-step roots, per-preset TileJSON -- and the engine re-reads it every 60 s,
so uploading it in the ordinary concurrent batch left a window in which a
published manifest referenced step documents that were still uploading.

The delete guard (``check_delete_guard``) withholds the deletions and
nothing else in *this* function: a refused run still publishes the three
late manifest objects and still invalidates everything it uploaded
(adversarial review finding 3). Every ordinary upload has already succeeded
by then, so the ordering rule above is satisfied, and letting
``manifest/published.json`` advance is what keeps the refusal from
re-uploading the whole tree every night. The withheld keys stay in the new
index (only keys this run actually deleted are dropped from it), so they
remain deletion candidates on the next run -- the refusal converges only
when an operator re-runs with ``--force``, never by quietly forgetting what
it refused to remove. It stays loud: exit code 3 and a warning naming
``--force``. One caller-side effect also stays withheld on exit code 3:
``cli.py``'s own multi-region routing-table publish (contracts.md §11) only
runs when this function's exit code is 0, so a refused run leaves the live
KVS routing table frozen too, on top of the deletions, until a forced run
(issue #106; bounded impact -- region-routing optimality only, per
contracts.md §11).

Invalidation paths are derived only from the keys this run uploaded or
deleted, collapsed per contracts.md's routes (catalog-level wildcards for
``styles/`` and ``catalogs/``; shared wildcards for the two ``basemaps/``
document families; exact paths otherwise -- including every ``vector/``
key, review finding 5: a tileset's own ``tilejson.json`` has its own
short-TTL cache row and the tile route itself is either immutable or
mutable-with-SWR, so a whole-catalog wildcard there would needlessly purge
every immutable versioned tile entry on every ordinary sync), capped at 15
paths per run (falling back to ``/*`` beyond that), and counted against a
monthly cap stored in ``manifest/invalidations.json``. Each path is
percent-encoded the way a browser would request it (CloudFront matches the
encoded form), with the trailing ``*`` wildcard itself always left alone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

#: Site-bucket keys the sync job writes at runtime, not part of the local tree.
PUBLISHED_INDEX_KEY = "manifest/published.json"
INVALIDATIONS_KEY = "manifest/invalidations.json"

#: Local-tree keys that must be uploaded last, in this order (module docstring).
FULL_MANIFEST_KEY = "manifest/full.json"
#: contracts.md §18: the raster runtime manifest, which references the raster
#: documents (mosaic shards, per-step roots, per-preset TileJSON) the ordinary
#: batch uploads -- late-phase for the same reason ``gateway.json`` is
#: (adversarial review P3-e).
RASTER_MANIFEST_KEY = "manifest/raster.json"
GATEWAY_MANIFEST_KEY = "manifest/gateway.json"

#: Never deletion candidates, even with ``--delete --force`` (decisions doc).
#: Review fix round 5, ruling 6: ``lookup.json`` and ``index.json`` are how
#: a client finds anything at all, and ``errors/404.json``/``robots.txt`` are
#: route fixtures -- since the documents step can now decline to rewrite a
#: document for its size, ``--delete`` must never be what removes one of
#: these from the bucket.
NEVER_DELETE_KEYS = frozenset(
    {
        PUBLISHED_INDEX_KEY,
        INVALIDATIONS_KEY,
        "lookup.json",
        "index.json",
        "errors/404.json",
        "robots.txt",
        # the agent-facing entry point (contracts.md §2/§9): always written
        # by write_pages, same "route fixture" reasoning as robots.txt above.
        "llms.txt",
    }
)
#: issue #3: every lookup/{prefix}.json shard is always written, just like
#: lookup.json/index.json above -- never a deletion candidate either.
#: ``stats/`` (review ruling, usage-stats follow-up fix): stats/*.json
#: documents are written straight to S3 by the separate ``stats``
#: subcommand, never into the local build tree ``run_publish`` hashes --
#: so they never appear in ``local_hashes`` and, in FALLBACK mode
#: (``manifest/published.json`` missing/unreadable), a plain
#: ``ListObjectsV2`` listing would otherwise mark them stale and delete
#: them on the very next ordinary Publish run even though the Stats step
#: never touched them. They are outside the published tree entirely --
#: see docs/contracts.md §13 for the manual-cleanup command used when
#: stats really are retired.
NEVER_DELETE_PREFIXES = ("basemaps/fonts/", "basemaps/sprites/", "lookup/", "stats/")

#: ``--delete`` refuses when it would remove more than this fraction of the
#: objects known from the published index (or, when that index is missing,
#: from a fresh ``ListObjectsV2`` listing).
DELETE_GUARD_FRACTION = 0.10

#: Invalidation collapsing/backoff (task-9 brief).
MAX_INVALIDATION_PATHS = 15
INVALIDATION_MONTHLY_CAP = 800

#: Concurrency for ordinary object uploads (task-9 decisions).
UPLOAD_CONCURRENCY = 16

#: Recorded in the published-hash index for a key we know is still in the
#: bucket (from a fallback ``ListObjectsV2`` listing) but didn't touch this
#: run, so it stays a deletion candidate even though its real hash is
#: unknown (review finding 1).
UNKNOWN_HASH = "unknown"

# ---------------------------------------------------------------------------
# contracts.md §9 content types / cache control
# ---------------------------------------------------------------------------

JSON_CACHE_CONTROL = "public, max-age=300, s-maxage=3600, stale-while-revalidate=86400"
DAY_CACHE_CONTROL = "public, max-age=86400"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
NO_STORE_CACHE_CONTROL = "no-store"
#: issue #3: a lookup/{prefix}.json shard is immutable for a build's
#: lifetime (it is rewritten whole on the next one, never patched), so it
#: can carry a longer edge cache time than lookup.json's own ``s-maxage``.
SHARD_CACHE_CONTROL = "public, max-age=300, s-maxage=86400, stale-while-revalidate=86400"

#: issue #18: a tilejson.json's tiles[] template is versioned, so a stale
#: CDN-cached copy no longer just serves slightly-old tiles -- it hands out
#: a dead `v` that the gateway's versioned route 404s outright (contracts
#: §4). ``s-maxage`` is shrunk to match ``max-age`` (no longer edge cache
#: than the browser gets), and ``stale-while-revalidate`` is dropped
#: entirely: serving a stale copy while revalidating is exactly the broken
#: case this exists to avoid. Worst-case staleness window is now browser
#: 300s + CDN 300s + the gateway's own manifest refresh (<=60s) -- about 11
#: minutes -- not the ~25h the generic JSON_CACHE_CONTROL row allowed.
TILEJSON_CACHE_CONTROL = "public, max-age=300, s-maxage=300"

#: suffix -> (Content-Type, default Cache-Control). ``manifest/*`` overrides
#: the cache-control (never the content type) to ``no-store``, ``lookup/*``
#: to ``SHARD_CACHE_CONTROL`` (decisions doc / issue #3), and a real
#: TileJSON key (``vector/{tileset id}/tilejson.json``) to
#: ``TILEJSON_CACHE_CONTROL`` (issue #18).
_CONTENT_TYPES: dict[str, tuple[str, str]] = {
    ".json": ("application/json", JSON_CACHE_CONTROL),
    ".html": ("text/html; charset=utf-8", JSON_CACHE_CONTROL),
    ".pbf": ("application/protobuf", IMMUTABLE_CACHE_CONTROL),
    ".png": ("image/png", DAY_CACHE_CONTROL),
    ".css": ("text/css", DAY_CACHE_CONTROL),
    ".js": ("text/javascript", DAY_CACHE_CONTROL),
    ".xml": ("application/xml", JSON_CACHE_CONTROL),
    # Also covers the site-root `llms.txt` agent guide (contracts.md §2/§9) --
    # an ordinary suffix row, not an exact-key special case, since `.txt` is
    # never consulted by `partition_uploads_for_unknown_basemap_assets` for
    # anything under `basemaps/fonts/`/`basemaps/sprites/` the way `.md`
    # would have been (review I3); see `robots.txt`, which already used
    # this same row before `llms.txt` existed.
    ".txt": ("text/plain; charset=utf-8", JSON_CACHE_CONTROL),
    ".ico": ("image/x-icon", JSON_CACHE_CONTROL),
    ".svg": ("image/svg+xml", JSON_CACHE_CONTROL),
    ".webp": ("image/webp", JSON_CACHE_CONTROL),
}


def headers_for_key(key: str) -> tuple[str, str]:
    """``(Content-Type, Cache-Control)`` for a site-bucket key (contracts.md §9).

    Raises ``ValueError`` for an unrecognized (or absent) suffix: refuse to
    publish rather than guess at a content type (decisions doc). A stray
    filesystem artifact such as ``.DS_Store`` landing in the built tree hits
    this and aborts the whole run -- it is not silently skipped.
    """
    if key == "thumbnails/index":
        # The /thumbnails/index discovery document (contracts.md §2/§9):
        # deliberately suffixless, because a thumbnails/*.json key is
        # hoisted to the `*.json` behaviour whose viewer-request function
        # has no /thumbnails route, while this key is served by the
        # function-less /thumbnails* behaviour straight from the bucket.
        return ("application/json", JSON_CACHE_CONTROL)
    suffix = Path(key).suffix
    try:
        content_type, cache_control = _CONTENT_TYPES[suffix]
    except KeyError:
        raise ValueError(f"unknown suffix for key {key!r}; refusing to publish") from None
    if key.startswith("manifest/"):
        cache_control = NO_STORE_CACHE_CONTROL
    elif key.startswith("lookup/"):
        cache_control = SHARD_CACHE_CONTROL
    elif key.startswith("vector/") and key.endswith("/tilejson.json"):
        # A real TileJSON key is always `vector/{tileset id}/tilejson.json`
        # (contracts.md §8) -- both halves of this match matter (review
        # finding E1): `.endswith("tilejson.json")` alone also matched a
        # filename merely ending in that substring with no path-segment
        # boundary before it (e.g. "xtilejson.json"), and matched a
        # DIFFERENT document that merely happens to share the filename
        # (e.g. a style key, which lives under `styles/`, not `vector/`).
        cache_control = TILEJSON_CACHE_CONTROL
    return content_type, cache_control


# ---------------------------------------------------------------------------
# local tree hashing
# ---------------------------------------------------------------------------


#: Every document a published tree must contain (contracts.md §6, task-13
#: brief B3). Without ``lookup.json``/``index.json`` a client cannot find
#: anything; without the two manifests the gateway and the next run have no
#: authority to read.
REQUIRED_TREE_KEYS = (
    FULL_MANIFEST_KEY,
    GATEWAY_MANIFEST_KEY,
    "index.json",
    "lookup.json",
)


def incomplete_tree_reasons(site_dir: Path) -> list[str]:
    """Why ``site_dir`` must not be published, or ``[]`` when it may be
    (contracts.md §6; task-13 brief B3).

    A tree is refused when it lacks any of ``REQUIRED_TREE_KEYS``, or when
    its ``manifest/full.json`` says the run was ``partial`` -- a limited
    (``--catalog``) or incomplete (``--skip-*``) build describes only part
    of the service, and publishing it would replace a complete site with
    it. ``--allow-partial`` is the operator's explicit override, and it
    never combines with ``--delete``: a partial tree must not delete what
    it does not contain.
    """
    reasons: list[str] = []
    for key in REQUIRED_TREE_KEYS:
        if not (site_dir / key).is_file():
            reasons.append(f"{key} is missing from the built tree")

    full_path = site_dir / FULL_MANIFEST_KEY
    if not full_path.is_file():
        return reasons
    try:
        document = json.loads(full_path.read_bytes())
    except (OSError, ValueError) as exc:
        reasons.append(f"{FULL_MANIFEST_KEY} could not be read as JSON ({exc})")
        return reasons
    if not isinstance(document, dict):
        reasons.append(f"{FULL_MANIFEST_KEY} is not a JSON object")
    elif document.get("partial") is not False:
        # contracts.md §6 (amended): the manifest must STATE ``partial`` as
        # the boolean ``false``. ``document.get("partial")`` alone was
        # fail-open -- absent, ``null``, ``0``, ``[]`` and ``""`` were all
        # accepted as "not partial", so a manifest written by an older
        # build, or truncated, or from another tool, published silently
        # (fix round 1, I7).
        reasons.append(
            f"{FULL_MANIFEST_KEY} does not state \"partial\": false "
            f"(it says {document.get('partial')!r}); a complete build always does"
        )
    return reasons


def sha256_of_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_local_hashes(site_dir: Path) -> dict[str, str]:
    """``{key: sha256 hex}`` for every file under ``site_dir``, keys as
    POSIX-style relative paths (contracts.md §2: these equal site-bucket keys).

    Raises ``ValueError`` naming the path if any file or directory in the
    tree is a symlink: a symlinked directory could point outside the build
    tree (or back into it, looping), and we'd rather refuse to publish than
    upload or hash something unexpected (review finding 4).
    """
    hashes: dict[str, str] = {}
    for path in sorted(site_dir.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"refusing to publish: {path} is a symlink")
        if path.is_file():
            hashes[path.relative_to(site_dir).as_posix()] = sha256_of_file(path)
    return hashes


# ---------------------------------------------------------------------------
# upload planning
# ---------------------------------------------------------------------------


def plan_uploads(local_hashes: Mapping[str, str], published: Mapping[str, str] | None) -> list[str]:
    """Keys that need uploading: every key when ``published`` is ``None``
    (missing/unreadable index -- decisions doc), else only new/changed keys."""
    if published is None:
        return sorted(local_hashes)
    return sorted(key for key, digest in local_hashes.items() if published.get(key) != digest)


def partition_uploads_for_unknown_basemap_assets(
    keys: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Split ``keys`` into ``(uploadable, skipped)`` (review I3).

    A key under ``NEVER_DELETE_PREFIXES`` (``basemaps/fonts/``,
    ``basemaps/sprites/`` -- a third-party asset tree this job does not
    control the shape of) whose suffix ``headers_for_key`` does not
    recognize is moved to ``skipped`` instead of ``uploadable``, so the
    caller can warn and never upload it rather than let the whole publish
    fail on one upstream file this job did not expect. Every other key
    with an unknown suffix is left in ``uploadable`` unchanged: it still
    reaches ``headers_for_key`` inside ``upload_many`` and raises there,
    which stays a fatal ``PublishError`` as before -- this function only
    ever removes keys from the upload set, never adds a reason to fail.
    """
    uploadable: list[str] = []
    skipped: list[str] = []
    for key in keys:
        if key.startswith(NEVER_DELETE_PREFIXES) and Path(key).suffix not in _CONTENT_TYPES:
            skipped.append(key)
        else:
            uploadable.append(key)
    return uploadable, skipped


# ---------------------------------------------------------------------------
# deletion planning + guard
# ---------------------------------------------------------------------------


def plan_deletions(
    local_keys: Iterable[str],
    previous_keys: Iterable[str],
    *,
    skipped_keys: Iterable[str] = (),
    incomplete_compat_prefixes: Iterable[str] = (),
) -> list[str]:
    """Keys present previously but absent from the local tree now, excluding
    ``basemaps/fonts/``, ``basemaps/sprites/`` (task-9 brief), the runtime
    manifests that are never part of the tree (decisions doc), and every
    key ``skipped_keys`` names (contracts.md §6, fix round 2 M2): one this
    build INTENDED to write and could not. Without that exclusion, a
    transient per-item write failure -- the key is simply absent from the
    local tree, exactly like a real removal -- would delete the previously
    published copy from the bucket.

    ``incomplete_compat_prefixes`` (task-15 review round 2, F2): one key
    PREFIX per catalog whose wmts or ogc compat-document BUILD failed
    this run -- ``wmts/{catalog}/`` or ``ogc/{catalog}/`` -- excluded from
    deletion candidates the same way, for the same reason, but at prefix
    granularity rather than exact-key: a catalog-level BUILD failure has
    no exact previously-written key list to name in ``skipped_keys``
    (unlike a per-key write failure, which still does and is still
    excluded by ``skipped_keys`` alone)."""
    candidates = set(previous_keys) - set(local_keys) - set(skipped_keys)
    prefixes = tuple(incomplete_compat_prefixes)
    return sorted(
        key
        for key in candidates
        if key not in NEVER_DELETE_KEYS
        and not key.startswith(NEVER_DELETE_PREFIXES)
        and not key.startswith(prefixes)
    )


def skipped_keys_of(site_dir: Path) -> list[str]:
    """The site-bucket keys ``manifest/full.json`` says this build could
    not write (contracts.md §6 ``"skipped"``). ``--delete`` must never
    remove one of these (see ``plan_deletions``). Empty on any read/parse
    problem -- ``incomplete_tree_reasons`` is what refuses an unusable
    tree; this is purely protective and never raises."""
    full_path = site_dir / FULL_MANIFEST_KEY
    try:
        document = json.loads(full_path.read_bytes())
    except (OSError, ValueError):
        return []
    if not isinstance(document, dict):
        return []
    skipped = document.get("skipped")
    if not isinstance(skipped, list):
        return []
    return [key for key in skipped if isinstance(key, str)]


def incomplete_compat_catalog_prefixes_of(site_dir: Path) -> list[str]:
    """Every ``wmts/{catalog}/``/``ogc/{catalog}/`` key prefix
    ``manifest/full.json`` says this build's compat-document BUILD step
    failed for (contracts.md §6, task-15 review round 2 F2:
    ``full["incomplete_compat_catalogs"]``) -- passed to
    ``plan_deletions`` so that catalog's previously published wmts/ogc
    documents are never treated as a genuine removal just because a
    guarded catalog-level exception kept this run from rebuilding them.
    Empty on any read/parse problem, same defensive shape as
    ``skipped_keys_of``."""
    full_path = site_dir / FULL_MANIFEST_KEY
    try:
        document = json.loads(full_path.read_bytes())
    except (OSError, ValueError):
        return []
    if not isinstance(document, dict):
        return []
    incomplete = document.get("incomplete_compat_catalogs")
    if not isinstance(incomplete, Mapping):
        return []
    prefixes: list[str] = []
    for family in ("wmts", "ogc"):
        catalogs = incomplete.get(family)
        if isinstance(catalogs, list):
            prefixes.extend(
                f"{family}/{catalog}/" for catalog in catalogs if isinstance(catalog, str)
            )
    return prefixes


def check_delete_guard(deletions: Sequence[str], index_size: int, *, force: bool) -> bool:
    """``True`` when it's safe to proceed. Refuses once deletions would
    exceed 10% of the known object count, unless ``--force`` (decisions doc)."""
    return force or len(deletions) <= index_size * DELETE_GUARD_FRACTION


# ---------------------------------------------------------------------------
# invalidation path collapsing (task-9 brief + decisions)
# ---------------------------------------------------------------------------


def _catalog_segment(key: str, prefix: str) -> str | None:
    """The catalog segment of ``key`` under ``prefix`` (``vector/``, ``styles/``
    or ``catalogs/``), or ``None`` when ``key`` isn't under a catalog there."""
    if not key.startswith(prefix):
        return None
    rest = key[len(prefix) :]
    if "/" not in rest:
        return None
    return rest.split("/", 1)[0]


#: Characters CloudFront accepts unencoded in an invalidation path (the same
#: set a browser would leave alone when requesting the URL).
_PATH_SAFE_CHARS = "/:~@!$&'()+,;=-._"


def _encode_invalidation_path(path: str) -> str:
    """Percent-encode ``path`` the way a browser would request it (e.g. a
    space in a font family name becomes ``%20``), without ever encoding a
    ``*`` -- that's CloudFront's own wildcard syntax, not part of the URL,
    and our own paths put at most one in (review finding 2)."""
    return "*".join(quote(part, safe=_PATH_SAFE_CHARS) for part in path.split("*"))


def _raw_paths_for_key(key: str) -> list[str]:
    """The URL path for ``key``, plus its directory URL when it's an
    ``index.html`` (the route that rewrites ``…/`` to ``…/index.html``):
    e.g. ``index.html`` -> ``/`` too. A catalog's own ``index.html`` is
    already covered by its catalog wildcard before this is ever called."""
    path = "/" + key
    if key.endswith("index.html"):
        directory = path[: -len("index.html")]
        return sorted({path, directory})
    return [path]


def compute_invalidation_paths(changed_keys: Iterable[str]) -> list[str]:
    """Collapse the keys that were uploaded or deleted this run into at most
    15 CloudFront invalidation paths (task-9 brief), falling back to a
    single ``/*`` when more would be needed.

    ``vector/`` keys are NEVER collapsed to a catalog wildcard (review
    finding 5, contracts.md §8/§9): a tileset's own ``tilejson.json`` has
    its own short ``max-age``/``s-maxage`` row, and the versioned tile
    route (the only other thing under ``vector/{catalog}/``) is either
    immutable (an exact ``v`` match -- never invalidated, by design) or
    served under the SAME mutable, short-TTL-with-SWR policy the
    unversioned route uses (design ruling A). A catalog-level wildcard
    would needlessly purge every immutable versioned tile entry for the
    whole catalog on every ordinary sync; an exact path for the one key
    that actually changed (a tileset's ``tilejson.json``) is enough.
    """
    style_catalogs: set[str] = set()
    catalog_catalogs: set[str] = set()
    basemap_docs = False
    basemap_styles = False
    lookup_shards = False
    stats_docs = False
    wmts_docs = False
    ogc_docs = False
    raster_docs = False
    exact_paths: set[str] = set()

    for key in changed_keys:
        catalog = _catalog_segment(key, "styles/")
        if catalog is not None:
            style_catalogs.add(catalog)
            continue
        catalog = _catalog_segment(key, "catalogs/")
        if catalog is not None:
            catalog_catalogs.add(catalog)
            continue
        if key.startswith("basemaps/styles/") and key.endswith(".json"):
            basemap_styles = True
            continue
        if key.startswith("basemaps/") and key.endswith(".json"):
            basemap_docs = True
            continue
        # issue #3: every build rewrites all 256 lookup/{prefix}.json shards
        # (they carry ``generated`` like lookup.json itself), so without
        # this collapse an ordinary run would need 256 invalidation paths
        # and silently fall back to a full "/*" every single night.
        if key.startswith("lookup/") and key.endswith(".json"):
            lookup_shards = True
            continue
        # usage-stats spec: stats/ holds exactly the four stats/*.json
        # documents, rewritten together every run they change at all
        # (like the lookup/ shards above), so a bare trailing wildcard is
        # the same safe collapse -- "stats/" holds nothing else.
        if key.startswith("stats/") and key.endswith(".json"):
            stats_docs = True
            continue
        # task-15 brief: a catalog's WMTS document(s) and every one of its
        # OGC API - Tiles documents (landing/conformance/api/collections
        # plus one collection/tiles/tileset trio per tileset) can change
        # together on an ordinary sync -- collapsed to one wildcard per
        # family (never a per-catalog one) so neither family can approach
        # the 15-path cap on its own, the same shape lookup/ and stats/
        # already use above.
        if key.startswith("wmts/") and key.endswith(".xml"):
            wmts_docs = True
            continue
        if key.startswith("ogc/") and key.endswith(".json"):
            ogc_docs = True
            continue
        # task-15 brief / contracts.md §18: manifest/raster.json and every
        # per-preset raster TileJSON can change together on an ordinary
        # sync (a re-probed raster record, a changed preset ladder) --
        # collapsed to one wildcard the same way lookup/stats/wmts/ogc
        # already are above, so a catalog with many raster presets can
        # never approach the 15-path cap on its own.
        if key.startswith("raster/") and key.endswith(".json"):
            raster_docs = True
            continue
        exact_paths.update(_raw_paths_for_key(key))

    paths = set(exact_paths)
    paths.update(f"/styles/{catalog}/*" for catalog in style_catalogs)
    paths.update(f"/catalogs/{catalog}/*" for catalog in catalog_catalogs)
    if basemap_docs:
        # KNOWN DEFECT, intentionally left: CloudFront only treats "*" as a
        # wildcard when it is the LAST character of an invalidation path
        # (AWS invalidation-specifying-objects docs) -- elsewhere it is a
        # literal character, so "/basemaps/*.json" invalidates nothing but
        # a literal object of that exact name (accepted by CreateInvalidation
        # without error). This flag conflates two subtrees -- top-level
        # basemaps/{set}.json (set count comes from an operator-supplied
        # config document, not a contract-bounded constant) and
        # basemaps/sprites/v4/*.json (a third-party asset tree) -- and a
        # bare trailing-wildcard "/basemaps/*" would also invalidate
        # basemaps/tiles/* (immutable) and basemaps/fonts/* (immutable),
        # which is wrong and expensive. Fixing this needs either a real
        # per-set bound or splitting sprites into their own flag, neither
        # of which this fix guesses at; lookup_shards below is narrowed
        # instead, since "lookup/" holds nothing but shard files.
        paths.add("/basemaps/*.json")
    if basemap_styles:
        paths.add("/basemaps/styles/*")
    if lookup_shards:
        # "lookup/" (NEVER_DELETE_PREFIXES) holds nothing but the 256
        # shard files, so a bare trailing wildcard is safe -- unlike
        # "/basemaps/*.json" above, this never needs the suffix filter.
        paths.add("/lookup/*")
    if stats_docs:
        paths.add("/stats/*")
    if wmts_docs:
        paths.add("/wmts/*")
    if ogc_docs:
        paths.add("/ogc/*")
    if raster_docs:
        paths.add("/raster/*")

    if len(paths) > MAX_INVALIDATION_PATHS:
        return ["/*"]
    return sorted(_encode_invalidation_path(path) for path in paths)


# ---------------------------------------------------------------------------
# monthly invalidation counter (UTC calendar month, injectable clock)
# ---------------------------------------------------------------------------


def current_month(now: datetime) -> str:
    return now.strftime("%Y-%m")


def plan_invalidation(
    paths: Sequence[str], counter: Mapping[str, Any] | None, *, now: datetime
) -> tuple[bool, int, str]:
    """Whether this run's invalidation may proceed under the monthly cap of
    800 paths (task-9 brief), the new count for the month if it does, and the
    current UTC month. ``counter`` from a different month starts back at 0."""
    month = current_month(now)
    current_count = counter["count"] if counter and counter.get("month") == month else 0
    new_total = current_count + len(paths)
    return new_total <= INVALIDATION_MONTHLY_CAP, new_total, month


class PublishError(Exception):
    """Raised when an S3 write (upload or delete) fails during ``run_publish``."""


# ---------------------------------------------------------------------------
# S3 I/O
# ---------------------------------------------------------------------------


def load_published_index(s3_client: Any, bucket: str) -> dict[str, str] | None:
    """The ``objects`` map of ``manifest/published.json``, or ``None`` when
    it's missing or unreadable (decisions doc: either falls back to treating
    every local file as changed)."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=PUBLISHED_INDEX_KEY)
        body = response["Body"].read()
        document = json.loads(body)
    except (ClientError, json.JSONDecodeError, KeyError, UnicodeDecodeError):
        return None
    if document.get("schema") != 1:
        return None
    objects = document.get("objects")
    return objects if isinstance(objects, dict) else None


def list_all_keys(s3_client: Any, bucket: str) -> set[str]:
    """Every key currently in ``bucket`` via a paginated ``ListObjectsV2``."""
    keys: set[str] = set()
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket):
        keys.update(obj["Key"] for obj in page.get("Contents", []))
    return keys


def upload_object(s3_client: Any, bucket: str, key: str, data: bytes, sha256_hex: str) -> None:
    """``PutObject`` with the headers from ``headers_for_key`` and the hash
    recorded as ``x-amz-meta-sha256`` (decisions doc)."""
    content_type, cache_control = headers_for_key(key)
    s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=data,
        ContentType=content_type,
        CacheControl=cache_control,
        Metadata={"sha256": sha256_hex},
    )


def upload_many(
    s3_client: Any,
    bucket: str,
    keys: Sequence[str],
    site_dir: Path,
    local_hashes: Mapping[str, str],
    *,
    max_workers: int = UPLOAD_CONCURRENCY,
) -> None:
    """Upload ``keys`` concurrently (bounded by ``max_workers``). Raises
    ``PublishError`` naming every failure if any upload fails -- the caller
    must stop before the manifest objects when this raises (module docstring)."""
    if not keys:
        return

    def _upload_one(key: str) -> None:
        data = (site_dir / key).read_bytes()
        upload_object(s3_client, bucket, key, data, local_hashes[key])

    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_upload_one, key): key for key in keys}
        for future in as_completed(futures):
            key = futures[future]
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001 - collected and reported below
                errors.append(f"{key}: {exc}")
    if errors:
        raise PublishError(f"{len(errors)} upload(s) failed: " + "; ".join(sorted(errors)))


def delete_many(s3_client: Any, bucket: str, keys: Sequence[str]) -> None:
    """``DeleteObjects`` in batches of 1,000 (task-9 decisions)."""
    for start in range(0, len(keys), 1000):
        batch = keys[start : start + 1000]
        response = s3_client.delete_objects(
            Bucket=bucket, Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True}
        )
        errors = response.get("Errors") or []
        if errors:
            raise PublishError(f"delete_objects reported errors: {errors}")


def read_invalidation_counter(s3_client: Any, bucket: str) -> dict[str, Any] | None:
    """The current contents of ``manifest/invalidations.json``, or ``None``
    when it's missing (nothing to warn about) or unreadable -- malformed
    JSON logs a warning and is treated as an empty counter rather than
    aborting the run (review finding 4)."""
    try:
        response = s3_client.get_object(Bucket=bucket, Key=INVALIDATIONS_KEY)
    except ClientError:
        return None
    try:
        return json.loads(response["Body"].read())
    except (json.JSONDecodeError, KeyError, UnicodeDecodeError) as exc:
        logger.warning(
            "manifest/invalidations.json is unreadable (%s); treating as an empty counter", exc
        )
        return None


def create_invalidation(cloudfront_client: Any, distribution_id: str, paths: Sequence[str]) -> str:
    """Create the invalidation and return its ID. Waits for nothing -- no
    polling for completion (decisions doc)."""
    response = cloudfront_client.create_invalidation(
        DistributionId=distribution_id,
        InvalidationBatch={
            "Paths": {"Quantity": len(paths), "Items": list(paths)},
            "CallerReference": str(uuid.uuid4()),
        },
    )
    return response["Invalidation"]["Id"]


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Everything the CLI needs to print a summary and pick an exit code."""

    dry_run: bool
    fallback_index: bool
    uploaded: list[str] = field(default_factory=list)
    #: The keys this run actually deleted -- so empty when the delete guard
    #: refused, since a refusal withholds every deletion. On a ``--dry-run``
    #: it is instead the candidate set the run WOULD delete (including the
    #: candidates a refusal names), which nothing was going to remove anyway.
    deleted: list[str] = field(default_factory=list)
    delete_guard_refused: bool = False
    invalidation_paths: list[str] = field(default_factory=list)
    invalidation_created: bool = False
    invalidation_skipped_cap: bool = False
    errors: list[str] = field(default_factory=list)
    #: Reasons the tree would have been refused, published anyway under
    #: ``--allow-partial`` (contracts.md §6: "the reasons are then printed
    #: as warnings"). Never a reason to fail -- except the one delete-guard
    #: refusal warning appended below, which accompanies exit code 3 and so
    #: is the one entry in this list that DOES mean the run failed.
    warnings: list[str] = field(default_factory=list)


def run_publish(
    *,
    site_dir: Path,
    bucket: str,
    s3_client: Any,
    distribution_id: str | None = None,
    cloudfront_client: Any | None = None,
    dry_run: bool = False,
    delete: bool = False,
    force: bool = False,
    allow_partial: bool = False,
    now: datetime,
) -> tuple[PublishResult, int]:
    """Upload the built tree, optionally delete what's gone, and invalidate
    CloudFront for what changed. Returns ``(result, exit_code)``: 0 success,
    1 failure, 3 when the delete guard refused (task-9 brief exit codes).

    ``dry_run`` performs every read (the index ``GetObject``, and the
    ``ListObjectsV2`` when ``delete`` needs it) but no write of any kind.
    """
    # task-13 brief B3: checked first, before any S3 read or write of any
    # kind, and in ``--dry-run`` too -- a refusal must be the same decision
    # whether or not it would have uploaded.
    reasons = incomplete_tree_reasons(site_dir)
    if reasons and not allow_partial:
        return (
            PublishResult(
                dry_run=dry_run,
                fallback_index=False,
                errors=[
                    "refusing to publish an incomplete tree: "
                    + "; ".join(reasons)
                    + ". Rebuild without --catalog/--skip-* flags, or pass "
                    "--allow-partial to publish it anyway (it cannot be "
                    "combined with --delete)."
                ],
            ),
            1,
        )
    tree_warnings = (
        [f"published anyway under --allow-partial: {reason}" for reason in reasons]
        if reasons
        else []
    )

    try:
        local_hashes = compute_local_hashes(site_dir)
    except ValueError as exc:
        return PublishResult(dry_run=dry_run, fallback_index=False, errors=[str(exc)]), 1

    published = load_published_index(s3_client, bucket)
    fallback = published is None

    special_keys = (FULL_MANIFEST_KEY, RASTER_MANIFEST_KEY, GATEWAY_MANIFEST_KEY)
    ordinary_hashes = {k: v for k, v in local_hashes.items() if k not in special_keys}
    to_upload_ordinary = plan_uploads(ordinary_hashes, None if fallback else published)
    to_upload_ordinary, skipped_basemap_assets = partition_uploads_for_unknown_basemap_assets(
        to_upload_ordinary
    )
    tree_warnings.extend(
        f"unrecognized suffix for basemap asset key {key!r}; skipped, not uploaded"
        for key in skipped_basemap_assets
    )

    def _changed(key: str) -> bool:
        return key in local_hashes and (fallback or published.get(key) != local_hashes[key])

    full_changed = _changed(FULL_MANIFEST_KEY)
    raster_changed = _changed(RASTER_MANIFEST_KEY)
    gateway_changed = _changed(GATEWAY_MANIFEST_KEY)

    # ``previous_keys`` is also this run's view of "everything already known
    # to be in the bucket" for both the delete guard and the new index below.
    if fallback:
        previous_keys: set[str] = list_all_keys(s3_client, bucket)
        # A key the listing finds that isn't in the local tree: we don't know
        # its hash, but it must still end up in the new index (sentinel) so
        # it stays a deletion candidate later -- never inferred as deleted
        # just because the old index was unreadable (review finding 1).
        base_index: dict[str, str] = {
            key: UNKNOWN_HASH for key in previous_keys if key not in local_hashes
        }
    else:
        previous_keys = set(published)
        base_index = dict(published)

    deletions: list[str] = []
    guard_refused = False
    if delete:
        index_size = len(previous_keys)
        deletions = plan_deletions(
            local_hashes,
            previous_keys,
            skipped_keys=skipped_keys_of(site_dir),
            incomplete_compat_prefixes=incomplete_compat_catalog_prefixes_of(site_dir),
        )
        guard_refused = not check_delete_guard(deletions, index_size, force=force)
        if guard_refused:
            # Finding 3: the refusal withholds the deletions and nothing else,
            # and stays loud -- exit code 3 below, plus this warning, so CI
            # still signals and an operator knows what to re-run. Under
            # ``--dry-run`` nothing is published either, so the clause is
            # conditional there rather than a false past-tense claim (review
            # round 2, IMPORTANT 1).
            outcome = (
                "the deletions would be withheld and everything else published"
                if dry_run
                else "the deletions were withheld and everything else was published"
            )
            tree_warnings.append(
                f"delete guard refused: {len(deletions)} deletion candidate(s) exceed "
                f"{DELETE_GUARD_FRACTION:.0%} of the {index_size} known objects; "
                f"{outcome} -- re-run with --force to apply them"
            )
    deletions_to_apply = deletions if (delete and not guard_refused) else []

    # The new published-hash index: the old index (or, in fallback mode, the
    # sentinel-seeded baseline above), plus every key this run uploads, minus
    # every key this run actually deletes. A key this run doesn't touch keeps
    # its old entry -- it is never silently dropped just because it's absent
    # from this run's local tree (review finding 1).
    new_index = dict(base_index)
    for key in to_upload_ordinary:
        new_index[key] = local_hashes[key]
    if full_changed:
        new_index[FULL_MANIFEST_KEY] = local_hashes[FULL_MANIFEST_KEY]
    if raster_changed:
        new_index[RASTER_MANIFEST_KEY] = local_hashes[RASTER_MANIFEST_KEY]
    if gateway_changed:
        new_index[GATEWAY_MANIFEST_KEY] = local_hashes[GATEWAY_MANIFEST_KEY]
    for key in deletions_to_apply:
        new_index.pop(key, None)
    published_changed = fallback or new_index != published

    # The late manifest phase, in upload order (module docstring) with the
    # condition that decides whether each key is written at all -- one place,
    # so the order below and the upload block further down cannot drift.
    late_manifest_phase = (
        (FULL_MANIFEST_KEY, full_changed),
        (RASTER_MANIFEST_KEY, raster_changed),
        (PUBLISHED_INDEX_KEY, published_changed),
        (GATEWAY_MANIFEST_KEY, gateway_changed),
    )
    manifest_uploads = [key for key, changed in late_manifest_phase if changed]
    uploaded = sorted(to_upload_ordinary) + manifest_uploads
    changed_keys = (
        set(to_upload_ordinary)
        | ({FULL_MANIFEST_KEY} if full_changed else set())
        | ({RASTER_MANIFEST_KEY} if raster_changed else set())
        | ({GATEWAY_MANIFEST_KEY} if gateway_changed else set())
    )
    changed_for_invalidation = changed_keys | set(deletions_to_apply)
    invalidation_paths = (
        compute_invalidation_paths(changed_for_invalidation) if changed_for_invalidation else []
    )

    if dry_run:
        return (
            PublishResult(
                dry_run=True,
                fallback_index=fallback,
                uploaded=uploaded,
                deleted=deletions,
                delete_guard_refused=guard_refused,
                invalidation_paths=invalidation_paths,
                warnings=tree_warnings,
            ),
            0,
        )

    try:
        upload_many(s3_client, bucket, to_upload_ordinary, site_dir, local_hashes)
    except PublishError as exc:
        return (
            PublishResult(dry_run=False, fallback_index=fallback, errors=[str(exc)]),
            1,
        )

    # A guard refusal skips only this block: every ordinary upload above has
    # already happened, and the late manifest phase below still runs (finding
    # 3). ``deletions_to_apply`` is empty in that case, so the withheld keys
    # also stay in ``new_index`` and remain candidates on the next run.
    if deletions_to_apply:
        try:
            delete_many(s3_client, bucket, deletions_to_apply)
        except PublishError as exc:
            return (
                PublishResult(
                    dry_run=False,
                    fallback_index=fallback,
                    uploaded=sorted(to_upload_ordinary),
                    errors=[str(exc)],
                ),
                1,
            )

    try:
        if full_changed:
            data = (site_dir / FULL_MANIFEST_KEY).read_bytes()
            upload_object(
                s3_client, bucket, FULL_MANIFEST_KEY, data, local_hashes[FULL_MANIFEST_KEY]
            )
        if raster_changed:
            data = (site_dir / RASTER_MANIFEST_KEY).read_bytes()
            upload_object(
                s3_client, bucket, RASTER_MANIFEST_KEY, data, local_hashes[RASTER_MANIFEST_KEY]
            )
        if published_changed:
            index_body = json.dumps({"schema": 1, "objects": new_index}, sort_keys=True).encode()
            upload_object(
                s3_client, bucket, PUBLISHED_INDEX_KEY, index_body, sha256_of_bytes(index_body)
            )
        if gateway_changed:
            data = (site_dir / GATEWAY_MANIFEST_KEY).read_bytes()
            upload_object(
                s3_client, bucket, GATEWAY_MANIFEST_KEY, data, local_hashes[GATEWAY_MANIFEST_KEY]
            )
    except ClientError as exc:
        return (
            PublishResult(
                dry_run=False,
                fallback_index=fallback,
                uploaded=sorted(to_upload_ordinary),
                deleted=deletions_to_apply,
                errors=[str(exc)],
            ),
            1,
        )

    invalidation_created = False
    invalidation_skipped_cap = False
    if distribution_id and invalidation_paths:
        counter = read_invalidation_counter(s3_client, bucket)
        allowed, new_total, month = plan_invalidation(invalidation_paths, counter, now=now)
        if allowed:
            create_invalidation(cloudfront_client, distribution_id, invalidation_paths)
            counter_body = json.dumps({"schema": 1, "month": month, "count": new_total}).encode()
            upload_object(
                s3_client, bucket, INVALIDATIONS_KEY, counter_body, sha256_of_bytes(counter_body)
            )
            invalidation_created = True
        else:
            invalidation_skipped_cap = True

    return (
        PublishResult(
            dry_run=False,
            fallback_index=fallback,
            uploaded=uploaded,
            deleted=deletions_to_apply,
            delete_guard_refused=guard_refused,
            invalidation_paths=invalidation_paths,
            invalidation_created=invalidation_created,
            invalidation_skipped_cap=invalidation_skipped_cap,
            warnings=tree_warnings,
        ),
        3 if guard_refused else 0,
    )
