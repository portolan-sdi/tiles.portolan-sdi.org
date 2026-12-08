"""Reads the registry index and turns it into catalogs and collections.

Inputs (contracts.md §1, task brief): ``catalogs.json`` (a STAC catalog whose
``rel: child`` links carry the ``portolan_registry:*`` fields) and
``collections.parquet`` (one row per catalog/collection document, with the
whole STAC document in the ``original`` column). Both may be a local path or
an HTTPS URL.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import urljoin

import duckdb

from . import guard, sanitize
from .ids import (
    MAX_CATALOG_ID_LENGTH,
    collection_path,
    is_valid_catalog_id,
    sanitize_segment,
)
from .models import AssetRef, Catalog, Collection, StyleCandidate, TilesetCandidate
from .textio import is_http_url, read_text

#: review fix round 3, item 1b: a collection id longer than this is skipped
#: entirely at the crawl boundary (no raw echo of it in the warning).
MAX_COLLECTION_ID_LENGTH = 1000

#: contracts.md §1 (amended; fix round 1, I8): a collection whose SANITIZED
#: path is longer than this is left out. The character cap above bounds the
#: raw id, not the path a key is built from -- five 200-character segments
#: made a legal id whose ``vector/{catalog}/{path}/tilejson.json`` key was
#: 1,029 characters, past ``siteio``'s 1,024 limit, and the write raised.
#: With 600 here, the longest catalog id (100), archive stem (200) and style
#: id (200) all still fit inside 1,024.
MAX_COLLECTION_PATH_LENGTH = 600

#: And the same bound in written bytes (task-13 brief C2): a 1,000-character
#: non-BMP id is 12,000 bytes of escaped JSON, repeated in every tileset
#: record, every ``lookup.json`` key and every catalog-index entry. An id
#: past this is refused outright rather than cut -- it is a lookup key.
MAX_COLLECTION_ID_JSON_BYTES = 4000

#: Intake-time caps for collection text fields (review fix round 3, item
#: 1b) -- a first, generous bound at the point the registry's own data
#: enters the manifest; documents.py/pages.py apply the tighter *display*
#: caps on top of these when building a page or public document.
MAX_INTAKE_TITLE_LENGTH = 1000
MAX_INTAKE_DESCRIPTION_LENGTH = 5000
MAX_INTAKE_LICENSE_LENGTH = 200

#: The same caps in the one measure that holds for every alphabet: bytes of
#: escaped JSON (review fix round 5, ruling 1). The character caps above are
#: an additional lower bound; these are what bound the stored record, where
#: 50,000 non-BMP characters of title used to arrive as 600,000 bytes.
MAX_INTAKE_TITLE_JSON_BYTES = sanitize.MAX_TITLE_JSON_BYTES
MAX_INTAKE_DESCRIPTION_JSON_BYTES = sanitize.MAX_DESCRIPTION_JSON_BYTES
MAX_INTAKE_LICENSE_JSON_BYTES = sanitize.MAX_LICENSE_JSON_BYTES
MAX_INTAKE_ATTRIBUTION_JSON_BYTES = sanitize.MAX_ATTRIBUTION_JSON_BYTES

#: How much of an over-long identifier to show in a warning message --
#: never the raw, potentially-hostile-length value itself.
_WARNING_ID_LENGTH = 100


def _warning_id(value: object) -> str:
    """A short, safe-to-echo identifier for a warning message (review fix
    round 3, item 1b): never the raw, potentially-unbounded value."""
    text = value if isinstance(value, str) else str(value)
    return sanitize.display_text(text, _WARNING_ID_LENGTH)


def _intake_text(
    value: object, limit: int, *, byte_limit: int, preserve_newlines: bool = False
) -> str | None:
    """An optional text field, bounded at intake (review fix round 3, item
    1b): control/bidi characters stripped, cut to ``limit`` characters and
    to ``byte_limit`` bytes of escaped JSON (review fix round 5, ruling 1),
    or ``None`` when ``value`` isn't a usable string at all.
    ``preserve_newlines`` keeps tab/newline/CR -- a markdown description's
    paragraph breaks must survive intake bounding, not be deleted into one
    run-on blob (found while verifying byte-identical live output)."""
    cleaned = sanitize.display_text(
        value, limit, byte_limit=byte_limit, preserve_newlines=preserve_newlines
    )
    return cleaned or None

# PMTiles asset predicate, ported from
# ~/repos/portolan-cli/portolan_cli/viz/pmtiles_links.py (pmtiles_asset_hrefs /
# pmtiles_link_hrefs): an asset is PMTiles when its type is
# application/vnd.pmtiles or its href ends in .pmtiles; a link is PMTiles when
# its rel is "pmtiles".
_PMTILES_MEDIA_TYPE = "application/vnd.pmtiles"
_PMTILES_SUFFIX = ".pmtiles"


def _resolve(collection_href: str, href: str) -> str:
    return urljoin(collection_href, href)


def _is_pmtiles_asset(asset: Mapping[str, Any]) -> bool:
    href = asset.get("href")
    return bool(href) and (
        asset.get("type") == _PMTILES_MEDIA_TYPE or str(href).endswith(_PMTILES_SUFFIX)
    )


# ---------------------------------------------------------------------------
# catalogs.json
# ---------------------------------------------------------------------------


def fetch_catalogs_document(source: str) -> dict[str, Any]:
    """Fetch and parse ``catalogs.json`` once (local path or HTTPS URL).

    The single fetch shared by ``load_catalog_links`` (below) and
    ``manifest.read_registry_generated`` -- both used to independently
    fetch the same document, once each, every run (review I2)."""
    return json.loads(read_text(source))


def load_catalog_links(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ``rel: child`` links of an already-fetched ``catalogs.json`` document."""
    return [link for link in document.get("links", []) if link.get("rel") == "child"]


