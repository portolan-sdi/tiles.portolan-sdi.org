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
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from urllib.request import urlopen

import duckdb

from .ids import is_valid_catalog_id
from .models import AssetRef, Catalog, Collection, StyleCandidate, TilesetCandidate

# PMTiles asset predicate, ported from
# ~/repos/portolan-cli/portolan_cli/viz/pmtiles_links.py (pmtiles_asset_hrefs /
# pmtiles_link_hrefs): an asset is PMTiles when its type is
# application/vnd.pmtiles or its href ends in .pmtiles; a link is PMTiles when
# its rel is "pmtiles".
_PMTILES_MEDIA_TYPE = "application/vnd.pmtiles"
_PMTILES_SUFFIX = ".pmtiles"


def _is_http_url(source: str) -> bool:
    return source.startswith("http://") or source.startswith("https://")


def _read_text(source: str) -> str:
    if _is_http_url(source):
        with urlopen(source) as response:  # noqa: S310 - trusted registry URL
            return response.read().decode("utf-8")
    return Path(source).read_text(encoding="utf-8")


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
    document = json.loads(_read_text(source))
    return [link for link in document.get("links", []) if link.get("rel") == "child"]


def catalogs_from_links(links: Iterable[Mapping[str, Any]]) -> tuple[list[Catalog], list[str]]:
    """Build ``Catalog`` objects from child links, recording but not filtering ``stac_valid``.

    A link whose ``portolan_registry:id`` starts with ``x-`` is rejected (that
    prefix is reserved for admin-added sources) and reported as a warning.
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
        catalogs.append(
            Catalog(
                id=catalog_id,
                title=link.get("title"),
                href=link.get("href"),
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
    if _is_http_url(source):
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
) -> dict[str, tuple[str, ...]]:
    """Absolute archive URL -> ``default_layers``, union of links and assets, deduplicated.

    PMTiles from ``links[rel == "pmtiles"]`` (keeping ``pmtiles:layers``) and
    from PMTiles assets (which carry no ``pmtiles:layers``), every href
    resolved with ``urljoin(collection_href, href)``.
    """
    candidates: dict[str, tuple[str, ...]] = {}
    for link in original.get("links") or []:
        if not isinstance(link, dict) or link.get("rel") != "pmtiles":
            continue
        href = link.get("href")
        if not href:
            continue
        url = _resolve(collection_href, str(href))
        layers = tuple(link.get("pmtiles:layers") or ())
        existing = candidates.get(url, ())
        candidates[url] = existing or layers
    for asset in (original.get("assets") or {}).values():
        if not isinstance(asset, dict) or not _is_pmtiles_asset(asset):
            continue
        url = _resolve(collection_href, str(asset["href"]))
        candidates.setdefault(url, ())
    return candidates


def style_asset_candidates(
    original: Mapping[str, Any], collection_href: str
) -> list[tuple[str, str, str | None, bool]]:
    """``(asset key, absolute href, title, is_default)`` for every asset with role ``style``."""
    candidates: list[tuple[str, str, str | None, bool]] = []
    for key, asset in (original.get("assets") or {}).items():
        if not isinstance(asset, dict):
            continue
        roles = asset.get("roles") or []
        href = asset.get("href")
        if "style" not in roles or not href:
            continue
        candidates.append(
            (key, _resolve(collection_href, str(href)), asset.get("title"), "default" in roles)
        )
    return candidates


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
    """Join provider names (contracts.md §1 tileset fields), or ``None`` if there are none."""
    seen: list[str] = []
    for provider in original.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        name = provider.get("name")
        if name and name not in seen:
            seen.append(name)
    return "; ".join(seen) if seen else None


def build_collection(catalog: str, row: Mapping[str, Any]) -> Collection:
    """Turn one row from ``load_collection_rows`` into a ``Collection``."""
    original = row["original"]
    if isinstance(original, str):
        original = json.loads(original)
    collection_id = row["id"]
    href = row["href"]

    title = original.get("title")
    description = original.get("description")
    license_ = original.get("license")
    attribution = attribution_from_providers(original)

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
        for url, layers in pmtiles_candidates(original, href).items()
    )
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
        for key, style_href, style_title, is_default in style_asset_candidates(original, href)
    )

    return Collection(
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

    collections = [
        build_collection(row["catalog"], row)
        for row in load_collection_rows(collections_source)
        if row.get("catalog") in admitted_ids
    ]
    return all_catalogs, collections, warnings
