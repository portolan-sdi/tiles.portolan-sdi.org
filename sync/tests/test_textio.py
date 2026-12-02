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
