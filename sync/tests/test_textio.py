"""Unit tests for the shared local-path-or-HTTPS-URL text reader (``textio.py``).

Both ``crawl.py`` and ``manifest.py`` read their inputs this way (review
finding: they had duplicated the same private logic); this is the one
shared, public implementation.
"""

from __future__ import annotations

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
