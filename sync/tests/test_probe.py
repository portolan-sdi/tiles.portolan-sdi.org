"""Unit tests for HTTP probing (``probe.py``), against ``httpx.MockTransport``.

No real network access (global-constraints.md): every test below builds its
own in-memory archive and transport.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from _pmtiles_fixtures import build_archive
from pmtiles.tile import TileType

from portolan_tiles_sync import probe, sourcecoop
from portolan_tiles_sync.probe import (
    FRESHNESS_CHANGED,
    FRESHNESS_INCONCLUSIVE,
    FRESHNESS_UNCHANGED,
    FreshnessItem,
    Limiter,
    ProbeOutcome,
    check_freshness,
    compare_freshness,
    needs_probe,
    probe_archive,
    probe_many,
    probe_tileset,
    probe_with_freshness_checks,
)

ARCHIVE_URL = "https://example.com/a.pmtiles"


def _range_bounds(request: httpx.Request, total: int) -> tuple[int, int]:
    range_header = request.headers.get("Range", "")
    assert range_header.startswith("bytes=")
    start_s, end_s = range_header[len("bytes=") :].split("-")
    start = int(start_s)
    end = min(int(end_s), total - 1)
    return start, end


def make_range_server(
    blob: bytes, *, etag: str = '"etag-1"', last_modified: str = "Mon, 01 Jan 2026 00:00:00 GMT"
):
    """A transport handler that honours Range requests like a static file host."""

    def handler(request: httpx.Request) -> httpx.Response:
        start, end = _range_bounds(request, len(blob))
        chunk = blob[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{len(blob)}",
                "ETag": etag,
                "Last-Modified": last_modified,
            },
        )

    return handler


def make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class _CountingAsyncStream(httpx.AsyncByteStream):
    """An ``AsyncByteStream`` that records how many chunks were actually
    iterated, so a test can prove a response body was never read."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.iterations = 0

    async def __aiter__(self):
        for chunk in self._chunks:
            self.iterations += 1
            yield chunk

    async def aclose(self) -> None:
        pass


def _minimal_root_bytes() -> bytes:
    """Five raw (uncompressed) bytes: a real, decodable PMTiles v3 root
    directory with one ordinary tile entry (``run_length`` 1, so it is never
    a leaf pointer) -- just enough for task-15's new root-directory checks
    in ``probe_archive`` to pass through untriggered.
    """
    import io

    from pmtiles.tile import write_varint

    buf = io.BytesIO()
    write_varint(buf, 1)  # n = 1 entry
    write_varint(buf, 0)  # tile_id delta
    write_varint(buf, 1)  # run_length
    write_varint(buf, 1)  # length
    write_varint(buf, 1)  # offset + 1 (offset = 0)
    return buf.getvalue()


#: Header (127 bytes) + ``_minimal_root_bytes()``: where a hand-crafted
#: archive's real body (metadata, padding, ...) starts.
_HEADER_AND_ROOT_LENGTH = 127 + len(_minimal_root_bytes())


def _craft_header_bytes(*, metadata_offset: int, metadata_length: int) -> bytes:
    """A hand-built PMTiles header plus a minimal real root directory
    (task-15: ``probe_archive`` now checks the root directory before ever
    looking at metadata, so every hand-crafted archive needs one).

    Byte layout mirrors pmtiles.py's parser (itself ported from the reference
    module); this is a test-only construction, not production code.
    """
    import struct

    header = bytearray(127)
    header[0:7] = b"PMTiles"
    header[7] = 3
    struct.pack_into("<Q", header, 8, 127)  # root_offset
    struct.pack_into("<Q", header, 16, len(_minimal_root_bytes()))  # root_length
    struct.pack_into("<Q", header, 24, metadata_offset)
    struct.pack_into("<Q", header, 32, metadata_length)
    header[96] = 1  # clustered
    header[97] = 1  # internal_compression = none
    header[98] = 1  # tile_compression = none
    header[99] = 1  # tile_type = mvt
    header[100] = 0  # min_zoom
    header[101] = 5  # max_zoom
    struct.pack_into("<iiii", header, 102, -100000000, -200000000, 300000000, 400000000)
    header[118] = 2
    struct.pack_into("<ii", header, 119, 50000000, 60000000)
    return bytes(header) + _minimal_root_bytes()


# --- probe_archive: success --------------------------------------------------


