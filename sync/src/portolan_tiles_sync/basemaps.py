"""Resolve the service's own vector basemaps into
``manifest/full.json``/``manifest/gateway.json`` entries and TileJSON
documents (task 8; docs/contracts.md §2 ``/basemaps/...`` routes, §3 the
``basemaps`` map of gateway.json, §6 the ``basemaps`` section of full.json,
§8 TileJSON shape).

Two kinds of basemap set, configured in ``sources/basemaps.yaml``
(schema/sources-basemaps.schema.json):

- ``single``: one archive at a fixed URL (Protomaps). Its build identifier
  is the archive's own 12-hex version token, so a new build simply means the
  URL now serves different bytes.
- ``releases``: several archives (one per "theme") published together under
  a dated release string. The build identifier is the release string; a
  release's theme archives each live at their own URL (``url_template``), so
  an older release can still be re-probed on its own for as long as the
  publisher keeps it around. No set in ``sources/basemaps.yaml`` is of this
  kind today -- the Overture set that was, was withdrawn (issue #63) -- but
  the support is kept, and tested against fixtures, for #63's replacement.

``resolve_basemaps`` is the async orchestrator; ``resolve_single`` and
``resolve_releases`` are its per-set-kind halves, exercised directly by
tests. Every probe goes through ``probe.probe_archive``/``probe.Limiter``
(the same machinery ``manifest.py`` uses for ordinary tilesets); only the S3
bucket-listing fetch (a plain capped GET, not a PMTiles range request) needed
a small fetch helper of its own (``fetch_listing``), which still shares
``probe.Limiter`` for concurrency bounds and runs the same
``urlsafety.ensure_safe_to_fetch`` check before its request.

Shared modules this builds on, rather than restating (review fix round 5):

- ``sanitize``: ``plain_attribution`` for attribution text (see
  ``carried_attribution``), ``bounded_vector_layers`` for every
  ``vector_layers`` list (the very function ``probe.py`` applies to freshly
  probed metadata), and the licence character/byte caps.
- ``manifest.bound_tileset_record``: the per-record byte budget, applied to
  every basemap record *and* its TileJSON document (``bound_basemap_record``
  / ``bound_basemap_tilejson``) through the one chokepoint ``_collect``.
- ``urlsafety.ensure_safe_to_fetch``: in front of the listing fetch here,
  and already in front of every archive range request inside ``probe.py``.
  Nothing this module fetches is a compiled-in constant: the Protomaps
  ``read_url``, a ``releases`` set's listing URL and ``url_template`` all come from
  ``sources/basemaps.yaml``, a previous manifest's ``read_url``/
  ``previous_read_url`` come from disk, and a later listing page's URL comes
  from the listing's own ``NextContinuationToken``. ``PUBLIC_BASE`` is the
  one compiled-in constant, and it is only ever written into documents,
  never fetched.
- ``sources``: ``load_yaml_mapping``, ``schema_errors_for`` and
  ``guarded_load``, so ``sources/basemaps.yaml`` is validated and reported
  exactly like the other ``sources/`` files.
- ``styles``: ``PUBLIC_BASE`` and ``find_disallowed_urls`` (contracts.md
  §8's backstop).

Nothing here writes to disk: ``cli.py`` puts every document into the output
tree through ``siteio``, the one writer allowed to (contracts.md §8).
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import defusedxml.ElementTree as defused_et
import httpx

from . import probe as probe_mod
from . import sanitize
from . import sources as sources_mod
from . import styles as styles_mod
from .manifest import bound_tileset_record, header_dict
from .pmtiles import COMPRESSIONS
from .probe import Limiter, ProbeOutcome, probe_archive
from .urlsafety import ensure_safe_to_fetch

#: Public base URL for the service (docs/contracts.md header note), the one
#: ``styles.py``/``documents.py``/``pages.py`` already share. Re-exported
#: here so this module's own callers and tests keep importing it from the
#: module they are testing.
PUBLIC_BASE = styles_mod.PUBLIC_BASE

#: Grace window for carrying a basemap set's previous build forward in
#: gateway.json even on a run where it fails to re-probe (task brief).
PREVIOUS_BUILD_GRACE = timedelta(days=7)

#: Cap for the S3 ListObjectsV2 XML listing (task brief), per page.
MAX_LISTING_BYTES = 1024 * 1024

#: Maximum number of ListObjectsV2 pages followed per listing (review
#: finding: `IsTruncated` must not be silently ignored, but pagination must
#: still be bounded).
MAX_LISTING_PAGES = 10

#: Review I1: the newest releases ``resolve_releases`` will probe looking
#: for one that probes completely, before falling back to "no release
#: currently probes completely". Unsliced, a theme the publisher stops
#: publishing (or a bucket that starts 503-ing) made it walk every release
#: in the listing, each with its own retries -- bounded enough to run past
#: sync.yml's job timeout and publish nothing at all, for the whole
#: service, not just this basemap set.
MAX_RELEASE_CANDIDATES = 5

#: A build identifier -- a release string like ``2026-11-18.0`` or a 12-hex
#: version token -- must be a safe URL path segment before it is ever used
#: to build a probe URL, a gateway key or a tile route (review finding).
#: Broader than ``SET_NAME_RE`` on purpose: a release string carries dots.
#: A dot-only value matches the character class and is refused by the
#: negative lookahead (``.``, ``..``, ``....``, …): no identifier this job
#: builds a path from may ever be one (contracts.md §1; task-13 brief E3).
_SAFE_SEGMENT_RE = re.compile(r"(?!\.+\Z)(?!.*\.\.)[A-Za-z0-9._~-]{1,64}")

#: Default location of the committed, generated basemap style documents
#: (basemaps/build-styles.mjs writes these; task 8 commits the output).
#: sync/src/portolan_tiles_sync/basemaps.py -> repo root is 3 parents up.
DEFAULT_STYLES_DIR = Path(__file__).resolve().parents[3] / "basemaps" / "styles"


class BasemapsConfigError(ValueError):
    """``sources/basemaps.yaml`` does not match the shape this module expects."""


# ---------------------------------------------------------------------------
# sources/basemaps.yaml
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SingleSetConfig:
    """A basemap set backed by one archive at a fixed URL (``kind: single``)."""

    name: str
    href: str
    read_url: str
    license: str | None
    attribution: str
    flavors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReleasesSetConfig:
    """A basemap set published as dated releases, one archive per theme
    (``kind: releases``)."""

    name: str
    listing_url: str
    url_template: str
    themes: tuple[str, ...]
    license: str | None
    attribution: str


@dataclass(frozen=True, slots=True)
class BasemapsConfig:
    """Every basemap set from ``sources/basemaps.yaml``, split by kind."""

    single: tuple[SingleSetConfig, ...]
    releases: tuple[ReleasesSetConfig, ...]


EMPTY_BASEMAPS_CONFIG = BasemapsConfig(single=(), releases=())

#: A basemap set name becomes a URL path segment (``/basemaps/{set}.json``)
#: and a ``gateway.json`` key (``{set}/{build}``), so it is restricted to
#: lower-case letters, digits and hyphens, first character alphanumeric, at
#: most 32 characters. ``schema/sources-basemaps.schema.json`` says the same.
SET_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

#: A style name becomes a ``basemaps/styles/{name}.json`` document name and
#: the landing page's link text/href (``pages.BASEMAP_STYLE_NAME_RE``). A
#: dot-only name is refused (task-13 brief E3), like every other identifier
#: this job turns into a path segment.
STYLE_NAME_RE = re.compile(r"(?!\.+\Z)(?!.*\.\.)[A-Za-z0-9._~-]{1,64}")

#: The file name every error line names (never the full path, which would
#: leak the build environment's directory layout -- the same rule
#: ``sources.load_yaml_mapping`` follows).
BASEMAPS_FILENAME = "basemaps.yaml"


@dataclass(frozen=True, slots=True)
class BasemapsConfigResult:
    """``sources/basemaps.yaml`` parsed, plus every error found in it.

    ``config`` holds only the sets that validated cleanly; ``errors`` is one
    line per problem, each naming the file and the key (the same shape
    ``sources.load_sources_dir`` reports for the other ``sources/`` files),
    so ``validate-sources`` can print them beside the rest and ``build`` can
    report them without a traceback.
    """

    config: BasemapsConfig
    errors: tuple[str, ...]


def _error(key: str, message: str) -> str:
    return f"{BASEMAPS_FILENAME} ({key}): {message}"


def _set_errors(name: str, entry: Mapping[str, Any]) -> list[str]:
    """The rules the JSON Schema cannot express: a theme has to make a legal
    *set* name once it is joined to its parent's name (``{set}-{theme}`` is
    what becomes a path segment and a gateway key, not the theme alone)."""
    errors: list[str] = []
    for theme in entry.get("themes") or []:
        if not isinstance(theme, str):
            continue
        combined = f"{name}-{theme}"
        if not SET_NAME_RE.fullmatch(combined):
            errors.append(
                _error(
                    f"sets/{name}/themes",
                    f"theme {theme!r} makes the set name {combined!r}, which is not "
                    "a legal basemap set name",
                )
            )
    return errors


def load_basemaps_config_file(path: str | Path) -> BasemapsConfigResult:
    """Validate and parse ``sources/basemaps.yaml`` (contracts.md §2/§6).

    Structural loading reuses ``sources.load_yaml_mapping`` -- the same
    size cap, UTF-8 check, duplicate-key check and anchor/alias
    "billion laughs" guard the other ``sources/`` files get -- and the shape
    is checked against ``schema/sources-basemaps.schema.json`` through
    ``sources.schema_errors_for``, so a wrong type, an unknown key, a
    duplicate flavor/theme, a non-``https`` URL, an unsafe set name and an
    unsafe style name are all reported as error *lines* naming the file and
    the key, never raised.

    A file with any error yields a ``config`` holding only the sets that
    validated; the caller decides what to do with a partially valid file
    (``cli.py``'s ``build`` carries the previous basemaps forward untouched
    rather than publishing from a half-read allowlist).
    """
    path = Path(path)
    try:
        document = sources_mod.load_yaml_mapping(path)
    except sources_mod.SourceFileError as exc:
        return BasemapsConfigResult(config=EMPTY_BASEMAPS_CONFIG, errors=(str(exc),))

    errors = list(
        sources_mod.schema_errors_for(
            document, "sources-basemaps.schema.json", filename=BASEMAPS_FILENAME
        )
    )

    sets = document.get("sets")
    if not isinstance(sets, dict):
        return BasemapsConfigResult(
            config=EMPTY_BASEMAPS_CONFIG,
            errors=tuple(errors or [_error("sets", "must be an object")]),
        )

    single: list[SingleSetConfig] = []
    releases: list[ReleasesSetConfig] = []
    for name, entry in sets.items():
        if not isinstance(name, str) or not SET_NAME_RE.fullmatch(name):
            # The schema already reported this; the set is simply not built.
            continue
        if not isinstance(entry, dict):
            continue
        errors.extend(_set_errors(name, entry))
        # Only a set with no error of its own is built, so every value read
        # below has already been type- and pattern-checked by the schema.
        # The two prefixes are the exact shapes ``schema_errors_for``
        # produces for this set: one for the set object itself
        # ("(sets/protomaps)") and one for anything inside it
        # ("(sets/protomaps/flavors)"). Matching the whole segment, not just
        # its start, keeps a sibling set called ``protomaps-extra`` from
        # suppressing this one.
        own = (f"{BASEMAPS_FILENAME} (sets/{name})", f"{BASEMAPS_FILENAME} (sets/{name}/")
        if any(error.startswith(own) for error in errors):
            continue
        kind = entry.get("kind")
        if kind == "single":
            single.append(
                SingleSetConfig(
                    name=name,
                    href=entry["href"],
                    read_url=entry["read_url"],
                    license=entry.get("license"),
                    attribution=entry["attribution"],
                    flavors=tuple(entry["flavors"]),
                )
            )
        elif kind == "releases":
            releases.append(
                ReleasesSetConfig(
                    name=name,
                    listing_url=entry["listing_url"],
                    url_template=entry["url_template"],
                    themes=tuple(entry["themes"]),
                    license=entry.get("license"),
                    attribution=entry["attribution"],
                )
            )
    return BasemapsConfigResult(
        config=BasemapsConfig(single=tuple(single), releases=tuple(releases)),
        errors=tuple(errors),
    )


def load_basemaps_config_guarded(path: str | Path) -> tuple[BasemapsConfig, list[str]]:
    """``load_basemaps_config_file`` under ``sources.guarded_load``, so a
    missing or unreadable file (or any unexpected failure at all) is an
    error line rather than a traceback that would abort the whole build."""
    result, guard_error = sources_mod.guarded_load(
        BASEMAPS_FILENAME, load_basemaps_config_file, Path(path)
    )
    if guard_error is not None or result is None:
        return EMPTY_BASEMAPS_CONFIG, [guard_error or f"{BASEMAPS_FILENAME}: could not be loaded"]
    return result.config, list(result.errors)


def load_basemaps_config(path: str | Path) -> BasemapsConfig:
    """``sources/basemaps.yaml`` as a ``BasemapsConfig``, raising
    ``BasemapsConfigError`` when the file has any error at all. For callers
    (and tests) that want a hard failure; ``build`` uses the guarded pair
    above instead."""
    result = load_basemaps_config_file(path)
    if result.errors:
        raise BasemapsConfigError("; ".join(result.errors))
    return result.config


# ---------------------------------------------------------------------------
# S3 bucket-listing XML (`kind: releases` release discovery)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ListingPage:
    """One page of an S3 ListObjectsV2 response: the release strings it
    held, and the pagination state needed to fetch the next one."""

    releases: list[str]
    is_truncated: bool
    next_token: str | None


def _parse_listing_page(xml_bytes: bytes, *, prefix: str) -> _ListingPage:
    """Parse one page of an S3 ListObjectsV2 XML listing: its
    ``CommonPrefixes`` (task brief: pick the lexically/greatest release),
    ``IsTruncated`` and ``NextContinuationToken`` (review finding:
    truncation must not be silently ignored).

    Parsed with ``defusedxml`` rather than a hand-configured
    ``xml.etree.ElementTree``: this is the only XML document this job ever
    parses, so a small, well-known, actively maintained dependency is a
    simpler way to rule out entity expansion and external entities than a
    bespoke parser configuration would be.

    ``prefix`` is the request's own ``prefix=`` query parameter (e.g.
    ``"tiles/"``); only ``CommonPrefixes/Prefix`` values are considered (the
    top-level ``<Prefix>`` just echoes the query and is ignored).
    """
    root = defused_et.fromstring(xml_bytes)
    releases: list[str] = []
    is_truncated = False
    next_token: str | None = None
    for element in root:
        tag = _local_tag(element.tag)
        if tag == "CommonPrefixes":
            for child in element:
                if _local_tag(child.tag) != "Prefix" or not child.text:
                    continue
                text = child.text
                if text.startswith(prefix) and text.endswith("/"):
                    releases.append(text[len(prefix) : -1])
        elif tag == "IsTruncated":
            is_truncated = (element.text or "").strip().lower() == "true"
        elif tag == "NextContinuationToken":
            next_token = element.text
    return _ListingPage(releases=releases, is_truncated=is_truncated, next_token=next_token)


def parse_release_listing(xml_bytes: bytes, *, prefix: str) -> list[str]:
    """The release strings in one page of an S3 ListObjectsV2 XML listing
    (see ``_parse_listing_page``; this single-page entry point is kept for
    callers/tests that only ever see one page). ``fetch_releases`` is the
    paginated, network-aware counterpart."""
    return _parse_listing_page(xml_bytes, prefix=prefix).releases


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _with_continuation_token(listing_url: str, token: str) -> str:
    """``listing_url`` with ``continuation-token={token}`` set (replacing
    any prior value), for following an S3 ListObjectsV2 ``NextContinuationToken``."""
    parts = urlsplit(listing_url)
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "continuation-token"
    ]
    query_pairs.append(("continuation-token", token))
    new_query = urlencode(query_pairs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


async def fetch_releases(
    client: httpx.AsyncClient, listing_url: str, *, limiter: Limiter
) -> tuple[list[str], list[str]]:
    """Fetch and parse the S3 release listing, following
    ``NextContinuationToken`` for up to ``MAX_LISTING_PAGES`` pages (review
    finding: a truncated first page was previously used as if it were
    complete). Each page goes through ``fetch_listing`` (same 1 MiB cap,
    same ``Limiter``).

    Returns ``(releases, warnings)``. If a page fails to fetch/parse, or the
    listing is still truncated after the page cap, a warning is recorded and
    only the releases seen on the pages fetched so far are returned (never
    an exception: a listing problem must not crash the whole run).
    """
    warnings: list[str] = []
    prefix = _listing_prefix(listing_url)
    releases: list[str] = []
    url = listing_url
    for page_number in range(1, MAX_LISTING_PAGES + 1):
        try:
            xml_bytes = await fetch_listing(client, url, limiter=limiter)
            page = _parse_listing_page(xml_bytes, prefix=prefix)
        except Exception as exc:  # noqa: BLE001 - one bad page must not crash the run
            warnings.append(
                f"release listing page {page_number} of {listing_url!r} failed "
                f"({exc}); using the releases seen on the pages fetched so far"
            )
            break
        releases.extend(page.releases)
        if not page.is_truncated or not page.next_token:
            break
        if page_number == MAX_LISTING_PAGES:
            warnings.append(
                f"release listing {listing_url!r} is still truncated after "
                f"{MAX_LISTING_PAGES} pages; using the releases seen so far"
            )
            break
        url = _with_continuation_token(listing_url, page.next_token)
    return releases, warnings


def valid_releases(releases: Sequence[str]) -> tuple[list[str], list[str]]:
    """Every release string matching the safe-URL-path-segment pattern
    (review finding: a release string is used to build probe URLs and
    gateway/build identifiers, so it must be validated before use).

    Returns ``(valid, warnings)``; an invalid entry is dropped with a
    warning rather than failing the whole listing.
    """
    valid: list[str] = []
    warnings: list[str] = []
    for release in releases:
        # task-13 brief E3: the same predicate every other build id goes
        # through, so a dot-only entry cannot slip in here alone.
        if _is_safe_build(release):
            valid.append(release)
        else:
            warnings.append(
                f"ignoring release listing entry {release!r}: not a safe URL path segment"
            )
    return valid, warnings


def _release_sort_key(release: str) -> tuple[str, int]:
    """``"2026-11-18.0"`` -> ``("2026-11-18", 0)``, so releases sort by date
    then by sequence number numerically (not lexically: ``.10`` > ``.2``)."""
    date, _, sequence = release.rpartition(".")
    try:
        return (date, int(sequence))
    except ValueError:
        return (release, 0)


def sorted_releases_desc(releases: Sequence[str]) -> list[str]:
    """Releases ordered newest-first (task brief: parse as (date, sequence))."""
    return sorted(releases, key=_release_sort_key, reverse=True)


class _ListingTooLarge(Exception):
    """The S3 listing response exceeded ``MAX_LISTING_BYTES``."""


class _UnsafeUrl(Exception):
    """``urlsafety.ensure_safe_to_fetch`` rejected a URL before any request
    was made (review fix round 5, ruling B) -- the same guard
    ``probe.py::_fetch_range`` puts in front of every archive range request,
    here in front of the one fetch this module makes on its own."""


async def fetch_listing(
    client: httpx.AsyncClient, url: str, *, limiter: Limiter, cap: int = MAX_LISTING_BYTES
) -> bytes:
    """A capped, streamed plain GET for the S3 bucket listing.

    Mirrors ``probe.py``'s streaming-and-capped pattern (abort as soon as the
    cap is exceeded, never buffer an unbounded body) and reuses its
    ``Limiter`` for concurrency bounds; it is not itself a PMTiles range
    request (the listing is a plain ``200``, not a ``206``), so it is its own
    small helper rather than a call into ``probe.py``'s range-specific one.

    Being its own helper, it carries its own copy of the one thing
    ``probe.py`` does before every request: ``urlsafety.ensure_safe_to_fetch``
    (review fix round 5, ruling B). The listing URL comes from
    ``sources/basemaps.yaml`` and each later page's URL is derived from the
    listing's own ``NextContinuationToken``, so neither is a compiled-in
    constant and both are checked here, before any connection is made.
    """
    unsafe = await ensure_safe_to_fetch(url)
    if unsafe:
        raise _UnsafeUrl(f"unsafe URL: {'; '.join(unsafe)}")
    headers = {"User-Agent": probe_mod.USER_AGENT}
    async with limiter.acquire(url):
        # task-13 brief E2: pinned on the request, not left to the client's
        # own setting -- a redirect then surfaces as an ordinary 3xx that
        # ``raise_for_status`` refuses, instead of being followed to a host
        # ``ensure_safe_to_fetch`` never saw.
        async with client.stream(
            "GET",
            url,
            headers=headers,
            timeout=probe_mod.PER_REQUEST_TIMEOUT,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > cap:
                    raise _ListingTooLarge(f"{url} returned more than {cap} bytes")
            return bytes(chunks)


def _listing_prefix(listing_url: str) -> str:
    """The ``prefix=`` query parameter of an S3 ``ListObjectsV2`` URL."""
    query = urlsplit(listing_url).query
    for part in query.split("&"):
        key, _, value = part.partition("=")
        if key == "prefix":
            return value
    return ""


# ---------------------------------------------------------------------------
# build records / gateway / TileJSON
# ---------------------------------------------------------------------------


def _build_record(outcome: ProbeOutcome, *, build: str) -> dict[str, Any]:
    """The probe-derived fields shared by a full.json basemap entry and its
    ``previous_build`` bookkeeping. ``vector_layers`` is carried along so
    ``tilejson_for_single``/``tilejson_for_theme`` can use it (contracts.md
    §8); it is an addition beyond contracts.md §6's worked example, which
    full.json's schema tolerates (its ``basemaps`` entries are unconstrained)
    and contracts.md §3 explicitly expects readers to ignore if unused."""
    assert outcome.header is not None  # only called on a successful probe
    return {
        "build": build,
        "read_url": outcome.read_url,
        "version": outcome.version,
        "header": header_dict(outcome.header),
        "vector_layers": outcome.vector_layers or [],
    }


def dropped_layers_warning(set_name: str, outcome: ProbeOutcome) -> str | None:
    """A warning when a basemap probe's ``vector_layers`` lost items at the
    input boundary, or ``None`` (task-13 brief E4).

    Parity with ``manifest.py``'s use of ``ProbeOutcome.vector_layers_dropped``
    for ordinary tilesets: a nonzero count is a note on an otherwise
    successful probe (``sanitize.bounded_vector_layers`` refused some
    entries or ran out of budget), never a probe failure -- and a basemap's
    layer list is what every published basemap style is written against, so
    silently losing part of it is exactly what an operator needs told."""
    if not outcome.vector_layers_dropped:
        return None
    return (
        f"basemap {set_name!r}: {outcome.vector_layers_dropped} vector_layers items "
        "(layers or field entries) dropped or cut by bounded_vector_layers"
    )


def gateway_entry(record: Mapping[str, Any]) -> dict[str, Any]:
    """One ``<set>/<build>`` entry of gateway.json's ``basemaps`` map
    (contracts.md §3; same shape as a vector entry)."""
    header = record["header"]
    return {
        "u": record["read_url"],
        "v": record["version"],
        "t": header["tile_type"],
        "z": [header["minzoom"], header["maxzoom"]],
    }


def _flatten_previous(record: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``previous_*`` fields of a full.json basemap entry (flat, like
    the rest of the entry) from an internal previous-build record, or all
    ``None`` when there is no previous build to carry."""
    if record is None:
        return {
            "previous_build": None,
            "previous_read_url": None,
            "previous_version": None,
            "previous_header": None,
            "previous_last_probed": None,
            "previous_last_ok": None,
        }
    return {
        "previous_build": record["build"],
        "previous_read_url": record["read_url"],
        "previous_version": record["version"],
        "previous_header": record["header"],
        "previous_last_probed": record.get("last_probed"),
        "previous_last_ok": record.get("last_ok"),
    }