#: The registry field that names a catalog, in ``catalogs.json``'s child links.
_REGISTRY_ID_KEY = "portolan_registry:id"

#: contracts.md §1: how much of a rejected catalog ID a warning may show --
#: a sanitized hint, never the raw value, which may be unbounded in length
#: or carry control characters, lone surrogates or path separators.
_CATALOG_HINT_LENGTH = 40


def _rejected_catalog_warning(catalog_id: object) -> str:
    """The one run-level warning for a catalog ID contracts.md §1 refuses.

    Never echoes the raw ID: it gives the ID's length (or its type, when it
    is not a string at all) and a hint that has been through
    ``sanitize.display_text`` -- control characters, lone surrogates and
    bidi overrides stripped, cut to 40 characters -- and then
    ``ids.sanitize_segment``, so every remaining character is one a path
    segment could legally hold.
    """
    if isinstance(catalog_id, str):
        measured = f"{len(catalog_id)} characters"
        hint = sanitize_segment(sanitize.display_text(catalog_id, _CATALOG_HINT_LENGTH))
    else:
        measured = f"not a string (a {type(catalog_id).__name__})"
        hint = ""
    return (
        "catalog id rejected: it must match the registry's own entry schema "
        f"'^[a-z0-9]+(-[a-z0-9]+)*$', be at most {MAX_CATALOG_ID_LENGTH} characters "
        f"and not start with 'x-'; this one is {measured} (sanitized hint: {hint!r}); "
        "the catalog is excluded entirely"
    )


def catalogs_from_links(links: Iterable[Mapping[str, Any]]) -> tuple[list[Catalog], list[str]]:
    """Build ``Catalog`` objects from child links, recording but not filtering ``stac_valid``.

    A link whose ``portolan_registry:id`` is not a registry catalog ID
    contracts.md §1 admits -- the registry's own entry-schema shape
    ``^[a-z0-9]+(-[a-z0-9]+)*$``, at most 100 characters, never starting
    with the reserved ``x-`` prefix -- is left out entirely, with one
    run-level warning that does not echo the raw ID. Because the catalog
    never becomes a ``Catalog`` at all, ``crawl`` below also drops every
    collection row naming it, so no tileset, style, document, page,
    ``lookup.json`` or ``index.json`` entry is produced for it.

    A link whose ``href`` fails ``sanitize.bounded_url`` is dropped the
    same way (review fix round 3, item 1b: every publisher URL taken from
    the registry is bounded at the point it enters the manifest).
    """
    catalogs: list[Catalog] = []
    warnings: list[str] = []
    for link in links:
        if _REGISTRY_ID_KEY not in link:
            # Not a registry catalog entry at all (``catalogs.json`` carries
            # other child links too); skipped silently, as it always was.
            continue
        catalog_id = link[_REGISTRY_ID_KEY]
        if not is_valid_catalog_id(catalog_id):
            warnings.append(_rejected_catalog_warning(catalog_id))
            continue
        href = link.get("href")
        if href is not None and sanitize.bounded_url(href) is None:
            warnings.append(f"catalog {catalog_id!r}: href failed URL bounds; excluded")
            continue
        catalogs.append(
            Catalog(
                id=catalog_id,
                title=_intake_text(
                    link.get("title"),
                    MAX_INTAKE_TITLE_LENGTH,
                    byte_limit=MAX_INTAKE_TITLE_JSON_BYTES,
                ),
                href=href,
                status=link.get("portolan_registry:status"),
                deprecated=bool(link.get("portolan_registry:deprecated")),
                stac_valid=link.get("portolan_registry:stac_valid"),
            )
        )
    return catalogs, warnings