def test_probe_archive_success_captures_header_etag_last_modified_size():
    archive = build_archive(
        tile_type=TileType.MVT,
        metadata={"vector_layers": [{"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 5}]},
    )
    client = make_client(make_range_server(archive, etag='"abc123"'))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.fail_reason is None
    assert outcome.accept_ranges is True
    assert outcome.etag == '"abc123"'
    assert outcome.last_modified == "Mon, 01 Jan 2026 00:00:00 GMT"
    assert outcome.size == len(archive)
    assert outcome.header.tile_type == "mvt"
    assert outcome.vector_layers == [{"id": "roads", "fields": {}, "minzoom": 0, "maxzoom": 5}]
    assert outcome.vector_layers_dropped == 0
    assert len(outcome.version) == 12


# --- fix round 1: URL safety at the single archive-fetch choke point -----------


def test_probe_archive_fails_on_an_unsafe_url_without_ever_requesting_it():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never be requested: the URL is unsafe")

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_archive(client, "http://example.com/a.pmtiles", limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "unsafe" in outcome.fail_reason.lower()


def test_probe_archive_fails_when_the_url_resolves_to_a_private_address():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never be requested: resolution is private")

    client = make_client(handler)

    async def private_resolver(_hostname: str) -> list[str]:
        return ["10.0.0.5"]

    async def run():
        async with client:
            return await probe_archive(
                client, ARCHIVE_URL, limiter=Limiter(), resolver=private_resolver
            )

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "unsafe" in outcome.fail_reason.lower()


def test_probe_tileset_fails_on_an_unsafe_href_without_ever_requesting_it():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never be requested: the URL is unsafe")

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(client, "http://example.com/a.pmtiles", limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "unsafe" in outcome.fail_reason.lower()


def test_probe_many_rejects_an_unsafe_url():
    client = make_client(lambda request: (_ for _ in ()).throw(AssertionError("no request")))

    async def run():
        async with client:
            return await probe_many(client, ["http://example.com/a.pmtiles"], deadline_seconds=5.0)

    outcomes = asyncio.run(run())
    assert outcomes["http://example.com/a.pmtiles"].ok is False


def test_probe_archive_bounds_vector_layers_and_counts_what_was_dropped():
    # review fix round 3, item 1b (probe boundary): vector_layers parsed
    # from archive metadata is rebuilt through sanitize.bounded_vector_layers
    # before being stored on the outcome, so a hostile metadata document
    # (a 50,000-character layer id, a non-object entry) never reaches the
    # manifest unbounded; the drop count becomes vector_layers_dropped, a
    # probe *note*, not a failure.
    archive = build_archive(
        tile_type=TileType.MVT,
        metadata={"vector_layers": [{"id": "x" * 50_000}, "not an object", {"id": "ok"}]},
    )
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert len(outcome.vector_layers) == 2
    assert len(outcome.vector_layers[0]["id"]) == 500
    assert outcome.vector_layers[1] == {"id": "ok"}
    assert outcome.vector_layers_dropped == 1


def test_probe_archive_fails_on_200_without_reading_the_body():
    # A 200 to a ranged request means the host ignored Range: it is unusable
    # (the gateway only ever reads archives by range), so the probe must
    # fail *and* must never download the body to find that out.
    archive = build_archive(tile_type=TileType.PNG)
    stream = _CountingAsyncStream([archive])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Length": str(len(archive))}, stream=stream)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "range" in outcome.fail_reason.lower()
    assert outcome.header is None
    assert stream.iterations == 0


def test_probe_archive_fails_on_redirect_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.com/elsewhere"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "302" in outcome.fail_reason


def test_probe_archive_fails_on_redirect_even_if_the_client_allows_them():
    # Fix round 2, item 3: _stream_one must pin follow_redirects=False on
    # the request itself, never relying on how the caller's client
    # happens to be configured.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.com/elsewhere"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "302" in outcome.fail_reason


def test_probe_archive_fails_when_response_body_exceeds_the_requested_length():
    # 20 chunks of 2000 bytes (40000 total) against a cap of 16384: a correct
    # implementation must abort partway through, not read every chunk.
    chunk_count = 20
    chunk_size = 2000
    chunks = [b"x" * chunk_size for _ in range(chunk_count)]
    total = chunk_size * chunk_count
    stream = _CountingAsyncStream(chunks)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206, headers={"Content-Range": f"bytes 0-{total - 1}/{total}"}, stream=stream
        )

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason is not None
    # Must give up well before reading the whole oversized body.
    assert stream.iterations < chunk_count


def test_probe_archive_fails_when_declared_metadata_length_exceeds_the_cap():
    oversized = probe.MAX_METADATA_LENGTH + 1
    archive = _craft_header_bytes(metadata_offset=127, metadata_length=oversized)
    calls: list[tuple[int, int]] = []
    inner = make_range_server(archive)

    def counting_handler(request: httpx.Request) -> httpx.Response:
        calls.append(_range_bounds(request, len(archive)))
        return inner(request)

    client = make_client(counting_handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "metadata" in outcome.fail_reason
    # Refused up front: no second request for the oversized metadata.
    assert len(calls) == 1


def test_probe_archive_fetches_metadata_beyond_the_first_read():
    metadata_json = b'{"vector_layers": [{"id": "x", "fields": {}, "minzoom": 0, "maxzoom": 1}]}'
    metadata_offset = probe.INITIAL_RANGE_LENGTH + 500
    archive = _craft_archive_with_distant_metadata(metadata_offset, metadata_json)
    client = make_client(make_range_server(archive))

    calls: list[tuple[int, int]] = []
    inner_handler = make_range_server(archive)

    def counting_handler(request: httpx.Request) -> httpx.Response:
        calls.append(_range_bounds(request, len(archive)))
        return inner_handler(request)

    client = make_client(counting_handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.vector_layers == [{"id": "x", "fields": {}, "minzoom": 0, "maxzoom": 1}]
    assert len(calls) == 2
    assert calls[1][0] == metadata_offset


def _craft_archive_with_distant_metadata(metadata_offset: int, metadata_json: bytes) -> bytes:
    """A hand-built header whose metadata sits past the first 16384-byte read."""
    header = _craft_header_bytes(
        metadata_offset=metadata_offset, metadata_length=len(metadata_json)
    )
    padding = b"\x00" * (metadata_offset - len(header))
    return header + padding + metadata_json


# --- probe_archive: failures -------------------------------------------------


def test_probe_archive_fails_clearly_on_unsupported_tile_type():
    archive = build_archive(tile_type=TileType.UNKNOWN)
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "tile type" in outcome.fail_reason
    assert outcome.header is None


def test_probe_archive_fails_clearly_on_header_zoom_range_outside_0_30():
    # Shared by the vector-tileset and basemap probe paths (both call
    # probe_archive): a header byte the publisher controls (contracts.md
    # §7) must never reach a build record unvalidated (review C2).
    archive = bytearray(build_archive())
    archive[100] = 0
    archive[101] = 31
    client = make_client(make_range_server(bytes(archive)))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "header zoom range 0-31 is outside 0-30" in outcome.fail_reason
    assert outcome.header is None


def test_probe_archive_fails_on_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout")

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason is not None
    assert outcome.header is None


# --- retries ------------------------------------------------------------------


def test_probe_archive_retries_on_503_then_succeeds():
    archive = build_archive()
    inner = make_range_server(archive)
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(503, headers={"Retry-After": "0"})
        return inner(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert attempts["n"] == 3


def test_probe_archive_gives_up_after_exhausting_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": "0"})

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "503" in outcome.fail_reason


def test_retry_after_is_capped_at_30_seconds():
    response = httpx.Response(503, headers={"Retry-After": "9999"})
    assert probe._retry_delay(response) == 30.0


def test_retry_after_missing_uses_a_short_default():
    response = httpx.Response(503)
    assert probe._retry_delay(response) == 1.0


# --- deadline -----------------------------------------------------------------


def test_probe_many_marks_unfinished_probes_failed_when_deadline_already_passed():
    archive = build_archive()
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_many(client, [ARCHIVE_URL], deadline_seconds=0.0)

    results = asyncio.run(run())
    outcome = results[ARCHIVE_URL]
    assert outcome.ok is False
    assert outcome.fail_reason == "probe deadline exceeded"


def test_probe_many_cancels_a_probe_that_outlives_the_deadline():
    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return httpx.Response(200, content=b"irrelevant")

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))

    async def run():
        async with client:
            return await probe_many(client, [ARCHIVE_URL], deadline_seconds=0.05)

    results = asyncio.run(run())
    outcome = results[ARCHIVE_URL]
    assert outcome.ok is False
    assert outcome.fail_reason == "probe deadline exceeded"


def test_probe_many_survives_an_unexpected_exception_from_one_probe(monkeypatch):
    archive = build_archive()
    client = make_client(make_range_server(archive))
    bad_url = "https://example.com/bad.pmtiles"

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(probe, "probe_tileset", boom)

    async def run():
        async with client:
            return await probe_many(client, [bad_url], deadline_seconds=5.0)

    results = asyncio.run(run())
    outcome = results[bad_url]
    assert outcome.ok is False
    assert "boom" in outcome.fail_reason


def test_probe_many_continues_after_one_url_raises(monkeypatch):
    archive = build_archive()
    client = make_client(make_range_server(archive))

    real_probe_tileset = probe.probe_tileset

    async def flaky(client_arg, url, *, limiter, resolver=None, mirror_lookup=None):
        if url == "https://example.com/bad.pmtiles":
            raise RuntimeError("boom")
        return await real_probe_tileset(
            client_arg, url, limiter=limiter, resolver=resolver, mirror_lookup=mirror_lookup
        )

    monkeypatch.setattr(probe, "probe_tileset", flaky)

    async def run():
        async with client:
            return await probe_many(
                client,
                ["https://example.com/bad.pmtiles", ARCHIVE_URL],
                deadline_seconds=5.0,
            )

    results = asyncio.run(run())
    assert results["https://example.com/bad.pmtiles"].ok is False
    assert results[ARCHIVE_URL].ok is True


# --- metadata parsing robustness: a malformed archive must not crash -----------


def test_probe_archive_fails_cleanly_on_malformed_metadata_json():
    bad_metadata = b"{not valid json"
    metadata_offset = _HEADER_AND_ROOT_LENGTH
    archive = _craft_header_bytes(
        metadata_offset=metadata_offset, metadata_length=len(bad_metadata)
    )
    archive += bad_metadata
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason is not None


# --- concurrency limits --------------------------------------------------------


def test_limiter_respects_per_host_concurrency():
    max_seen = {"value": 0}
    current = {"value": 0}
    lock = asyncio.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        async with lock:
            current["value"] += 1
            max_seen["value"] = max(max_seen["value"], current["value"])
        await asyncio.sleep(0.01)
        async with lock:
            current["value"] -= 1
        return httpx.Response(200, content=b"x" * 10)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    limiter = Limiter(per_host=2, overall=64)

    async def run():
        async with client:
            urls = (f"https://example.com/{i}.pmtiles" for i in range(6))
            await asyncio.gather(*(probe_archive(client, url, limiter=limiter) for url in urls))

    asyncio.run(run())
    assert max_seen["value"] <= 2


def test_limiter_acquire_handles_a_malformed_url_without_raising():
    # Fix round 2, item 3: Limiter.acquire's urlsplit(url).netloc must never
    # crash the prober on a malformed archive URL (e.g. bad IPv6 brackets).
    limiter = Limiter()

    async def run():
        async with limiter.acquire("http://[bad"):
            return "entered"

    assert asyncio.run(run()) == "entered"


# --- read_url: Source Cooperative rewrite -------------------------------------


def test_source_coop_rewrite_builds_the_s3_url():
    assert probe.source_coop_rewrite("https://data.source.coop/someone/thing/file.pmtiles") == (
        "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/"
        "someone/thing/file.pmtiles"
    )


def test_source_coop_rewrite_returns_none_for_other_publishers():
    assert probe.source_coop_rewrite("https://example.com/a.pmtiles") is None


def test_probe_tileset_prefers_s3_url_when_header_bytes_match():
    archive = build_archive()
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    s3_url = probe.source_coop_rewrite(href)

    def handler(request: httpx.Request) -> httpx.Response:
        return make_range_server(archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(client, href, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == s3_url
    assert outcome.href == href


def test_probe_tileset_falls_back_to_publisher_url_when_s3_header_differs():
    publisher_archive = build_archive(tile_type=TileType.MVT)
    s3_archive = build_archive(tile_type=TileType.PNG)  # different header bytes
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    s3_url = probe.source_coop_rewrite(href)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == s3_url or str(request.url).startswith(s3_url):
            return make_range_server(s3_archive)(request)
        return make_range_server(publisher_archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(client, href, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == href


def test_probe_tileset_falls_back_when_s3_candidate_errors():
    archive = build_archive()
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    s3_url = probe.source_coop_rewrite(href)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(s3_url):
            return httpx.Response(404)
        return make_range_server(archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(client, href, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == href


def test_probe_tileset_does_not_rewrite_non_source_coop_urls():
    archive = build_archive()
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_tileset(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.read_url == ARCHIVE_URL
    assert outcome.source_coop_kind is None


def test_probe_tileset_without_mirror_lookup_classifies_legacy_guess():
    archive = build_archive()
    href = "https://data.source.coop/someone/thing/file.pmtiles"

    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_tileset(client, href, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.read_url == probe.source_coop_rewrite(href)
    assert outcome.source_coop_kind == "legacy_guess"


def test_probe_tileset_without_mirror_lookup_classifies_proxy_when_nothing_matches():
    publisher_archive = build_archive(tile_type=TileType.MVT)
    s3_archive = build_archive(tile_type=TileType.PNG)
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    s3_url = probe.source_coop_rewrite(href)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(s3_url):
            return make_range_server(s3_archive)(request)
        return make_range_server(publisher_archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(client, href, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.read_url == href
    assert outcome.source_coop_kind == "proxy"


# --- read_url: mirror_lookup-driven candidates --------------------------------


class _FakeMirrorLookup:
    """A ``sourcecoop.SourceCoopLookup``-shaped fake: ``candidates(href)``
    returns a fixed, caller-given list, no network at all."""

    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self._mapping = mapping
        self.calls: list[str] = []

    async def candidates(self, href: str) -> list[str]:
        self.calls.append(href)
        return self._mapping.get(href, [])


def test_probe_tileset_prefers_the_api_candidate_over_the_legacy_guess():
    archive = build_archive()
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    api_url = "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/thing.pmtiles"
    legacy_url = probe.source_coop_rewrite(href)
    mirror_lookup = _FakeMirrorLookup({href: [api_url, legacy_url]})

    def handler(request: httpx.Request) -> httpx.Response:
        return make_range_server(archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(
                client, href, limiter=Limiter(), mirror_lookup=mirror_lookup
            )

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == api_url
    assert outcome.source_coop_kind == "api"
    assert mirror_lookup.calls == [href]


def test_probe_tileset_falls_through_to_legacy_guess_when_api_candidate_header_mismatches():
    publisher_archive = build_archive(tile_type=TileType.MVT)
    api_archive = build_archive(tile_type=TileType.PNG)  # different header bytes
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    api_url = "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/thing.pmtiles"
    legacy_url = probe.source_coop_rewrite(href)
    mirror_lookup = _FakeMirrorLookup({href: [api_url, legacy_url]})

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(api_url):
            return make_range_server(api_archive)(request)
        if url.startswith(legacy_url):
            return make_range_server(publisher_archive)(request)
        return make_range_server(publisher_archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(
                client, href, limiter=Limiter(), mirror_lookup=mirror_lookup
            )

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == legacy_url
    assert outcome.source_coop_kind == "legacy_guess"


def test_probe_tileset_falls_through_every_candidate_to_the_proxy():
    publisher_archive = build_archive(tile_type=TileType.MVT)
    mismatching_archive = build_archive(tile_type=TileType.PNG)
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    api_url = "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/thing.pmtiles"
    legacy_url = probe.source_coop_rewrite(href)
    mirror_lookup = _FakeMirrorLookup({href: [api_url, legacy_url]})

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(api_url) or url.startswith(legacy_url):
            return make_range_server(mismatching_archive)(request)
        return make_range_server(publisher_archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(
                client, href, limiter=Limiter(), mirror_lookup=mirror_lookup
            )

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == href
    assert outcome.source_coop_kind == "proxy"


def test_probe_tileset_falls_back_to_legacy_guess_when_candidate_request_errors():
    archive = build_archive()
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    api_url = "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/thing.pmtiles"
    legacy_url = probe.source_coop_rewrite(href)
    mirror_lookup = _FakeMirrorLookup({href: [api_url, legacy_url]})

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(api_url):
            return httpx.Response(404)
        return make_range_server(archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(
                client, href, limiter=Limiter(), mirror_lookup=mirror_lookup
            )

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == legacy_url
    assert outcome.source_coop_kind == "legacy_guess"


def test_probe_tileset_with_mirror_lookup_unavailable_behaves_exactly_as_without_one():
    # Task brief: "a build with the lookup unavailable must behave exactly
    # as today" -- passing mirror_lookup=None (the default) must be
    # indistinguishable from never having passed the parameter at all.
    archive = build_archive()
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_tileset(client, href, limiter=Limiter(), mirror_lookup=None)

    outcome = asyncio.run(run())
    assert outcome.read_url == probe.source_coop_rewrite(href)
    assert outcome.source_coop_kind == "legacy_guess"


def test_probe_tileset_skips_an_api_candidate_urlsafety_itself_refuses():
    # Defense in depth (task brief: "every candidate must also pass the
    # package's existing URL-safety rules before it is fetched"): a prefix
    # containing a raw space isn't caught by sourcecoop.py's own prefix
    # checks (only `..`, a leading `/`, backslashes, control characters,
    # `?`/`#`), but the resulting URL has whitespace in it, which
    # urlsafety.unsafe_url_reasons refuses outright -- _fetch_range raises
    # _UnsafeUrl for it, and probe_tileset must fall through to the legacy
    # guess rather than ever actually requesting it.
    archive = build_archive()
    href = "https://data.source.coop/fieldmaps/international/file.pmtiles"
    legacy_url = probe.source_coop_rewrite(href)

    connections = [
        {
            "data_connection_id": "conn-1",
            "details": {
                "provider": "s3",
                "bucket": "eu-central-1.opendata.source.coop",
                "base_prefix": "",
                "region": "eu-central-1",
            },
        }
    ]
    product_doc = {
        "metadata": {
            "primary_mirror": "m1",
            "mirrors": {
                "m1": {
                    "connection_id": "conn-1",
                    "is_primary": True,
                    "prefix": "fieldmaps international/",  # raw space
                }
            },
        }
    }
    requested_api_candidates: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://source.coop/api/v1/data-connections":
            return httpx.Response(200, json=connections)
        if url == "https://source.coop/api/v1/products/fieldmaps/international":
            return httpx.Response(200, json=product_doc)
        if "eu-central-1.opendata.source.coop" in url:
            requested_api_candidates.append(url)
            raise AssertionError("must never be requested: urlsafety must refuse it first")
        return make_range_server(archive)(request)

    client = make_client(handler)
    mirror_lookup = sourcecoop.SourceCoopLookup(client)

    async def run():
        async with client:
            return await probe_tileset(
                client, href, limiter=Limiter(), mirror_lookup=mirror_lookup
            )

    outcome = asyncio.run(run())
    assert requested_api_candidates == []
    assert outcome.ok is True
    assert outcome.read_url == legacy_url
    assert outcome.source_coop_kind == "legacy_guess"


def test_probe_tileset_a_previously_direct_url_that_stops_matching_falls_back_to_a_working_url():
    # Task brief item 3: if a direct URL chosen earlier later stops
    # matching, the probe must still end at a working read_url (the proxy
    # href, which always serves -- that's what probe_archive just verified).
    publisher_archive = build_archive(tile_type=TileType.MVT)
    stale_archive = build_archive(tile_type=TileType.PNG)
    href = "https://data.source.coop/someone/thing/file.pmtiles"
    previously_chosen_api_url = (
        "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/thing.pmtiles"
    )
    legacy_url = probe.source_coop_rewrite(href)
    mirror_lookup = _FakeMirrorLookup({href: [previously_chosen_api_url, legacy_url]})

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(previously_chosen_api_url) or url.startswith(legacy_url):
            return make_range_server(stale_archive)(request)
        return make_range_server(publisher_archive)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_tileset(
                client, href, limiter=Limiter(), mirror_lookup=mirror_lookup
            )

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.read_url == href
    assert outcome.source_coop_kind == "proxy"


# --- source_coop build summary (task brief item 4) ---------------------------


def _outcome(*, read_url: str, source_coop_kind: str | None, ok: bool = True) -> ProbeOutcome:
    return ProbeOutcome(
        href=read_url,
        read_url=read_url,
        ok=ok,
        status_code=206 if ok else None,
        accept_ranges=True,
        etag=None,
        last_modified=None,
        size=None,
        header=None,
        version="abc",
        vector_layers=None,
        fail_reason=None if ok else "boom",
        source_coop_kind=source_coop_kind,
    )


def test_summarize_source_coop_outcomes_counts_each_kind():
    outcomes = {
        "a": _outcome(read_url="https://s3.eu-central-1.amazonaws.com/x/a", source_coop_kind="api"),
        "b": _outcome(read_url="https://s3.eu-central-1.amazonaws.com/x/b", source_coop_kind="api"),
        "c": _outcome(
            read_url="https://s3.us-west-2.amazonaws.com/x/c", source_coop_kind="legacy_guess"
        ),
        "d": _outcome(read_url="https://data.source.coop/x/d", source_coop_kind="proxy"),
        "e": _outcome(read_url="https://example.com/e", source_coop_kind=None),
    }
    summary = probe.summarize_source_coop_outcomes(outcomes, lookup_failures=7)
    assert summary == probe.SourceCoopSummary(api=2, legacy_guess=1, proxy=1, lookup_failures=7)


def test_summarize_source_coop_outcomes_ignores_failed_probes():
    outcomes = {
        "a": _outcome(read_url="https://data.source.coop/x/a", source_coop_kind=None, ok=False)
    }
    summary = probe.summarize_source_coop_outcomes(outcomes, lookup_failures=0)
    assert summary == probe.SourceCoopSummary()


def test_summarize_source_coop_outcomes_empty():
    assert probe.summarize_source_coop_outcomes({}, lookup_failures=0) == probe.SourceCoopSummary()


# --- incremental 7-day rule ----------------------------------------------------


def test_needs_probe_true_when_full_probe_requested():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    assert needs_probe(
        previous_status="ok", previous_last_probed=now.isoformat(), now=now, full_probe=True
    )


def test_needs_probe_false_when_ok_and_recently_probed():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    recent = (now - timedelta(days=1)).isoformat()
    assert not needs_probe(
        previous_status="ok", previous_last_probed=recent, now=now, full_probe=False
    )


def test_needs_probe_true_at_exactly_seven_days():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    seven_days_ago = (now - timedelta(days=7)).isoformat()
    assert needs_probe(
        previous_status="ok", previous_last_probed=seven_days_ago, now=now, full_probe=False
    )


def test_needs_probe_true_when_previous_status_not_ok():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    recent = (now - timedelta(hours=1)).isoformat()
    assert needs_probe(
        previous_status="degraded", previous_last_probed=recent, now=now, full_probe=False
    )


def test_needs_probe_true_when_there_is_no_previous_record():
    now = datetime(2026, 11, 25, tzinfo=UTC)
    assert needs_probe(previous_status=None, previous_last_probed=None, now=now, full_probe=False)


# --- freshness checks (stale-archive brief): compare_freshness, a pure table --

_LM1 = "Mon, 01 Jan 2026 00:00:00 GMT"
_LM2 = "Tue, 02 Jan 2026 00:00:00 GMT"

#: (stored_etag, stored_last_modified, stored_size,
#:  head_etag, head_last_modified, head_size, expected)
_FRESHNESS_TABLE = [
    # Each validator alone, equal.
    ('"a"', None, None, '"a"', None, None, FRESHNESS_UNCHANGED),
    (None, _LM1, None, None, _LM1, None, FRESHNESS_UNCHANGED),
    (None, None, 100, None, None, 100, FRESHNESS_UNCHANGED),
    # Each validator alone, different.
    ('"a"', None, None, '"b"', None, None, FRESHNESS_CHANGED),
    (None, _LM1, None, None, _LM2, None, FRESHNESS_CHANGED),
    (None, None, 100, None, None, 200, FRESHNESS_CHANGED),
    # Mixed: ETag equal but size different -> changed (any differing
    # comparable pair wins, even with another pair still agreeing).
    ('"a"', None, 100, '"a"', None, 200, FRESHNESS_CHANGED),
    # All three equal -> unchanged.
    ('"a"', _LM1, 100, '"a"', _LM1, 100, FRESHNESS_UNCHANGED),
    # No validator comparable at all (nothing stored, nothing read).
    (None, None, None, None, None, None, FRESHNESS_INCONCLUSIVE),
    # Stored record missing fields, but the HEAD had validators: still
    # nothing comparable.
    (None, None, None, '"a"', _LM1, 100, FRESHNESS_INCONCLUSIVE),
    # The reverse: stored had validators, the HEAD had none.
    ('"a"', _LM1, 100, None, None, None, FRESHNESS_INCONCLUSIVE),
    # Weak vs strong ETag: exact string comparison, no normalization --
    # a flip between them reads as changed.
    ('"a"', None, None, 'W/"a"', None, None, FRESHNESS_CHANGED),
]


@pytest.mark.parametrize(
    (
        "stored_etag",
        "stored_last_modified",
        "stored_size",
        "head_etag",
        "head_last_modified",
        "head_size",
        "expected",
    ),
    _FRESHNESS_TABLE,
)
def test_compare_freshness_table(
    stored_etag,
    stored_last_modified,
    stored_size,
    head_etag,
    head_last_modified,
    head_size,
    expected,
):
    assert (
        compare_freshness(
            stored_etag=stored_etag,
            stored_last_modified=stored_last_modified,
            stored_size=stored_size,
            head_etag=head_etag,
            head_last_modified=head_last_modified,
            head_size=head_size,
        )
        == expected
    )


# --- freshness checks: header bounding helpers ------------------------------


def test_bounded_validator_header_passes_through_an_ordinary_value():
    assert probe._bounded_validator_header('"etag-1"') == '"etag-1"'


def test_bounded_validator_header_is_none_for_an_absurdly_long_value():
    huge = "x" * (probe.MAX_VALIDATOR_HEADER_LENGTH + 1)
    assert probe._bounded_validator_header(huge) is None


def test_bounded_validator_header_is_none_for_missing_value():
    assert probe._bounded_validator_header(None) is None


def test_head_content_length_parses_a_non_negative_integer():
    response = probe._RangeResponse(
        status_code=200, headers=httpx.Headers({"Content-Length": "1234"}), content=b""
    )
    assert probe._head_content_length(response) == 1234


@pytest.mark.parametrize("value", ["-1", "1.5", "abc", "", "1e3"])
def test_head_content_length_is_none_for_anything_not_a_non_negative_integer(value):
    response = probe._RangeResponse(
        status_code=200, headers=httpx.Headers({"Content-Length": value}), content=b""
    )
    assert probe._head_content_length(response) is None


def test_head_content_length_is_none_when_absent():
    response = probe._RangeResponse(status_code=200, headers=httpx.Headers({}), content=b"")
    assert probe._head_content_length(response) is None


# --- freshness checks: check_freshness (one HEAD, end to end) ---------------


def make_head_server(
    *,
    status_code: int = 200,
    etag: str | None = '"etag-1"',
    last_modified: str | None = "Mon, 01 Jan 2026 00:00:00 GMT",
    content_length: str | None = None,
):
    """A transport handler for a bare ``HEAD`` -- no Range, no body."""

    def handler(request: httpx.Request) -> httpx.Response:
        headers: dict[str, str] = {}
        if etag is not None:
            headers["ETag"] = etag
        if last_modified is not None:
            headers["Last-Modified"] = last_modified
        if content_length is not None:
            headers["Content-Length"] = content_length
        return httpx.Response(status_code, headers=headers)

    return handler


def test_check_freshness_unchanged_when_head_validators_match_stored():
    client = make_client(make_head_server(etag='"same"'))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"same"',
                stored_last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_UNCHANGED


def test_check_freshness_changed_when_head_etag_differs():
    client = make_client(make_head_server(etag='"new-etag"'))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"old-etag"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_CHANGED


def test_check_freshness_inconclusive_when_host_sends_no_validators():
    client = make_client(make_head_server(etag=None, last_modified=None, content_length=None))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"old-etag"',
                stored_last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                stored_size=123,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_INCONCLUSIVE


def test_check_freshness_inconclusive_on_405():
    client = make_client(make_head_server(status_code=405))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"old-etag"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_INCONCLUSIVE


def test_check_freshness_inconclusive_on_403():
    client = make_client(make_head_server(status_code=403))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"old-etag"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_INCONCLUSIVE


def test_check_freshness_inconclusive_on_redirect_even_if_the_client_allows_them():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.com/elsewhere"})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"old-etag"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_INCONCLUSIVE


def test_check_freshness_inconclusive_on_request_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"old-etag"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_INCONCLUSIVE


def test_check_freshness_inconclusive_on_an_unsafe_url_without_ever_requesting_it():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await check_freshness(
                client,
                "https://127.0.0.1/a.pmtiles",
                stored_etag='"old-etag"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_INCONCLUSIVE
    assert calls == []


def test_check_freshness_retries_a_503_then_succeeds():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "0"})
        return httpx.Response(200, headers={"ETag": '"same"'})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await check_freshness(
                client,
                ARCHIVE_URL,
                stored_etag='"same"',
                stored_last_modified=None,
                stored_size=None,
                limiter=Limiter(),
            )

    assert asyncio.run(run()) == FRESHNESS_UNCHANGED
    assert attempts["n"] == 2


# --- freshness checks: probe_with_freshness_checks (scheduling, deadline) --


def test_probe_with_freshness_checks_unchanged_archive_gets_no_full_probe():
    archive = build_archive()
    range_server = make_range_server(archive, etag='"same"')
    must_url = "https://example.com/must.pmtiles"
    fresh_url = "https://example.com/fresh.pmtiles"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            assert request.url == fresh_url  # never HEADs the must-probe url
            return httpx.Response(
                200, headers={"ETag": '"same"', "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT"}
            )
        assert request.url == must_url  # never a ranged GET for the fresh url
        return range_server(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[must_url],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"same"',
                        stored_last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                        stored_size=None,
                    )
                ],
                deadline_seconds=5.0,
            )

    outcomes, summary = asyncio.run(run())
    assert outcomes[must_url].ok is True
    assert fresh_url not in outcomes  # carried forward, never probed
    assert summary.unchanged == 1
    assert summary.changed == 0
    assert summary.inconclusive_or_failed == 0
    assert summary.not_completed == 0


def test_probe_with_freshness_checks_changed_archive_gets_a_full_probe():
    archive = build_archive()
    range_server = make_range_server(archive, etag='"new"')
    must_url = "https://example.com/must.pmtiles"
    fresh_url = "https://example.com/fresh.pmtiles"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"ETag": '"new"'})
        return range_server(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[must_url],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"old"',
                        stored_last_modified=None,
                        stored_size=None,
                    )
                ],
                deadline_seconds=5.0,
            )

    outcomes, summary = asyncio.run(run())
    assert outcomes[fresh_url].ok is True
    assert outcomes[fresh_url].etag == '"new"'
    assert summary.changed == 1


def test_probe_with_freshness_checks_runs_must_probe_phase_fully_before_any_check():
    archive = build_archive()
    range_server = make_range_server(archive, etag='"same"')
    call_order: list[str] = []
    must_url = "https://example.com/must.pmtiles"
    fresh_url = "https://example.com/fresh.pmtiles"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            call_order.append("HEAD")
            return httpx.Response(
                200, headers={"ETag": '"same"', "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT"}
            )
        call_order.append("GET")
        return range_server(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[must_url],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"same"',
                        stored_last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                        stored_size=None,
                    )
                ],
                deadline_seconds=5.0,
            )

    asyncio.run(run())
    # Every GET (the must-probe archive's header, then its metadata read)
    # happens before the one HEAD -- the must-probe phase is fully awaited
    # before the freshness-check phase ever starts, so a check can never
    # take a concurrency slot or wall-clock time away from an archive that
    # has to be probed regardless.
    assert "HEAD" in call_order
    assert call_order.index("HEAD") > call_order.index("GET")


def test_probe_with_freshness_checks_counts_not_run_when_must_probe_exhausts_the_deadline():
    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.0)
        return httpx.Response(200, content=b"irrelevant")

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
    must_url = "https://example.com/must.pmtiles"
    fresh_url = "https://example.com/fresh.pmtiles"

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[must_url],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"x"',
                        stored_last_modified=None,
                        stored_size=None,
                    )
                ],
                deadline_seconds=0.05,
            )

    outcomes, summary = asyncio.run(run())
    assert outcomes[must_url].ok is False
    assert outcomes[must_url].fail_reason == "probe deadline exceeded"
    assert fresh_url not in outcomes
    assert summary.not_completed == 1
    assert summary.unchanged == 0
    assert summary.changed == 0
    assert summary.inconclusive_or_failed == 0


def test_probe_with_freshness_checks_counts_not_run_when_the_check_itself_outlives_the_deadline():
    archive = build_archive()
    range_server = make_range_server(archive)
    must_url = "https://example.com/must.pmtiles"
    fresh_url = "https://example.com/fresh.pmtiles"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            await asyncio.sleep(1.0)
            return httpx.Response(200, headers={"ETag": '"same"'})
        return range_server(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[must_url],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"same"',
                        stored_last_modified=None,
                        stored_size=None,
                    )
                ],
                deadline_seconds=0.05,
            )

    outcomes, summary = asyncio.run(run())
    assert outcomes[must_url].ok is True
    assert fresh_url not in outcomes
    assert summary.not_completed == 1


def test_probe_with_freshness_checks_second_phase_deadline_drops_the_outcome():
    """Review fix round 1, I3: a CHANGED (or INCONCLUSIVE) archive's
    triggered re-probe can itself be cut off by the same shared deadline.
    That is scheduling pressure, not a probe result -- the outcome is
    dropped entirely (never ``ok=False`` in the returned mapping) and
    counted in ``not_completed``, never in ``changed``/
    ``inconclusive_or_failed``."""
    fresh_url = "https://example.com/fresh.pmtiles"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"ETag": '"new"'})  # differs -> CHANGED
        await asyncio.sleep(1.0)  # the reprobe GET: far longer than the deadline
        return httpx.Response(200, content=b"irrelevant")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"old"',
                        stored_last_modified=None,
                        stored_size=None,
                    )
                ],
                deadline_seconds=0.3,
            )

    outcomes, summary = asyncio.run(run())
    assert fresh_url not in outcomes
    assert summary.changed == 0
    assert summary.inconclusive_or_failed == 0
    assert summary.not_completed == 1