_VERSION_RE = re.compile(r"[0-9a-f]{12}")
_VALID_TILE_TYPES = frozenset({"mvt", "png", "jpg", "webp", "avif"})
#: review ruling (round 4): `tile_compression` is a closed vocabulary, not
#: "any string" -- the very vocabulary pmtiles.py decodes headers into.
_VALID_TILE_COMPRESSIONS = frozenset(COMPRESSIONS.values())

#: Control characters (C0, DEL and C1) and lone surrogates (U+D800-U+DFFF,
#: task-13 brief A1 -- a string holding one has no UTF-8 encoding): never
#: legitimate in any of the text this module carries forward, and the reason
#: a hostile value can hide from a length- or character-class check.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")

#: Review ruling (round 4) limits for the values a previous manifest's
#: basemap entry may carry forward. Everything that has a shared cap in
#: ``sanitize`` uses that one instead (review fix round 5, ruling B): the
#: attribution caps are ``sanitize.MAX_ATTRIBUTION_LENGTH``/
#: ``MAX_ATTRIBUTION_JSON_BYTES``, the licence caps
#: ``sanitize.MAX_LICENSE_LENGTH``/``MAX_LICENSE_JSON_BYTES``, and every
#: ``vector_layers`` cap lives in ``sanitize.bounded_vector_layers``.
MAX_TIMESTAMP_CHARS = 40
MAX_STYLES = 100
MAX_ZOOM = 30


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    """A JSON number this job will re-serialize: not a bool (``True`` is an
    ``int`` in Python but ``true`` in JSON), and not NaN/±Infinity (which
    ``json.dumps`` would write as non-JSON ``NaN``/``Infinity`` tokens)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_safe_build(value: Any) -> bool:
    """A build identifier safe to put in a URL path, a gateway key and a
    tile route. ``_SAFE_SEGMENT_RE`` itself now refuses every dot-only
    value (task-13 brief E3: ``.``, ``..`` and ``....`` were all accepted
    before), so this is the type check plus that pattern."""
    return isinstance(value, str) and bool(_SAFE_SEGMENT_RE.fullmatch(value))


def _is_https_url(value: Any) -> bool:
    """``value`` parses (``urlsplit``) as ``https`` with a hostname, no
    userinfo, no port -- the same rule contracts.md §8's backstop and this
    module's own style-URL check use elsewhere, applied here to a previous
    manifest's ``read_url``/``previous_read_url`` before it can ever reach
    gateway.json's ``u`` field (review finding)."""
    if not isinstance(value, str):
        return False
    parts = urlsplit(value)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.port is None
    )


