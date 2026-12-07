"""Frozen dataclasses produced by crawling the registry (``crawl.py``).

These are the types ``ids.py`` assigns identifiers to, and that later tasks
(probing, manifest writing, style rewriting, page generation) build on. See
``docs/contracts.md`` §1 (identifiers) and §6 (manifest fields) for the
authoritative field semantics.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Catalog:
    """One child of the registry's ``catalogs.json`` (or an admin ``x-`` source).

    ``status`` and ``deprecated`` decide admission (contracts.md §1); ``stac_valid``
    is recorded but never used to filter.
    """

    id: str
    title: str | None
    href: str | None
    status: str | None
    deprecated: bool
    stac_valid: bool | None
    #: contracts.md §6 full.json ``catalogs[].source``: ``"registry"`` for
    #: everything crawl.py admits, ``"extra"`` for an admin ``sources/extra/``
    #: catalog (Task 7). Defaulted so every existing construction keeps working.
    source: str = "registry"


@dataclass(frozen=True, slots=True)
class AssetRef:
    """A raster (COG) or Zarr asset, recorded without further processing."""

    key: str
    href: str
    type: str | None


@dataclass(frozen=True, slots=True)
class TilesetCandidate:
    """One PMTiles archive reachable from a collection.

    The natural key used for ID stickiness and collision resolution
    (contracts.md §1) is ``(catalog, collection_id, href)``.
    """

    catalog: str
    collection_id: str
    collection_href: str
    href: str
    default_layers: tuple[str, ...]
    title: str | None
    description: str | None
    license: str | None
    attribution: str | None


@dataclass(frozen=True, slots=True)
class StyleCandidate:
    """One style asset (``roles`` contains ``style``) reachable from a collection."""

    catalog: str
    collection_id: str
    collection_href: str
    asset_key: str
    href: str
    title: str | None
    is_default: bool


@dataclass(frozen=True, slots=True)
class Collection:
    """One admitted STAC collection and everything crawled from it.

    ``raster_assets`` and ``zarr_assets`` feed Task 3's raster-record
    discovery (``rasters.py``, contracts.md §18). ``metadata_assets``
    (task 3's sidecar-rung controller ruling) is a narrower cut: only
    assets with role ``metadata`` whose href ends in ``.classes.parquet``
    -- the input to ``probe.classes_sidecar_url``. Defaulted to ``()`` so
    every existing keyword construction (``sources.py``'s
    ``collections_from_tilesets_source``, every test fixture) keeps
    working unchanged.
    """

    catalog: str
    id: str
    href: str
    title: str | None
    description: str | None
    license: str | None
    tilesets: tuple[TilesetCandidate, ...]
    styles: tuple[StyleCandidate, ...]
    raster_assets: tuple[AssetRef, ...]
    zarr_assets: tuple[AssetRef, ...]
    metadata_assets: tuple[AssetRef, ...] = ()
    #: The raw STAC collection document (task 15b), kept so a later step can
    #: run the preset ladder (``presets.presets_for``/``zarr_presets_for``)
    #: without re-fetching or re-parsing it. Defaulted to ``{}`` so every
    #: existing keyword construction (every test fixture, ``sources.py``'s
    #: ``collections_from_tilesets_source``) keeps working unchanged.
    original: Mapping[str, Any] = field(default_factory=dict)
