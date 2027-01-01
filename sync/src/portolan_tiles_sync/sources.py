"""Admin allowlist: ``sources/`` (task 7 brief, docs/contracts.md §1/§6/§7).

By default the sync job serves every catalog in the Portolan registry.
``sources/`` lets an administrator add catalogs that are not in the registry
(``sources/extra/{stem}.yaml``), deny ones that are (``sources/deny.yaml``),
and override a few tileset fields (``sources/overrides.yaml``). Changes to
these files arrive as pull requests, possibly from outside contributors, so
they are parsed defensively (``load_yaml_mapping``) and validated strictly
against closed JSON Schemas before anything in them is trusted.
"""

from __future__ import annotations

import functools
import json
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import jsonschema
import yaml

from . import crawl, ids, pmtiles, sanitize
from . import probe as probe_mod
from . import sourcecoop as sourcecoop_mod
from .ids import NaturalKey
from .models import Catalog, Collection, StyleCandidate, TilesetCandidate
from .urlsafety import Resolver, ensure_safe_to_fetch, unsafe_url_reasons

#: Repository root, two levels above ``sync/`` (``sync/src/portolan_tiles_sync/``).
SCHEMA_DIR = Path(__file__).resolve().parents[3] / "schema"

#: ``sources/extra/{stem}.yaml``: the file's stem becomes catalog ID ``x-{stem}``.
STEM_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

#: Filenames in ``sources/`` that are not this task's concern (task 8 owns
#: ``basemaps.yaml`` and its schema) and must be silently skipped rather than
#: rejected as an unexpected file.
IGNORED_SOURCES_FILES = frozenset({"basemaps.yaml", "README.md"})

#: A sources/ YAML file larger than this, or whose anchors/aliases would
#: "expand" past it, is rejected outright (decisions: these files can come
#: from a pull request).
MAX_YAML_BYTES = 256 * 1024


