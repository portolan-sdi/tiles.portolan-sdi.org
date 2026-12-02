"""Resolve and rebuild publishers' MapLibre styles (task brief; contracts.md
§1 style ID, §2 ``/styles/…`` route, §6 ``styles`` sections, §8 last bullet).

A publisher's style is fetched once (capped, like ``probe.py``'s archive
reads), its vector/raster PMTiles sources are matched against this run's own
tilesets of the same catalog, and a published style is **rebuilt from an
allowlist** -- never the publisher's document copied and patched. Only the
top-level keys, rewritten source shape, and layer keys contracts.md §8 names
survive; everything else (an unknown top-level key, a layer's own
``metadata``, ``sprite``/``terrain``/``sky``/``projection``) is dropped. A
final backstop (``find_disallowed_urls``) still walks the rebuilt document
for anything that looks like a URL outside ``PUBLIC_BASE``, as defence in
depth against a bug in the rebuild, not as the primary defence.

Source resolution (``_archive_url``, ``_tiles_archive``, ``match_archive``,
``pmtiles_sources``) is ported from the read-only reference
``~/repos/portolan-registry-qgis/portolan_registry_qgis/core/style.py``.

``rewrite_style`` and ``find_disallowed_urls`` are the pure core (no I/O, easy
to unit test). ``fetch_capped`` and ``resolve_one_style`` do the per-style
network I/O (including the "previous published copy" fallback). ``build_styles``
is the async orchestrator ``cli.py`` calls once per ``build`` run: it mutates
the run's ``full.json`` in place (``styles`` section, each tileset's ``styles``
list) and returns the style documents that must be written to disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import posixpath
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from . import ids, manifest, sanitize
from .models import Collection, StyleCandidate
from .pmtiles import TILE_EXTENSIONS as _TILE_EXTENSIONS
from .probe import Limiter
from .urlsafety import ensure_safe_to_fetch

logger = logging.getLogger(__name__)

#: contracts.md: the service's own base URL. A single constant so tests (and,
#: eventually, other config) can override it instead of hardcoding the string.
PUBLIC_BASE = "https://tiles.portolan-sdi.org"

#: Style fetches: one GET, 10s timeout, 2MB cap, no redirects (task brief;
#: same streaming-cap approach as probe.py's archive reads).
STYLE_FETCH_TIMEOUT = 10.0
STYLE_MAX_BYTES = 2 * 1024 * 1024

#: contracts.md §8 "Bounds": at most this many styles are processed per
#: collection, and the rest are skipped with one warning per collection
#: naming the count. Applied BEFORE any fetch (task-13 brief C1): a
#: collection advertising 600 style assets must cost 20 requests, not 600.
MAX_STYLES_PER_COLLECTION = 20

#: Statuses a style's target tileset must have in this run's manifest
#: (task brief: "the style-level allowlist").
_ALLOWED_TILESET_STATUSES = frozenset({"ok", "degraded"})

#: The one metadata field exempt from the URL-allowlist walk (contracts.md
#: §8), and the only place it may be written.
_METADATA_SOURCE_KEY = "portolan:source"

#: contracts.md §8: "all recursive walks carry an explicit depth limit of 64
#: and reject beyond it." Shared by the backstop walk and the light/transition
#: shape check below.
MAX_WALK_DEPTH = 64

#: contracts.md §8: top-level publisher keys dropped with a note (naming the
#: key itself -- never publisher content -- is safe).
_NOTED_DROPPED_TOP_LEVEL_KEYS = {
    "sprite": "sprite dropped",
    "terrain": "terrain dropped",
    "sky": "sky dropped",
    "projection": "projection dropped",
}

#: contracts.md §8: a kept layer is reduced to exactly these keys.
_LAYER_KEYS = (
    "id",
    "type",
    "source",
    "source-layer",
    "minzoom",
    "maxzoom",
    "filter",
    "layout",
    "paint",
)

#: contracts.md §8: a kept style's top-level ``name`` is cut to this length.
_MAX_NAME_LENGTH = 200

#: contracts.md §8 backstop (fix round 2, item 2): an object key longer than
#: this rejects the whole style.
_MAX_KEY_LENGTH = 200
_KEY_TOO_LONG_SENTINEL = "<object key longer than 200 characters>"
_NON_STRING_KEY_SENTINEL = "<non-string object key>"

#: contracts.md §8 (fix round 2, item 2): the serialized result may not
#: exceed this size.
STYLE_MAX_OUTPUT_BYTES = 2 * 1024 * 1024

#: Every surrogate code point. In a *decoded* Python string one of these can
#: only be unpaired: a legitimately encoded astral character (an emoji) is
#: one code point outside this range, never two surrogates. Matching the
#: serialized ``\udXXX`` escape instead -- which is what fix round 0 did --
#: flags each half of a legitimate pair, so every style containing an emoji
#: was rejected while a lone LOW surrogate sailed through (fix round 1, C2).
_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


class TooDeepError(Exception):
    """A document nested deeper than ``MAX_WALK_DEPTH`` (contracts.md §8)."""


# ---------------------------------------------------------------------------
# source resolution, ported from the reference ``style.py`` (see module docstring)
# ---------------------------------------------------------------------------

_PMTILES_SCHEME = "pmtiles://"
_TILE_TEMPLATE = re.compile(r"/\{z\}/\{x\}/\{y\}[^/]*$")


def _tiles_archive(tiles: object) -> str | None:
    """The archive of a ``tiles`` list whose first entry is a ``pmtiles://`` template."""
    if not isinstance(tiles, list) or not tiles or not isinstance(tiles[0], str):
        return None
    if not tiles[0].startswith(_PMTILES_SCHEME):
        return None
    return _TILE_TEMPLATE.sub("", tiles[0])


def _archive_url(source: object, style_url: str, fallback: str | None) -> str | None:
    """The absolute archive URL of one style source, or ``None`` for another source.

    Handles all five source forms from the task brief: ``pmtiles://../x.pmtiles``,
    a bare relative ``../x.pmtiles``, ``pmtiles://https://host/x.pmtiles``,
    ``tiles: ["pmtiles://…/{z}/{x}/{y}"]``, and neither ``url`` nor ``tiles``
    (resolves to ``fallback``).
    """
    if not isinstance(source, dict) or source.get("type") not in ("vector", "raster"):
        return None
    url = source.get("url")
    if url is None:
        url = _tiles_archive(source.get("tiles"))
    if url is None and "tiles" not in source:
        return fallback
    if not isinstance(url, str):
        return None
    if url.startswith(_PMTILES_SCHEME):
        url = url[len(_PMTILES_SCHEME) :]
    elif not urlsplit(url).path.lower().endswith(".pmtiles"):
        return None
    return urljoin(style_url, url)


