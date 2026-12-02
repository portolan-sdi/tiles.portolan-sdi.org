"""Unit tests for PMTiles v3 header/metadata parsing (``pmtiles.py``).

Archives are built on the fly with the ``pmtiles`` Python package (dev
dependency) rather than committed as binary fixtures, per the task brief.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import struct
from dataclasses import replace

import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import Compression, Entry, TileType, serialize_directory, write_varint

from portolan_tiles_sync.pmtiles import (
    HEADER_LENGTH,
    MAX_GATEWAY_READ_BYTES,
    MAX_METADATA_DECOMPRESSED_BYTES,
    MAX_ROOT_DIRECTORY_DECOMPRESSED_BYTES,
    TILE_EXTENSIONS,
    PmtilesError,
    decompress_metadata,
    max_leaf_directory_length,
    parse_header,
    parse_metadata,
    root_directory_limits,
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


def test_parse_header_accepts_max_zoom_30():
    data = bytearray(build_archive())
    data[100] = 0
    data[101] = 30
    assert parse_header(bytes(data)).max_zoom == 30


def test_parse_header_rejects_max_zoom_31():
    data = bytearray(build_archive())
    data[100] = 0
    data[101] = 31
    with pytest.raises(PmtilesError, match=r"header zoom range 0-31 is outside 0-30"):
        parse_header(bytes(data))


def test_parse_header_rejects_min_zoom_greater_than_max_zoom():
    data = bytearray(build_archive())
    data[100] = 5
    data[101] = 4
    with pytest.raises(PmtilesError, match=r"header zoom range 5-4 is outside 0-30"):
        parse_header(bytes(data))


def test_parse_header_rejects_max_zoom_255():
    data = bytearray(build_archive())
    data[100] = 0
    data[101] = 255
    with pytest.raises(PmtilesError, match=r"header zoom range 0-255 is outside 0-30"):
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


# --- task-15: header's leaf_directory_offset/length ------------------------


def test_parse_header_reads_leaf_directory_offset_and_length():
    data = build_archive()
    header = parse_header(data)
    numbers = struct.unpack_from("<11Q", data, 8)
    assert header.leaf_directory_offset == numbers[4]
    assert header.leaf_directory_length == numbers[5]


# --- task-15: max_leaf_directory_length -------------------------------------


def _header_with_compression(compression: str):
    return replace(parse_header(build_archive()), internal_compression=compression)


def _raw_root(entries: list[Entry]) -> bytes:
    """Raw (un-gzipped) PMTiles v3 root-directory bytes for ``entries``."""
    return gzip.decompress(serialize_directory(entries))


def test_max_leaf_directory_length_no_leaves():
    entries = [Entry(0, 0, 100, 1), Entry(1, 100, 50, 2)]
    root = _raw_root(entries)
    assert max_leaf_directory_length(root, _header_with_compression("none")) == 0


def test_max_leaf_directory_length_one_leaf():
    entries = [Entry(0, 0, 500, 1), Entry(5, 0, 12345, 0)]
    root = _raw_root(entries)
    assert max_leaf_directory_length(root, _header_with_compression("none")) == 12345


def test_max_leaf_directory_length_several_leaves_largest_wins():
    entries = [Entry(0, 0, 10, 0), Entry(1, 0, 99999, 0), Entry(2, 0, 500, 0)]
    root = _raw_root(entries)
    assert max_leaf_directory_length(root, _header_with_compression("none")) == 99999


def test_max_leaf_directory_length_leaf_pointers_mixed_with_tile_entries():
    entries = [
        Entry(0, 0, 100, 3),  # ordinary tile entry, run_length 3
        Entry(3, 0, 70000, 0),  # leaf pointer
        Entry(4, 0, 55, 1),  # ordinary tile entry
    ]
    root = _raw_root(entries)
    assert max_leaf_directory_length(root, _header_with_compression("none")) == 70000


# --- amendment 1: root_directory_limits distinguishes leaf vs tile --------


def test_root_directory_limits_separates_leaf_and_tile_maxima():
    entries = [
        Entry(0, 0, 100, 3),  # ordinary tile entry, run_length 3
        Entry(3, 0, 70000, 0),  # leaf pointer
        Entry(4, 0, 55, 1),  # ordinary tile entry
        Entry(5, 0, 90000, 2),  # ordinary tile entry, run_length 2 -- counts as a tile
    ]
    root = _raw_root(entries)
    limits = root_directory_limits(root, _header_with_compression("none"))
    assert limits.max_leaf_length == 70000
    assert limits.max_tile_length == 90000


def test_root_directory_limits_an_entry_with_run_length_greater_than_1_is_a_tile():
    entries = [Entry(0, 0, 500, 7)]
    root = _raw_root(entries)
    limits = root_directory_limits(root, _header_with_compression("none"))
    assert limits.max_leaf_length == 0
    assert limits.max_tile_length == 500


def test_root_directory_limits_no_leaves_at_all():
    entries = [Entry(0, 0, 100, 1), Entry(1, 100, 200, 1)]
    root = _raw_root(entries)
    limits = root_directory_limits(root, _header_with_compression("none"))
    assert limits.max_leaf_length == 0
    assert limits.max_tile_length == 200


def test_root_directory_limits_no_tiles_at_all():
    entries = [Entry(0, 0, 123, 0), Entry(1, 0, 456, 0)]
    root = _raw_root(entries)
    limits = root_directory_limits(root, _header_with_compression("none"))
    assert limits.max_leaf_length == 456
    assert limits.max_tile_length == 0


def test_root_directory_limits_the_real_riveratlas_shape():
    # Amendment 1's confirmed real shape: no leaf pointers at all
    # (leaf_directory_length == 0), ordinary root-level tile entries, two
    # of which are the task's own named bytes.
    entries = [
        Entry(0, 0, 52_746_532, 1),
        Entry(1, 0, 1000, 1),
        Entry(2, 0, 67_571_250, 1),
        Entry(3, 0, 2000, 1),
    ]
    root = _raw_root(entries)
    limits = root_directory_limits(root, _header_with_compression("none"))
    assert limits.max_leaf_length == 0
    assert limits.max_tile_length == 67_571_250


def test_max_leaf_directory_length_is_a_thin_wrapper_over_root_directory_limits():
    entries = [Entry(0, 0, 999, 1), Entry(1, 0, 12345, 0)]
    root = _raw_root(entries)
    header = _header_with_compression("none")
    expected = root_directory_limits(root, header).max_leaf_length
    assert max_leaf_directory_length(root, header) == expected


def test_max_leaf_directory_length_decodes_gzip_compression():
    entries = [Entry(0, 0, 10, 1), Entry(1, 0, 8_000_000, 0)]
    root = serialize_directory(entries)  # gzip-compressed, as the library always writes
    assert max_leaf_directory_length(root, _header_with_compression("gzip")) == 8_000_000


@pytest.mark.parametrize("codec", ["brotli", "zstd"])
def test_max_leaf_directory_length_refuses_a_codec_this_job_cannot_bound(codec):
    with pytest.raises(PmtilesError, match=codec):
        max_leaf_directory_length(b"\x00", _header_with_compression(codec))


def test_max_leaf_directory_length_refuses_a_gzip_bomb():
    huge = b"\x00" * (8 * 1024 * 1024)  # past the 4 MiB root-directory bound
    blob = gzip.compress(huge)
    with pytest.raises(PmtilesError, match="root directory larger than 4 MiB after decompression"):
        max_leaf_directory_length(blob, _header_with_compression("gzip"))


# --- task-15: max_leaf_directory_length -- hostile shapes -------------------


def test_max_leaf_directory_length_refuses_zero_entries():
    buf = io.BytesIO()
    write_varint(buf, 0)
    with pytest.raises(PmtilesError, match="root directory has no entries"):
        max_leaf_directory_length(buf.getvalue(), _header_with_compression("none"))


def test_max_leaf_directory_length_refuses_empty_data():
    with pytest.raises(PmtilesError):
        max_leaf_directory_length(b"", _header_with_compression("none"))


def test_max_leaf_directory_length_refuses_a_count_larger_than_the_bytes_available():
    buf = io.BytesIO()
    write_varint(buf, 1000)  # claims 1000 entries
    buf.write(b"\x00\x00\x00")  # far fewer bytes than that could ever need
    with pytest.raises(PmtilesError, match="entry count exceeds the bytes available"):
        max_leaf_directory_length(buf.getvalue(), _header_with_compression("none"))


def test_max_leaf_directory_length_refuses_a_count_that_only_just_cannot_fit_three_columns():
    # Review D1: the guard compares against three bytes per entry (one
    # each for the tile-ID delta, run_length and length columns this
    # function walks -- its own comment already said so), not one. 100
    # entries need >= 300 bytes; this gives 250, enough to satisfy the old
    # (wrong) 1x check and start walking, but not enough to actually
    # finish -- it must be rejected up front with this exact message,
    # never reaching the "runs past the end" error a partial walk would
    # hit instead.
    buf = io.BytesIO()
    write_varint(buf, 100)
    buf.write(b"\x00" * 250)
    with pytest.raises(PmtilesError, match="entry count exceeds the bytes available"):
        max_leaf_directory_length(buf.getvalue(), _header_with_compression("none"))


def test_max_leaf_directory_length_accepts_a_count_that_exactly_fits_three_columns():
    buf = io.BytesIO()
    write_varint(buf, 100)
    buf.write(b"\x00" * 300)  # exactly 3 bytes/entry: tile-ID, run_length, length
    # Must not raise: this is the boundary's accepting side.
    max_leaf_directory_length(buf.getvalue(), _header_with_compression("none"))


def test_max_leaf_directory_length_refuses_a_varint_that_runs_past_the_end_of_the_data():
    data = bytes([0x80])  # continuation bit set, then nothing
    with pytest.raises(PmtilesError, match="runs past the end"):
        max_leaf_directory_length(data, _header_with_compression("none"))


def test_max_leaf_directory_length_refuses_a_varint_longer_than_10_bytes():
    data = bytes([0x80] * 10)  # 10 continuation bytes, never terminates
    with pytest.raises(PmtilesError, match="longer than 10 bytes"):
        max_leaf_directory_length(data, _header_with_compression("none"))


def test_max_leaf_directory_length_refuses_a_varint_above_2_64_minus_1():
    # 9 continuation bytes of all-ones payload, then a 10th (terminating)
    # byte whose contribution alone (2 << 63) already exceeds 2**64 - 1.
    data = bytes([0xFF] * 9 + [0x02])
    with pytest.raises(PmtilesError, match=r"exceeds 2\*\*64 - 1"):
        max_leaf_directory_length(data, _header_with_compression("none"))


def test_max_gateway_read_bytes_is_8_mebibytes():
    assert MAX_GATEWAY_READ_BYTES == 8 * 1024 * 1024


def test_max_root_directory_decompressed_bytes_is_4_mebibytes():
    assert MAX_ROOT_DIRECTORY_DECOMPRESSED_BYTES == 4 * 1024 * 1024