class _SafeLiteralDatesLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` with two small changes, both strictly stricter
    than plain ``yaml.safe_load`` (never more permissive):

    - The implicit ``timestamp``/date resolver is removed, so an unquoted
      ``2026-11-25`` stays the plain string the sources/ schemas (and
      JSON, which has no date type) expect, instead of silently becoming
      a ``datetime.date``.
    - A duplicate key in any one mapping is a load error (fix round 1,
      item 7), rather than PyYAML's default of silently keeping the last
      occurrence -- an admin file with ``title`` set twice should never
      have one copy quietly overridden without comment. An unhashable key
      (e.g. a sequence) is also a clean load error rather than a bare,
      uncaught ``TypeError``.

    YAML merge keys (``<<: *anchor``) are **not supported**: this
    ``construct_mapping`` never calls PyYAML's ``flatten_mapping``, so a
    document that uses one fails to load with a constructor error (fix
    round 2, item 3), the same as any other document using a feature
    this loader doesn't implement.
    """

    def construct_mapping(self, node: yaml.Node, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, f"expected a mapping node, but found {node.id}", node.start_mark
            )
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found unacceptable key ({exc})",
                    key_node.start_mark,
                ) from exc
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_SafeLiteralDatesLoader.yaml_implicit_resolvers = {
    first_char: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag != "tag:yaml.org,2002:timestamp"
    ]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class SourceFileError(ValueError):
    """A ``sources/`` YAML file failed structural validation.

    Raised before any JSON Schema or ID-rule check even runs: the file isn't
    safe to look at yet (too big, not a mapping, malformed, or an
    anchor/alias "billion laughs" shape).
    """


def _node_text_size(value: Any) -> int:
    """Rough character cost of one *non-aliased* YAML node (used only to
    price an anchor's subtree once, at definition time)."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_node_text_size(k) + _node_text_size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(_node_text_size(item) for item in value)
    return 1


def _check_expansion(value: Any, ancestors: frozenset[int], budget: list[int]) -> None:
    """Walk ``value`` the way a "billion laughs" YAML bomb is dangerous:
    without deduplicating by object identity, so a value reached through
    many aliases is priced every time it is reached (decisions: "anchors/
    aliases expanding beyond [256 KB] is rejected"). ``ancestors`` guards
    against a genuinely cyclic structure (PyYAML's safe loader can construct
    one via a self-referencing anchor), which this walk would otherwise
    recurse into forever.
    """
    budget[0] -= 1
    if budget[0] < 0:
        raise SourceFileError(
            f"YAML anchors/aliases expand past the {MAX_YAML_BYTES}-byte cap"
        )
    if not isinstance(value, (dict, list, tuple)):
        return
    key = id(value)
    if key in ancestors:
        raise SourceFileError("YAML document contains a cyclic anchor/alias reference")
    descendants = ancestors | {key}
    if isinstance(value, dict):
        for item_key, item_value in value.items():
            _check_expansion(item_key, descendants, budget)
            _check_expansion(item_value, descendants, budget)
    else:
        for item in value:
            _check_expansion(item, descendants, budget)


def load_yaml_mapping(path: Path) -> dict[str, Any]:
    """Load one ``sources/`` YAML file as a plain mapping, defensively.

    Rejects (``SourceFileError``) a file that: is larger than
    ``MAX_YAML_BYTES``; is not valid UTF-8; is not valid YAML (including a
    document nested deep enough to raise a bare ``RecursionError`` from
    inside PyYAML's own parser -- fix round 1, finding 2); does not parse
    to a mapping at its top level; has a duplicate mapping key; or whose
    anchors/aliases would "expand" past ``MAX_YAML_BYTES`` worth of
    content, or are cyclic. Uses ``yaml.safe_load`` only -- never the full
    ``Loader``.

    The size is checked via ``stat`` *before* the file is read (fix round
    1, item 7), so the 256 KB cap actually bounds how much is ever loaded
    into memory, rather than being checked only after a much larger file
    was already read in full.

    Every message below names only ``path.name`` -- never the full path
    -- since these end up in ``full.json`` and in pull-request summaries,
    and must never reveal the build environment's own directory layout
    (fix round 2, item: "name files relative to the sources directory").
    """
    name = path.name
    if path.stat().st_size > MAX_YAML_BYTES:
        raise SourceFileError(f"{name}: file is larger than {MAX_YAML_BYTES // 1024} KB")
    raw = path.read_bytes()
    if len(raw) > MAX_YAML_BYTES:
        raise SourceFileError(f"{name}: file is larger than {MAX_YAML_BYTES // 1024} KB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceFileError(f"{name}: file is not valid UTF-8: {exc}") from exc
    try:
        data = yaml.load(text, Loader=_SafeLiteralDatesLoader)
    except yaml.YAMLError as exc:
        raise SourceFileError(f"{name}: invalid YAML: {exc}") from exc
    except RecursionError as exc:
        raise SourceFileError(f"{name}: YAML document is nested too deeply") from exc
    if not isinstance(data, dict):
        raise SourceFileError(f"{name}: the document's top level must be a mapping")
    _check_expansion(data, frozenset(), [MAX_YAML_BYTES])
    return data


# ---------------------------------------------------------------------------
# URL safety: sources.py uses the shared, stricter checks in urlsafety.py
# (decisions + fix round 1 finding 1). ``unsafe_url_reasons`` is re-exported
# here so every existing call site/import in this module (and in tests)
# keeps working unchanged.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# JSON Schema loading
# ---------------------------------------------------------------------------


@functools.cache
def _schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMA_DIR / name).read_text())


def schema_errors_for(data: Any, schema_name: str, *, filename: str) -> list[str]:
    validator = jsonschema.Draft7Validator(_schema(schema_name))
    errors = sorted(validator.iter_errors(data), key=lambda e: list(map(str, e.path)))
    return [
        f"{filename} ({'/'.join(map(str, error.path)) or '<root>'}): {error.message}"
        for error in errors
    ]


# ---------------------------------------------------------------------------
# sources/extra/{stem}.yaml (task 7 brief)
# ---------------------------------------------------------------------------


def is_valid_stem(stem: str) -> bool:
    """Whether ``stem`` is a legal ``sources/extra/{stem}.yaml`` file stem.

    Must match ``^[a-z0-9]+(-[a-z0-9]+)*$`` and must not start with ``x-``
    (that prefix names the catalog ID this stem produces, not the stem
    itself; contracts.md §1 reserves it for admin sources already).
    """
    return bool(STEM_PATTERN.fullmatch(stem)) and not stem.startswith("x-")


@dataclass(frozen=True, slots=True)
class ExtraCatalogSource:
    """One ``sources/extra/{stem}.yaml`` file with ``kind: catalog``."""

    stem: str
    catalog_id: str
    title: str
    catalog_url: str
    added_by: str
    added: str
    reason: str
    attribution: str | None
    license: str | None


@dataclass(frozen=True, slots=True)
class ExtraStyleEntry:
    """One entry of a ``kind: tilesets`` tileset's ``styles`` list."""

    id: str
    href: str
    default: bool


@dataclass(frozen=True, slots=True)
class ExtraTilesetEntry:
    """One entry of a ``kind: tilesets`` file's ``tilesets`` list."""

    id: str
    href: str
    styles: tuple[ExtraStyleEntry, ...]


@dataclass(frozen=True, slots=True)
class ExtraTilesetsSource:
    """One ``sources/extra/{stem}.yaml`` file with ``kind: tilesets``."""

    stem: str
    catalog_id: str
    title: str
    catalog_url: str
    added_by: str
    added: str
    reason: str
    attribution: str | None
    license: str | None
    tilesets: tuple[ExtraTilesetEntry, ...]


@dataclass(frozen=True, slots=True)
class ExtraFileResult:
    """The outcome of validating and parsing one ``sources/extra/*.yaml`` file.

    ``source`` is ``None`` whenever ``schema_errors`` or ``id_errors`` is
    non-empty: an admin file with any validation problem is never partially
    trusted (in particular, never fetched if its URLs are unsafe).
    """

    source: ExtraCatalogSource | ExtraTilesetsSource | None
    schema_errors: tuple[str, ...]
    id_errors: tuple[str, ...]


def _unsafe_tileset_id_reasons(tileset_id: str) -> list[str]:
    """Fix round 1, finding 4: a general safeguard where tileset IDs are
    finalised for admin sources, beyond the schema pattern alone (which
    already can't match a segment starting with ``.``, since that's
    exactly how ``.``/``..`` themselves always start). Also rejects an ID
    ending in three all-digit segments, matching ``ids.py``'s own rule
    for every other tileset ID.
    """
    reasons: list[str] = []
    segments = tileset_id.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        reasons.append("must not contain an empty, '.' or '..' segment")
    if len(segments) >= 3 and all(segment.isdigit() for segment in segments[-3:]):
        reasons.append("must not end in three all-digit segments")
    return reasons


def load_extra_file(path: Path) -> ExtraFileResult:
    """Validate and parse one ``sources/extra/{stem}.yaml`` file.

    Checks, in order: the stem rule (contracts.md §1 / task-7 brief); the
    file's YAML/size/mapping safety (``load_yaml_mapping``); the closed JSON
    Schema (``schema/sources-extra.schema.json``); and the URL-safety rule
    for ``catalog_url`` and every tileset/style ``href`` (decisions: not
    expressible in JSON Schema).
    """
    stem = path.stem
    if not is_valid_stem(stem):
        return ExtraFileResult(
            source=None,
            schema_errors=(),
            id_errors=(
                f"{path.name}: stem {stem!r} must match "
                f"'{STEM_PATTERN.pattern}' and must not start with 'x-'",
            ),
        )

    try:
        data = load_yaml_mapping(path)
    except SourceFileError as exc:
        return ExtraFileResult(source=None, schema_errors=(str(exc),), id_errors=())

    schema_errors = schema_errors_for(data, "sources-extra.schema.json", filename=path.name)
    if schema_errors:
        return ExtraFileResult(source=None, schema_errors=tuple(schema_errors), id_errors=())

    id_errors: list[str] = []
    catalog_url = data["catalog_url"]
    for reason in unsafe_url_reasons(catalog_url):
        id_errors.append(f"{path.name}: catalog_url {catalog_url!r} {reason}")
    if sanitize.bounded_url(catalog_url) is None:
        id_errors.append(
            f"{path.name}: catalog_url is over {sanitize.MAX_URL_LENGTH} characters "
            f"or {sanitize.MAX_URL_JSON_BYTES} written bytes"
        )

    catalog_id = f"x-{stem}"
    header = {
        "stem": stem,
        "catalog_id": catalog_id,
        "title": data["title"],
        "catalog_url": catalog_url,
        "added_by": data["added_by"],
        "added": data["added"],
        "reason": data["reason"],
        "attribution": data.get("attribution"),
        "license": data.get("license"),
    }

    if data["kind"] == "catalog":
        if id_errors:
            return ExtraFileResult(source=None, schema_errors=(), id_errors=tuple(id_errors))
        return ExtraFileResult(
            source=ExtraCatalogSource(**header), schema_errors=(), id_errors=()
        )

    tilesets: list[ExtraTilesetEntry] = []
    for i, item in enumerate(data["tilesets"]):
        tileset_id = item["id"]
        for reason in _unsafe_tileset_id_reasons(tileset_id):
            id_errors.append(f"{path.name}: tilesets[{i}].id {tileset_id!r} {reason}")
        href = item["href"]
        for reason in unsafe_url_reasons(href):
            id_errors.append(f"{path.name}: tilesets[{i}].href {href!r} {reason}")
        if sanitize.bounded_url(href) is None:
            id_errors.append(
                f"{path.name}: tilesets[{i}].href is over {sanitize.MAX_URL_LENGTH} "
                f"characters or {sanitize.MAX_URL_JSON_BYTES} written bytes"
            )
        styles: list[ExtraStyleEntry] = []
        for j, style in enumerate(item.get("styles") or []):
            style_href = style["href"]
            for reason in unsafe_url_reasons(style_href):
                id_errors.append(
                    f"{path.name}: tilesets[{i}].styles[{j}].href {style_href!r} {reason}"
                )
            if sanitize.bounded_url(style_href) is None:
                id_errors.append(
                    f"{path.name}: tilesets[{i}].styles[{j}].href is over "
                    f"{sanitize.MAX_URL_LENGTH} characters or "
                    f"{sanitize.MAX_URL_JSON_BYTES} written bytes"
                )
            styles.append(
                ExtraStyleEntry(
                    id=style["id"], href=style_href, default=bool(style.get("default", False))
                )
            )
        tilesets.append(ExtraTilesetEntry(id=item["id"], href=href, styles=tuple(styles)))

    if id_errors:
        return ExtraFileResult(source=None, schema_errors=(), id_errors=tuple(id_errors))
    return ExtraFileResult(
        source=ExtraTilesetsSource(**header, tilesets=tuple(tilesets)),
        schema_errors=(),
        id_errors=(),
    )


# ---------------------------------------------------------------------------
# sources/deny.yaml (task 7 brief)
# ---------------------------------------------------------------------------

#: One ``(catalog, collection, reason)`` deny entry.
CollectionDeny = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class DenyRules:
    """Parsed, normalized ``sources/deny.yaml`` (empty when the file is absent)."""

    catalogs: dict[str, str]  # catalog id -> reason
    collections: tuple[CollectionDeny, ...]
    tilesets: dict[str, str]  # tileset id -> reason
    hosts: dict[str, str]  # lowercased hostname -> reason


EMPTY_DENY_RULES = DenyRules(catalogs={}, collections=(), tilesets={}, hosts={})


@dataclass(frozen=True, slots=True)
class DenyFileResult:
    rules: DenyRules | None
    schema_errors: tuple[str, ...]
    id_errors: tuple[str, ...]


def load_deny_file(path: Path) -> DenyFileResult:
    """Validate and parse ``sources/deny.yaml``."""
    try:
        data = load_yaml_mapping(path)
    except SourceFileError as exc:
        return DenyFileResult(rules=None, schema_errors=(str(exc),), id_errors=())

    schema_errors = schema_errors_for(data, "sources-deny.schema.json", filename=path.name)
    if schema_errors:
        return DenyFileResult(rules=None, schema_errors=tuple(schema_errors), id_errors=())

    catalogs = {entry["id"]: entry["reason"] for entry in data.get("catalogs") or []}
    collections = tuple(
        (entry["catalog"], entry["collection"], entry["reason"])
        for entry in data.get("collections") or []
    )
    tilesets = {entry["id"]: entry["reason"] for entry in data.get("tilesets") or []}
    hosts = {entry["host"].lower(): entry["reason"] for entry in data.get("hosts") or []}

    rules = DenyRules(catalogs=catalogs, collections=collections, tilesets=tilesets, hosts=hosts)
    return DenyFileResult(rules=rules, schema_errors=(), id_errors=())


# ---------------------------------------------------------------------------
# sources/overrides.yaml (task 7 brief)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OverrideEntry:
    """One ``overrides.yaml`` ``tilesets.<tileset ID>`` entry.

    ``title``/``attribution`` always replace the manifest values; ``read_url``
    is applied only when it probes to the same version token as the
    publisher URL (decisions), which ``sources.apply_overrides`` checks.
    """

    read_url: str | None
    title: str | None
    attribution: str | None


@dataclass(frozen=True, slots=True)
class RasterOverrideEntry:
    """One ``overrides.yaml`` ``rasters.<raster ID>`` entry (task-4 brief,
    contracts.md §18's preset ladder, rung 1: ``override`` wins over
    everything).

    ``title``/``attribution`` replace the raster record's display fields,
    the same role they play for a tileset's ``OverrideEntry``.
    ``presets`` is the raw ``{preset id: preset fields}`` mapping, already
    validated against the schema's closed ``preset`` shape and the
    preset-id grammar (``patternProperties`` in
    ``schema/sources-overrides.schema.json``) -- it is handed to
    ``presets.from_override`` unchanged by whichever later task wires the
    ladder into ``rasters.records()``; this module never builds it into a
    ``presets.Preset`` itself.
    """

    title: str | None
    attribution: str | None
    presets: dict[str, dict[str, Any]] | None
    #: task-17 brief, as amended by #39 (#36 G2a): a THREE-state flag.
    #: ``True`` opts this exact raster ID into an item-level COG mosaic
    #: (``mosaics.mosaic_for``) even when auto-detection would not have
    #: found it -- the escape hatch. ``False`` SUPPRESSES one that
    #: auto-detection did find. ``None`` (no ``mosaic:`` key at all, the
    #: default for every override written before #39) means neither:
    #: ``manifest._attach_raster_mosaics`` decides from the collection's
    #: own metadata. It was a plain ``bool`` before #39, when nothing was
    #: ever auto-detected and "absent" and "false" could not differ.
    mosaic: bool | None = None
    #: task-1 brief (multi-asset RGB mosaics): the ordered band group this
    #: mosaic composites. ``None`` when absent -- never an empty tuple;
    #: the order IS the band order (first entry -> band 1 -> red). The
    #: schema bounds each entry to the same id grammar as preset ids, but
    #: cannot check it against the collection's own ``item_assets`` (the
    #: schema never sees the STAC) -- a later task warns on that.
    assets: tuple[str, ...] | None = None
    #: task-1 brief (controller ruling): the zoom at which the mosaic's
    #: per-quadkey floor sits, threaded to the mosaic engine by a later
    #: task. ``None`` when absent -- no floor override.
    quadkey_zoom: int | None = None


@dataclass(frozen=True, slots=True)
class Overrides:
    tilesets: dict[str, OverrideEntry]  # tileset id -> override
    #: raster id -> override (task-4 brief). Defaulted so every existing
    #: ``Overrides(tilesets=...)`` construction keeps working.
    rasters: dict[str, RasterOverrideEntry] = field(default_factory=dict)
    #: #36's "Host safety", #39: lowercased hostname -> reason, the
    #: operator's own additions to the registry-derived host allowlist a
    #: mosaic's item hrefs are restricted to
    #: (``mosaics.item_host_allowlist``). Same ``{host, reason}`` entry
    #: shape ``deny.yaml``'s own ``hosts`` list uses, and the same exact
    #: (never suffix) hostname matching -- the opposite polarity.
    mosaic_hosts: dict[str, str] = field(default_factory=dict)


EMPTY_OVERRIDES = Overrides(tilesets={}, rasters={}, mosaic_hosts={})


@dataclass(frozen=True, slots=True)
class OverridesFileResult:
    overrides: Overrides | None
    schema_errors: tuple[str, ...]
    id_errors: tuple[str, ...]


def load_overrides_file(path: Path) -> OverridesFileResult:
    """Validate and parse ``sources/overrides.yaml``."""
    try:
        data = load_yaml_mapping(path)
    except SourceFileError as exc:
        return OverridesFileResult(overrides=None, schema_errors=(str(exc),), id_errors=())

    schema_errors = schema_errors_for(data, "sources-overrides.schema.json", filename=path.name)
    if schema_errors:
        return OverridesFileResult(overrides=None, schema_errors=tuple(schema_errors), id_errors=())

    id_errors: list[str] = []
    tilesets: dict[str, OverrideEntry] = {}
    for tileset_id, entry in (data.get("tilesets") or {}).items():
        read_url = entry.get("read_url")
        if read_url is not None:
            for reason in unsafe_url_reasons(read_url):
                id_errors.append(
                    f"{path.name}: tilesets.{tileset_id}.read_url {read_url!r} {reason}"
                )
        tilesets[tileset_id] = OverrideEntry(
            read_url=read_url, title=entry.get("title"), attribution=entry.get("attribution")
        )

    rasters: dict[str, RasterOverrideEntry] = {}
    for raster_id, entry in (data.get("rasters") or {}).items():
        mosaic = entry.get("mosaic")
        rasters[raster_id] = RasterOverrideEntry(
            title=entry.get("title"),
            attribution=entry.get("attribution"),
            presets=entry.get("presets"),
            # #39: ``None`` when the key is absent entirely, never
            # collapsed to ``False`` -- "absent" and "suppressed" are
            # different answers now that candidates are auto-detected.
            mosaic=bool(mosaic) if mosaic is not None else None,
            # task-1 brief: ``None`` when absent, never an empty tuple.
            assets=tuple(entry["assets"]) if entry.get("assets") else None,
            quadkey_zoom=entry.get("quadkey_zoom"),
        )

    # #39: hostnames are matched case-insensitively, so two entries that
    # differ only in case are one entry with two reasons -- last-wins
    # silently would hide whichever reason an operator reads the file for
    # (review of #39, finding 4). An ID error, not a warning: duplicates
    # are an error in every other admin file (``sources/README.md``'s own
    # rule for ``basemaps.yaml``), and ``validate-sources`` is where they
    # are meant to be caught, before merge.
    mosaic_hosts: dict[str, str] = {}
    for entry in data.get("mosaic_hosts") or []:
        host = entry["host"].lower()
        if host in mosaic_hosts:
            id_errors.append(
                f"{path.name}: mosaic_hosts lists host {host!r} more than once "
                "(hostnames are matched case-insensitively)"
            )
            continue
        mosaic_hosts[host] = entry["reason"]

    if id_errors:
        return OverridesFileResult(overrides=None, schema_errors=(), id_errors=tuple(id_errors))
    return OverridesFileResult(
        overrides=Overrides(tilesets=tilesets, rasters=rasters, mosaic_hosts=mosaic_hosts),
        schema_errors=(),
        id_errors=(),
    )


# ---------------------------------------------------------------------------
# sources/ directory scan (task 7 brief)
# ---------------------------------------------------------------------------

#: Filenames at the top of ``sources/`` this task owns directly.
_KNOWN_SOURCES_FILES = frozenset({"deny.yaml", "overrides.yaml"})


@dataclass(frozen=True, slots=True)
class SourcesDir:
    """Everything parsed and validated from one ``sources/`` directory
    (schema + ID rules only; deny/override "matches nothing" warnings need
    the run's candidates and are computed later, at build time)."""

    extra_catalogs: tuple[ExtraCatalogSource, ...]
    extra_tilesets_sources: tuple[ExtraTilesetsSource, ...]
    deny: DenyRules
    overrides: Overrides
    schema_errors: tuple[str, ...]
    id_errors: tuple[str, ...]


def guarded_load(
    filename: str, loader: Callable[[Path], Any], path: Path
) -> tuple[Any | None, str | None]:
    """Call ``loader(path)``, never letting an exception escape (fix round
    1, finding 2: ``load_sources_dir`` must never raise for any file
    content). Returns ``(result, None)`` on success or ``(None, error)``
    on failure. Only the exception's *type name* ever appears in
    ``error`` -- never its message, which could echo file content.
    """
    try:
        return loader(path), None
    except Exception as exc:  # noqa: BLE001 - last-resort guard, by design
        return None, f"{filename}: unexpected error loading this file: {type(exc).__name__}"


def load_sources_dir(sources_dir: Path) -> SourcesDir:
    """Load and validate everything under ``sources_dir``.

    A missing directory is not an error -- it is treated as empty (task
    brief: ``build --sources DIR``, default ``sources/``). ``sources/
    basemaps.yaml`` and ``sources/README.md`` are ignored (another task
    owns the former; the latter is documentation); any other unexpected
    file in ``sources/`` or ``sources/extra/`` is an ID error.

    Never raises, regardless of file content (fix round 1, finding 2):
    every per-file loader call below is wrapped by ``guarded_load``.
    """
    if not sources_dir.is_dir():
        return SourcesDir(
            extra_catalogs=(),
            extra_tilesets_sources=(),
            deny=EMPTY_DENY_RULES,
            overrides=EMPTY_OVERRIDES,
            schema_errors=(),
            id_errors=(),
        )

    schema_errors: list[str] = []
    id_errors: list[str] = []

    deny_path = sources_dir / "deny.yaml"
    deny = EMPTY_DENY_RULES
    if deny_path.is_file():
        deny_result, guard_error = guarded_load("deny.yaml", load_deny_file, deny_path)
        if guard_error:
            id_errors.append(guard_error)
        elif deny_result is not None:
            schema_errors.extend(deny_result.schema_errors)
            id_errors.extend(deny_result.id_errors)
            deny = deny_result.rules or EMPTY_DENY_RULES

    overrides_path = sources_dir / "overrides.yaml"
    overrides = EMPTY_OVERRIDES
    if overrides_path.is_file():
        overrides_result, guard_error = guarded_load(
            "overrides.yaml", load_overrides_file, overrides_path
        )
        if guard_error:
            id_errors.append(guard_error)
        elif overrides_result is not None:
            schema_errors.extend(overrides_result.schema_errors)
            id_errors.extend(overrides_result.id_errors)
            overrides = overrides_result.overrides or EMPTY_OVERRIDES

    for path in sorted(sources_dir.iterdir()):
        if path.name == "extra" and path.is_dir():
            continue
        if path.is_dir():
            id_errors.append(f"{path.name}/: unexpected directory in sources/")
            continue
        if path.name in _KNOWN_SOURCES_FILES or path.name in IGNORED_SOURCES_FILES:
            continue
        id_errors.append(f"{path.name}: unexpected file in sources/")

    extra_catalogs: list[ExtraCatalogSource] = []
    extra_tilesets_sources: list[ExtraTilesetsSource] = []
    extra_dir = sources_dir / "extra"
    if extra_dir.is_dir():
        for path in sorted(extra_dir.iterdir()):
            if path.is_dir():
                id_errors.append(f"extra/{path.name}/: unexpected directory in sources/extra/")
                continue
            if path.name == ".gitkeep":
                continue
            # Fix round 1, finding 3: ".yml" is rejected, not accepted --
            # otherwise "x.yaml" and "x.yml" could both claim catalog ID
            # "x-x".
            if path.suffix != ".yaml":
                id_errors.append(f"extra/{path.name}: unexpected file in sources/extra/")
                continue
            file_result, guard_error = guarded_load("extra/" + path.name, load_extra_file, path)
            if guard_error:
                id_errors.append(guard_error)
                continue
            assert file_result is not None  # guard_error is None, so loader succeeded
            schema_errors.extend(file_result.schema_errors)
            id_errors.extend(file_result.id_errors)
            if isinstance(file_result.source, ExtraCatalogSource):
                extra_catalogs.append(file_result.source)
            elif isinstance(file_result.source, ExtraTilesetsSource):
                extra_tilesets_sources.append(file_result.source)

    # Fix round 1, finding 3: a duplicate catalog ID (case-insensitively)
    # across two different admin source files is an error -- defensive,
    # since the filename-derived stem rule alone should already make this
    # unreachable on a case-sensitive filesystem.
    seen_catalog_ids: dict[str, str] = {}
    for source in (*extra_catalogs, *extra_tilesets_sources):
        folded = source.catalog_id.lower()
        if folded in seen_catalog_ids and seen_catalog_ids[folded] != source.stem:
            id_errors.append(
                f"extra/{source.stem}.yaml: catalog ID {source.catalog_id!r} is already "
                f"claimed by extra/{seen_catalog_ids[folded]}.yaml"
            )
        else:
            seen_catalog_ids[folded] = source.stem

    return SourcesDir(
        extra_catalogs=tuple(extra_catalogs),
        extra_tilesets_sources=tuple(extra_tilesets_sources),
        deny=deny,
        overrides=overrides,
        schema_errors=tuple(schema_errors),
        id_errors=tuple(id_errors),
    )


# ---------------------------------------------------------------------------
# kind: catalog -- walking the STAC tree from catalog_url (task 7 brief)
# ---------------------------------------------------------------------------

#: STAC-walk caps (task 7 brief / decisions).
STAC_DEPTH_CAP = 6
STAC_DOCUMENT_CAP = 5000
STAC_WALL_CLOCK_SECONDS = 300.0
STAC_PER_REQUEST_TIMEOUT_SECONDS = 10.0

#: Decisions: STAC documents fetched by the walk are capped like any other
#: streamed fetch of untrusted content; no redirects are ever followed
#: (the shared client is constructed with ``follow_redirects=False``, as
#: ``manifest.py``'s own client already is).
STAC_MAX_DOCUMENT_BYTES = 5 * 1024 * 1024

#: Fix round 1, item 7: a fixed total budget for reading one document's
#: body, independent of (and typically much tighter than) the walk's
#: overall wall-clock cap -- defends against a slow-drip body that stays
#: just under httpx's own per-read timeout forever.
STAC_PER_DOCUMENT_BUDGET_SECONDS = 30.0


async def _fetch_json_document(
    client: httpx.AsyncClient,
    url: str,
    *,
    cap_bytes: int = STAC_MAX_DOCUMENT_BYTES,
    timeout: float = STAC_PER_REQUEST_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    overall_deadline_at: float | None = None,
) -> dict[str, Any]:
    """A streamed GET of ``url``, capped at ``cap_bytes`` and aborted past
    it -- the same streaming-capped-fetch shape ``probe.py`` uses for
    PMTiles archives, applied here to a STAC JSON document instead.

    ``follow_redirects=False`` is pinned on the request itself (fix round
    1, item 5): never relies on how the caller's client happens to be
    configured. The wall-clock deadline is also checked on every chunk
    (fix round 1, item 7) against both ``STAC_PER_DOCUMENT_BUDGET_SECONDS``
    and, when given, the walk's own overall deadline -- whichever is
    sooner.
    """
    document_deadline_at = clock() + STAC_PER_DOCUMENT_BUDGET_SECONDS
    deadline_at = (
        document_deadline_at
        if overall_deadline_at is None
        else min(document_deadline_at, overall_deadline_at)
    )
    async with client.stream("GET", url, timeout=timeout, follow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"unexpected status {response.status_code}")
        chunks = bytearray()
        async for chunk in response.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > cap_bytes:
                raise ValueError(f"response exceeded the {cap_bytes}-byte cap")
            if clock() >= deadline_at:
                raise ValueError(
                    f"exceeded the {STAC_PER_DOCUMENT_BUDGET_SECONDS:.0f}s per-document "
                    "streaming budget"
                )
        body = bytes(chunks)
    document = json.loads(body.decode("utf-8"))
    if not isinstance(document, dict):
        raise ValueError("document is not a JSON object")
    return document


@dataclass(frozen=True, slots=True)
class CatalogWalkResult:
    collections: tuple[Collection, ...]
    warnings: tuple[str, ...]


#: Fix round 1, finding 6: bounds on the BFS itself, independent of the
#: document cap -- a single document (or a long chain of them) must never
#: be able to grow the pending queue without limit before the document
#: cap even gets a chance to stop the walk.
STAC_MAX_CHILD_LINKS_PER_DOCUMENT = 2000
STAC_MAX_QUEUE_SIZE = 20000

#: Fix round 2, finding 4: a STAC-walked collection's own ``id`` is
#: attacker-controlled (it comes straight from a document an admin's
#: ``catalog_url`` points at) and -- unlike a ``kind: tilesets`` entry's
#: id -- never passes through ``load_extra_file``'s own id checks. The
#: real sanitizing (``ids.sanitize_segment`` turning a bad character into
#: ``-``) happens downstream in ``ids.py``, which another task is making
#: stricter about dot-only segments; this is a belt-and-suspenders check
#: at the point the raw id is first seen, so a traversal-shaped id never
#: reaches that code at all.
STAC_MAX_COLLECTION_ID_LENGTH = 1000


def _unsafe_stac_collection_id_reason(raw_id: Any) -> str | None:
    """Why a STAC-walked collection's raw ``id`` must be skipped, or
    ``None`` if it's fine. Never includes the id itself in its return
    value -- the caller is responsible for only ever logging a sanitized
    hint, never the raw id."""
    if not isinstance(raw_id, str):
        return "its id is not a string"
    if not raw_id:
        return "its id is empty"
    if len(raw_id) > STAC_MAX_COLLECTION_ID_LENGTH:
        return f"its id is longer than {STAC_MAX_COLLECTION_ID_LENGTH} characters"
    if any(segment in ("", ".", "..") for segment in raw_id.split("/")):
        return "its id contains an empty, '.' or '..' segment"
    return None


async def walk_stac_catalog(
    client: httpx.AsyncClient,
    catalog_id: str,
    root_url: str,
    *,
    depth_cap: int = STAC_DEPTH_CAP,
    document_cap: int = STAC_DOCUMENT_CAP,
    wall_clock_seconds: float = STAC_WALL_CLOCK_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    resolver: Resolver | None = None,
) -> CatalogWalkResult:
    """Walk a ``kind: catalog`` admin source's STAC tree from ``root_url``.

    Follows ``rel: child`` links only (``rel: item`` is ignored); resolves
    relative links against the document's own URL; detects cycles by
    visited URL; respects ``depth_cap``, ``document_cap`` and
    ``wall_clock_seconds`` (task 7 brief / decisions), plus
    ``STAC_MAX_CHILD_LINKS_PER_DOCUMENT`` and ``STAC_MAX_QUEUE_SIZE`` (fix
    round 1: an unbounded BFS queue). Every ``Collection`` document found
    is turned into the same ``Collection`` record the registry crawl
    produces, by reusing ``crawl.build_collection`` -- the PMTiles/style
    discovery logic is never duplicated.
    """
    warnings: list[str] = []
    collections: list[Collection] = []
    visited: set[str] = set()
    deadline_at = clock() + wall_clock_seconds
    documents_fetched = 0
    queue_dropped_count = 0

    queue: deque[tuple[str, int]] = deque([(root_url, 0)])
    while queue:
        if documents_fetched >= document_cap:
            warnings.append(f"{catalog_id}: STAC walk stopped at the {document_cap}-document cap")
            break
        if clock() >= deadline_at:
            warnings.append(
                f"{catalog_id}: STAC walk stopped at the {wall_clock_seconds:.0f}s "
                "wall-clock cap"
            )
            break

        url, depth = queue.popleft()
        if url in visited:
            continue
        visited.add(url)

        problems = await ensure_safe_to_fetch(url, resolver=resolver)
        if problems:
            warnings.append(f"{catalog_id}: refused to fetch {url!r}: {'; '.join(problems)}")
            continue

        try:
            document = await _fetch_json_document(
                client, url, clock=clock, overall_deadline_at=deadline_at
            )
        except Exception as exc:  # noqa: BLE001 - one bad document must not abort the walk
            warnings.append(f"{catalog_id}: failed to fetch {url!r}: {exc}")
            continue
        documents_fetched += 1

        if document.get("type") == "Collection":
            raw_id = document.get("id")
            id_problem = _unsafe_stac_collection_id_reason(raw_id)
            if id_problem is not None:
                if isinstance(raw_id, str) and raw_id:
                    hint = ids.sanitize_segment(raw_id[:40])
                else:
                    hint = "<empty>"
                warnings.append(
                    f"{catalog_id}: skipped a collection at {url!r}: {id_problem} "
                    f"(sanitized hint: {hint!r})"
                )
            else:
                row = {"id": raw_id, "href": url, "original": document}
                try:
                    built, built_warnings = crawl.build_collection(catalog_id, row)
                except Exception as exc:  # noqa: BLE001 - malformed collection, not a crash
                    warnings.append(f"{catalog_id}: failed to parse collection at {url!r}: {exc}")
                else:
                    # build_collection bounds publisher text at intake and
                    # reports what it refused; a collection it refuses
                    # outright comes back as None with the reason.
                    warnings.extend(built_warnings)
                    if built is not None:
                        collections.append(built)

        if depth >= depth_cap:
            continue

        child_links = [
            link
            for link in (document.get("links") or [])
            if isinstance(link, dict) and link.get("rel") == "child" and link.get("href")
        ]
        if len(child_links) > STAC_MAX_CHILD_LINKS_PER_DOCUMENT:
            warnings.append(
                f"{catalog_id}: {url!r} has more than "
                f"{STAC_MAX_CHILD_LINKS_PER_DOCUMENT} child links; the rest were ignored"
            )
            child_links = child_links[:STAC_MAX_CHILD_LINKS_PER_DOCUMENT]

        for link in child_links:
            if len(queue) >= STAC_MAX_QUEUE_SIZE:
                queue_dropped_count += 1
                continue
            queue.append((urljoin(url, str(link["href"])), depth + 1))

    if queue_dropped_count > 0:
        # One warning per walk (not one per dropped link), naming the
        # actual count dropped, not just the cap value.
        warnings.append(
            f"{catalog_id}: STAC walk's pending queue hit {STAC_MAX_QUEUE_SIZE} entries; "
            f"{queue_dropped_count} further child link(s) were ignored"
        )

    return CatalogWalkResult(collections=tuple(collections), warnings=tuple(warnings))


# ---------------------------------------------------------------------------
# kind: tilesets -- candidates built directly, no STAC walk (task 7 brief)
# ---------------------------------------------------------------------------


def catalog_from_extra_source(source: ExtraCatalogSource | ExtraTilesetsSource) -> Catalog:
    """The ``Catalog`` record for one admitted ``sources/extra/`` entry.

    Always admitted (``status="valid"``, never deprecated): denying an
    admin source is ``deny.yaml``'s job, applied later over the merged
    candidate set, not a reason to leave it out of ``full.json``'s
    ``catalogs`` entirely before that.
    """
    return Catalog(
        id=source.catalog_id,
        title=source.title,
        href=source.catalog_url,
        status="valid",
        deprecated=False,
        stac_valid=None,
        source="extra",
    )


def collections_from_tilesets_source(source: ExtraTilesetsSource) -> tuple[Collection, ...]:
    """One ``Collection`` per ``tilesets[]`` entry (brief: "collection path
    = id"): each becomes its own collection, with the file's header
    ``title``/``attribution``/``license`` applied to every one."""
    collections: list[Collection] = []
    for entry in source.tilesets:
        tileset = TilesetCandidate(
            catalog=source.catalog_id,
            collection_id=entry.id,
            collection_href=source.catalog_url,
            href=entry.href,
            default_layers=(),
            title=source.title,
            description=None,
            license=source.license,
            attribution=source.attribution,
        )
        styles = tuple(
            StyleCandidate(
                catalog=source.catalog_id,
                collection_id=entry.id,
                collection_href=source.catalog_url,
                asset_key=style.id,
                href=style.href,
                title=None,
                is_default=style.default,
            )
            for style in entry.styles
        )
        collections.append(
            Collection(
                catalog=source.catalog_id,
                id=entry.id,
                href=source.catalog_url,
                title=source.title,
                description=None,
                license=source.license,
                tilesets=(tileset,),
                styles=styles,
                raster_assets=(),
                zarr_assets=(),
            )
        )
    return tuple(collections)


# ---------------------------------------------------------------------------
# sources/deny.yaml applied to the merged run (task 7 brief / decisions)
# ---------------------------------------------------------------------------


def apply_deny(
    all_catalogs: Sequence[Catalog],
    collections: Sequence[Collection],
    deny: DenyRules,
    previous_map: Mapping[NaturalKey, str],
) -> tuple[list[Catalog], list[Collection], list[str]]:
    """Remove denied catalogs, collections, tilesets and hosts before
    probing and before ID assignment ever sees the candidates.

    Every deny granularity is matched against the *original* (un-filtered)
    input, independently of the others, so an "matches nothing" warning for
    one rule is never caused by a different rule having already removed
    its target. A tileset ID deny matches either the candidate's sticky
    previous ID (``previous_map``) or, for a candidate that has never been
    assigned one, its deterministic desired ID (``ids.desired_tileset_id``)
    -- collision resolution itself must never see a denied candidate.

    A tileset removed here that still has a previous manifest record is not
    special-cased: simply leaving it out of the returned collections means
    the normal retirement rule (contracts.md §7) applies to it downstream,
    exactly as if its natural key had just disappeared from the registry.
    """
    warnings: list[str] = []

    def _host_of(href: str) -> str:
        return (urlsplit(href).hostname or "").lower()

    # --- "matched" is computed once, against the ORIGINAL (un-filtered)
    # input, independently for each granularity -- so one rule's removal
    # can never make a different rule's match look like it "matched
    # nothing" (fix round 1, finding 7).
    denied_catalog_ids = set(deny.catalogs)
    matched_catalog_ids = {c.id for c in all_catalogs if c.id in denied_catalog_ids}

    collection_keys = {(c, col) for c, col, _reason in deny.collections}
    matched_collection_keys = {
        (collection.catalog, collection.id)
        for collection in collections
        if (collection.catalog, collection.id) in collection_keys
    }

    matched_hosts: set[str] = set()
    for collection in collections:
        for tileset in collection.tilesets:
            host = _host_of(tileset.href)
            if host in deny.hosts:
                matched_hosts.add(host)
        for style in collection.styles:
            host = _host_of(style.href)
            if host in deny.hosts:
                matched_hosts.add(host)

    matched_tileset_ids: set[str] = set()
    for collection in collections:
        multi_archive = len(collection.tilesets) > 1
        for candidate in collection.tilesets:
            key = ids.natural_key(candidate)
            candidate_id = previous_map.get(key) or ids.desired_tileset_id(
                candidate, multi_archive=multi_archive
            )
            if candidate_id in deny.tilesets:
                matched_tileset_ids.add(candidate_id)

    for catalog_id, reason in deny.catalogs.items():
        if catalog_id not in matched_catalog_ids:
            warnings.append(
                f"deny.yaml catalogs: {catalog_id!r} matches no catalog (reason: {reason})"
            )
    for catalog, collection_id, reason in deny.collections:
        if (catalog, collection_id) not in matched_collection_keys:
            warnings.append(
                f"deny.yaml collections: {catalog}/{collection_id} matches no collection "
                f"(reason: {reason})"
            )
    for host, reason in deny.hosts.items():
        if host not in matched_hosts:
            warnings.append(f"deny.yaml hosts: {host!r} matches no tileset (reason: {reason})")
    for tileset_id, reason in deny.tilesets.items():
        if tileset_id not in matched_tileset_ids:
            warnings.append(
                f"deny.yaml tilesets: {tileset_id!r} matches no tileset (reason: {reason})"
            )

    # --- actual (cascading) removal: a catalog- or collection-level deny
    # drops the whole collection; host/tileset-id denies only drop the
    # specific tilesets/styles they target.
    kept_catalogs = [c for c in all_catalogs if c.id not in denied_catalog_ids]

    final_collections: list[Collection] = []
    for collection in collections:
        if collection.catalog in denied_catalog_ids:
            continue
        if (collection.catalog, collection.id) in collection_keys:
            continue

        kept_styles = tuple(s for s in collection.styles if _host_of(s.href) not in deny.hosts)

        multi_archive = len(collection.tilesets) > 1
        kept_tilesets = []
        for candidate in collection.tilesets:
            if _host_of(candidate.href) in deny.hosts:
                continue
            key = ids.natural_key(candidate)
            candidate_id = previous_map.get(key) or ids.desired_tileset_id(
                candidate, multi_archive=multi_archive
            )
            if candidate_id in deny.tilesets:
                continue
            kept_tilesets.append(candidate)
        kept_tilesets_tuple = tuple(kept_tilesets)

        if kept_tilesets_tuple == collection.tilesets and kept_styles == collection.styles:
            final_collections.append(collection)
        else:
            final_collections.append(
                replace(collection, tilesets=kept_tilesets_tuple, styles=kept_styles)
            )

    return kept_catalogs, final_collections, warnings


# ---------------------------------------------------------------------------
# sources/overrides.yaml applied after probing (task 7 brief / decisions)
# ---------------------------------------------------------------------------


async def apply_overrides(
    full: Mapping[str, Any],
    gateway: Mapping[str, Any],
    overrides: Overrides,
    *,
    client: httpx.AsyncClient,
    limiter: probe_mod.Limiter | None = None,
    denied_hosts: frozenset[str] = frozenset(),
    mirror_lookup: sourcecoop_mod.SourceCoopLookup | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Apply ``sources/overrides.yaml`` to an already-assembled pair of
    manifests (decisions: overrides are applied after probing, unlike deny).

    ``title``/``attribution`` always replace the full-manifest tileset's
    values. ``read_url`` is probed (``probe.probe_tileset``, so a Source
    Cooperative mirror is itself eligible for the usual direct-URL
    candidates when ``mirror_lookup`` is given -- review round 1, item 4:
    without this, an overridden Source Cooperative ``read_url`` would be
    probed through the legacy-guess-only path every build, forever, with
    no way to ever pick up a real direct URL) and only takes effect when it
    yields the identical version token as the tileset's own already-probed
    ``version``; otherwise it is ignored with a warning. A ``read_url`` on
    a host named in ``denied_hosts``
    (``deny.yaml``'s ``hosts``, fix round 1 finding 7: a denied host is
    poison everywhere, including as an admin-trusted override mirror) is
    rejected the same way, without ever being probed. An override whose
    tileset ID matches nothing in ``full["tilesets"]`` also produces a
    warning (decisions: "matches nothing" is a warning, never an error).
    Neither input mapping is mutated; new ``(full, gateway, warnings)``
    are returned.
    """
    warnings: list[str] = []
    limiter = limiter or probe_mod.Limiter()

    new_tilesets = dict(full.get("tilesets", {}))
    new_vector = dict(gateway.get("vector", {}))

    for tileset_id, override in overrides.tilesets.items():
        record = new_tilesets.get(tileset_id)
        if record is None:
            warnings.append(f"overrides.yaml: tileset ID {tileset_id!r} matches no tileset")
            continue

        record = dict(record)
        if override.title is not None:
            record["title"] = override.title
        if override.attribution is not None:
            record["attribution"] = override.attribution

        read_url_host = (
            (urlsplit(override.read_url).hostname or "").lower()
            if override.read_url is not None
            else None
        )
        if read_url_host is not None and read_url_host in denied_hosts:
            warnings.append(
                f"overrides.yaml: read_url for tileset {tileset_id!r} is on a denied host; "
                "ignored"
            )
        elif override.read_url is not None:
            outcome = await probe_mod.probe_tileset(
                client, override.read_url, limiter=limiter, mirror_lookup=mirror_lookup
            )
            if outcome.ok and outcome.version == record.get("version"):
                record["read_url"] = outcome.read_url
                if tileset_id in new_vector:
                    entry = dict(new_vector[tileset_id])
                    entry["u"] = record["read_url"]
                    new_vector[tileset_id] = entry
            else:
                warnings.append(
                    f"overrides.yaml: read_url for tileset {tileset_id!r} did not probe to "
                    "the same version as the publisher URL; ignored"
                )

        new_tilesets[tileset_id] = record

    new_full = {
        **full,
        "tilesets": new_tilesets,
        "warnings": [*full.get("warnings", []), *warnings],
    }
    new_gateway = {**gateway, "vector": new_vector}
    return new_full, new_gateway, warnings


# ---------------------------------------------------------------------------
# top-level orchestration: everything prepare_manifests needs from sources/
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MergeResult:
    """Registry + admin catalogs/collections, with deny already applied --
    ready for ``ids.assign_tileset_ids`` and probing, unchanged otherwise.

    ``denied_hosts`` is exposed so the caller can also pass it to
    ``apply_overrides`` (fix round 1, finding 7: a denied host blocks an
    override ``read_url`` too, not just a registry/admin tileset href).
    """

    all_catalogs: list[Catalog]
    collections: list[Collection]
    overrides: Overrides
    warnings: list[str]
    denied_hosts: frozenset[str]


def _with_header_fallback(
    collection: Collection, *, attribution: str | None, license_: str | None
) -> Collection:
    """A STAC-walked collection's own attribution/license (from its STAC
    document, same as the registry crawl) wins; the admin source's header
    fields only fill in when the collection itself has none."""
    if not attribution and not license_:
        return collection
    return replace(
        collection,
        tilesets=tuple(
            replace(
                t,
                attribution=t.attribution or attribution,
                license=t.license or license_,
            )
            for t in collection.tilesets
        ),
    )


async def merge_sources(
    sources_dir: Path,
    registry_catalogs: Sequence[Catalog],
    registry_collections: Sequence[Collection],
    *,
    client: httpx.AsyncClient,
    previous_map: Mapping[NaturalKey, str],
) -> MergeResult:
    """Load ``sources_dir``, crawl every ``kind: catalog`` admin entry,
    merge everything with the registry crawl's own output, and apply
    ``deny.yaml`` -- everything ``prepare_manifests`` needs before
    assigning tileset IDs and probing.

    A schema or ID error found anywhere in ``sources/`` becomes a run-level
    warning, never a hard failure: a malformed admin file simply
    contributes nothing to this run, rather than stopping the registry's
    own catalogs from being served (``validate-sources`` is where such
    errors are meant to be caught, before merge, with a non-zero exit).
    """
    loaded = load_sources_dir(sources_dir)
    warnings: list[str] = [
        *(f"sources/: {error}" for error in loaded.schema_errors),
        *(f"sources/: {error}" for error in loaded.id_errors),
    ]

    extra_catalogs: list[Catalog] = []
    extra_collections: list[Collection] = []

    for source in loaded.extra_catalogs:
        extra_catalogs.append(catalog_from_extra_source(source))
        walk_result = await walk_stac_catalog(client, source.catalog_id, source.catalog_url)
        warnings.extend(walk_result.warnings)
        extra_collections.extend(
            _with_header_fallback(
                collection, attribution=source.attribution, license_=source.license
            )
            for collection in walk_result.collections
        )

    for source in loaded.extra_tilesets_sources:
        extra_catalogs.append(catalog_from_extra_source(source))
        extra_collections.extend(collections_from_tilesets_source(source))

    all_catalogs = [*registry_catalogs, *extra_catalogs]
    collections = [*registry_collections, *extra_collections]

    kept_catalogs, kept_collections, deny_warnings = apply_deny(
        all_catalogs, collections, loaded.deny, previous_map
    )
    warnings.extend(deny_warnings)

    return MergeResult(
        all_catalogs=kept_catalogs,
        collections=kept_collections,
        overrides=loaded.overrides,
        warnings=warnings,
        denied_hosts=frozenset(loaded.deny.hosts),
    )


# ---------------------------------------------------------------------------
# validate-sources --probe: a reachability report (task 7 brief)
# ---------------------------------------------------------------------------

#: The report never prints anything beyond these headers (decisions: never
#: print response bodies or any other header).
PROBE_RANGE_LENGTH = 16384


@dataclass(frozen=True, slots=True)
class ProbeReportRow:
    """One row of ``validate-sources --probe``'s reachability table."""

    url: str
    status: int | str
    accept_ranges: str
    pmtiles_readable: bool
    access_control_allow_origin: str


async def probe_url_for_report(
    client: httpx.AsyncClient, url: str, *, resolver: Resolver | None = None
) -> ProbeReportRow:
    """One ranged GET of ``url``, reduced to exactly the four reported
    columns. Never raises: a request error, or a failed URL-safety/DNS
    check, becomes a row with an empty status/headers and
    ``pmtiles_readable=False``, same as any other unreachable URL. The URL
    is never requested at all once ``ensure_safe_to_fetch`` rejects it."""
    unsafe = await ensure_safe_to_fetch(url, resolver=resolver)
    if unsafe:
        return ProbeReportRow(
            url=url,
            status=f"unsafe: {'; '.join(unsafe)}",
            accept_ranges="",
            pmtiles_readable=False,
            access_control_allow_origin="",
        )
    try:
        async with client.stream(
            "GET",
            url,
            headers={"Range": f"bytes=0-{PROBE_RANGE_LENGTH - 1}"},
            timeout=10.0,
            follow_redirects=False,
        ) as response:
            status: int | str = response.status_code
            accept_ranges = response.headers.get("Accept-Ranges", "")
            acao = response.headers.get("Access-Control-Allow-Origin", "")
            body = bytearray()
            if status == 206:
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) >= PROBE_RANGE_LENGTH:
                        break
    except httpx.HTTPError as exc:
        return ProbeReportRow(
            url=url,
            status=f"error: {type(exc).__name__}",
            accept_ranges="",
            pmtiles_readable=False,
            access_control_allow_origin="",
        )

    readable = False
    if status == 206 and body:
        try:
            pmtiles.parse_header(bytes(body))
            readable = True
        except Exception:  # noqa: BLE001 - "readable" is simply False otherwise
            readable = False

    return ProbeReportRow(
        url=url,
        status=status,
        accept_ranges=accept_ranges,
        pmtiles_readable=readable,
        access_control_allow_origin=acao,
    )


#: Markdown-active characters escaped in every report cell, beyond the
#: decisions' own list (``|``, backtick, newline): fix round 1, item 7.
#: Order matters -- backslash must be escaped first, or every other
#: escape's own backslash would itself get doubled.
_MARKDOWN_ESCAPED_CHARS = ("\\", "|", "`", "[", "]", "(", ")", "<", ">", "*", "_")


