"""A small, hand-built ``full.json``/``gateway.json`` pair exercising every
shape ``documents.py`` and ``pages.py`` must handle (task-6 brief: "document
shape tests against the Task 4 golden manifest"). Rather than re-deriving a
manifest from the Task 3/4 registry fixtures (which -- see
``test_manifest.py``'s ``test_golden_build_from_task3_fixtures_...`` -- all
come back ``status: ok`` with uniform ``mvt`` tiles, since every archive is
served by one mocked range server), this fixture is built directly so it
can cover the branches those fixtures don't: a raster tileset, every status
(``ok``/``degraded``/``unavailable``/``retired``), every style result
(``ok``/``ok_with_notes``/``rejected``), a catalog with ``stac_valid: false``,
and a tileset with no title/description/attribution at all.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

NOW_ISO = "2026-11-25T04:31:07+00:00"

PUBLIC_BASE = "https://tiles.portolan-sdi.org"


def _header(
    tile_type: str, *, minzoom: int = 0, maxzoom: int = 12
) -> dict[str, Any]:
    return {
        "tile_type": tile_type,
        "tile_compression": "gzip",
        "minzoom": minzoom,
        "maxzoom": maxzoom,
        "bounds": [-122.9, 45.3, -122.4, 45.65],
        "center": [-122.65, 45.47, 6],
    }


def _tileset(
    *,
    catalog: str,
    collection_id: str,
    kind: str = "vector",
    tile_type: str = "mvt",
    status: str = "ok",
    title: str | None = "A Tileset",
    description: str | None = "A tileset description.",
    attribution: str | None = "Some <b>Publisher</b> & Co.",
    license_: str | None = "CC-BY-4.0",
    href: str = "https://publisher.example.com/data/archive.pmtiles",
    version: str = "abcdef012345",
    styles: list[str] | None = None,
    fail_count: int = 0,
    last_ok: str | None = NOW_ISO,
    retired_since: str | None = None,
) -> dict[str, Any]:
    return {
        "catalog": catalog,
        "collection_id": collection_id,
        "collection_href": "https://registry.example.com/collection.json",
        "title": title,
        "description": description,
        "kind": kind,
        "href": href,
        "read_url": href,
        "version": version,
        "size": 123456,
        "etag": '"etag"',
        "last_modified": "Mon, 23 Nov 2026 00:00:00 GMT",
        "header": _header(tile_type),
        "vector_layers": (
            [{"id": "roads", "fields": {"name": "String"}, "minzoom": 0, "maxzoom": 12}]
            if kind == "vector"
            else []
        ),
        "default_layers": ["roads"] if kind == "vector" else [],
        "attribution": attribution,
        "license": license_,
        "status": status,
        "first_seen": "2026-01-01T00:00:00+00:00",
        "last_ok": last_ok,
        "last_probed": NOW_ISO,
        "fail_count": fail_count,
        "fail_reason": None,
        "retired_since": retired_since,
        "styles": styles or [],
    }


def build_full_and_gateway() -> tuple[dict[str, Any], dict[str, Any]]:
    """A representative ``(full, gateway)`` pair, deterministic and self-contained."""
    tilesets: dict[str, dict[str, Any]] = {
        "trimet/roads": _tileset(
            catalog="trimet",
            collection_id="roads",
            status="ok",
            styles=["default"],
            href="https://trimet.example.org/data/roads.pmtiles",
        ),
        "trimet/stops": _tileset(
            catalog="trimet",
            collection_id="stops",
            status="degraded",
            fail_count=3,
            href="https://trimet.example.org/data/stops.pmtiles",
        ),
        "trimet/old-routes": _tileset(
            catalog="trimet",
            collection_id="old-routes",
            status="unavailable",
            fail_count=7,
            href="https://trimet.example.org/data/old-routes.pmtiles",
        ),
        "trimet/retired-layer": _tileset(
            catalog="trimet",
            collection_id="retired-layer",
            status="retired",
            retired_since="2026-11-01T00:00:00+00:00",
            href="https://trimet.example.org/data/retired-layer.pmtiles",
        ),
        "unosat/imagery": _tileset(
            catalog="unosat",
            collection_id="tropical-cyclones/2018/tc1/imagery",
            kind="raster",
            tile_type="png",
            status="ok",
            title=None,
            description=None,
            attribution=None,
            href="https://unosat.example.org/data/imagery.pmtiles",
        ),
        "bad-catalog/only-collection": _tileset(
            catalog="bad-catalog",
            collection_id="only-collection",
            status="ok",
            href="https://bad.example.org/data/a.pmtiles",
        ),
    }

    catalogs: dict[str, dict[str, Any]] = {
        "trimet": {
            "title": "TriMet",
            "source": "registry",
            "catalog_url": "https://registry.example.com/catalogs/trimet.json",
            "stac_valid": True,
            "tileset_count": 2,
            "warnings": [],
        },
        "unosat": {
            "title": "UNOSAT",
            "source": "registry",
            "catalog_url": "https://registry.example.com/catalogs/unosat.json",
            "stac_valid": True,
            "tileset_count": 1,
            "warnings": [],
        },
        "bad-catalog": {
            "title": "Bad Catalog",
            "source": "registry",
            "catalog_url": "https://registry.example.com/catalogs/bad-catalog.json",
            "stac_valid": False,
            "tileset_count": 1,
            "warnings": ["STAC validation failed: ..."],
        },
    }

    styles: dict[str, dict[str, Any]] = {
        "trimet/roads/default": {
            "tileset_ids": ["trimet/roads"],
            "source_href": "https://trimet.example.org/styles/default.json",
            "title": "Default",
            "is_default": True,
            "result": "ok",
            "notes": [],
        },
        "trimet/roads/muted": {
            "tileset_ids": ["trimet/roads"],
            "source_href": "https://trimet.example.org/styles/muted.json",
            "title": "Muted",
            "is_default": False,
            "result": "ok_with_notes",
            "notes": ["sprite dropped"],
        },
        "trimet/stops/broken": {
            "tileset_ids": [],
            "source_href": "https://trimet.example.org/styles/broken.json",
            "title": "Broken",
            "is_default": False,
            "result": "rejected",
            "notes": ["no layers left"],
        },
    }

    full = {
        "schema": 1,
        "generated": NOW_ISO,
        "registry_generated": "2026-11-24T00:00:00+00:00",
        "catalogs": catalogs,
        "tilesets": tilesets,
        "styles": styles,
        "basemaps": {},
        "warnings": [],
    }

    gateway_vector = {}
    for tileset_id, record in tilesets.items():
        if record["status"] in ("ok", "degraded", "unavailable", "retired") and record["last_ok"]:
            header = record["header"]
            gateway_vector[tileset_id] = {
                "u": record["read_url"],
                "v": record["version"],
                "t": header["tile_type"],
                "z": [header["minzoom"], header["maxzoom"]],
            }

    gateway = {
        "schema": 1,
        "generated": NOW_ISO,
        "vector": gateway_vector,
        "basemaps": {},
    }

    return deepcopy(full), deepcopy(gateway)
