"""Build a ``full.json``/``gateway.json`` pair through the REAL crawl,
probe, manifest and style functions from deliberately awful publisher
input (task-13 brief A2).

Nothing here touches the network: one ``httpx.MockTransport`` handler
serves the in-memory PMTiles archives (honouring ``Range`` like a static
file host) and the style documents, so the pipeline under test is the
production one end to end.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from _pmtiles_fixtures import build_archive

from portolan_tiles_sync import crawl, documents, manifest, pages, styles
from portolan_tiles_sync.probe import Limiter, probe_archive

#: A lone high surrogate: what ``json.loads('"\\ud800"')`` yields, and what
#: a UTF-8 encode of the containing string would raise on.
LONE_SURROGATE = "\ud800"
#: And a lone low surrogate, which is just as unencodable on its own.
LONE_LOW_SURROGATE = "\udfff"

#: Every surrogate code point (contracts.md §8 "Bounds"). A *decoded*
#: Python string can only hold one of these when it is unpaired: a
#: legitimately encoded non-BMP character decodes to one astral character,
#: never to two surrogates.
SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _strings(node: Any) -> Iterator[str]:
    """Every string in a parsed JSON document -- object keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def lone_surrogates_in(path: Path) -> list[str]:
    """Every string in the file at ``path`` that holds a lone surrogate.

    A ``.json`` file is PARSED and its decoded strings checked, rather than
    its bytes grepped for ``\\udXXX``: that escape is also how JSON spells
    the halves of a legitimate surrogate pair, so grepping the bytes flags
    every ordinary non-BMP character (task-13's full-registry run has real
    titles containing an emoji, and a byte grep called all 19 of those
    files a failure). ``json.loads`` decodes a real pair to one astral
    character and an UNPAIRED escape to an actual lone surrogate, which is
    exactly the distinction this has to make. Any other file is decoded as
    UTF-8, which has no encoding for a lone surrogate at all.
    """
    data = path.read_bytes()
    if path.suffix == ".json":
        return [
            value for value in _strings(json.loads(data)) if SURROGATE_RE.search(value)
        ]
    text = data.decode("utf-8")
    return [text] if SURROGATE_RE.search(text) else []


