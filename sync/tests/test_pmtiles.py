"""Unit tests for PMTiles v3 header/metadata parsing (``pmtiles.py``).

Archives are built on the fly with the ``pmtiles`` Python package (dev
dependency) rather than committed as binary fixtures, per the task brief.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import replace

import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import Compression, TileType

from portolan_tiles_sync.pmtiles import (
    HEADER_LENGTH,
    MAX_METADATA_DECOMPRESSED_BYTES,
    TILE_EXTENSIONS,
    PmtilesError,
    decompress_metadata,
    parse_header,
    parse_metadata,
    tile_extension,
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
    brotli_header = replace(header, internal_compression="brotli")
    raw = gzip.compress(json.dumps({"vector_layers": []}).encode())
    with pytest.raises(PmtilesError, match="brotli"):
        parse_metadata(raw, brotli_header)


# --- TILE_EXTENSIONS / tile_extension (review fix round 1, item 5: one
# shared map, imported by documents.py and styles.py) ------------------------


@pytest.mark.parametrize(
    ("tile_type", "ext"),
    [("mvt", "mvt"), ("png", "png"), ("jpg", "jpg"), ("webp", "webp"), ("avif", "avif")],
)
def test_tile_extension_known_types(tile_type, ext):
    assert tile_extension(tile_type) == ext


def test_tile_extension_unknown_type_raises():
    with pytest.raises(ValueError, match="unknown tile type"):
        tile_extension("mlt")


def test_tile_extensions_map_has_exactly_the_supported_tile_types():
    assert set(TILE_EXTENSIONS) == {"mvt", "png", "jpg", "webp", "avif"}


# --- bounded metadata decompression (review fix round 4, item 2) ------------
#
# The compressed metadata read is capped, the decompressed size was not:
# gzip.decompress on a 972KB blob of publisher-supplied bytes ran 9.8s and
# peaked at 1.94GB RSS before returning ok=True. Decompression is now
# streaming and stops as soon as the output passes
# MAX_METADATA_DECOMPRESSED_BYTES, raising this module's own error type so
# the probe records an ordinary failure.

#: A blob that expands to 512MB -- the reviewer's shape.
_HUGE_PLAIN = b"a" * (512 * 1024 * 1024)


def test_decompress_metadata_refuses_a_gzip_blob_that_expands_past_the_limit():
    blob = gzip.compress(_HUGE_PLAIN)
    assert len(blob) < 1024 * 1024  # a small compressed blob, as a hostile one is
    with pytest.raises(PmtilesError, match="metadata larger than 4 MiB after decompression"):
        decompress_metadata(blob, "gzip")


def test_decompress_metadata_peak_memory_stays_small_for_a_huge_expansion():
    import tracemalloc

    blob = gzip.compress(_HUGE_PLAIN)
    tracemalloc.start()
    try:
        with pytest.raises(PmtilesError):
            decompress_metadata(blob, "gzip")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 32 * 1024 * 1024, f"peak was {peak} bytes"


def test_decompress_metadata_accepts_a_gzip_blob_exactly_at_the_limit():
    payload = b"b" * MAX_METADATA_DECOMPRESSED_BYTES
    assert decompress_metadata(gzip.compress(payload), "gzip") == payload


def test_decompress_metadata_refuses_a_gzip_blob_one_byte_over_the_limit():
    payload = b"b" * (MAX_METADATA_DECOMPRESSED_BYTES + 1)
    with pytest.raises(PmtilesError, match="after decompression"):
        decompress_metadata(gzip.compress(payload), "gzip")


def test_decompress_metadata_bounds_uncompressed_metadata_too():
    assert decompress_metadata(b"x" * 10, "none") == b"x" * 10
    at_limit = b"x" * MAX_METADATA_DECOMPRESSED_BYTES
    assert decompress_metadata(at_limit, "none") == at_limit
    with pytest.raises(PmtilesError, match="after decompression"):
        decompress_metadata(at_limit + b"x", "none")


def test_decompress_metadata_fails_cleanly_on_a_truncated_gzip_stream():
    blob = gzip.compress(b"{}" * 1000)
    with pytest.raises(PmtilesError):
        decompress_metadata(blob[: len(blob) // 2], "gzip")


def test_decompress_metadata_fails_cleanly_on_a_corrupt_gzip_stream():
    with pytest.raises(PmtilesError):
        decompress_metadata(b"\x1f\x8b\x08\x00not actually a gzip stream", "gzip")


@pytest.mark.parametrize("codec", ["brotli", "zstd"])
def test_decompress_metadata_refuses_a_codec_this_job_cannot_bound(codec):
    # Neither a brotli nor a zstd library is installed (nor declared as a
    # dependency), so these archives are refused outright, before any
    # allocation at all -- the strongest possible bound. Should support ever
    # be added it must use the library's incremental decompressor the same
    # bounded way the gzip path above does.
    with pytest.raises(PmtilesError, match=codec):
        decompress_metadata(gzip.compress(b"{}"), codec)


def test_parse_metadata_refuses_a_gzip_bomb_in_an_archives_metadata():
    data = build_archive(metadata={"vector_layers": [{"id": "a" * (6 * 1024 * 1024)}]})
    header = parse_header(data)
    raw = data[header.metadata_offset : header.metadata_offset + header.metadata_length]
    assert len(raw) < 64 * 1024  # tiny compressed, 6MB+ decompressed
    with pytest.raises(PmtilesError, match="after decompression"):
        parse_metadata(raw, header)


def test_parse_metadata_still_decodes_a_metadata_document_within_the_limit():
    data = build_archive(metadata={"vector_layers": [{"id": "roads"}]})
    header = parse_header(data)
    raw = data[header.metadata_offset : header.metadata_offset + header.metadata_length]
    assert parse_metadata(raw, header)["vector_layers"] == [{"id": "roads"}]
    # an "unknown" internal compression is still passed through unchanged,
    # bounded only by the decompressed-size limit.
    assert parse_metadata(b'{"a": 1}', replace(header, internal_compression="unknown")) == {"a": 1}


# --- one gzip member, and nothing after it (review fix round 5, item 8) ----


def test_decompress_metadata_refuses_a_second_gzip_member():
    # a multi-member gzip stream used to decode as its first member alone,
    # silently losing the rest: the metadata this job then parsed was not
    # the metadata the archive carried.
    blob = gzip.compress(b'{"a": 1}') + gzip.compress(b'{"b": 2}')
    with pytest.raises(PmtilesError, match="unexpected data after the gzip stream"):
        decompress_metadata(blob, "gzip")


def test_decompress_metadata_refuses_trailing_garbage_after_a_complete_stream():
    blob = gzip.compress(b'{"a": 1}') + b"junk"
    with pytest.raises(PmtilesError, match="unexpected data after the gzip stream"):
        decompress_metadata(blob, "gzip")


def test_decompress_metadata_still_accepts_one_complete_member():
    assert decompress_metadata(gzip.compress(b'{"a": 1}'), "gzip") == b'{"a": 1}'