def match_archive(url: str, archives: Sequence[str], *, style_url: str) -> str | None:
    """The archive in ``archives`` that ``url`` names, or ``None``.

    An exact URL wins. Else the archive with the same file name, but *only*
    when ``url`` resolves to the same scheme and host as the style's own URL
    (fix round 1, item 11): a relative reference always lands on that host by
    construction, so the basename fallback is for exactly that case. An
    absolute, cross-host reference that happens to share a file name with
    one of this catalog's archives is not a match -- there is no ambiguity
    to resolve, it is simply a different archive.
    """
    if url in archives:
        return url
    url_parts = urlsplit(url)
    style_parts = urlsplit(style_url)
    if (url_parts.scheme, url_parts.hostname) != (style_parts.scheme, style_parts.hostname):
        return None
    name = posixpath.basename(url_parts.path)
    named = [archive for archive in archives if posixpath.basename(urlsplit(archive).path) == name]
    return named[0] if len(named) == 1 else None


def pmtiles_sources(
    style: Mapping[str, Any], style_url: str, fallback: str | None = None
) -> dict[str, str]:
    """Map each vector/raster source id of ``style`` to an absolute archive URL.

    A source with neither ``url`` nor ``tiles`` resolves to ``fallback``. Only
    sources that resolve to *something* (not necessarily an allowed tileset)
    are included; ``rewrite_style`` does the allowlist check.
    """
    sources = style.get("sources")
    if not isinstance(sources, dict):
        return {}
    found = {
        str(source_id): _archive_url(source, style_url, fallback)
        for source_id, source in sources.items()
    }
    return {source_id: url for source_id, url in found.items() if url is not None}


# ---------------------------------------------------------------------------
# the URL-allowlist backstop (contracts.md §8, last bullet)
# ---------------------------------------------------------------------------

#: ASCII whitespace (incl. space) and C0/DEL control characters.
_CONTROL_OR_WHITESPACE_RE = re.compile(r"[\x00-\x20\x7f]")
#: Any URI scheme immediately followed by a slash, e.g. "https:/", "ftp://",
#: "ws://", "pmtiles://" -- deliberately broader than "//" (which only
#: catches protocol-relative strings) so a single-slash "http:/evil" is
#: caught too.
_SCHEME_SLASH_RE = re.compile(r"^[a-z][a-z0-9+.\-]*:/")
#: Schemes with no "/" immediately after the colon that still need a
#: dedicated check (contracts.md §8).
_DANGEROUS_PREFIXES = ("data:", "javascript:", "blob:")


def _normalize_for_backstop(value: str) -> str:
    """ASCII whitespace/control characters stripped, ``\\`` -> ``/``, lower-cased."""
    stripped = _CONTROL_OR_WHITESPACE_RE.sub("", value)
    return stripped.replace("\\", "/").lower()


def _is_disallowed_pattern(normalized: str) -> bool:
    if normalized.startswith("//"):
        return True
    if normalized.startswith(_DANGEROUS_PREFIXES):
        return True
    return bool(_SCHEME_SLASH_RE.match(normalized))


def _is_service_url(value: str, *, public_base: str = PUBLIC_BASE) -> bool:
    """A service URL is recognised by parsing, never by string prefix
    (contracts.md §8 -- a naive ``str.startswith(public_base)`` is exactly
    the bug this guards against, e.g. ``"{public_base}evil/x"`` or
    ``"{public_base}.evil.example/x"`` both pass a prefix check but are not
    this host): scheme ``https``, host exactly the host of ``public_base``,
    no userinfo, no port.
    """
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    base = urlsplit(public_base)
    return (
        parsed.scheme == "https"
        and parsed.hostname is not None
        and parsed.hostname == base.hostname
        and parsed.port is None
        and not parsed.username
        and not parsed.password
    )


def _check_string(value: str, *, public_base: str) -> bool:
    """True if ``value`` is disallowed by the backstop's pattern/service-URL
    check (not a key-length or key-type concern, just the string content)."""
    normalized = _normalize_for_backstop(value)
    disallowed = _is_disallowed_pattern(normalized)
    return disallowed and not _is_service_url(value, public_base=public_base)


def find_disallowed_urls(document: Any, *, public_base: str = PUBLIC_BASE) -> list[str]:
    """Every string anywhere in ``document`` -- object keys as well as
    values -- that the backstop disallows (contracts.md §8, last bullet).

    Walks nested dicts and lists, including inside expressions, to a depth
    limit of ``MAX_WALK_DEPTH`` (a document nested deeper is itself reported
    as disallowed, rather than raising). A key longer than
    ``_MAX_KEY_LENGTH`` characters, or that is not a string at all, rejects
    the style too (fix round 2, item 2) -- reported as a short, fixed
    sentinel rather than the key itself, so a single huge key can never
    bloat this result or anything built from it.

    ``metadata.portolan:source`` and any source's ``attribution`` VALUES
    (exempt by their exact position in the document, identified
    structurally -- not by key name occurring anywhere) are the only things
    skipped entirely; the keys at those same positions are still checked
    like any other key (though in practice they are always the fixed,
    harmless strings this module itself writes there).
    """
    found: list[str] = []
    metadata_obj = document.get("metadata") if isinstance(document, dict) else None
    sources_obj = document.get("sources") if isinstance(document, dict) else None
    source_ids: set[int] = set()
    if isinstance(sources_obj, dict):
        source_ids = {id(value) for value in sources_obj.values()}

    def walk(node: Any, depth: int) -> None:
        if depth > MAX_WALK_DEPTH:
            raise TooDeepError
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str):
                    found.append(_NON_STRING_KEY_SENTINEL)
                elif len(key) > _MAX_KEY_LENGTH:
                    found.append(_KEY_TOO_LONG_SENTINEL)
                elif _check_string(key, public_base=public_base):
                    found.append(key)
                exempt = (node is metadata_obj and key == _METADATA_SOURCE_KEY) or (
                    id(node) in source_ids and key == "attribution"
                )
                if not exempt:
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, str):
            if _check_string(node, public_base=public_base):
                found.append(node)

    try:
        walk(document, 0)
    except TooDeepError:
        found.append("<document nesting exceeds the depth limit>")
    return found


# ---------------------------------------------------------------------------
# JSON parsing: never let a hostile body crash the run
# ---------------------------------------------------------------------------


def has_lone_surrogate(document: Any, *, depth: int = 0) -> bool:
    """Whether any string anywhere in ``document`` -- object keys as well as
    values, at any nesting -- holds a lone surrogate (contracts.md §8: "A
    style document containing a lone surrogate in any string is rejected").

    Walks the DECODED Python values, so an astral character is one code
    point and a legitimate surrogate pair cannot be mistaken for two lone
    surrogates. Depth-limited like every other walk here (contracts.md §8);
    a document nested deeper than ``MAX_WALK_DEPTH`` is reported as unsafe
    rather than raising, since it cannot be checked.
    """
    if depth > MAX_WALK_DEPTH:
        return True
    if isinstance(document, str):
        return bool(_LONE_SURROGATE_RE.search(document))
    if isinstance(document, dict):
        return any(
            (isinstance(key, str) and bool(_LONE_SURROGATE_RE.search(key)))
            or has_lone_surrogate(value, depth=depth + 1)
            for key, value in document.items()
        )
    if isinstance(document, list):
        return any(has_lone_surrogate(item, depth=depth + 1) for item in document)
    return False