def test_probe_with_freshness_checks_second_phase_non_deadline_failure_still_counts_as_changed():
    """The other half of I3: a re-probe that fails for an ORDINARY reason
    (not the deadline) is kept and counted exactly as before -- only the
    deadline case moves into ``not_completed``."""
    fresh_url = "https://example.com/fresh.pmtiles"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"ETag": '"new"'})  # differs -> CHANGED
        return httpx.Response(500)  # retried, still 500: an ordinary probe failure

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def run():
        async with client:
            return await probe_with_freshness_checks(
                client,
                must_probe=[],
                freshness_candidates=[
                    FreshnessItem(
                        href=fresh_url,
                        stored_etag='"old"',
                        stored_last_modified=None,
                        stored_size=None,
                    )
                ],
                deadline_seconds=5.0,
            )

    outcomes, summary = asyncio.run(run())
    assert outcomes[fresh_url].ok is False
    assert outcomes[fresh_url].deadline_exceeded is False
    assert summary.changed == 1
    assert summary.not_completed == 0


def test_compare_freshness_duplicate_etag_header_is_not_unchanged_unless_it_really_matches():
    """Minor (review fix round 1): a HEAD response with a duplicated ETag
    header must never read as UNCHANGED unless a comparable validator
    genuinely equals the stored one. ``httpx.Headers`` combines a
    repeated header into one comma-joined string (RFC 9110 §5.3) --
    ``'"first", "second"'`` here -- rather than silently picking one, so
    it never happens to equal either individual value a well-behaved host
    would have stored, and the mismatch surfaces as CHANGED."""
    headers = httpx.Headers([("ETag", '"first"'), ("ETag", '"second"')])
    response = probe._RangeResponse(status_code=200, headers=headers, content=b"")
    head_etag = probe._bounded_validator_header(response.headers.get("ETag"))
    assert head_etag == '"first", "second"'

    for stored in ('"first"', '"second"'):
        assert (
            compare_freshness(
                stored_etag=stored,
                stored_last_modified=None,
                stored_size=None,
                head_etag=head_etag,
                head_last_modified=None,
                head_size=None,
            )
            == FRESHNESS_CHANGED
        )