def admitted_catalogs(catalogs: Iterable[Catalog]) -> list[Catalog]:
    """Catalogs with status ``valid`` and not deprecated (``stac_valid`` is never a filter)."""
    return [catalog for catalog in catalogs if catalog.status == "valid" and not catalog.deprecated]


# ---------------------------------------------------------------------------
# collections.parquet
# ---------------------------------------------------------------------------


def load_collection_rows(source: str) -> list[dict[str, Any]]:
    """Rows of ``collections.parquet`` with ``type = 'Collection'`` (local path or HTTPS URL).

    Reads through the ``duckdb`` Python package. ``httpfs`` is only installed
    and loaded for an HTTPS source, so reading a local fixture needs no network.
    Rows are returned ordered by ``(catalog, id, href)`` so nothing downstream
    can depend on the parquet file's own row order.
    """
    connection = duckdb.connect()
    if is_http_url(source):
        connection.execute("INSTALL httpfs")
        connection.execute("LOAD httpfs")
    escaped_source = source.replace("'", "''")
    result = connection.execute(
        "SELECT \"portolan_registry:id\" AS catalog, id, href, original "
        f"FROM read_parquet('{escaped_source}') WHERE type = 'Collection' "
        "ORDER BY catalog, id, href"
    )
    columns = [column[0] for column in result.description]
    return [dict(zip(columns, row, strict=True)) for row in result.fetchall()]


# ---------------------------------------------------------------------------
# per-collection extraction from the `original` STAC document
# ---------------------------------------------------------------------------


def pmtiles_candidates(
    original: Mapping[str, Any], collection_href: str
) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    """Absolute archive URL -> ``default_layers``, union of links and assets, deduplicated.

    PMTiles from ``links[rel == "pmtiles"]`` (keeping ``pmtiles:layers``,
    bounded through ``sanitize.bounded_layer_ids``) and from PMTiles
    assets (which carry no ``pmtiles:layers``), every href resolved with
    ``urljoin(collection_href, href)`` and then bounded through
    ``sanitize.bounded_url`` -- an archive whose resolved href fails that
    bound is dropped with a warning (review fix round 3, item 1b).

    Returns ``(candidates, warnings)``.
    """
    candidates: dict[str, tuple[str, ...]] = {}
    warnings: list[str] = []
    for link in original.get("links") or []:
        if not isinstance(link, dict) or link.get("rel") != "pmtiles":
            continue
        href = link.get("href")
        if not href:
            continue
        resolved = _resolve(collection_href, str(href))
        url = sanitize.bounded_url(resolved)
        if url is None:
            warnings.append(
                f"archive link href failed URL bounds in collection {collection_href!r}; skipped"
            )
            continue
        layers = tuple(sanitize.bounded_layer_ids(link.get("pmtiles:layers")))
        existing = candidates.get(url, ())
        candidates[url] = existing or layers
    for asset in (original.get("assets") or {}).values():
        if not isinstance(asset, dict) or not _is_pmtiles_asset(asset):
            continue
        resolved = _resolve(collection_href, str(asset["href"]))
        url = sanitize.bounded_url(resolved)
        if url is None:
            warnings.append(
                f"archive asset href failed URL bounds in collection {collection_href!r}; skipped"
            )
            continue
        candidates.setdefault(url, ())
    return candidates, warnings


