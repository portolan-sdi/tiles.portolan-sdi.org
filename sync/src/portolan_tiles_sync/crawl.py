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

from . import sanitize
from .ids import is_valid_catalog_id
from .models import AssetRef, Catalog, Collection, StyleCandidate, TilesetCandidate
from .textio import is_http_url, read_text

#: review fix round 3, item 1b: a collection id longer than this is skipped
#: entirely at the crawl boundary (no raw echo of it in the warning).
MAX_COLLECTION_ID_LENGTH = 1000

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


def load_catalog_links(source: str) -> list[dict[str, Any]]:
    """The ``rel: child`` links of ``catalogs.json`` (local path or HTTPS URL)."""
    document = json.loads(read_text(source))
    return [link for link in document.get("links", []) if link.get("rel") == "child"]


def catalogs_from_links(links: Iterable[Mapping[str, Any]]) -> tuple[list[Catalog], list[str]]:
    """Build ``Catalog`` objects from child links, recording but not filtering ``stac_valid``.

    A link whose ``portolan_registry:id`` starts with ``x-`` is rejected (that
    prefix is reserved for admin-added sources) and reported as a warning.
    A link whose ``href`` fails ``sanitize.bounded_url`` is dropped the
    same way (review fix round 3, item 1b: every publisher URL taken from
    the registry is bounded at the point it enters the manifest).
    """
    catalogs: list[Catalog] = []
    warnings: list[str] = []
    for link in links:
        catalog_id = link.get("portolan_registry:id")
        if not catalog_id:
            continue
        if not is_valid_catalog_id(catalog_id):
            warnings.append(
                f"catalog id {catalog_id!r} starts with the reserved 'x-' prefix; excluded"
            )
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
    for provider in original.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        name = provider.get("name")
        if name and name not in seen:
            seen.append(name)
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
    original = row["original"]
    if isinstance(original, str):
        original = json.loads(original)
    collection_id = row["id"]
    href = row["href"]

    if isinstance(collection_id, str) and len(collection_id) > MAX_COLLECTION_ID_LENGTH:
        warnings.append(
            f"collection id longer than {MAX_COLLECTION_ID_LENGTH} characters "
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
    )
    return collection, warnings


# ---------------------------------------------------------------------------
# top-level entry point
# ---------------------------------------------------------------------------


def crawl(
    collections_source: str, catalogs_source: str
) -> tuple[list[Catalog], list[Collection], list[str]]:
    """Read both inputs and return ``(all catalogs, admitted collections, warnings)``.

    ``all catalogs`` includes catalogs that are not admitted (so callers can
    still record their ``stac_valid`` flag etc., contracts.md §6); only
    collections belonging to an admitted catalog are crawled.
    """
    all_catalogs, warnings = catalogs_from_links(load_catalog_links(catalogs_source))
    admitted_ids = {catalog.id for catalog in admitted_catalogs(all_catalogs)}

    collections: list[Collection] = []
    for row in load_collection_rows(collections_source):
        if row.get("catalog") not in admitted_ids:
            continue
        collection, collection_warnings = build_collection(row["catalog"], row)
        warnings.extend(collection_warnings)
        if collection is not None:
            collections.append(collection)
    return all_catalogs, collections, warnings
