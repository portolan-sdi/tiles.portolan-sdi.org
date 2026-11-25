"""Unit tests for PMTiles v3 header/metadata parsing (``pmtiles.py``).

Archives are built on the fly with the ``pmtiles`` Python package (dev
dependency) rather than committed as binary fixtures, per the task brief.
"""

from __future__ import annotations

import gzip
import hashlib
import json

import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import Compression, TileType

from portolan_tiles_sync.pmtiles import (
    HEADER_LENGTH,
    PmtilesError,
    parse_header,
    parse_metadata,
    version_token,
)


def test_parse_header_reads_mvt_archive():
    data = build_archive(
        tile_type=TileType.MVT,
        tile_compression=Compression.GZIP,
        tiles={(0, 0, 0): b"t00", (3, 2, 1): b"t321"},
        bounds=(-10.0, -20.0, 30.0, 40.0),
        center=(5.0, 6.0, 2),
    )
    header = parse_header(data)
    assert header.tile_type == "mvt"
    assert header.tile_compression == "gzip"
    assert header.internal_compression == "gzip"
    assert header.min_zoom == 0
    assert header.max_zoom == 3
    assert header.bounds == pytest.approx((-10.0, -20.0, 30.0, 40.0))
    assert header.center == pytest.approx((5.0, 6.0, 2))


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (TileType.MVT, "mvt"),
        (TileType.PNG, "png"),
        (TileType.JPEG, "jpg"),
        (TileType.WEBP, "webp"),
        (TileType.AVIF, "avif"),
    ],
)
def test_parse_header_maps_every_supported_tile_type(code, name):
    data = build_archive(tile_type=code)
    assert parse_header(data).tile_type == name


def test_parse_header_rejects_unknown_tile_type():
    data = build_archive(tile_type=TileType.UNKNOWN)
    with pytest.raises(PmtilesError, match="tile type"):
        parse_header(data)


def test_parse_header_rejects_unsupported_tile_type_mlt():
    data = build_archive(tile_type=TileType.MLT)
    with pytest.raises(PmtilesError, match="tile type"):
        parse_header(data)


def test_parse_header_rejects_bad_magic_bytes():
    with pytest.raises(PmtilesError, match="PMTiles"):
        parse_header(b"not-a-pmtiles-archive" + b"\x00" * 120)


def test_parse_header_rejects_truncated_bytes():
    with pytest.raises(PmtilesError):
        parse_header(b"PMTiles\x03short")


def test_parse_header_rejects_unsupported_version():
    data = bytearray(build_archive())
    data[7] = 2
    with pytest.raises(PmtilesError, match="version"):
        parse_header(bytes(data))


def test_version_token_is_first_12_hex_of_sha256_of_header_bytes():
    data = build_archive()
    expected = hashlib.sha256(data[:HEADER_LENGTH]).hexdigest()[:12]
    assert version_token(data) == expected
    assert len(version_token(data)) == 12


def test_version_token_matches_a_precomputed_value_and_is_lowercase():
    # Pinned independently of the implementation (not re-derived via
    # hashlib here): the Rust gateway compares `v` byte-for-byte against its
    # own lowercase computation, so an uppercase token would 503 every tile.
    data = b"\x00" * HEADER_LENGTH
    assert version_token(data) == "15dae5979058"
    assert version_token(data) == version_token(data).lower()


def test_version_token_depends_only_on_first_127_bytes():
    data = build_archive(tiles={(0, 0, 0): b"abc"})
    # Changing bytes well past the header must not change the token.
    mutated = data[:HEADER_LENGTH] + b"\xff" * (len(data) - HEADER_LENGTH)
    assert version_token(data) == version_token(mutated)


def test_parse_metadata_decodes_gzip_internal_compression():
    layers = [{"id": "roads", "fields": {"name": "String"}, "minzoom": 0, "maxzoom": 10}]
    data = build_archive(metadata={"vector_layers": layers})
    header = parse_header(data)
    raw = data[header.metadata_offset : header.metadata_offset + header.metadata_length]
    metadata = parse_metadata(raw, header)
    assert metadata["vector_layers"] == layers


def test_parse_metadata_returns_empty_dict_for_empty_bytes():
    header = parse_header(build_archive())
    assert parse_metadata(b"", header) == {}


def test_parse_metadata_rejects_unsupported_internal_compression():
    header = parse_header(build_archive())
    # Fabricate a header claiming brotli, which the stdlib cannot decompress.
    from dataclasses import replace

    brotli_header = replace(header, internal_compression="brotli")
    raw = gzip.compress(json.dumps({"vector_layers": []}).encode())
    with pytest.raises(PmtilesError, match="brotli"):
        parse_metadata(raw, brotli_header)