def _reject_non_finite(token: str) -> None:
    """``parse_constant`` callback: fix round 1, item 6 -- NaN/Infinity are
    not valid JSON and must never reach a published document."""
    raise ValueError("non-finite number")


def _parse_float(token: str) -> float:
    """``parse_float`` callback: fix round 2, item 1 -- a decimal literal
    that *overflows* to +/-inf (``1e999``, ``-1e999``, ``1E400``, ...) is
    caught here too. ``parse_constant`` only ever sees the bare ``NaN``/
    ``Infinity``/``-Infinity`` tokens; every other numeric literal in the
    document -- in ``paint``, ``layout``, ``filter``, a layer's ``minzoom``,
    anywhere -- goes through this hook instead, so this is the single place
    that makes a non-finite number impossible anywhere in a parsed style."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def safe_json_loads(body: bytes) -> tuple[Any | None, str | None]:
    """Parse ``body`` as JSON, or return a clean error instead of raising.

    Catches a ``RecursionError`` from a maliciously deep body (fix round 1,
    item 5) alongside ordinary parse errors, and rejects ``NaN``/``Infinity``
    literals and any numeric literal that overflows to a non-finite float
    (fix round 1 item 6; fix round 2 item 1), wherever in the document it
    appears.
    """
    try:
        return json.loads(body, parse_constant=_reject_non_finite, parse_float=_parse_float), None
    except RecursionError:
        return None, "document nesting too deep"
    except (ValueError, TypeError) as exc:
        return None, f"not valid JSON: {exc}"


# ---------------------------------------------------------------------------
# rebuilding one parsed style document from the allowlist (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RewriteResult:
    """The outcome of rebuilding one already-parsed style document."""

    document: dict[str, Any] | None
    notes: list[str]
    tileset_ids: list[str]
    rejected: bool
    reject_reason: str | None


def _finite_number(value: object) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _is_plain_jsonish(value: object, depth: int) -> bool:
    """Whether ``value`` is a number, string, or list of such (recursively),
    suitable for ``light``/``transition`` (contracts.md §8). Depth-limited
    (fix round 1, item 5)."""
    if depth > MAX_WALK_DEPTH:
        raise TooDeepError
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        return True
    if isinstance(value, list):
        return all(_is_plain_jsonish(item, depth + 1) for item in value)
    return False


def _is_safe_shallow_object(value: object) -> bool:
    return isinstance(value, dict) and all(_is_plain_jsonish(v, 1) for v in value.values())


def _copy_top_level(style: Mapping[str, Any], notes: list[str]) -> dict[str, Any]:
    """Build the top-level of a rebuilt style (contracts.md §8): only
    ``version``, ``name``, ``center``, ``zoom``, ``bearing``, ``pitch``,
    ``light``, ``transition`` survive, each type-checked; every other
    publisher key is dropped (a note for ``sprite``/``terrain``/``sky``/
    ``projection`` only -- an unknown key needs no note, since naming it
    risks nothing but adds no information either).
    """
    document: dict[str, Any] = {"version": 8}

    name = style.get("name")
    if isinstance(name, str):
        # contracts.md §8 "Bounds" / task-13 brief A1: control characters
        # and lone surrogates are stripped from publisher text wherever it
        # enters a published document -- a lone surrogate here has no UTF-8
        # encoding and used to reach ``_serialize_style``'s encode.
        document["name"] = sanitize.strip_control_chars(name)[:_MAX_NAME_LENGTH]

    center = style.get("center")
    if (
        isinstance(center, list)
        and len(center) == 2
        and all(_finite_number(v) is not None for v in center)
    ):
        document["center"] = [float(center[0]), float(center[1])]

    for key in ("zoom", "bearing", "pitch"):
        value = _finite_number(style.get(key))
        if value is not None:
            document[key] = value

    for key in ("light", "transition"):
        value = style.get(key)
        if value is None:
            continue
        if _is_safe_shallow_object(value):
            document[key] = value
        else:
            notes.append(f"'{key}' dropped (invalid)")

    for key, note in _NOTED_DROPPED_TOP_LEVEL_KEYS.items():
        if key in style:
            notes.append(note)

    return document


def _rewritten_source(
    *, kind: str, tileset_id: str, record: Mapping[str, Any], original: Mapping[str, Any]
) -> dict[str, Any] | None:
    """One rewritten ``sources.*`` entry (contracts.md §8), or ``None`` if
    ``record`` (a tileset record from this run's manifest) is malformed --
    fix round 1, item 11: a bad previous-manifest record must drop the
    source, never raise.
    """
    header = record.get("header")
    if not isinstance(header, dict):
        return None
    tile_type = header.get("tile_type")
    ext = _TILE_EXTENSIONS.get(tile_type) if isinstance(tile_type, str) else None
    minzoom = header.get("minzoom")
    maxzoom = header.get("maxzoom")
    if ext is None or not isinstance(minzoom, int) or not isinstance(maxzoom, int):
        return None
    if isinstance(minzoom, bool) or isinstance(maxzoom, bool):
        return None

    template = f"{PUBLIC_BASE}/vector/{tileset_id}/{{z}}/{{x}}/{{y}}.{ext}"
    source: dict[str, Any] = {
        "type": kind,
        "tiles": [template],
        "minzoom": minzoom,
        "maxzoom": maxzoom,
    }
    attribution = sanitize.plain_attribution(record.get("attribution"))
    if attribution:
        source["attribution"] = attribution
    if kind == "raster" and isinstance(original, dict):
        tile_size = original.get("tileSize")
        if isinstance(tile_size, (int, float)) and not isinstance(tile_size, bool):
            source["tileSize"] = tile_size
    return source


def rewrite_style(
    style: Mapping[str, Any],
    *,
    style_url: str,
    fallback_archive: str | None,
    catalog_archives: Mapping[str, str],
    tilesets: Mapping[str, Mapping[str, Any]],
) -> RewriteResult:
    """Rebuild one already-parsed, already-version-8-checked style document
    from the allowlist (contracts.md §8) -- never the publisher's document
    copied and patched.

    ``catalog_archives`` maps a publisher archive href to a tileset ID, for
    every tileset of this style's catalog that is ``ok``/``degraded`` in this
    run's manifest (the style-level allowlist, task brief) -- the only
    archives a source may resolve to. ``fallback_archive`` is the collection's
    single archive href, or ``None`` when the collection has none or several.

    A source that does not resolve to an allowed tileset of this catalog is
    dropped together with every layer that reads it. A style is accepted
    when at least one source (vector or raster) was rewritten and at least
    one layer remains (contracts.md §8). Never raises on malformed publisher
    input or a malformed tileset record.
    """
    notes: list[str] = []
    raw_sources = style.get("sources")
    sources = raw_sources if isinstance(raw_sources, dict) else {}
    resolved_sources = pmtiles_sources(style, style_url, fallback_archive)

    new_sources: dict[str, Any] = {}
    source_tileset: dict[str, str] = {}
    tileset_ids: list[str] = []
    resolved_any = False

    for raw_source_id, source in sources.items():
        source_id = str(raw_source_id)
        kind = source.get("type") if isinstance(source, dict) else None
        resolved = resolved_sources.get(source_id)
        rewritten: dict[str, Any] | None = None
        tileset_id: str | None = None
        if resolved is not None and kind in ("vector", "raster"):
            matched = match_archive(resolved, list(catalog_archives), style_url=style_url)
            if matched is not None:
                candidate_id = catalog_archives[matched]
                record = tilesets.get(candidate_id)
                if isinstance(record, dict) and record.get("kind") == kind:
                    rewritten = _rewritten_source(
                        kind=kind, tileset_id=candidate_id, record=record, original=source
                    )
                    if rewritten is not None:
                        tileset_id = candidate_id
        if tileset_id is None:
            notes.append(f"source '{ids.sanitize_segment(source_id)}' dropped (foreign host)")
            continue
        new_sources[source_id] = rewritten
        source_tileset[source_id] = tileset_id
        tileset_ids.append(tileset_id)
        resolved_any = True

    raw_layers = style.get("layers")
    layers = raw_layers if isinstance(raw_layers, list) else []
    new_layers: list[dict[str, Any]] = []
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        layer_source = layer.get("source")
        safe_layer_id = ids.sanitize_segment(str(layer.get("id") or "layer"))
        if layer_source is not None:
            layer_source_id = str(layer_source)
            if layer_source_id not in new_sources:
                notes.append(f"layer '{safe_layer_id}' dropped (source removed)")
                continue
            layer_tileset_id = source_tileset[layer_source_id]
            source_layer = layer.get("source-layer")
            if isinstance(source_layer, str):
                vector_layers = tilesets.get(layer_tileset_id, {}).get("vector_layers")
                vector_layer_ids = {
                    vl.get("id") for vl in vector_layers if isinstance(vl, dict)
                } if isinstance(vector_layers, list) else set()
                if source_layer not in vector_layer_ids:
                    safe_source_layer = ids.sanitize_segment(source_layer)
                    notes.append(
                        f"layer '{safe_layer_id}' source-layer '{safe_source_layer}' "
                        "not in tileset vector_layers"
                    )
        elif layer.get("type") != "background":
            notes.append(f"layer '{safe_layer_id}' dropped (no source)")
            continue
        new_layers.append({key: layer[key] for key in _LAYER_KEYS if key in layer})

    if not new_layers:
        return RewriteResult(None, notes, [], True, "no layers left")
    if not resolved_any:
        return RewriteResult(None, notes, [], True, "no PMTiles source resolved")

    try:
        document = _copy_top_level(style, notes)
    except TooDeepError:
        return RewriteResult(None, notes, [], True, "document nesting too deep")

    document["sources"] = new_sources
    document["layers"] = new_layers

    glyphs_url = PUBLIC_BASE + "/basemaps/fonts/{fontstack}/{range}.pbf"
    if style.get("glyphs") is not None and style.get("glyphs") != glyphs_url:
        notes.append("glyphs endpoint replaced")
    document["glyphs"] = glyphs_url

    final_tileset_ids = sorted(set(tileset_ids))
    document["metadata"] = {
        _METADATA_SOURCE_KEY: style_url,
        "portolan:tilesets": final_tileset_ids,
        "portolan:notes": list(notes),
    }

    return RewriteResult(document, notes, final_tileset_ids, False, None)


def _serialize_style(document: Mapping[str, Any]) -> tuple[bytes | None, str | None]:
    """The final JSON bytes for a style document, or a clean rejection
    reason -- never a crash (fix round 2, item 1 and 2).

    This is the second, independent place a non-finite number is rejected
    (the first is ``safe_json_loads``'s ``parse_float``/``parse_constant``
    hooks): ``allow_nan=False`` makes ``json.dumps`` itself raise
    ``ValueError`` if one ever reached this point some other way, and that
    is treated as a rejection of this one style rather than left to crash
    the whole run. Also enforces the 2 MB serialized-size cap.
    """
    # contracts.md §8: a lone surrogate anywhere in the rebuilt document (a
    # paint value, a layout expression, an object key) has no UTF-8 encoding
    # at all, and ``paint``/``layout``/``filter`` are copied wholesale from
    # the publisher (§8 names them in the layer allowlist), so there is no
    # single field to clean: the whole style is rejected, which is what §8
    # asks for. Checked on the DECODED values, before serializing, so an
    # astral character -- whose JSON form is a surrogate PAIR -- is kept
    # and written intact (fix round 1, C2).
    if has_lone_surrogate(document):
        return None, "lone surrogate in style text"
    try:
        text = json.dumps(document, sort_keys=True, indent=2, allow_nan=False) + "\n"
    except ValueError:
        return None, "non-finite number"
    body = text.encode("utf-8")
    if len(body) > STYLE_MAX_OUTPUT_BYTES:
        return None, "serialized style exceeds 2MB"
    return body, None


def parse_and_rewrite(
    body: bytes,
    *,
    style_url: str,
    fallback_archive: str | None,
    catalog_archives: Mapping[str, str],
    tilesets: Mapping[str, Mapping[str, Any]],
) -> RewriteResult:
    """Parse raw bytes as a MapLibre v8 style and rebuild it, or reject it.

    Rejects (task brief): not JSON (including too-deeply-nested or
    non-finite-number JSON, fix round 1), not a JSON object, not
    ``version: 8``. Then defers to ``rewrite_style``, and finally re-checks
    the result against ``find_disallowed_urls`` as a last, defence-in-depth
    gate.
    """
    parsed, error = safe_json_loads(body)
    if error is not None:
        return RewriteResult(None, [], [], True, error)
    if not isinstance(parsed, dict):
        return RewriteResult(None, [], [], True, "not a MapLibre GL style (not a JSON object)")
    if parsed.get("version") != 8:
        return RewriteResult(None, [], [], True, "not a MapLibre GL style (version 8 required)")

    result = rewrite_style(
        parsed,
        style_url=style_url,
        fallback_archive=fallback_archive,
        catalog_archives=catalog_archives,
        tilesets=tilesets,
    )
    if result.rejected:
        return result

    disallowed = find_disallowed_urls(result.document)
    if disallowed:
        reason = f"URL allowlist assertion failed: {disallowed!r}"
        return RewriteResult(None, result.notes, [], True, reason)
    return result


# ---------------------------------------------------------------------------
# per-style network I/O
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FetchResult:
    """The outcome of one capped, non-redirecting GET."""

    body: bytes | None
    error: str | None


async def fetch_capped(client: httpx.AsyncClient, url: str, *, limiter: Limiter) -> FetchResult:
    """One GET, 10s timeout, 2MB cap, no redirects (task brief), behind
    ``urlsafety.ensure_safe_to_fetch`` (task-13 brief E1).

    Any non-200 status is a failure (unlike ``probe.py``, which requires 206:
    a style is fetched whole, not by range). ``follow_redirects=False`` is
    pinned on the request itself (task-13 brief E1), so a redirect is
    reported by httpx as an ordinary 3xx status -- which this treats as a
    failure too -- whatever client the caller passes.

    Catches *any* exception, not just ``httpx.HTTPError`` (fix round 2, item
    3(b)): a publisher-controlled URL can fail in ways that never touch the
    network at all (an invalid IDNA hostname, a malformed URL reaching
    ``Limiter.acquire``'s own ``urlsplit``, ...), and none of those may
    escape to crash the caller. ``except Exception`` deliberately excludes
    ``asyncio.CancelledError``/``KeyboardInterrupt`` (both ``BaseException``,
    not ``Exception``), which must still propagate.
    """
    try:
        # task-13 brief E1: the same guard ``probe.py`` and ``basemaps.py``
        # already put in front of their own requests. Every URL reaching
        # here is publisher-supplied (a style asset's href) or built from
        # ``PUBLIC_BASE`` (the previously published copy), and the sync job
        # runs in CI with cloud credentials in its environment.
        unsafe = await ensure_safe_to_fetch(url)
        if unsafe:
            return FetchResult(None, f"unsafe URL: {'; '.join(unsafe)}")
        async with limiter.acquire(url):
            # follow_redirects is pinned on the request, not left to the
            # client's own setting: a 3xx is then an ordinary failure
            # status below, whatever client a caller passes.
            async with client.stream(
                "GET", url, timeout=STYLE_FETCH_TIMEOUT, follow_redirects=False
            ) as response:
                if response.status_code != 200:
                    return FetchResult(None, f"unexpected status {response.status_code}")
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > STYLE_MAX_BYTES:
                        return FetchResult(None, f"response exceeded {STYLE_MAX_BYTES} bytes")
                return FetchResult(bytes(chunks), None)
    except Exception as exc:  # noqa: BLE001 - fix round 2, item 3(b): any exception becomes a result.
        return FetchResult(None, f"request error: {exc}")


def _validate_style_url(url: str) -> str | None:
    """``None`` if ``url`` is a well-formed ``https`` URL with a hostname;
    else a clean rejection reason (fix round 2, item 3(a)). Checked before
    any fetch is attempted, so a style whose own URL can't even be parsed
    (bad IPv6 brackets, ...) or isn't ``https`` never reaches ``fetch_capped``.
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "style URL is malformed"
    if not parsed.hostname:
        return "style URL is malformed"
    if parsed.scheme != "https":
        return "style URL is not https"
    return None


def _is_valid_previous_document(document: Any) -> bool:
    """Whether a previously-published copy is an actual MapLibre-shaped
    style object, not just any JSON value (fix round 2, item 5)."""
    return (
        isinstance(document, dict)
        and document.get("version") == 8
        and isinstance(document.get("sources"), dict)
        and isinstance(document.get("layers"), list)
    )


@dataclass(frozen=True, slots=True)
class StyleOutcome:
    """Everything needed to fill ``full.json`` and (maybe) write a style file."""

    style_id: str
    style_key: str
    result: str  # "ok" | "ok_with_notes" | "rejected"
    notes: list[str]
    tileset_ids: list[str]
    document: dict[str, Any] | None


def _rejected_outcome(*, style_id: str, style_key: str, rewrite: RewriteResult) -> StyleOutcome:
    """Turn a rejecting ``RewriteResult`` into a ``StyleOutcome``, keeping
    every note gathered before the reject reason was decided."""
    notes = [*rewrite.notes, rewrite.reject_reason]
    return StyleOutcome(
        style_id=style_id,
        style_key=style_key,
        result="rejected",
        notes=notes,
        tileset_ids=[],
        document=None,
    )


def _internal_error_outcome(*, style_id: str, style_key: str, exc: BaseException) -> StyleOutcome:
    """An unexpected error handling one style never crashes the run (fix
    round 2, item 3(c)/(d)): the note is the exception's TYPE name only,
    never its message, since the message may quote publisher strings."""
    return StyleOutcome(
        style_id=style_id,
        style_key=style_key,
        result="rejected",
        notes=[f"internal error: {type(exc).__name__}"],
        tileset_ids=[],
        document=None,
    )


def _dedupe_notes(notes: Sequence[str]) -> list[str]:
    """``notes`` with exact duplicates removed, first occurrence kept, order
    preserved (fix round 2, item 4: a style that keeps colliding and keeps
    failing to fetch must not grow its notes list without bound)."""
    seen: set[str] = set()
    result: list[str] = []
    for note in notes:
        if note not in seen:
            seen.add(note)
            result.append(note)
    return result


#: fix round 1, item 7: the exact note text appended when a fetch fails but
#: the previous published copy is re-emitted -- never duplicated (now via
#: ``_dedupe_notes``, fix round 2 item 4).
_PREVIOUS_KEPT_NOTE = "fetch failed this run; previous version kept"


async def resolve_one_style(
    candidate: StyleCandidate,
    *,
    style_id: str,
    fallback_archive: str | None,
    catalog_archives: Mapping[str, str],
    tilesets: Mapping[str, Mapping[str, Any]],
    previous_styles: Mapping[str, Mapping[str, Any]],
    client: httpx.AsyncClient,
    limiter: Limiter,
    collection_path: str | None = None,
) -> StyleOutcome:
    """Resolve one style candidate end to end (see ``_resolve_one_style``
    for the actual logic): fetch, rebuild, and (on a fetch failure) fall
    back to re-emitting the previously published copy.

    This is the last-resort guard (fix round 2, item 3(c)): no publisher
    input may abort the whole run, so any unexpected ``Exception`` while
    resolving one style is caught here and turned into a ``rejected``
    outcome whose note names only the exception's type, logging the full
    exception for operators. ``asyncio.CancelledError`` and
    ``KeyboardInterrupt`` are not ``Exception`` subclasses and still
    propagate normally.

    ``collection_path`` is the slot ``assign_collection_paths`` gave this
    candidate's collection (task-13 brief D2); omitted, it falls back to
    ``ids.collection_path``, which is correct whenever the collection has
    no path collision to resolve.
    """
    if collection_path is None:
        collection_path = ids.collection_path(candidate.collection_id)
    style_key = f"{candidate.catalog}/{collection_path}/{style_id}"
    try:
        return await _resolve_one_style(
            candidate,
            style_id=style_id,
            style_key=style_key,
            collection_path=collection_path,
            fallback_archive=fallback_archive,
            catalog_archives=catalog_archives,
            tilesets=tilesets,
            previous_styles=previous_styles,
            client=client,
            limiter=limiter,
        )
    except Exception as exc:  # noqa: BLE001 - one style's bug must not crash the batch.
        logger.exception("unexpected error resolving style %s", style_key)
        return _internal_error_outcome(style_id=style_id, style_key=style_key, exc=exc)


async def _resolve_one_style(
    candidate: StyleCandidate,
    *,
    style_id: str,
    style_key: str,
    collection_path: str,
    fallback_archive: str | None,
    catalog_archives: Mapping[str, str],
    tilesets: Mapping[str, Mapping[str, Any]],
    previous_styles: Mapping[str, Mapping[str, Any]],
    client: httpx.AsyncClient,
    limiter: Limiter,
) -> StyleOutcome:
    """The real per-style resolution logic, wrapped by ``resolve_one_style``.

    ``style_id`` is passed in (rather than derived here) so a collision
    between two style assets of the same collection can be resolved by the
    caller (``build_styles``) before any candidate is resolved.

    Checked before any fetch (fix round 2, item 3(a)): the candidate's own
    URL must be a well-formed ``https`` URL with a hostname.

    The three fetch-failure branches:
    - fetch fails, no usable previous record -> ``rejected`` with the fetch error.
    - fetch fails, previous record's tileset(s) no longer ok/degraded ->
      ``rejected`` with "tileset no longer available", previous copy never fetched.
    - fetch fails, previous copy re-fetched, is a well-shaped style object
      (fix round 2, item 5), and passes the URL assertion -> the previous
      result/tileset_ids are kept, with an added note (never duplicated
      across runs, fix round 2 item 4), and the previously published
      document is re-emitted unchanged.
    - fetch fails, the previous copy also cannot be fetched (or isn't a
      valid style object, or fails the assertion) -> ``rejected`` with a
      note that both fetches failed.
    """
    url_error = _validate_style_url(candidate.href)
    if url_error is not None:
        return StyleOutcome(
            style_id=style_id,
            style_key=style_key,
            result="rejected",
            notes=[url_error],
            tileset_ids=[],
            document=None,
        )

    fetch = await fetch_capped(client, candidate.href, limiter=limiter)
    if fetch.body is not None:
        rewrite = parse_and_rewrite(
            fetch.body,
            style_url=candidate.href,
            fallback_archive=fallback_archive,
            catalog_archives=catalog_archives,
            tilesets=tilesets,
        )
        if not rewrite.rejected:
            result = "ok_with_notes" if rewrite.notes else "ok"
            return StyleOutcome(
                style_id=style_id,
                style_key=style_key,
                result=result,
                notes=rewrite.notes,
                tileset_ids=rewrite.tileset_ids,
                document=rewrite.document,
            )
        return _rejected_outcome(style_id=style_id, style_key=style_key, rewrite=rewrite)

    previous_record = previous_styles.get(style_key)
    if previous_record is None or previous_record.get("result") not in ("ok", "ok_with_notes"):
        return StyleOutcome(
            style_id=style_id,
            style_key=style_key,
            result="rejected",
            notes=[f"fetch failed: {fetch.error}"],
            tileset_ids=[],
            document=None,
        )

    previous_tileset_ids: list[str] = list(previous_record.get("tileset_ids") or [])
    if not all(
        isinstance(tilesets.get(tileset_id), dict)
        and tilesets[tileset_id].get("status") in _ALLOWED_TILESET_STATUSES
        for tileset_id in previous_tileset_ids
    ):
        return StyleOutcome(
            style_id=style_id,
            style_key=style_key,
            result="rejected",
            notes=["tileset no longer available"],
            tileset_ids=[],
            document=None,
        )

    published_url = f"{PUBLIC_BASE}/styles/{candidate.catalog}/{collection_path}/{style_id}.json"
    published_fetch = await fetch_capped(client, published_url, limiter=limiter)
    previous_document: Any | None = None
    if published_fetch.body is not None:
        parsed_previous, _parse_error = safe_json_loads(published_fetch.body)
        if _is_valid_previous_document(parsed_previous):
            previous_document = parsed_previous

    if previous_document is None or find_disallowed_urls(previous_document):
        return StyleOutcome(
            style_id=style_id,
            style_key=style_key,
            result="rejected",
            notes=[
                "both fetches failed: "
                f"publisher fetch: {fetch.error}; "
                "previous published copy: "
                f"{published_fetch.error or 'invalid or disallowed content'}"
            ],
            tileset_ids=[],
            document=None,
        )

    kept_notes = _dedupe_notes([*(previous_record.get("notes") or []), _PREVIOUS_KEPT_NOTE])
    return StyleOutcome(
        style_id=style_id,
        style_key=style_key,
        result=previous_record["result"],
        notes=kept_notes,
        tileset_ids=previous_tileset_ids,
        document=previous_document,
    )


# ---------------------------------------------------------------------------
# style ID collisions within one collection (contracts.md §1)
# ---------------------------------------------------------------------------


def previous_collection_paths(
    previous_full: Mapping[str, Any] | None,
) -> dict[tuple[str, str], str]:
    """``(catalog, original collection id) -> collection-path slot`` for
    every style the previous run recorded (contracts.md §1 "Suffixes and
    reserved IDs": "A style's collection path ... is sticky through the
    style record's ``collection_id``").

    Read straight off each style record's own ``collection_id`` (§6). The
    first version went through ``tileset_ids`` to a tileset record instead,
    which forgot the slot for every REJECTED style -- those have no tileset
    id -- so a collection that published no usable style that run lost its
    slot and could move to a different ``/styles/`` URL next run.
    """
    result: dict[tuple[str, str], str] = {}
    previous = previous_full or {}
    styles_section = previous.get("styles")
    if not isinstance(styles_section, Mapping):
        return {}
    for style_key, record in styles_section.items():
        if not isinstance(style_key, str) or not isinstance(record, Mapping):
            continue
        parts = style_key.split("/")
        if len(parts) < 3:
            continue
        collection_id = record.get("collection_id")
        if not isinstance(collection_id, str) or not collection_id:
            continue
        result[(parts[0], collection_id)] = "/".join(parts[1:-1])
    return {key: value for key, value in result.items() if value}


def assign_collection_paths(
    collections: Sequence[Collection],
    previous_paths: Mapping[tuple[str, str], str] | None = None,
) -> tuple[dict[tuple[str, str], str], list[str]]:
    """The collection-path slot each collection's styles are published
    under, resolving collisions the way contracts.md §1 resolves tileset
    IDs (task-13 brief D2).

    Two collections of one catalog can sanitize to the same collection
    path (``a b`` and ``a-b``; ``a/..`` and ``a/__``), which silently gave
    them one shared style key -- so one collection's style document
    overwrote the other's at the same ``/styles/...`` URL. Here the first
    contender keeps the plain path and later ones get ``-2``, ``-3``, …
    appended to the last segment, ordered deterministically by the
    ORIGINAL collection id, with a warning naming both. ``previous_paths``
    (from ``previous_collection_paths``) makes the assignment sticky: a
    collection keeps the slot its styles were published under last run,
    and that slot is reserved even if the collection that used to hold the
    plain path is absent this run.

    Returns ``({(catalog, collection id): path}, warnings)``.
    """
    previous_paths = previous_paths or {}
    assigned: dict[tuple[str, str], str] = {}
    used: dict[str, set[str]] = defaultdict(set)
    warnings: list[str] = []

    # Every slot the previous run handed out stays reserved for its own
    # collection, exactly as a previous tileset ID does (contracts.md §1).
    for (catalog, _collection_id), path in previous_paths.items():
        used[catalog].add(path)

    #: (desired path, "has an archive" rank, the collection's first archive
    #: URL, catalog, collection id) -- the same ordering
    #: ``ids.assign_tileset_ids`` resolves tileset collisions by
    #: (contracts.md §1 "Suffixes and reserved IDs"), plus one extra key:
    #: "a collection with no archive sorts after every collection that has
    #: one" (contracts.md §1, task-13 fix round 2 N2). Without that rank, an
    #: archive-less collection's empty ``first_archive`` ("") sorted BEFORE
    #: any real URL and claimed the plain slot from the collection that
    #: actually publishes tiles there. With a different order from the
    #: tileset-ID one, the tileset ID and the style path of ONE collection
    #: could take opposite sides of the same collision, so its tiles and its
    #: styles landed under different paths.
    fresh: list[tuple[str, int, str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for collection in collections:
        key = (collection.catalog, collection.id)
        # The registry really does carry the same collection id twice in one
        # catalog (found by task-13's full-registry run: two
        # ``planet-disasterdata/post-event-planetscope-2026-10-11`` rows).
        # That is one collection path by definition, not a collision: both
        # rows must share the slot, with no warning and no ``-2``.
        if key in assigned or key in seen:
            continue
        seen.add(key)
        desired = ids.collection_path(collection.id)
        sticky = previous_paths.get(key)
        if sticky is not None:
            assigned[key] = sticky
            if sticky != desired:
                warnings.append(
                    f"style collection path collision: collection "
                    f"{collection.catalog!r}/{sanitize.display_text(collection.id, 100)!r} "
                    f"keeps its previous path {sticky!r} rather than {desired!r}"
                )
            continue
        archives = sorted(tileset.href for tileset in collection.tilesets)
        has_archive_rank = 0 if archives else 1
        first_archive = archives[0] if archives else ""
        fresh.append(
            (desired, has_archive_rank, first_archive, collection.catalog, collection.id)
        )

    fresh.sort()
    for desired, _has_archive_rank, _first_archive, catalog, collection_id in fresh:
        path = desired
        n = 1
        while path in used[catalog]:
            n += 1
            path = _bump_last_segment(desired, n)
        used[catalog].add(path)
        assigned[(catalog, collection_id)] = path
        if path != desired:
            warnings.append(
                f"style collection path collision: collection {catalog!r}/"
                f"{sanitize.display_text(collection_id, 100)!r} wanted {desired!r}, "
                f"assigned {path!r}"
            )
    return assigned, warnings


def _bump_last_segment(path: str, n: int) -> str:
    """``a/b`` -> ``a/b-2`` (contracts.md §1's own collision suffix rule,
    applied to a collection path).

    The suffixed segment goes through ``ids.sanitize_segment`` again, so it
    never exceeds 200 characters (contracts.md §1 "Suffixes and reserved
    IDs"); the caller re-checks the result against the used set, so the
    re-cut cannot produce a silent duplicate.
    """
    if "/" in path:
        prefix, last = path.rsplit("/", 1)
        return f"{prefix}/{ids.sanitize_segment(f'{last}-{n}')}"
    return ids.sanitize_segment(f"{path}-{n}")


def assign_style_ids(
    candidates: Sequence[StyleCandidate],
) -> tuple[dict[str, str], dict[str, str]]:
    """Style IDs for one collection's style candidates (contracts.md §1).

    Candidates are ordered by asset key; the first to want a given
    sanitized ID keeps it, later ones get ``-2``, ``-3``, … Returns
    ``({asset key: assigned style ID}, {asset key: collision note})`` --
    the second dict only has entries for the candidates that were bumped.
    """
    ordered = sorted(candidates, key=lambda candidate: candidate.asset_key)
    assigned: dict[str, str] = {}
    collision_notes: dict[str, str] = {}
    used: set[str] = set()
    for candidate in ordered:
        desired = ids.style_id(candidate.asset_key)
        candidate_id = desired
        n = 1
        while candidate_id in used:
            n += 1
            candidate_id = f"{desired}-{n}"
        used.add(candidate_id)
        assigned[candidate.asset_key] = candidate_id
        if candidate_id != desired:
            collision_notes[candidate.asset_key] = (
                f"style ID collision: wanted '{desired}', assigned '{candidate_id}'"
            )
    return assigned, collision_notes


# ---------------------------------------------------------------------------
# async orchestration: every style of every crawled collection
# ---------------------------------------------------------------------------


def _style_output_path(candidate: StyleCandidate, style_id: str, collection_path: str) -> str:
    """``styles/{catalog}/{collection path}/{style ID}.json`` (contracts.md §2).

    ``collection_path`` is the slot ``assign_collection_paths`` gave this
    collection, not ``ids.collection_path`` applied again: two collections
    of one catalog can sanitize to the same path, and the resolved slot is
    what makes their published URLs distinct (task-13 brief D2)."""
    return f"styles/{candidate.catalog}/{collection_path}/{style_id}.json"


async def build_styles(
    *,
    collections: Sequence[Collection],
    full: dict[str, Any],
    previous_full: Mapping[str, Any] | None,
    client: httpx.AsyncClient,
    limiter: Limiter | None = None,
    carry_styles: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, bytes]:
    """Resolve every style candidate of ``collections`` concurrently and fill
    ``full`` in place.

    Every candidate is resolved under the same ``Limiter`` (fix round 1, item
    8: 8 per host, 64 overall, shared with archive probing) via
    ``asyncio.gather``; results are processed back in the fixed order the
    candidates were built in, so the final manifest and file set never
    depend on completion order.

    Sets ``full["styles"]`` (contracts.md §6) and, for every tileset whose
    ``(catalog, collection_id)`` belongs to one of ``collections`` (i.e. one
    this run actually crawled), its ``styles`` list -- tilesets outside that
    scope (a different catalog in a ``--catalog`` dev run, or a retired
    tileset whose collection disappeared entirely) are left untouched, so
    this never silently erases style information this run has no way to
    recompute.

    Returns ``{relative output path: body bytes}`` for every ``ok``/
    ``ok_with_notes`` style; performs no disk I/O itself.

    ``asyncio.gather(..., return_exceptions=True)`` is a second,
    independent line of defence (fix round 2, item 3(d)) behind
    ``resolve_one_style``'s own last-resort guard: even a stray exception
    raised *before* that guard could run (for instance if a caller replaces
    ``resolve_one_style`` itself) is turned into the same ``rejected``
    outcome rather than crashing the whole batch. ``asyncio.CancelledError``/
    ``KeyboardInterrupt`` are re-raised, never swallowed.
    """
    limiter = limiter or Limiter()
    tilesets: dict[str, dict[str, Any]] = full["tilesets"]
    previous_styles: Mapping[str, Mapping[str, Any]] = (previous_full or {}).get("styles", {})

    catalog_archives: dict[str, dict[str, str]] = defaultdict(dict)
    for tileset_id, record in tilesets.items():
        if record.get("status") in _ALLOWED_TILESET_STATUSES:
            catalog_archives[record["catalog"]][record["href"]] = tileset_id

    tasks: list[Any] = []
    #: (candidate, collision note or None, style_id, style_key,
    #: collection path) per task, in the same fixed order as `tasks` --
    #: needed both to recover a sensible StyleOutcome for a task that
    #: raised, and to assemble styles_out and the output paths.
    task_order: list[tuple[StyleCandidate, str | None, str, str, str]] = []

    run_warnings = full.get("warnings")
    if not isinstance(run_warnings, list):
        run_warnings = []

    # task-13 brief D2: two collections of one catalog can sanitize to the
    # same collection path, which silently gave their styles one shared key
    # and one shared published URL. Resolved once, up front, for the whole
    # run, so every candidate below knows its collection's slot.
    collection_paths, path_warnings = assign_collection_paths(
        collections, previous_collection_paths(previous_full)
    )
    run_warnings.extend(path_warnings)

    for collection in collections:
        collection_archives = [tileset.href for tileset in collection.tilesets]
        fallback_archive = collection_archives[0] if len(collection_archives) == 1 else None
        # contracts.md §8 (amended): at most 20 styles per collection --
        # "the default style first, then by asset key" -- chosen
        # deterministically and applied before any candidate is fetched.
        # The default style is the one a client asks for first, so a
        # collection whose default happens to sort last by asset key must
        # not lose it to the cut.
        ordered = sorted(
            collection.styles,
            key=lambda candidate: (not candidate.is_default, candidate.asset_key),
        )
        processed = ordered[:MAX_STYLES_PER_COLLECTION]
        if len(ordered) > len(processed):
            run_warnings.append(
                f"collection {collection.catalog!r}/"
                f"{sanitize.display_text(collection.id, 100)!r}: "
                f"{len(ordered) - len(processed)} of {len(ordered)} styles skipped; "
                f"at most {MAX_STYLES_PER_COLLECTION} styles are processed per collection"
            )
        id_map, collision_notes = assign_style_ids(processed)
        collection_path = collection_paths.get(
            (collection.catalog, collection.id)
        ) or ids.collection_path(collection.id)
        for candidate in processed:
            style_id = id_map[candidate.asset_key]
            style_key = f"{candidate.catalog}/{collection_path}/{style_id}"
            tasks.append(
                resolve_one_style(
                    candidate,
                    style_id=style_id,
                    fallback_archive=fallback_archive,
                    catalog_archives=catalog_archives.get(candidate.catalog, {}),
                    tilesets=tilesets,
                    previous_styles=previous_styles,
                    client=client,
                    limiter=limiter,
                    collection_path=collection_path,
                )
            )
            collision_note = collision_notes.get(candidate.asset_key)
            task_order.append(
                (candidate, collision_note, style_id, style_key, collection_path)
            )

    raw_outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    outcomes: list[StyleOutcome] = []
    for (_candidate, _collision_note, style_id, style_key, _path), raw in zip(
        task_order, raw_outcomes, strict=True
    ):
        if isinstance(raw, BaseException):
            if not isinstance(raw, Exception):
                raise raw  # CancelledError / KeyboardInterrupt propagate.
            logger.exception("unexpected error resolving style %s", style_key)
            error_outcome = _internal_error_outcome(style_id=style_id, style_key=style_key, exc=raw)
            outcomes.append(error_outcome)
        else:
            outcomes.append(raw)

    # contracts.md §6: a limited run carries forward the style records it
    # did not process (``--catalog`` leaves other catalogs' alone,
    # ``--skip-styles`` leaves every one). The caller decides which; a
    # record processed below overrides a carried one of the same key.
    styles_out: dict[str, dict[str, Any]] = {
        key: dict(record) for key, record in (carry_styles or {}).items()
    }
    tileset_styles: dict[str, list[str]] = defaultdict(list)
    files: dict[str, bytes] = {}
    crawled_pairs = {(collection.catalog, collection.id) for collection in collections}

    for (candidate, collision_note, _style_id, _style_key, collection_path), outcome in zip(
        task_order, outcomes, strict=True
    ):
        notes = _dedupe_notes([*outcome.notes, collision_note] if collision_note else outcome.notes)
        result = outcome.result
        tileset_ids = outcome.tileset_ids
        document_bytes: bytes | None = None

        if result in ("ok", "ok_with_notes") and outcome.document is not None:
            document_bytes, serialize_error = _serialize_style(outcome.document)
            if serialize_error is not None:
                result = "rejected"
                tileset_ids = []
                notes = _dedupe_notes([*notes, serialize_error])
                document_bytes = None

        styles_out[outcome.style_key] = {
            # contracts.md §6: every style record names its collection, so
            # its path slot is sticky even when the style is rejected.
            "collection_id": candidate.collection_id,
            "tileset_ids": tileset_ids,
            "source_href": candidate.href,
            "title": candidate.title,
            "is_default": candidate.is_default,
            "result": result,
            "notes": notes,
        }
        if document_bytes is not None:
            path = _style_output_path(candidate, outcome.style_id, collection_path)
            files[path] = document_bytes
            for tileset_id in tileset_ids:
                tileset_styles[tileset_id].append(outcome.style_id)

    manifest.set_styles(full, styles_out)
    for tileset_id, record in tilesets.items():
        if (record.get("catalog"), record.get("collection_id")) in crawled_pairs:
            record["styles"] = sorted(set(tileset_styles.get(tileset_id, [])))

    return files