def _is_safe_version(value: Any) -> bool:
    return isinstance(value, str) and bool(_VERSION_RE.fullmatch(value))


def _is_valid_iso_or_none(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or len(value) > MAX_TIMESTAMP_CHARS:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _as_iso_or_none(value: Any) -> str | None:
    return value if _is_valid_iso_or_none(value) else None


def _normalize_header(value: Any) -> dict[str, Any] | None:
    """A full.json basemap entry's ``header``/``previous_header``, rebuilt
    field by field from validated primitives, or ``None`` if it is unusable
    (review ruling). ``tile_type``, ``tile_compression`` (both closed
    vocabularies -- the latter is ``pmtiles.COMPRESSIONS``, imported rather
    than restated) and ``minzoom``/``maxzoom`` are required; ``bounds``
    (exactly 4 finite numbers) and ``center`` (exactly 3) are omitted when
    malformed, and the TileJSON builder omits what the header omits.
    """
    if not isinstance(value, dict):
        return None
    tile_type = value.get("tile_type")
    if tile_type not in _VALID_TILE_TYPES:
        return None
    tile_compression = value.get("tile_compression")
    if tile_compression not in _VALID_TILE_COMPRESSIONS:
        return None
    minzoom = value.get("minzoom")
    maxzoom = value.get("maxzoom")
    if not _is_plain_int(minzoom) or not _is_plain_int(maxzoom):
        return None
    if not (0 <= minzoom <= maxzoom <= MAX_ZOOM):
        return None
    header: dict[str, Any] = {
        "tile_type": tile_type,
        "tile_compression": tile_compression,
        "minzoom": minzoom,
        "maxzoom": maxzoom,
    }
    for key, length in (("bounds", 4), ("center", 3)):
        field_value = value.get(key)
        if (
            isinstance(field_value, list)
            and len(field_value) == length
            and all(_is_finite_number(item) for item in field_value)
        ):
            header[key] = list(field_value)
    return header


def carried_attribution(value: Any) -> str:
    """``sanitize.plain_attribution`` applied to a value this module itself
    may already have written (review fix round 5, ruling B).

    ``plain_attribution`` is the project's one attribution rule and is used
    unchanged here -- tags removed, whitespace collapsed, control and bidi
    characters stripped, cut to 500 characters and to
    ``sanitize.MAX_ATTRIBUTION_JSON_BYTES`` of escaped JSON, and ``&``,
    ``<``, ``>``, ``"`` escaped last. Anything that is not a string becomes
    ``""``, exactly as it does on the registry path (``documents.py`` stores
    that ``""``; ``styles.py`` omits the field for it), so a basemap record's
    ``attribution`` is a string, never ``None``.

    The one thing this adds is the *decode* in front, for the same reason
    ``pages.py`` decodes before re-rendering: a basemap record read back
    from a previous manifest already holds ``plain_attribution``'s output,
    and escaping it a second time would turn ``&amp;`` into ``&amp;amp;``
    and drift one entity further every nightly run.
    ``decode_plain_attribution_entities`` reverses exactly the four entities
    ``plain_attribution`` introduces, in a single pass, so applying the pair
    is idempotent and an attribution that never contained an entity is
    unaffected.
    """
    if isinstance(value, str):
        value = sanitize.decode_plain_attribution_entities(value)
    return sanitize.plain_attribution(value)


def _normalize_license(value: Any) -> str | None:
    """A short licence label, or ``None``: never cut (a half licence name is
    worse than none), so an over-long or control-character-bearing one is
    dropped outright. Bounded by the shared character *and* byte caps
    (``sanitize.MAX_LICENSE_LENGTH``/``MAX_LICENSE_JSON_BYTES``) -- 100
    non-BMP characters is 1,200 bytes of escaped JSON."""
    if not isinstance(value, str) or len(value) > sanitize.MAX_LICENSE_LENGTH:
        return None
    if sanitize.json_len(value) > sanitize.MAX_LICENSE_JSON_BYTES:
        return None
    if _CONTROL_RE.search(value):
        return None
    return value


def _normalize_styles(value: Any) -> tuple[list[str], int]:
    """The ``styles`` list: style IDs that are safe path segments, at most
    ``MAX_STYLES``. Returns ``(styles, dropped_count)``."""
    if value is None:
        return [], 0
    if not isinstance(value, list):
        return [], 1
    styles: list[str] = []
    dropped = 0
    for item in value:
        if len(styles) >= MAX_STYLES:
            dropped += 1
        elif isinstance(item, str) and STYLE_NAME_RE.fullmatch(item):
            styles.append(item)
        else:
            dropped += 1
    return styles, dropped


def _normalize_vector_layers(value: Any) -> tuple[list[dict[str, Any]], int]:
    """``sanitize.bounded_vector_layers`` -- the project's one
    ``vector_layers`` bounding function, the very one ``probe.py`` applies
    to freshly probed archive metadata (review fix round 5, ruling B).

    It rebuilds every layer into a new dict with only ``id`` (required),
    ``description``, ``minzoom``/``maxzoom`` and ``fields``, applies the
    shared per-field character and escaped-JSON-byte caps, and stops at
    ``sanitize.VECTOR_LAYERS_BUDGET_BYTES`` of serialized output, so a
    carried-forward list is bounded by the same ceiling a probed one is.
    Returns ``(layers, dropped_count)``.
    """
    return sanitize.bounded_vector_layers(value)


def normalize_previous_entry(set_name: str, raw: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """The ONE normalizing reader for anything taken from a previous run's
    ``full.json basemaps[set_name]`` (review ruling, rounds 3 and 4). Every
    field is re-derived into a brand-new dict, from validated primitives --
    never the input object, never one of its nested containers, never an
    unknown key copied through, and never a value accepted on its Python
    type alone. Warnings name the set and the field, and never echo a raw
    value or a count-free detail of one.

    Returns ``(None, warnings)`` when the *current* part is unusable: the
    set then has no usable previous state at all. Otherwise returns a
    normalized entry. Every field, and its rule:

    =========================  =================================================
    field                      rule (invalid -> consequence)
    =========================  =================================================
    (the ``set_name`` key)     safe path segment ``[A-Za-z0-9._~-]{1,64}``, not
                               ``.``/``..`` -> whole entry dropped
    ``build``                  the same safe-path-segment rule -> entry dropped
    ``read_url``               ``https``, a hostname, no userinfo, no port
                               (``urlsplit``, never a prefix test) -> dropped
    ``version``               ``^[0-9a-f]{12}$`` -> entry dropped
    ``header``                 object; ``tile_type`` in ``_VALID_TILE_TYPES``;
                               ``tile_compression`` in ``pmtiles.COMPRESSIONS``;
                               plain-int ``0 <= minzoom <= maxzoom <= 30``
                               -> entry dropped
    ``header.bounds``          exactly 4 finite non-bool numbers -> omitted
    ``header.center``          exactly 3 finite non-bool numbers -> omitted
    ``attribution``            plain text (contracts.md §8: tags removed,
                               whitespace collapsed, cut to 500, then escaped)
                               -> ``None`` when not a string
    ``license``                string, <= 100 chars, no control chars -> ``None``
    ``styles``                 list of safe path segments, <= 100 -> others
                               dropped, one warning
    ``vector_layers``          list of <= 1000 objects, each rebuilt with only
                               ``id`` (string 1-500, no control chars; required),
                               ``description`` (string cut to 1000),
                               ``minzoom``/``maxzoom`` (plain int 0-30) and
                               ``fields`` (string -> string, <= 500 entries,
                               keys/values <= 200 chars, control chars stripped)
                               -> item dropped or value cut, one warning
    ``previous_build``         ``None`` -> the whole ``previous_*`` group is
                               ``None`` (the ordinary "no previous build" case,
                               no warning); otherwise the ``build`` rule
    ``previous_read_url``      the ``read_url`` rule
    ``previous_version``       the ``version`` rule
    ``previous_header``        the ``header`` rule (``bounds``/``center`` too)
    ``previous_last_ok``       ``datetime.fromisoformat``-parsable string of
                               <= 40 chars, or ``None``
    ``previous_last_probed``   the same timestamp rule, but not gating -> just
                               ``None``
    =========================  =================================================

    Any invalid field of the ``previous_*`` group except ``previous_last_probed``
    drops that whole group (one warning): a previous build is only ever used
    as a complete record. Every other key of ``raw`` -- including a top-level
    ``last_probed``/``last_ok``, which a basemap entry never has (only the
    ``previous_*`` pair exists; see ``_flatten_previous``) -- is dropped.

    This is the single boundary: every other function that touches a
    previous basemap entry (``resolve_single``/``resolve_releases``'s own
    lookups, every carry-forward branch, ``--skip-basemaps``) normalizes
    through this before the entry is used for anything, so
    ``gateway_entries_for``/the TileJSON builders only ever see already-safe
    values, and malformed content can never persist across runs (every
    entry this run writes to ``full.json`` is itself a normalized one).
    Normalizing an already-normalized entry is a no-op with no warnings.
    """
    if raw is None:
        return None, []  # no previous state at all: expected, not a warning
    malformed_state = [
        f"basemap set {set_name!r}: previous entry is malformed; "
        "treated as having no previous state"
    ]
    if not isinstance(set_name, str) or not SET_NAME_RE.fullmatch(set_name):
        # The map key itself becomes a gateway key and a TileJSON filename;
        # an unsafe one is never named back in the warning. The rule is the
        # very one sources/basemaps.yaml is validated against at config
        # load (SET_NAME_RE), so a name this run would never produce cannot
        # arrive from a previous manifest either.
        return None, [
            "a basemap set name in the previous manifest is not a safe "
            "identifier; the entry was dropped"
        ]

    if not isinstance(raw, dict):
        return None, malformed_state

    build = raw.get("build")
    read_url = raw.get("read_url")
    version = raw.get("version")
    header = _normalize_header(raw.get("header"))
    current_ok = (
        _is_safe_build(build)
        and _is_https_url(read_url)
        and _is_safe_version(version)
        and header is not None
    )
    if not current_ok:
        return None, malformed_state

    styles, styles_dropped = _normalize_styles(raw.get("styles"))
    vector_layers, layers_dropped = _normalize_vector_layers(raw.get("vector_layers"))
    warnings: list[str] = []
    if styles_dropped:
        warnings.append(
            f"basemap set {set_name!r}: dropped {styles_dropped} unusable "
            "entries of 'styles'"
        )
    if layers_dropped:
        warnings.append(
            f"basemap set {set_name!r}: dropped or cut {layers_dropped} unusable "
            "values in 'vector_layers'"
        )

    entry: dict[str, Any] = {
        "build": build,
        "read_url": read_url,
        "version": version,
        "header": header,
        "attribution": carried_attribution(raw.get("attribution")),
        "license": _normalize_license(raw.get("license")),
        "styles": styles,
        "vector_layers": vector_layers,
    }

    previous_build = raw.get("previous_build")
    if previous_build is None:
        entry.update(_flatten_previous(None))
        return entry, warnings

    previous_read_url = raw.get("previous_read_url")
    previous_version = raw.get("previous_version")
    previous_header = _normalize_header(raw.get("previous_header"))
    previous_last_ok = raw.get("previous_last_ok")
    previous_ok = (
        _is_safe_build(previous_build)
        and _is_https_url(previous_read_url)
        and _is_safe_version(previous_version)
        and previous_header is not None
        and _is_valid_iso_or_none(previous_last_ok)
    )
    if not previous_ok:
        entry.update(_flatten_previous(None))
        warnings.append(f"basemap set {set_name!r}: previous build record malformed; dropped")
        return entry, warnings

    entry.update(
        _flatten_previous(
            {
                "build": previous_build,
                "read_url": previous_read_url,
                "version": previous_version,
                "header": previous_header,
                "last_probed": _as_iso_or_none(raw.get("previous_last_probed")),
                "last_ok": previous_last_ok,
            }
        )
    )
    return entry, warnings


def gateway_entries_for(set_name: str, entry: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The current build's gateway key, plus the previous build's (when
    ``entry["previous_build"]`` is set) -- contracts.md §3's ``<set>/<build>``
    keys, for one set's full.json entry. Public: also used by the CLI to
    rebuild gateway.json's basemaps entries from a carried-forward full
    manifest on a ``--skip-basemaps`` run.

    ``entry`` must already be normalized -- either built fresh by
    ``resolve_single``/``resolve_releases`` (inherently well-formed), or
    produced by ``normalize_previous_entry`` (the single boundary for
    anything read back from a previous manifest); this function does not
    re-validate it.
    """
    entries = {f"{set_name}/{entry['build']}": gateway_entry(entry)}
    if entry.get("previous_build") is not None:
        previous = {
            "read_url": entry["previous_read_url"],
            "version": entry["previous_version"],
            "header": entry["previous_header"],
        }
        entries[f"{set_name}/{entry['previous_build']}"] = gateway_entry(previous)
    return entries


def _within_grace(last_ok_iso: str | None, now_iso: str) -> bool:
    if not last_ok_iso:
        return False
    age = datetime.fromisoformat(now_iso) - datetime.fromisoformat(last_ok_iso)
    return age < PREVIOUS_BUILD_GRACE


async def _reevaluate_previous_build(
    *,
    candidate_build: str,
    url: str,
    stored: Mapping[str, Any] | None,
    now_iso: str,
    client: httpx.AsyncClient,
    limiter: Limiter,
    label: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Re-probe ``url`` (expected to serve ``candidate_build``) every run
    (review finding: a previous build was never re-verified once the
    current build stopped changing). Keeps it if the probe succeeds and
    actually matches ``candidate_build``'s content, or if ``stored`` (the
    same candidate's own previously recorded state) is within the 7-day
    grace window; otherwise drops it, with a warning either way except on
    an unqualified success.
    """
    warnings: list[str] = []
    outcome = await probe_archive(client, url, limiter=limiter)
    if outcome.ok:
        record = _build_record(outcome, build=candidate_build)
        dropped = dropped_layers_warning(f"{label} previous build", outcome)
        if dropped is not None:
            warnings.append(dropped)
        return {**record, "last_probed": now_iso, "last_ok": now_iso}, warnings
    if (
        stored is not None
        and stored.get("build") == candidate_build
        and _within_grace(stored.get("last_ok"), now_iso)
    ):
        kept = dict(stored)
        kept["last_probed"] = now_iso
        warnings.append(
            f"{label}: previous build {candidate_build!r} failed to re-probe "
            f"({outcome.fail_reason}); kept via the 7-day grace window"
        )
        return kept, warnings
    warnings.append(
        f"{label}: previous build {candidate_build!r} failed to re-probe "
        f"({outcome.fail_reason}) and is outside the 7-day grace window; dropped"
    )
    return None, warnings


def build_tilejson(
    *,
    set_name: str,
    description: str,
    build: str,
    header: Mapping[str, Any],
    vector_layers: list[dict[str, Any]],
    attribution: str,
    source_href: str,
    version: str,
) -> dict[str, Any]:
    """TileJSON 3.0.0 for one basemap set/build (contracts.md §8).

    ``bounds``/``center`` are both optional in TileJSON 3.0.0 and are
    emitted only when the header has them: ``_normalize_header`` omits a
    malformed pair rather than inventing one, and a missing key must not
    crash the run that carries such an entry forward (review round 4).
    """
    return {
        "tilejson": "3.0.0",
        "name": set_name,
        "description": description,
        "attribution": attribution,
        "scheme": "xyz",
        "tiles": [f"{PUBLIC_BASE}/basemaps/tiles/{set_name}/{build}/{{z}}/{{x}}/{{y}}.mvt"],
        "minzoom": header["minzoom"],
        "maxzoom": header["maxzoom"],
        **({"bounds": list(header["bounds"])} if "bounds" in header else {}),
        **({"center": list(header["center"])} if "center" in header else {}),
        "vector_layers": vector_layers,
        "portolan:source": source_href,
        "portolan:version": version,
    }


# ---------------------------------------------------------------------------
# style discovery: which basemaps/styles/*.json reference which set
# ---------------------------------------------------------------------------


def discover_style_references(styles_dir: Path) -> dict[str, list[str]]:
    """Map each basemap set name (a TileJSON filename stem, e.g.
    ``"protomaps"``, or ``"{set}-{theme}"`` for a ``releases`` set) to the
    sorted style IDs
    (``basemaps/styles/*.json`` filename stems) whose sources reference its
    TileJSON, for full.json's ``styles`` list (contracts.md §6).
    """
    references: dict[str, set[str]] = defaultdict(set)
    prefix = f"{PUBLIC_BASE}/basemaps/"
    if not styles_dir.is_dir():
        return {}
    for style_path in sorted(styles_dir.glob("*.json")):
        style_id = style_path.stem
        document = json.loads(style_path.read_text())
        for source in document.get("sources", {}).values():
            url = source.get("url") if isinstance(source, dict) else None
            if isinstance(url, str) and url.startswith(prefix) and url.endswith(".json"):
                set_name = url[len(prefix) : -len(".json")]
                references[set_name].add(style_id)
    return {set_name: sorted(ids) for set_name, ids in references.items()}


# ---------------------------------------------------------------------------
# single (Protomaps)
# ---------------------------------------------------------------------------


async def resolve_single(
    cfg: SingleSetConfig,
    *,
    previous: Mapping[str, Any] | None,
    client: httpx.AsyncClient,
    limiter: Limiter,
    now_iso: str,
    styles: list[str],
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]], list[str]]:
    """Resolve one ``single`` basemap set.

    Returns ``(full_entry_or_None, gateway_entries, warnings)``. A failed
    probe never changes the pointer (task brief): it keeps the previous
    entry unchanged, or leaves the set absent on the very first run.
    """
    outcome = await probe_archive(client, cfg.read_url, limiter=limiter)
    warnings: list[str] = []

    if not outcome.ok:
        if previous is None:
            warnings.append(
                f"basemap {cfg.name!r}: initial probe of {cfg.read_url} failed "
                f"({outcome.fail_reason}); left absent this run"
            )
            return None, {}, warnings
        warnings.append(
            f"basemap {cfg.name!r}: probe of {cfg.read_url} failed "
            f"({outcome.fail_reason}); keeping previous build {previous['build']!r}"
        )
        return dict(previous), gateway_entries_for(cfg.name, previous), warnings

    build = outcome.version
    record = _build_record(outcome, build=build)
    dropped = dropped_layers_warning(cfg.name, outcome)
    if dropped is not None:
        warnings.append(dropped)

    # A `single` set has exactly one URL, which this very probe just showed
    # serves `build`. A previous build can therefore never be re-verified as
    # still present (there is no second URL for its bytes to live at, and
    # this probe already proved the one URL there is now serves something
    # else) -- previous_build is always None here, by construction rather
    # than by a wasted re-probe of the same URL.
    if previous is not None and previous["build"] != build:
        warnings.append(
            f"basemap {cfg.name!r}: build changed from {previous['build']!r} to "
            f"{build!r}; the previous build is no longer reachable at this URL "
            "and was dropped"
        )

    entry = {
        **record,
        "attribution": carried_attribution(cfg.attribution),
        "license": _normalize_license(cfg.license),
        "styles": list(styles),
        **_flatten_previous(None),
    }
    return entry, gateway_entries_for(cfg.name, entry), warnings


def tilejson_for_single(cfg: SingleSetConfig, entry: Mapping[str, Any]) -> dict[str, Any]:
    return build_tilejson(
        set_name=cfg.name,
        description=f"{cfg.name.capitalize()} vector basemap",
        build=entry["build"],
        header=entry["header"],
        vector_layers=entry.get("vector_layers", []),
        attribution=entry["attribution"],
        source_href=cfg.href,
        version=entry["version"],
    )


# ---------------------------------------------------------------------------
# releases
# ---------------------------------------------------------------------------


async def _probe_release_themes(
    cfg: ReleasesSetConfig, release: str, *, client: httpx.AsyncClient, limiter: Limiter
) -> dict[str, ProbeOutcome]:
    outcomes: dict[str, ProbeOutcome] = {}
    for theme in cfg.themes:
        url = cfg.url_template.format(release=release, theme=theme)
        outcomes[theme] = await probe_archive(client, url, limiter=limiter)
    return outcomes


async def _reevaluate_theme_previous_build(
    cfg: ReleasesSetConfig,
    theme: str,
    *,
    previous: Mapping[str, Any] | None,
    client: httpx.AsyncClient,
    limiter: Limiter,
    now_iso: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Whatever ``previous["previous_build"]`` currently is for this
    theme, re-verified via ``_reevaluate_previous_build`` -- called every
    run, independent of whether the *current* build changed (review
    finding). Returns ``(None, [])`` when there is nothing to re-verify.
    ``previous`` is always either ``None`` or an already-normalized entry
    (``normalize_previous_entry`` runs once, before this is ever reached),
    so its ``previous_*`` fields are trusted here without re-validation."""
    if previous is None or previous.get("previous_build") is None:
        return None, []
    stored = {
        "build": previous["previous_build"],
        "read_url": previous["previous_read_url"],
        "version": previous["previous_version"],
        "header": previous["previous_header"],
        "last_probed": previous.get("previous_last_probed"),
        "last_ok": previous.get("previous_last_ok"),
    }
    url = cfg.url_template.format(release=stored["build"], theme=theme)
    return await _reevaluate_previous_build(
        candidate_build=stored["build"],
        url=url,
        stored=stored,
        now_iso=now_iso,
        client=client,
        limiter=limiter,
        label=f"basemap {f'{cfg.name}-{theme}'!r}",
    )


async def resolve_releases(
    cfg: ReleasesSetConfig,
    *,
    previous_by_theme: Mapping[str, Mapping[str, Any] | None],
    client: httpx.AsyncClient,
    limiter: Limiter,
    now_iso: str,
    style_refs: Mapping[str, list[str]],
    listing_xml: bytes | None = None,
    probe_deadline_seconds: float = probe_mod.DEFAULT_PROBE_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, dict[str, Any] | None], dict[str, dict[str, dict[str, Any]]], list[str]]:
    """Resolve every theme of one ``releases`` basemap set together (they
    share one release; task brief: pick the greatest release whose archives
    ALL probe successfully, falling back on an incomplete newest release).
    Every theme's previous build (if any) is re-verified this same run,
    whether or not the current build changed (review finding).

    The candidate loop below tries at most ``MAX_RELEASE_CANDIDATES``
    releases, newest first, and is bounded by a wall-clock deadline in the
    style of ``probe.probe_many`` (review I1): unbounded, one theme the
    publisher stopped publishing (or a bucket that started 503-ing) made it
    walk every release in the listing with its own retries each, long
    enough to run past the whole sync job's timeout and publish nothing at
    all -- not just this basemap set. Either limit reached falls through
    to the same "no release currently probes completely" branch a listing
    with no complete release already uses.

    Returns ``(full_entries_by_theme_set, gateway_entries_by_theme_set, warnings)``.
    """
    warnings: list[str] = []

    if listing_xml is None:
        releases, listing_warnings = await fetch_releases(client, cfg.listing_url, limiter=limiter)
        warnings.extend(listing_warnings)
    else:
        try:
            releases = parse_release_listing(listing_xml, prefix=_listing_prefix(cfg.listing_url))
        except Exception as exc:  # noqa: BLE001 - a malformed listing must not crash the build
            warnings.append(
                f"basemap set {cfg.name!r}: failed to parse the release listing ({exc})"
            )
            releases = []

    releases, release_warnings = valid_releases(releases)
    warnings.extend(release_warnings)
    candidates = sorted_releases_desc(releases)[:MAX_RELEASE_CANDIDATES]

    deadline_at = clock() + probe_deadline_seconds
    selected_release: str | None = None
    selected_outcomes: dict[str, ProbeOutcome] = {}
    for candidate in candidates:
        if clock() >= deadline_at:
            warnings.append(
                f"basemap set {cfg.name!r}: release selection deadline "
                f"({probe_deadline_seconds}s) exceeded before any candidate release "
                "probed completely; trying no further releases"
            )
            break
        outcomes = await _probe_release_themes(cfg, candidate, client=client, limiter=limiter)
        failed = [theme for theme, outcome in outcomes.items() if not outcome.ok]
        if not failed:
            selected_release = candidate
            selected_outcomes = outcomes
            break
        warnings.append(
            f"basemap set {cfg.name!r}: release {candidate!r} is incomplete "
            f"(themes failed to probe: {failed}); trying an older release"
        )
        for theme in failed:
            warnings.append(
                f"basemap {f'{cfg.name}-{theme}'!r}: release {candidate!r} probe "
                f"failed ({outcomes[theme].fail_reason})"
            )

    full_entries: dict[str, dict[str, Any] | None] = {}
    gateway_entries: dict[str, dict[str, dict[str, Any]]] = {}

    if selected_release is None:
        for theme in cfg.themes:
            theme_set = f"{cfg.name}-{theme}"
            previous = previous_by_theme.get(theme)
            if previous is None:
                warnings.append(
                    f"basemap {theme_set!r}: no release currently probes completely; "
                    "left absent this run"
                )
                full_entries[theme_set] = None
                gateway_entries[theme_set] = {}
                continue
            warnings.append(
                f"basemap {theme_set!r}: no release currently probes completely; "
                f"keeping previous build {previous['build']!r}"
            )
            new_previous, pb_warnings = await _reevaluate_theme_previous_build(
                cfg, theme, previous=previous, client=client, limiter=limiter, now_iso=now_iso
            )
            warnings.extend(pb_warnings)
            entry = {**previous, **_flatten_previous(new_previous)}
            full_entries[theme_set] = entry
            gateway_entries[theme_set] = gateway_entries_for(theme_set, entry)
        return full_entries, gateway_entries, warnings

    for theme in cfg.themes:
        theme_set = f"{cfg.name}-{theme}"
        outcome = selected_outcomes[theme]
        record = _build_record(outcome, build=selected_release)
        dropped = dropped_layers_warning(theme_set, outcome)
        if dropped is not None:
            warnings.append(dropped)
        previous = previous_by_theme.get(theme)

        new_previous: dict[str, Any] | None
        if previous is not None and previous["build"] == selected_release:
            # The current build is unchanged: re-verify whatever previous
            # build was already on record (if any) -- this is the steady
            # state, and exactly the case the review flagged as never being
            # re-checked.
            new_previous, pb_warnings = await _reevaluate_theme_previous_build(
                cfg, theme, previous=previous, client=client, limiter=limiter, now_iso=now_iso
            )
            warnings.extend(pb_warnings)
        elif previous is not None:
            # The current build just changed: the old current becomes the
            # new candidate previous build, re-probed once on its own URL
            # (it has no grace history yet as a "previous" build, so a
            # failed first probe here drops it immediately).
            old_release = previous["build"]
            url = cfg.url_template.format(release=old_release, theme=theme)
            new_previous, pb_warnings = await _reevaluate_previous_build(
                candidate_build=old_release,
                url=url,
                stored=None,
                now_iso=now_iso,
                client=client,
                limiter=limiter,
                label=f"basemap {theme_set!r}",
            )
            warnings.extend(pb_warnings)
        else:
            new_previous = None

        entry = {
            **record,
            "attribution": carried_attribution(cfg.attribution),
            "license": _normalize_license(cfg.license),
            "styles": list(style_refs.get(theme_set, [])),
            **_flatten_previous(new_previous),
        }
        full_entries[theme_set] = entry
        gateway_entries[theme_set] = gateway_entries_for(theme_set, entry)

    return full_entries, gateway_entries, warnings


def tilejson_for_theme(
    cfg: ReleasesSetConfig, theme: str, entry: Mapping[str, Any]
) -> dict[str, Any]:
    set_name = f"{cfg.name}-{theme}"
    source_href = cfg.url_template.format(release=entry["build"], theme=theme)
    # The description is built from ``cfg.name``, not a hardcoded publisher:
    # this function is generic over any ``kind: releases`` set, and the one
    # set that ever used it (Overture) was withdrawn with issue #63. A
    # literal "Overture Maps" here would have mislabelled whatever set
    # #63's replacement turns out to be.
    return build_tilejson(
        set_name=set_name,
        description=f"{cfg.name} {theme} theme",
        build=entry["build"],
        header=entry["header"],
        vector_layers=entry.get("vector_layers", []),
        attribution=entry["attribution"],
        source_href=source_href,
        version=entry["version"],
    )


def tilejson_from_entry(set_name: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild one set's TileJSON purely from its full.json ``basemaps``
    entry, with no config/``cfg`` needed (``full.json``'s basemaps schema
    does not record a separate publisher ``href`` distinct from
    ``read_url``, so ``read_url`` doubles as ``portolan:source`` here).
    Used on a ``--skip-basemaps`` run to re-emit TileJSON for basemaps
    carried forward from a previous manifest, without loading
    ``sources/basemaps.yaml`` or touching the network (review finding)."""
    return build_tilejson(
        set_name=set_name,
        description=f"{set_name} vector basemap",
        build=entry["build"],
        header=entry["header"],
        vector_layers=entry.get("vector_layers", []),
        attribution=entry["attribution"],
        source_href=entry["read_url"],
        version=entry["version"],
    )


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BasemapsResult:
    """Everything a ``build`` run needs to finish writing basemaps."""

    full_basemaps: dict[str, dict[str, Any]]
    gateway_basemaps: dict[str, dict[str, Any]]
    tilejson: dict[str, dict[str, Any]]
    warnings: list[str]


def bound_basemap_record(
    set_name: str, record: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """One basemap record held to the registry's own per-record byte budget
    (review fix round 5, ruling B).

    ``manifest.bound_tileset_record`` is applied unchanged: a basemap record
    has the same ``vector_layers``-dominated shape as a tileset record, so
    the existing function's fixed shrink order (a layer's ``fields`` first,
    then its ``description``, then whole layers from the end, always keeping
    the ids that fit) already gives up the least valuable information first,
    and the ceiling is the same ``manifest.MAX_TILESET_RECORD_BYTES``.
    """
    return bound_tileset_record(f"basemap {set_name!r}", record)


def bound_basemap_tilejson(
    set_name: str, document: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """The TileJSON document for one set, held to the same ceiling.

    The record's budget does not imply the document's: TileJSON adds the
    tile-URL template, the name/description and ``portolan:*`` fields on top
    of the same ``vector_layers``. So the same bounding function is applied
    to the document too, which keeps ``/basemaps/{set}.json`` inside
    ``manifest.MAX_TILESET_RECORD_BYTES`` just like a tileset's
    ``tilejson.json``.
    """
    return bound_tileset_record(f"basemap {set_name!r} TileJSON", document)


def _collect(
    result: dict[str, tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]],
) -> BasemapsResult:
    """Bound every record and TileJSON document, then assemble the result.

    The single chokepoint both the resolution path and the carry-forward
    path funnel through, so neither can publish an unbounded record.
    """
    full_basemaps: dict[str, dict[str, Any]] = {}
    gateway_basemaps: dict[str, dict[str, Any]] = {}
    tilejson: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for set_name, (entry, gw_entries, document) in result.items():
        bounded_entry, entry_warning = bound_basemap_record(set_name, entry)
        if entry_warning is not None:
            warnings.append(entry_warning)
        bounded_document, document_warning = bound_basemap_tilejson(set_name, document)
        if document_warning is not None:
            warnings.append(document_warning)
        full_basemaps[set_name] = bounded_entry
        gateway_basemaps.update(gw_entries)
        tilejson[set_name] = bounded_document
    return BasemapsResult(
        full_basemaps=full_basemaps,
        gateway_basemaps=gateway_basemaps,
        tilejson=tilejson,
        warnings=warnings,
    )


def carry_forward_basemaps(
    previous_full: Mapping[str, Any] | None, *, warnings: Sequence[str] = ()
) -> BasemapsResult:
    """Whatever basemaps a previous manifest already published, carried
    forward untouched -- with no config and no network.

    Used by ``build --skip-basemaps`` and by ``build`` when
    ``sources/basemaps.yaml`` has any error at all: in both cases the run
    must not regress the live site by erasing basemaps it simply did not
    resolve this time. ``gateway.json``'s entries and each set's TileJSON
    are rebuilt purely from the previous ``full.json``.

    Every entry goes through ``normalize_previous_entry``, the single
    boundary for anything read from a previous manifest, so a malformed
    entry (or a ``basemaps`` section that is not even an object) is dropped
    or cleaned with a warning rather than copied through raw.
    """
    collected: dict[str, tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]] = {}
    notes = list(warnings)
    raw_basemaps = (previous_full or {}).get("basemaps", {})
    if not isinstance(raw_basemaps, dict):
        notes.append(
            "basemaps section of the previous manifest is malformed (not an "
            "object); treated as empty"
        )
        raw_basemaps = {}
    for set_name, raw_entry in raw_basemaps.items():
        entry, entry_warnings = normalize_previous_entry(set_name, raw_entry)
        notes.extend(entry_warnings)
        if entry is None:
            continue
        collected[set_name] = (
            entry,
            gateway_entries_for(set_name, entry),
            tilejson_from_entry(set_name, entry),
        )
    result = _collect(collected)
    return BasemapsResult(
        full_basemaps=result.full_basemaps,
        gateway_basemaps=result.gateway_basemaps,
        tilejson=result.tilejson,
        warnings=[*notes, *result.warnings],
    )


async def resolve_basemaps(
    config: BasemapsConfig,
    *,
    previous_full: Mapping[str, Any] | None,
    client: httpx.AsyncClient,
    limiter: Limiter | None = None,
    now_iso: str,
    styles_dir: Path = DEFAULT_STYLES_DIR,
) -> BasemapsResult:
    """Resolve every configured basemap set (task brief; docs/contracts.md
    §3, §6, §8). No I/O beyond the probes/listing fetch and reading the
    committed style documents under ``styles_dir`` (never written to).

    Tolerant of a malformed previous manifest and of an unexpected
    exception resolving any one set (review finding): a previous run's
    ``basemaps`` section that is not an object, or one set's entry within
    it that does not normalize cleanly (``normalize_previous_entry``, the
    single boundary for anything read from a previous manifest), is
    treated as "no previous state for that set", with a warning naming
    the set -- never the raw content -- rather than crashing. Each basemap
    *set*
    (one ``single`` config, or one whole ``releases`` config -- its themes
    share one release selection, so this module already treats them as one
    unit elsewhere) is resolved in isolation: an unexpected exception is
    caught, reported as a warning, and that set's previous entry (if any
    and if well-formed) is carried forward unchanged instead, or the set
    is left absent -- the rest of the build, and every other set,
    proceeds regardless. ``asyncio.CancelledError``/``KeyboardInterrupt``
    are not caught here; they propagate as usual.
    """
    limiter = limiter or Limiter()
    raw_basemaps = (previous_full or {}).get("basemaps", {})
    style_refs = discover_style_references(styles_dir)

    collected: dict[str, tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]] = {}
    warnings: list[str] = []

    if isinstance(raw_basemaps, dict):
        previous_basemaps: Mapping[str, Any] = raw_basemaps
    else:
        previous_basemaps = {}
        warnings.append(
            "basemaps section of the previous manifest is malformed (not an "
            "object); treated as empty"
        )

    for cfg in config.single:
        previous, validation_warnings = normalize_previous_entry(
            cfg.name, previous_basemaps.get(cfg.name)
        )
        warnings.extend(validation_warnings)
        try:
            entry, gw_entries, set_warnings = await resolve_single(
                cfg,
                previous=previous,
                client=client,
                limiter=limiter,
                now_iso=now_iso,
                styles=style_refs.get(cfg.name, []),
            )
            warnings.extend(set_warnings)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:  # noqa: BLE001 - one set's bug must not crash the build
            warnings.append(
                f"basemap set {cfg.name!r}: internal error: {type(exc).__name__}"
            )
            entry = previous  # already validated well-formed, or None
            gw_entries = gateway_entries_for(cfg.name, previous) if previous else {}
        if entry is not None:
            collected[cfg.name] = (entry, gw_entries, tilejson_for_single(cfg, entry))

    for cfg in config.releases:
        previous_by_theme: dict[str, dict[str, Any] | None] = {}
        for theme in cfg.themes:
            theme_set = f"{cfg.name}-{theme}"
            validated, validation_warnings = normalize_previous_entry(
                theme_set, previous_basemaps.get(theme_set)
            )
            warnings.extend(validation_warnings)
            previous_by_theme[theme] = validated
        try:
            full_entries, gw_entries_by_theme, set_warnings = await resolve_releases(
                cfg,
                previous_by_theme=previous_by_theme,
                client=client,
                limiter=limiter,
                now_iso=now_iso,
                style_refs=style_refs,
            )
            warnings.extend(set_warnings)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as exc:  # noqa: BLE001 - one set's bug must not crash the build
            warnings.append(
                f"basemap set {cfg.name!r}: internal error: {type(exc).__name__}"
            )
            full_entries = {}
            gw_entries_by_theme = {}
            for theme in cfg.themes:
                theme_set = f"{cfg.name}-{theme}"
                previous = previous_by_theme.get(theme)
                full_entries[theme_set] = previous
                gw_entries_by_theme[theme_set] = (
                    gateway_entries_for(theme_set, previous) if previous else {}
                )
        for theme in cfg.themes:
            theme_set = f"{cfg.name}-{theme}"
            entry = full_entries.get(theme_set)
            if entry is not None:
                collected[theme_set] = (
                    entry,
                    gw_entries_by_theme.get(theme_set, {}),
                    tilejson_for_theme(cfg, theme, entry),
                )

    result = _collect(collected)
    return BasemapsResult(
        full_basemaps=result.full_basemaps,
        gateway_basemaps=result.gateway_basemaps,
        tilejson=result.tilejson,
        warnings=[*warnings, *result.warnings],
    )


# ---------------------------------------------------------------------------
# the "no foreign URL" backstop for basemaps/styles/*.json (task brief)
# ---------------------------------------------------------------------------

#: The merge makes this module's own copy redundant (review fix round 5,
#: ruling E): ``styles.find_disallowed_urls`` is contracts.md §8's backstop
#: itself, and it is strictly stronger than the local version was -- it
#: normalizes ASCII whitespace/control characters and ``\`` -> ``/`` before
#: judging, refuses a non-string or over-long object key, bounds the walk's
#: depth, and recognises a service URL by parsing rather than by prefix. So
#: the local copy is gone and this is the one Python implementation.
#: ``basemaps/build-styles.mjs`` keeps its own JavaScript twin, because it
#: runs in Node before any Python sees the files.
find_foreign_urls = styles_mod.find_disallowed_urls
