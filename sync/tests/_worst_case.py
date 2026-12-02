"""Worst-case manifest inputs for the task-13 C7 ceiling tests.

Every value is built the way the production intake path would leave it --
cut with ``sanitize.cut_to_json_bytes`` to the exact contracts.md §8 byte
cap, lists bounded with the very ``sanitize.bounded_*`` functions
``crawl.py``/``probe.py`` apply -- so the records below are the largest a
real run could ever produce, in two alphabets:

* ``ASCII``: one written byte per character.
* ``NON_BMP``: U+1D54F, twelve written bytes per character (a JSON
  surrogate pair), which is what made four earlier rounds of
  character-counting caps fail.
"""

from __future__ import annotations

from functools import cache
from typing import Any

from portolan_tiles_sync import ids, manifest, sanitize

ASCII = "x"
NON_BMP = "\U0001d54f"

#: contracts.md §1: a collection id's sanitized segments are at most 200
#: characters, so a long id is many segments.
_SEGMENT = 200


@cache
def worst_text(alphabet: str, json_bytes: int) -> str:
    """The longest string of ``alphabet`` whose written size is
    ``json_bytes`` or just under."""
    per_char = sanitize.json_len(alphabet) - 2
    return sanitize.cut_to_json_bytes(alphabet * (json_bytes // per_char + 2), json_bytes)


@cache
def worst_collection_id(alphabet: str) -> str:
    """The longest collection id intake admits (contracts.md §1 + task-13
    C2: at most 1,000 characters AND 4,000 written bytes), as slash-
    separated 200-character segments so it is a realistic STAC id."""
    per_char = sanitize.json_len(alphabet) - 2
    characters = min(1000, 4000 // per_char)
    body = alphabet * characters
    segments = [body[i : i + _SEGMENT] for i in range(0, len(body), _SEGMENT)]
    return "/".join(segments)


@cache
def worst_vector_layers(alphabet: str) -> list[dict[str, Any]]:
    """``vector_layers`` filled right up to
    ``sanitize.VECTOR_LAYERS_BUDGET_BYTES`` through the production
    bounding function."""
    layer_id = worst_text(alphabet, sanitize.MAX_LAYER_ID_JSON_BYTES)
    field_key = worst_text(alphabet, sanitize.MAX_FIELD_KEY_JSON_BYTES)
    field_value = worst_text(alphabet, sanitize.MAX_FIELD_VALUE_JSON_BYTES)
    raw = [
        {
            "id": f"{index}-{layer_id}",
            "description": worst_text(alphabet, 4000),
            "minzoom": 0,
            "maxzoom": 12,
            "fields": {f"{i}-{field_key}": field_value for i in range(20)},
        }
        for index in range(sanitize.MAX_VECTOR_LAYERS)
    ]
    layers, _dropped = sanitize.bounded_vector_layers(raw)
    return layers


@cache
def worst_default_layers(alphabet: str) -> list[str]:
    """``default_layers`` filled up to ``sanitize.LAYER_IDS_BUDGET_BYTES``."""
    layer_id = worst_text(alphabet, sanitize.MAX_LAYER_ID_JSON_BYTES)
    return sanitize.bounded_layer_ids(
        [f"{index}-{layer_id}" for index in range(sanitize.MAX_LAYER_IDS)]
    )


def worst_header() -> dict[str, Any]:
    return {
        "tile_type": "mvt",
        "tile_compression": "gzip",
        "minzoom": 0,
        "maxzoom": 14,
        "bounds": [-179.99999999, -89.99999999, 179.99999999, 89.99999999],
        "center": [-122.65432198, 45.47654321, 12],
    }


@cache
def worst_href(alphabet: str) -> str:
    """A publisher archive URL at ``sanitize.MAX_URL_LENGTH``."""
    del alphabet  # a URL that passes bounded_url has no whitespace/controls
    tail = "a" * (sanitize.MAX_URL_LENGTH - len("https://publisher.example.com/") - len(".pmtiles"))
    return f"https://publisher.example.com/{tail}.pmtiles"


@cache
def worst_tileset_record_template(alphabet: str) -> dict[str, Any]:
    """One tileset record with every publisher-derived field at its intake
    ceiling, bounded by ``manifest.bound_tileset_record`` exactly as
    ``assemble_manifests`` bounds it. Cached and shallow-copied per tileset
    below, because building the ``vector_layers`` worst case is expensive."""
    href = worst_href(alphabet)
    record = {
        "catalog": "c",
        "collection_id": worst_collection_id(alphabet),
        "collection_href": href,
        "title": worst_text(alphabet, sanitize.MAX_TITLE_JSON_BYTES),
        "description": worst_text(alphabet, sanitize.MAX_DESCRIPTION_JSON_BYTES),
        "kind": "vector",
        "href": href,
        "read_url": href,
        "version": "abcdef012345",
        "size": 9_007_199_254_740_991,
        "etag": '"' + "e" * 100 + '"',
        "last_modified": "Mon, 23 Nov 2026 00:00:00 GMT",
        "header": worst_header(),
        "vector_layers": worst_vector_layers(alphabet),
        "default_layers": worst_default_layers(alphabet),
        "attribution": sanitize.plain_attribution("&" * 4000),
        "license": worst_text(alphabet, sanitize.MAX_LICENSE_JSON_BYTES),
        "status": "ok",
        "first_seen": "2026-01-01T00:00:00Z",
        "last_ok": "2026-11-25T04:31:07Z",
        "last_probed": "2026-11-25T04:31:07Z",
        "fail_count": 0,
        "fail_reason": None,
        "retired_since": None,
        "styles": [],
    }
    bounded, _warning = manifest.bound_tileset_record("c/x", record)
    return bounded


@cache
def worst_style_record_template(alphabet: str, result: str) -> dict[str, Any]:
    """One style record with the maximum notes (20 x 300 characters of
    ``&``) and title, bounded by ``manifest.bound_style_record``."""
    record = {
        "tileset_ids": [],
        "source_href": worst_href(alphabet),
        "title": worst_text(alphabet, sanitize.MAX_TITLE_JSON_BYTES),
        "is_default": False,
        "result": result,
        "notes": ["&" * sanitize.MAX_NOTE_LENGTH for _ in range(sanitize.MAX_NOTES_PER_STYLE)],
    }
    bounded, _warning = manifest.bound_style_record("c/x/y", record)
    return bounded


def worst_full(
    alphabet: str,
    *,
    tilesets: int,
    styles_per_tileset: int = 0,
    catalog_styles: int = 0,
    rejected_styles: int = 0,
) -> dict[str, Any]:
    """A whole ``full.json`` of worst-case records.

    ``styles_per_tileset`` style records all reference the FIRST tileset
    (task-13 C7: "500 styles referencing one tileset"); ``catalog_styles``
    further records spread over the catalog; ``rejected_styles`` of them are
    ``rejected`` (so they land in the page's catalog-level list).
    """
    collection_id = worst_collection_id(alphabet)
    collection_path = ids.collection_path(collection_id)
    template = worst_tileset_record_template(alphabet)

    style_ids = [f"style-{index}" for index in range(styles_per_tileset)]
    records: dict[str, dict[str, Any]] = {}
    for index in range(tilesets):
        tileset_id = f"c/{index}/{collection_path}"
        records[tileset_id] = {
            **template,
            "collection_id": f"{index}/{collection_id}",
            "styles": style_ids if index == 0 else [],
        }
    first_tileset = next(iter(records), "c/0")

    style_records: dict[str, dict[str, Any]] = {}
    ok_template = worst_style_record_template(alphabet, "ok")
    rejected_template = worst_style_record_template(alphabet, "rejected")
    for index in range(styles_per_tileset):
        key = f"c/{index}/{collection_path}/style-{index}"
        style_records[key] = {**ok_template, "tileset_ids": [first_tileset]}
    for index in range(catalog_styles):
        key = f"c/extra-{index}/{collection_path}/style"
        base = rejected_template if index < rejected_styles else ok_template
        style_records[key] = {**base, "tileset_ids": [first_tileset]}

    catalog_record, _warning = manifest.bound_catalog_record(
        "c",
        {
            "title": worst_text(alphabet, sanitize.MAX_TITLE_JSON_BYTES),
            "source": "registry",
            "catalog_url": worst_href(alphabet),
            "stac_valid": True,
            "tileset_count": tilesets,
            "warnings": [worst_text(alphabet, 1200) for _ in range(20)],
        },
    )
    return {
        "schema": 1,
        "generated": "2026-11-25T04:31:07Z",
        "registry_generated": "2026-11-24T00:00:00Z",
        "catalogs": {"c": catalog_record},
        "tilesets": records,
        "styles": style_records,
        "basemaps": {},
        "partial": False,
        "warnings": [],
    }