# --- metadata that is a decompression bomb (review fix round 4, item 2) ----


def _bomb_archive() -> bytes:
    """A valid archive whose (tiny) gzipped metadata expands past the
    4 MiB decompressed limit."""
    return build_archive(metadata={"vector_layers": [{"id": "a" * (6 * 1024 * 1024)}]})


def test_probe_archive_fails_cleanly_on_metadata_that_expands_past_the_limit():
    archive = _bomb_archive()
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert "metadata larger than 4 MiB after decompression" in outcome.fail_reason


def test_probe_archive_does_not_allocate_for_the_hostile_metadata_size():
    import tracemalloc

    archive = _bomb_archive()
    client = make_client(make_range_server(archive))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    tracemalloc.start()
    try:
        outcome = asyncio.run(run())
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert outcome.ok is False
    assert peak < 32 * 1024 * 1024, f"peak was {peak} bytes"


def test_probe_many_completes_the_other_archives_despite_one_metadata_bomb():
    bomb = _bomb_archive()
    good = build_archive(metadata={"vector_layers": [{"id": "roads"}]})
    bomb_url = "https://example.com/bomb.pmtiles"
    good_url = "https://example.com/good.pmtiles"
    bodies = {bomb_url: bomb, good_url: good}

    def handler(request: httpx.Request) -> httpx.Response:
        blob = bodies[str(request.url)]
        return make_range_server(blob)(request)

    client = make_client(handler)

    async def run():
        async with client:
            return await probe_many(client, [bomb_url, good_url], limiter=Limiter())

    results = asyncio.run(run())
    assert results[bomb_url].ok is False
    assert "after decompression" in results[bomb_url].fail_reason
    assert results[good_url].ok is True
    assert results[good_url].vector_layers == [{"id": "roads"}]