def style_asset_candidates(
    original: Mapping[str, Any], collection_href: str
) -> tuple[list[tuple[str, str, str | None, bool]], list[str]]:
    """``(asset key, absolute href, title, is_default)`` for every asset
    with role ``style``, plus any warnings (review fix round 3, item 1b:
    a resolved style href that fails ``sanitize.bounded_url`` is dropped
    with a warning instead of being kept)."""
    candidates: list[tuple[str, str, str | None, bool]] = []
    warnings: list[str] = []
    for key, asset in (original.get("assets") or {}).items():
        if not isinstance(asset, dict):
            continue
        roles = asset.get("roles") or []
        href = asset.get("href")
        if "style" not in roles or not href:
            continue
        resolved = _resolve(collection_href, str(href))
        url = sanitize.bounded_url(resolved)
        if url is None:
            warnings.append(
                f"style href failed URL bounds in collection {collection_href!r}; skipped"
            )
            continue
        candidates.append(
            (
                key,
                url,
                # review fix round 5, ruling 1: a style's title is stored in
                # the style record and shown on a page, so it is bounded at
                # intake like any other publisher text.
                _intake_text(
                    asset.get("title"),
                    MAX_INTAKE_TITLE_LENGTH,
                    byte_limit=MAX_INTAKE_TITLE_JSON_BYTES,
                ),
                "default" in roles,
            )
        )
    return candidates, warnings


def _assets_matching(
    original: Mapping[str, Any], collection_href: str, matches: Callable[[str], bool]
) -> list[AssetRef]:
    refs: list[AssetRef] = []
    for key, asset in (original.get("assets") or {}).items():
        if not isinstance(asset, dict):
            continue
        asset_type = asset.get("type")
        href = asset.get("href")
        if not href or not asset_type or not matches(asset_type):
            continue
        refs.append(AssetRef(key=key, href=_resolve(collection_href, str(href)), type=asset_type))
    return refs


def raster_asset_candidates(original: Mapping[str, Any], collection_href: str) -> list[AssetRef]:
    """Assets whose ``type`` starts with ``image/tiff`` (COGs), recorded for later phases."""
    return _assets_matching(original, collection_href, lambda t: str(t).startswith("image/tiff"))


def zarr_asset_candidates(original: Mapping[str, Any], collection_href: str) -> list[AssetRef]:
    """Assets whose ``type`` contains ``zarr``, recorded for later phases."""
    return _assets_matching(original, collection_href, lambda t: "zarr" in str(t).lower())


#: Task 3 controller ruling (contracts.md §18, preset ladder rung 4): the
#: classes-sidecar asset is named by its role and its href's own suffix,
#: not by a ``type``, so it needs its own matcher rather than
#: ``_assets_matching`` (which keys on ``type``).
_METADATA_ROLE = "metadata"
_CLASSES_SIDECAR_SUFFIX = ".classes.parquet"


def metadata_asset_candidates(original: Mapping[str, Any], collection_href: str) -> list[AssetRef]:
    """Assets with role ``metadata`` whose href ends in ``.classes.parquet``
    (case-insensitive) -- the classes-sidecar rung's input
    (``probe.classes_sidecar_url``), recorded for later phases exactly as
    ``raster_asset_candidates``/``zarr_asset_candidates`` are."""
    refs: list[AssetRef] = []
    for key, asset in (original.get("assets") or {}).items():
        if not isinstance(asset, dict):
            continue
        roles = asset.get("roles") or []
        href = asset.get("href")
        if _METADATA_ROLE not in roles or not href:
            continue
        if not str(href).lower().endswith(_CLASSES_SIDECAR_SUFFIX):
            continue
        asset_type = asset.get("type")
        refs.append(
            AssetRef(key=key, href=_resolve(collection_href, str(href)), type=asset_type)
        )
    return refs


def attribution_from_providers(original: Mapping[str, Any]) -> str | None:
    """Join provider names (contracts.md §1 tileset fields), or ``None`` if
    there are none.

    Bounded at intake to ``MAX_INTAKE_ATTRIBUTION_JSON_BYTES`` bytes of
    escaped JSON (review fix round 5, ruling 1): this is what gets *stored*
    in the tileset record, and it had no intake cap at all -- two providers
    with 50,000 non-BMP characters each put 600,000 bytes into the record,
    the dominant term in the reviewer's 996,373-byte worst case. Where it is
    published, ``sanitize.plain_attribution`` caps it again."""
    seen: list[str] = []
    providers = original.get("providers")
    for provider in providers if isinstance(providers, list) else []:
        if not isinstance(provider, dict):
            continue
        name = provider.get("name")
        # task-13 brief A2: a provider whose ``name`` is a number (or any
        # other non-string) used to reach ``"; ".join`` and raise
        # ``TypeError``, aborting the whole crawl over one publisher's
        # malformed STAC document.
        #
        # fix round 1, I4: and the name itself is cleaned here, not only
        # where it is displayed. This value is STORED verbatim in every
        # tileset record of the collection, so a control character or a
        # lone surrogate in it went straight into ``manifest/full.json``
        # -- the one file the A1 end-to-end test did not inspect. Astral
        # characters are kept (contracts.md §8).
        cleaned = sanitize.display_text(name, sanitize.MAX_ATTRIBUTION_LENGTH)
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    if not seen:
        return None
    return sanitize.cut_to_json_bytes("; ".join(seen), MAX_INTAKE_ATTRIBUTION_JSON_BYTES)


