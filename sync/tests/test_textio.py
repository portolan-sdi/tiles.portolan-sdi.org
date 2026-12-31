"""Unit tests for the shared local-path-or-HTTPS-URL text reader (``textio.py``).

Both ``crawl.py`` and ``manifest.py`` read their inputs this way (review
finding: they had duplicated the same private logic); this is the one
shared, public implementation.

The HTTP(S)-only, timeout, size-cap and redirect-safety tests (review I2)
run a real ``http.server`` bound to ``127.0.0.1`` on an OS-assigned port --
not "the network" in global-constraints.md's sense (no host outside this
machine is ever reached), and the one way to exercise ``urllib``'s real
redirect-following and timeout behaviour rather than mocking it away.
"""

from __future__ import annotations

import http.server
import threading
from contextlib import contextmanager

import pytest

from portolan_tiles_sync import textio
from portolan_tiles_sync.textio import is_http_url, read_text


def test_is_http_url_true_for_http_and_https():
    assert is_http_url("http://example.com/x.json")
    assert is_http_url("https://example.com/x.json")


def test_is_http_url_false_for_a_local_path():
    assert not is_http_url("/tmp/x.json")
    assert not is_http_url("relative/x.json")


def test_read_text_reads_a_local_file(tmp_path):
    path = tmp_path / "f.txt"
    path.write_text("hello world", encoding="utf-8")
    assert read_text(str(path)) == "hello world"


# --- https-only, with the loopback exception (review I2) -------------------


def test_read_text_rejects_a_plain_http_url_to_a_non_loopback_host():
    with pytest.raises(ValueError, match=r"non-HTTPS URL.*http://example\.com/x\.json"):
        read_text("http://example.com/x.json")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_read_text_rejects_a_plain_http_url_even_to_loopback_if_unreachable(host):
    # Confirms the scheme/host check passes for a loopback host (it is not
    # rejected for being loopback) by letting it reach the connection
    # attempt, which then fails because nothing is listening on this port --
    # a different, OSError-shaped failure than the ValueError above.
    with pytest.raises(OSError, match=rf"could not fetch http://{host}:1\b"):
        read_text(f"http://{host}:1/x.json")


# --- a tiny loopback-only HTTP server for the rest -------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    body = b"hello from the loopback server"
    redirect_to: str | None = None
    delay_seconds = 0.0

    def log_message(self, format, *args):  # noqa: A002 - quiet test output
        pass

    def do_GET(self):  # noqa: N802
        if self.delay_seconds:
            import time

            time.sleep(self.delay_seconds)
        if self.redirect_to is not None:
            self.send_response(302)
            self.send_header("Location", self.redirect_to)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(self.body)


@contextmanager
def _server(**handler_attrs):
    handler_cls = type("_ConfiguredHandler", (_Handler,), dict(handler_attrs))
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/x.json"
    finally:
        server.shutdown()
        thread.join()


def test_read_text_reads_from_a_loopback_http_server():
    with _server(body=b"catalogs text") as url:
        assert read_text(url) == "catalogs text"


def test_read_text_refuses_a_redirect_to_a_non_https_non_loopback_url():
    with _server(redirect_to="http://example.com/evil.json") as url:
        with pytest.raises(OSError, match="unsafe URL"):
            read_text(url)


def test_read_text_allows_a_redirect_between_loopback_servers():
    with _server(body=b"final body") as target_url:
        with _server(redirect_to=target_url) as url:
            assert read_text(url) == "final body"


def test_read_text_caps_the_response_at_max_text_bytes(monkeypatch):
    monkeypatch.setattr(textio, "MAX_TEXT_BYTES", 10)
    with _server(body=b"this body is way more than 10 bytes") as url:
        with pytest.raises(OSError, match=r"larger than the 10-byte limit"):
            read_text(url)


def test_read_text_within_the_cap_still_reads_fine(monkeypatch):
    monkeypatch.setattr(textio, "MAX_TEXT_BYTES", 1000)
    with _server(body=b"small") as url:
        assert read_text(url) == "small"