def test_compressed_metadata_cap_is_one_mebibyte():
    # review fix round 4, item 2: lowered from 8 MiB. A metadata document
    # this job can use never approaches even this, and a host that claims
    # more is refused before the second ranged GET is made at all.
    assert probe.MAX_METADATA_LENGTH == 1024 * 1024


# --- probe failure messages always name the exception type (task-13 F2) -------


def test_probe_failure_names_the_exception_type_when_it_has_no_message():
    """httpx raises several transport errors with an empty ``str()``, which
    made a probe failure read ``request error: `` and tell an operator
    nothing (three of 5,013 archives failed that way in task-13's
    full-registry run, all transiently)."""

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("")

    async def run():
        async with make_client(handler) as client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == "request error: ReadError"


def test_probe_failure_keeps_the_message_when_there_is_one():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name or service not known")

    async def run():
        async with make_client(handler) as client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.fail_reason == "request error: ConnectError: name or service not known"


# --- task-15: the gateway's leaf-directory single-read limit ------------------
#
# The gateway reads a leaf directory in one read of exactly its pointer's
# `length` bytes (contracts.md §4); anything over MAX_GATEWAY_READ_BYTES
# can never be served, so the probe must catch it from what it already
# downloads (the first INITIAL_RANGE_LENGTH bytes) rather than advertise an
# archive every one of whose affected tiles would 502.