def build_collection(catalog: str, row: Mapping[str, Any]) -> tuple[Collection | None, list[str]]:
    """Turn one row from ``load_collection_rows`` into a ``Collection``.

    Returns ``(collection, warnings)``; ``collection`` is ``None`` (and
    ``warnings`` names why) when the collection itself is dropped at the
    crawl input boundary (review fix round 3, item 1b): its ``id`` is
    longer than ``MAX_COLLECTION_ID_LENGTH`` characters (never echoed
    raw), or its own ``href`` fails ``sanitize.bounded_url``.
    """
    warnings: list[str] = []
    collection_id = row.get("id")
    href = row.get("href")

    # fix round 1, C3: a malformed ``original`` is one publisher's problem,
    # not the run's. ``None``/a list/a number raised ``AttributeError`` from
    # ``original.get``, an unparseable string raised ``JSONDecodeError`` and
    # a deeply nested one raised ``RecursionError`` -- and ``crawl`` wrapped
    # none of it. Each is now this row's own warning (contracts.md §8 "No
    # single item may abort the run").
    original = row.get("original")
    if isinstance(original, (str, bytes)):
        try:
            original = json.loads(original)
        except (ValueError, RecursionError, TypeError) as exc:
            warnings.append(
                f"collection {catalog!r}/{_warning_id(collection_id)!r}: its STAC "
                f"document could not be parsed ({type(exc).__name__}); skipped"
            )
            return None, warnings
    if not isinstance(original, Mapping):
        warnings.append(
            f"collection {catalog!r}/{_warning_id(collection_id)!r}: its STAC document "
            f"is not an object (a {type(original).__name__}); skipped"
        )
        return None, warnings

    if not isinstance(collection_id, str) or not collection_id:
        # task-13 brief A2: the id is a manifest lookup key and a path
        # segment; a number, a list or ``None`` there is not a collection
        # this job can name, and must not reach ``ids.collection_path``.
        warnings.append(f"collection in catalog {catalog!r} has no usable string id; skipped")
        return None, warnings
    if len(collection_id) > MAX_COLLECTION_ID_LENGTH:
        warnings.append(
            f"collection id longer than {MAX_COLLECTION_ID_LENGTH} characters "
            f"in catalog {catalog!r}; skipped"
        )
        return None, warnings
    # contracts.md §8 "Bounds": control characters and lone surrogates are
    # stripped from every publisher-supplied string, this one included --
    # the id is kept otherwise verbatim (it is a lookup key), but a lone
    # surrogate in it has no UTF-8 encoding and would abort the run in
    # ``lookup.json``'s ``by_collection`` key (task-13 brief A1).
    stripped_id = sanitize.strip_control_chars(collection_id)
    if stripped_id != collection_id:
        warnings.append(
            f"collection {catalog!r}/{_warning_id(stripped_id)!r}: control characters "
            "or lone surrogates stripped from its id"
        )
        collection_id = stripped_id
    if not collection_id:
        warnings.append(f"collection in catalog {catalog!r} has no usable string id; skipped")
        return None, warnings

    # contracts.md §8: the *written* bytes of an id are what bounds it, and
    # the brief's C2 ruling makes that explicit -- an id over 4,000 written
    # bytes is refused here rather than cut, since it is a lookup key.
    if sanitize.json_len(collection_id) > MAX_COLLECTION_ID_JSON_BYTES:
        warnings.append(
            f"collection id over {MAX_COLLECTION_ID_JSON_BYTES} written bytes "
            f"in catalog {catalog!r}; skipped"
        )
        return None, warnings

    bounded_href = sanitize.bounded_url(href)
    if bounded_href is None:
        warnings.append(
            f"collection {catalog!r}/{_warning_id(collection_id)!r}: "
            "href failed URL bounds; skipped"
        )
        return None, warnings
    href = bounded_href

    # contracts.md §1 (amended): the SANITIZED path is what every key is
    # built from, so it is what has to be bounded.
    sanitized_path = collection_path(collection_id)
    if len(sanitized_path) > MAX_COLLECTION_PATH_LENGTH:
        warnings.append(
            f"collection {catalog!r}/{_warning_id(collection_id)!r}: its sanitized "
            f"path is {len(sanitized_path)} characters, over the "
            f"{MAX_COLLECTION_PATH_LENGTH}-character limit; skipped"
        )
        return None, warnings

    title = _intake_text(
        original.get("title"), MAX_INTAKE_TITLE_LENGTH, byte_limit=MAX_INTAKE_TITLE_JSON_BYTES
    )
    description = _intake_text(
        original.get("description"),
        MAX_INTAKE_DESCRIPTION_LENGTH,
        byte_limit=MAX_INTAKE_DESCRIPTION_JSON_BYTES,
        preserve_newlines=True,
    )
    license_ = _intake_text(
        original.get("license"), MAX_INTAKE_LICENSE_LENGTH, byte_limit=MAX_INTAKE_LICENSE_JSON_BYTES
    )
    attribution = attribution_from_providers(original)

    archive_candidates, tileset_warnings = pmtiles_candidates(original, href)
    warnings.extend(tileset_warnings)
    tilesets = tuple(
        TilesetCandidate(
            catalog=catalog,
            collection_id=collection_id,
            collection_href=href,
            href=url,
            default_layers=layers,
            title=title,
            description=description,
            license=license_,
            attribution=attribution,
        )
        for url, layers in archive_candidates.items()
    )

    style_candidates, style_warnings = style_asset_candidates(original, href)
    warnings.extend(style_warnings)
    styles = tuple(
        StyleCandidate(
            catalog=catalog,
            collection_id=collection_id,
            collection_href=href,
            asset_key=key,
            href=style_href,
            title=style_title,
            is_default=is_default,
        )
        for key, style_href, style_title, is_default in style_candidates
    )

    collection = Collection(
        catalog=catalog,
        id=collection_id,
        href=href,
        title=title,
        description=description,
        license=license_,
        tilesets=tilesets,
        styles=styles,
        raster_assets=tuple(raster_asset_candidates(original, href)),
        zarr_assets=tuple(zarr_asset_candidates(original, href)),
        metadata_assets=tuple(metadata_asset_candidates(original, href)),
        original=original,
    )
    return collection, warnings