def _escape_markdown_cell(value: Any) -> str:
    """Make one value safe as a GitHub-flavoured Markdown table cell
    (decisions: escape ``|``, backticks and newlines in every cell -- this
    report is written to a pull request's job summary -- plus every other
    Markdown-active character: ``[``, ``]``, ``(``, ``)``, ``<``, ``>``,
    ``*``, ``_``)."""
    text = str(value)
    for char in _MARKDOWN_ESCAPED_CHARS:
        text = text.replace(char, "\\" + char)
    return text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def render_probe_report(rows: Sequence[ProbeReportRow]) -> str:
    """``validate-sources --probe``'s table, as GitHub-flavoured Markdown."""
    header = "| URL | HTTP status | Accept-Ranges | PMTiles header readable | " \
        "Access-Control-Allow-Origin |"
    separator = "|---|---|---|---|---|"
    lines = [header, separator]
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                _escape_markdown_cell(value)
                for value in (
                    row.url,
                    row.status,
                    row.accept_ranges,
                    row.pmtiles_readable,
                    row.access_control_allow_origin,
                )
            )
            + " |"
        )
    return "\n".join(lines)


def collect_probe_urls(loaded: SourcesDir) -> list[str]:
    """Every distinct URL named in ``loaded`` worth a reachability check:
    each admin catalog's ``catalog_url``, every ``kind: tilesets`` tileset
    and style ``href``, and every ``overrides.yaml`` ``read_url``."""
    urls: list[str] = []
    seen: set[str] = set()

    def add(url: str | None) -> None:
        if url and url not in seen:
            seen.add(url)
            urls.append(url)

    for source in loaded.extra_catalogs:
        add(source.catalog_url)
    for source in loaded.extra_tilesets_sources:
        add(source.catalog_url)
        for tileset in source.tilesets:
            add(tileset.href)
            for style in tileset.styles:
                add(style.href)
    for override in loaded.overrides.tilesets.values():
        add(override.read_url)

    return urls