def _one_request_only(archive: bytes) -> tuple[httpx.AsyncClient, list[tuple[int, int]]]:
    """A range server plus a call log, to prove a refused probe makes
    exactly one request (no metadata fetch)."""
    calls: list[tuple[int, int]] = []
    inner = make_range_server(archive)

    def counting_handler(request: httpx.Request) -> httpx.Response:
        calls.append(_range_bounds(request, len(archive)))
        return inner(request)

    return make_client(counting_handler), calls


def test_probe_archive_accepts_a_leaf_exactly_at_the_gateway_limit():
    archive = build_archive(leaf_pointers=[probe.pmtiles.MAX_GATEWAY_READ_BYTES])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.fail_reason is None
    # An ordinary successful probe: the metadata already fit in the first
    # read, so there is no second request either.
    assert len(calls) == 1


def test_probe_archive_refuses_a_leaf_one_byte_over_the_gateway_limit():
    oversize = probe.pmtiles.MAX_GATEWAY_READ_BYTES + 1
    archive = build_archive(leaf_pointers=[oversize])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.status_code == 206
    assert outcome.fail_reason == (
        f"leaf directory of {oversize} bytes exceeds the gateway's "
        f"{probe.pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )
    assert len(calls) == 1  # refused before any metadata fetch


def test_probe_archive_refuses_a_52_7_mb_leaf_directory():
    # A plain, synthetic 52.7 MB leaf-pointer test (amendment 1: this used
    # to be named after riveratlas, but riveratlas turned out to have no
    # leaf directories at all -- see the amendment-1 tile tests below).
    oversize = round(52.7 * 1024 * 1024)
    archive = build_archive(leaf_pointers=[oversize])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == (
        f"leaf directory of {oversize} bytes exceeds the gateway's "
        f"{probe.pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )
    assert len(calls) == 1


def test_probe_archive_several_leaves_reports_the_largest():
    oversize = probe.pmtiles.MAX_GATEWAY_READ_BYTES + 12345
    archive = build_archive(leaf_pointers=[10, oversize, 999])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert f"leaf directory of {oversize} bytes" in outcome.fail_reason
    assert len(calls) == 1


# --- amendment 1: oversize tiles named by the root directory -----------------


def test_probe_archive_accepts_a_tile_entry_exactly_at_the_gateway_limit():
    archive = build_archive(tile_lengths=[probe.pmtiles.MAX_GATEWAY_READ_BYTES])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert outcome.fail_reason is None
    assert len(calls) == 1


def test_probe_archive_refuses_a_tile_entry_one_byte_over_the_gateway_limit():
    oversize = probe.pmtiles.MAX_GATEWAY_READ_BYTES + 1
    archive = build_archive(tile_lengths=[oversize])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.status_code == 206
    assert outcome.fail_reason == (
        f"tile of {oversize} bytes exceeds the gateway's "
        f"{probe.pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )
    assert len(calls) == 1


def test_probe_archive_refuses_the_real_riveratlas_shape():
    # Amendment 1's confirmed real shape: no leaf pointers at all
    # (leaf_directory_length == 0), ordinary root-level tile entries, the
    # task's own named bytes among smaller ones -- the reason names the
    # larger of the two, 67,571,250.
    archive = build_archive(tile_lengths=[1000, 52_746_532, 2000, 67_571_250, 3000])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == (
        "tile of 67571250 bytes exceeds the gateway's "
        f"{probe.pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )
    assert len(calls) == 1


def test_probe_archive_a_run_length_greater_than_1_still_counts_as_a_tile():
    oversize = probe.pmtiles.MAX_GATEWAY_READ_BYTES + 1
    archive = build_archive(tile_lengths=[oversize], tile_run_length=5)
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == (
        f"tile of {oversize} bytes exceeds the gateway's "
        f"{probe.pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )
    assert len(calls) == 1


def test_probe_archive_leaf_and_tile_both_oversize_leaf_reason_wins():
    oversize_leaf = probe.pmtiles.MAX_GATEWAY_READ_BYTES + 1
    oversize_tile = probe.pmtiles.MAX_GATEWAY_READ_BYTES + 2
    archive = build_archive(leaf_pointers=[oversize_leaf], tile_lengths=[oversize_tile])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == (
        f"leaf directory of {oversize_leaf} bytes exceeds the gateway's "
        f"{probe.pmtiles.MAX_GATEWAY_READ_BYTES}-byte single-read limit"
    )
    assert len(calls) == 1


def test_probe_archive_fails_when_root_directory_starts_past_the_first_16384_bytes():
    archive = build_archive(root_padding=probe.INITIAL_RANGE_LENGTH)
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.status_code == 206
    assert outcome.fail_reason == (
        f"root directory is not within the first {probe.INITIAL_RANGE_LENGTH} bytes"
    )
    assert len(calls) == 1


def test_probe_archive_fails_when_root_directory_ends_past_the_first_16384_bytes():
    # root_offset itself is < 16384, but root_offset + root_length is not.
    padding = probe.INITIAL_RANGE_LENGTH - 127 - 10
    archive = build_archive(root_padding=padding, leaf_pointers=[1, 2, 3])
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == (
        f"root directory is not within the first {probe.INITIAL_RANGE_LENGTH} bytes"
    )
    assert len(calls) == 1


def test_probe_archive_fails_on_a_corrupt_root_directory():
    archive = bytearray(build_archive())
    header = probe.pmtiles.parse_header(bytes(archive))
    # Corrupt the gzip magic bytes of the (otherwise valid) root directory.
    archive[header.root_offset] ^= 0xFF
    archive[header.root_offset + 1] ^= 0xFF
    client, calls = _one_request_only(bytes(archive))

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason.startswith("invalid root directory: ")
    assert len(calls) == 1


def test_probe_archive_fails_when_root_length_is_zero():
    import struct

    header = bytearray(127)
    header[0:7] = b"PMTiles"
    header[7] = 3
    struct.pack_into("<Q", header, 8, 127)  # root_offset
    struct.pack_into("<Q", header, 16, 0)  # root_length = 0
    struct.pack_into("<Q", header, 24, 127)  # metadata_offset
    struct.pack_into("<Q", header, 32, 0)  # metadata_length
    header[96] = 1  # clustered
    header[97] = 1  # internal_compression = none
    header[98] = 1  # tile_compression = none
    header[99] = 1  # tile_type = mvt
    header[100] = 0  # min_zoom
    header[101] = 5  # max_zoom
    struct.pack_into("<iiii", header, 102, -100000000, -200000000, 300000000, 400000000)
    header[118] = 2
    struct.pack_into("<ii", header, 119, 50000000, 60000000)
    archive = bytes(header)
    client, calls = _one_request_only(archive)

    async def run():
        async with client:
            return await probe_archive(client, ARCHIVE_URL, limiter=Limiter())

    outcome = asyncio.run(run())
    assert outcome.ok is False
    assert outcome.fail_reason == (
        f"root directory is not within the first {probe.INITIAL_RANGE_LENGTH} bytes"
    )
    assert len(calls) == 1