# ---------------------------------------------------------------------------
# top-level entry point
# ---------------------------------------------------------------------------


def crawl(
    collections_source: str,
    catalogs_source: str,
    *,
    catalogs_document: Mapping[str, Any] | None = None,
) -> tuple[list[Catalog], list[Collection], list[str]]:
    """Read both inputs and return ``(all catalogs, admitted collections, warnings)``.

    ``all catalogs`` includes catalogs that are not admitted (so callers can
    still record their ``stac_valid`` flag etc., contracts.md §6); only
    collections belonging to an admitted catalog are crawled.

    ``catalogs_document`` (review I2) lets a caller that already fetched
    ``catalogs_source`` itself (``manifest.prepare_manifests``, to also read
    ``portolan_registry:generated`` from it) pass that same document
    through instead of this function fetching it a second time. ``None``
    (the default) fetches it here, unchanged from before.
    """
    if catalogs_document is None:
        catalogs_document = fetch_catalogs_document(catalogs_source)
    all_catalogs, warnings = catalogs_from_links(load_catalog_links(catalogs_document))
    admitted_ids = {catalog.id for catalog in admitted_catalogs(all_catalogs)}

    collections: list[Collection] = []
    for row in load_collection_rows(collections_source):
        catalog_id = row.get("catalog") if isinstance(row, Mapping) else None
        if catalog_id not in admitted_ids:
            continue
        # contracts.md §8: one row never aborts the crawl. ``build_collection``
        # reports what it can refuse itself; this guard is the net for
        # anything it cannot anticipate.
        with guard.item_guard(
            "registry row", f"{catalog_id}/{row.get('id')!r}", warnings
        ):
            collection, collection_warnings = build_collection(catalog_id, row)
            warnings.extend(collection_warnings)
            if collection is not None:
                collections.append(collection)
    return all_catalogs, collections, warnings