def range_handler(blobs: dict[str, bytes], documents_by_url: dict[str, bytes]):
    """A ``MockTransport`` handler serving ``blobs`` by byte range (206) and
    ``documents_by_url`` whole (200); anything else is a 404."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        blob = blobs.get(url)
        if blob is not None:
            header = request.headers.get("Range", "")
            assert header.startswith("bytes=")
            start_s, end_s = header[len("bytes=") :].split("-")
            start = int(start_s)
            end = min(int(end_s), len(blob) - 1)
            return httpx.Response(
                206,
                content=blob[start : end + 1],
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{len(blob)}",
                    "ETag": '"etag"',
                    "Last-Modified": "Mon, 23 Nov 2026 00:00:00 GMT",
                },
            )
        body = documents_by_url.get(url)
        if body is not None:
            return httpx.Response(200, content=body)
        return httpx.Response(404)

    return handler


def hostile_metadata() -> dict[str, Any]:
    """Archive metadata with a wrong type, a lone surrogate, a huge value
    and a 10,000-element array in every place ``vector_layers`` is read."""
    return {
        "vector_layers": [
            {
                "id": f"roads{LONE_SURROGATE}",
                "description": f"desc{LONE_LOW_SURROGATE}",
                "minzoom": 0,
                "maxzoom": 12,
                "fields": {
                    f"name{LONE_SURROGATE}": f"String{LONE_SURROGATE}",
                    "count": 12345,
                    "huge": "x" * 5000,
                },
            },
            {"id": 17, "fields": "not-a-map"},
            {"no-id": True},
            None,
            {"id": "deep", "fields": {str(i): str(i) for i in range(10_000)}},
            *({"id": f"l{i}"} for i in range(1200)),
        ],
        "tilestats": {"layerCount": float("inf")} if False else {"layerCount": 10**40},
    }


def hostile_collection_row(
    *, catalog: str = "hostile", collection_id: str, archive_url: str, style_url: str
) -> dict[str, Any]:
    """One ``collections.parquet`` row whose ``original`` STAC document has
    a hostile value in every field the crawl reads."""
    original = {
        "type": "Collection",
        "title": f"Title{LONE_SURROGATE}" + "T" * 3000,
        "description": [f"not a string{LONE_SURROGATE}"],
        "license": f"CC{LONE_SURROGATE}-BY",
        "providers": [
            {"name": f"Provider{LONE_SURROGATE} <b>X</b> & Co."},
            {"name": 42},
            "not-a-dict",
            {"name": "P" * 60_000},
        ],
        "links": [
            {
                "rel": "pmtiles",
                "href": archive_url,
                "pmtiles:layers": [
                    f"roads{LONE_SURROGATE}",
                    17,
                    None,
                    *(f"layer{i}" for i in range(10_000)),
                ],
            },
            {"rel": "pmtiles", "href": ""},
            {"rel": "pmtiles"},
            "not-a-dict",
        ],
        "assets": {
            f"styles/default{LONE_SURROGATE}.json": {
                "href": style_url,
                "roles": ["style", "default"],
                "title": f"Default{LONE_SURROGATE}",
            },
            "..": {"href": style_url, "roles": ["style"], "title": 17},
            "bad-type": {"href": 17, "roles": ["style"]},
            "not-a-dict": "x",
        },
    }
    return {"id": collection_id, "href": "https://pub.example.com/c.json", "original": original}


def hostile_style_document(archive_url: str) -> bytes:
    """A MapLibre style with a lone surrogate, wrong types and a 10,000
    element array in every position ``styles.rewrite_style`` reads."""
    document = {
        "version": 8,
        "name": f"Style{LONE_SURROGATE}" + "N" * 500,
        "center": ["x", None],
        "zoom": "not-a-number",
        "bearing": 10**40,
        "light": {"anchor": f"map{LONE_SURROGATE}"},
        "transition": {"duration": [1, 2, 3]},
        "sprite": "https://evil.example.com/sprite",
        "sources": {
            "src": {"type": "vector", "url": archive_url},
            "other": {"type": "vector", "url": "https://elsewhere.example.com/x.pmtiles"},
            "weird": 17,
        },
        "layers": [
            {
                "id": f"layer{LONE_SURROGATE}",
                "type": "line",
                "source": "src",
                "source-layer": f"roads{LONE_SURROGATE}",
                "paint": {"line-color": f"#fff{LONE_SURROGATE}"},
                "layout": {"visibility": ["literal", list(range(1000))]},
            },
            {"id": "no-source", "type": "line"},
            "not-a-dict",
            *(
                {"id": f"l{i}", "type": "line", "source": "src"}
                for i in range(200)
            ),
        ],
        "glyphs": "https://evil.example.com/{fontstack}/{range}.pbf",
    }
    return json.dumps(document).encode("utf-8")


def build_hostile_site(
    tmp_path, *, collection_ids: list[str] | None = None
) -> tuple[dict[str, Any], dict[str, Any], documents.DocumentsWritten, pages.PagesWritten]:
    """Run the whole pipeline on hostile input into ``tmp_path``.

    Returns ``(full, gateway, documents_written, pages_written)``.
    """
    collection_ids = collection_ids or ["roads", f"stops{LONE_SURROGATE}", "a/../b"]
    blobs: dict[str, bytes] = {}
    docs: dict[str, bytes] = {}
    rows = []
    for index, collection_id in enumerate(collection_ids):
        archive_url = f"https://pub.example.com/a{index}.pmtiles"
        style_url = f"https://pub.example.com/s{index}.json"
        blobs[archive_url] = build_archive(metadata=hostile_metadata())
        docs[style_url] = hostile_style_document(archive_url)
        rows.append(
            hostile_collection_row(
                collection_id=collection_id, archive_url=archive_url, style_url=style_url
            )
        )

    collections = []
    crawl_warnings: list[str] = []
    for row in rows:
        collection, warnings = crawl.build_collection("hostile", row)
        crawl_warnings.extend(warnings)
        if collection is not None:
            collections.append(collection)

    catalogs, catalog_warnings = crawl.catalogs_from_links(
        [
            {
                "rel": "child",
                "portolan_registry:id": "hostile",
                "href": "https://pub.example.com/catalog.json",
                "title": f"Catalog{LONE_SURROGATE}" + "C" * 3000,
                "portolan_registry:status": "valid",
                "portolan_registry:stac_valid": False,
            }
        ]
    )
    crawl_warnings.extend(catalog_warnings)

    candidates = [tileset for collection in collections for tileset in collection.tilesets]
    handler = range_handler(blobs, docs)

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            limiter = Limiter()
            outcomes = {
                candidate.href: await probe_archive(client, candidate.href, limiter=limiter)
                for candidate in candidates
            }
            result = manifest.assemble_manifests(
                all_catalogs=catalogs,
                candidates=candidates,
                previous_full=None,
                outcomes=outcomes,
                relevant_catalog_ids=None,
                now=datetime(2026, 11, 25, tzinfo=UTC),
                now_iso="2026-11-25T04:31:07Z",
                crawl_warnings=crawl_warnings,
                registry_generated="2026-11-24T00:00:00Z",
                collections=collections,
            )
            await styles.build_styles(
                collections=collections,
                full=result.full,
                previous_full=None,
                client=client,
                limiter=limiter,
            )
            return result.full, result.gateway

    full, gateway = asyncio.run(run())
    written = documents.write_documents(out_dir=tmp_path, full=full, gateway=gateway)
    rendered = pages.write_pages(out_dir=tmp_path, full=full)
    # fix round 1, I4: the manifests are written into the same tree, so the
    # "nothing written carries a lone surrogate" assertion covers them too
    # -- they were the one pair of files the old sweep never inspected, and
    # they were exactly where an uncleaned attribution landed.
    manifest.write_manifest_json(tmp_path, "manifest/full.json", full)
    manifest.write_manifest_json(tmp_path, "manifest/gateway.json", gateway)
    return full, gateway, written, rendered