def test_read_text_times_out_clearly_rather_than_hanging(monkeypatch):
    monkeypatch.setattr(textio, "TIMEOUT_SECONDS", 0.05)
    with _server(delay_seconds=0.5) as url:
        with pytest.raises(OSError, match=r"timed out|could not fetch"):
            read_text(url)


# --- retrying a transient read (2026-12-31 sync failure) -------------------
#
# The registry document is on the critical path of a ~35-minute run, and one
# malformed or unavailable response used to fail the whole job. These cover
# what is retried, what deliberately is NOT, and that a persistent failure
# still reads the same as it did before the retry existed.


class _ScriptedHandler(http.server.BaseHTTPRequestHandler):
    """Serves ``responses`` in order, one per request, repeating the last.

    Each entry is ``(status, body, headers)``. ``attempts`` counts requests,
    so a test can assert that something was NOT retried.
    """

    responses: list = []
    attempts = 0

    def log_message(self, format, *args):  # noqa: A002 - quiet test output
        pass

    def do_GET(self):  # noqa: N802
        index = min(type(self).attempts, len(self.responses) - 1)
        type(self).attempts += 1
        status, body, headers = self.responses[index]
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _scripted_server(responses):
    handler_cls = type(
        "_ConfiguredScripted", (_ScriptedHandler,), {"responses": responses, "attempts": 0}
    )
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/x.json", handler_cls
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture
def _no_backoff(monkeypatch):
    monkeypatch.setattr(textio, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))


_OK = (200, b"catalogs text", {"Content-Type": "text/plain; charset=utf-8"})


def test_read_text_retries_a_server_error_then_succeeds(_no_backoff):
    with _scripted_server([(503, b"nope", None), _OK]) as (url, handler):
        assert read_text(url) == "catalogs text"
        assert handler.attempts == 2


def test_read_text_retries_a_429_then_succeeds(_no_backoff):
    with _scripted_server([(429, b"slow down", None), _OK]) as (url, handler):
        assert read_text(url) == "catalogs text"
        assert handler.attempts == 2


def test_read_text_retries_a_body_that_is_not_utf8_then_succeeds(_no_backoff):
    """The real 2026-12-31 failure: a body whose byte 15 is 0xb5."""
    bad = b'{"type":"Catalo\xb5' + b"\x00" * 8
    with _scripted_server([(200, bad, None), _OK]) as (url, handler):
        assert read_text(url) == "catalogs text"
        assert handler.attempts == 2


def test_read_text_gives_up_after_max_attempts(_no_backoff):
    with _scripted_server([(503, b"nope", None)]) as (url, handler):
        with pytest.raises(OSError, match=r"HTTP 503"):
            read_text(url)
        assert handler.attempts == textio.MAX_ATTEMPTS


def test_read_text_does_not_retry_a_404(_no_backoff):
    """A 4xx is the registry's considered answer; retrying only delays it."""
    with _scripted_server([(404, b"gone", None)]) as (url, handler):
        with pytest.raises(OSError, match=r"HTTP 404"):
            read_text(url)
        assert handler.attempts == 1


def test_read_text_does_not_retry_the_size_cap(monkeypatch, _no_backoff):
    """Deterministic: the same request would be refused the same way."""
    monkeypatch.setattr(textio, "MAX_TEXT_BYTES", 4)
    with _scripted_server([(200, b"far too long", None)]) as (url, handler):
        with pytest.raises(OSError, match=r"larger than the 4-byte limit"):
            read_text(url)
        assert handler.attempts == 1


def test_read_text_names_the_encoding_and_first_bytes_when_it_never_decodes(_no_backoff):
    """So the next occurrence is diagnosable instead of a guess."""
    bad = b'{"type":"Catalo\xb5' + b"\x00" * 8
    with _scripted_server([(200, bad, {"Content-Encoding": "gzip"})]) as (url, handler):
        with pytest.raises(OSError) as excinfo:
            read_text(url)
        message = str(excinfo.value)
        assert "not UTF-8 text" in message
        assert "Content-Encoding: gzip" in message
        assert r"\xb5" in message
        assert handler.attempts == textio.MAX_ATTEMPTS
