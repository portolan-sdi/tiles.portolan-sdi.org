"""Unit tests for the region-probe Lambda handler (task-5 brief).

``engines/region-probe/handler.py`` is the whole deployment package for a
stdlib-only Lambda -- it lives outside ``portolan_tiles_sync`` on purpose
(global-constraints.md: "this file is the whole deployment package") and is
never imported as a package. Loaded here by file path, exactly as the task
brief specifies, so the suite's cwd (``sync/``, per CI) never matters.

No real network access (global-constraints.md): every test below either
needs no I/O at all (the validation tests) or monkeypatches the handler's
one network seam, ``_timed_read``. The single exception,
``test_live_read_of_a_public_archive``, is marked ``network`` and excluded
from the default run (``sync/pyproject.toml``'s ``addopts``).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

_HANDLER_PATH = (
    Path(__file__).resolve().parents[2] / "engines" / "region-probe" / "handler.py"
)
_SPEC = importlib.util.spec_from_file_location("region_probe", _HANDLER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
region_probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(region_probe)


def _urls(n: int = 1) -> list[str]:
    return [f"https://example{i}.com/archive.pmtiles" for i in range(n)]


# ---------------------------------------------------------------------------
# Validation: pure, no I/O -- a ValueError naming the field, before any read
# is attempted. Each test below monkeypatches ``_timed_read`` to blow up if
# it is ever called, proving the rejection happens before any network seam.
# ---------------------------------------------------------------------------


def _forbid_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(url, *, timeout_s, length):
        raise AssertionError("no read should have been attempted")

    monkeypatch.setattr(region_probe, "_timed_read", _boom)


def test_rejects_a_non_https_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["http://example.com/a.pmtiles"]}, None)


def test_rejects_a_url_with_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://user@host/x"]}, None)


def test_rejects_an_empty_url_list(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls"):
        region_probe.handler({"urls": []}, None)


def test_rejects_more_than_64_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls"):
        region_probe.handler({"urls": _urls(65)}, None)


def test_rejects_a_url_over_2048_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    long_url = "https://example.com/" + ("a" * 2048)
    with pytest.raises(ValueError, match="urls\\[0\\]") as excinfo:
        region_probe.handler({"urls": [long_url]}, None)
    # Never echoes more than 80 characters of the offending value.
    assert len(str(excinfo.value)) < 200


def test_rejects_an_unknown_top_level_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="sneaky"):
        region_probe.handler({"urls": _urls(1), "sneaky": 1}, None)


def test_rejects_a_non_list_urls_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls"):
        region_probe.handler({"urls": "not-a-list"}, None)


def test_rejects_a_url_with_an_explicit_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://example.com:443/a.pmtiles"]}, None)


def test_rejects_a_literal_ip_address_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_reads(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://93.184.216.34/a.pmtiles"]}, None)


def test_clamps_timeout_and_attempts_to_their_maxima(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[float] = []

    def _fake(url, *, timeout_s, length):
        calls.append(timeout_s)
        return 1.0, 200

    monkeypatch.setattr(region_probe, "_timed_read", _fake)
    region_probe.handler(
        {"urls": _urls(1), "timeout_ms": 999_999, "attempts": 99},
        None,
    )
    assert calls == [10.0, 10.0, 10.0]  # attempts clamped to 3, timeout_ms clamped to 10000


def test_reports_the_fastest_attempt_per_url(monkeypatch: pytest.MonkeyPatch) -> None:
    readings = iter([(50.0, 200), (41.0, 200)])

    def _fake(url, *, timeout_s, length):
        return next(readings)

    monkeypatch.setattr(region_probe, "_timed_read", _fake)
    result = region_probe.handler({"urls": _urls(1)}, None)
    assert result["results"] == [{"url": _urls(1)[0], "ms": 41.0, "status": 200}]


def test_a_failing_read_is_one_error_entry_not_a_raised_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake(url, *, timeout_s, length):
        raise OSError("connection refused")

    monkeypatch.setattr(region_probe, "_timed_read", _fake)
    result = region_probe.handler({"urls": _urls(1)}, None)
    assert len(result["results"]) == 1
    entry = result["results"][0]
    assert "ms" not in entry
    assert "status" not in entry
    assert "error" in entry


def test_remaining_urls_get_error_deadline_once_the_deadline_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_now = [0.0]

    def fake_monotonic() -> float:
        return fake_now[0]

    calls: list[str] = []

    def fake_timed_read(url, *, timeout_s, length):
        calls.append(url)
        fake_now[0] += 1_000_000.0  # jumps past any deadline after the first real read
        return 5.0, 200

    monkeypatch.setattr(region_probe.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(region_probe, "_timed_read", fake_timed_read)

    urls = _urls(3)
    result = region_probe.handler({"urls": urls}, None)

    assert calls == [urls[0]]  # the deadline check short-circuits the rest
    assert result["results"][0] == {"url": urls[0], "ms": 5.0, "status": 200}
    assert result["results"][1] == {"url": urls[1], "error": "probe deadline exceeded"}
    assert result["results"][2] == {"url": urls[2], "error": "probe deadline exceeded"}


def test_a_host_resolving_to_a_private_address_is_an_error_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hostname is allowed through validation (it's a real hostname, not
    a literal IP), but ``_resolve_public_address`` refuses to connect once
    it resolves to a private address -- recorded as that URL's error, not
    raised, and never aborting the batch (second URL still gets read)."""

    def fake_getaddrinfo(host, port, *, type):
        if host == "internal.example.com":
            return [(None, None, None, "", ("10.0.0.5", 443))]
        return [(None, None, None, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(region_probe.socket, "getaddrinfo", fake_getaddrinfo)

    # Avoid a real TLS handshake for the "public" second URL: once past
    # `_resolve_public_address`, swap in a trivial `_timed_read` so this
    # test exercises only the resolution/rejection logic, not sockets.
    original_resolve = region_probe._resolve_public_address

    def fake_timed_read(url, *, timeout_s, length):
        # Resolution still runs (and must succeed) for a URL that gets here.
        host = region_probe.urlsplit(url).hostname
        original_resolve(host)
        return 1.0, 200

    monkeypatch.setattr(region_probe, "_timed_read", fake_timed_read)

    result = region_probe.handler(
        {
            "urls": [
                "https://internal.example.com/a.pmtiles",
                "https://public.example.com/b.pmtiles",
            ]
        },
        None,
    )
    private, public = result["results"]
    assert "error" in private
    assert "ms" in public


def test_region_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    monkeypatch.setattr(region_probe, "_timed_read", lambda url, *, timeout_s, length: (1.0, 200))
    result = region_probe.handler({"urls": _urls(1)}, None)
    assert result["region"] == "eu-central-1"


@pytest.mark.network
def test_live_read_of_a_public_archive() -> None:
    # A small, stable public object known to support Range requests -- not
    # a PMTiles archive (the probe never parses the body, only times and
    # status-codes a ranged read), just something unlikely to disappear.
    result = region_probe.handler(
        {"urls": ["https://raw.githubusercontent.com/github/gitignore/main/Python.gitignore"]},
        None,
    )
    assert result["region"] == os.environ.get("AWS_REGION", "")
    entry = result["results"][0]
    assert "error" not in entry
    assert entry["status"] in (200, 206)
    assert entry["ms"] > 0
