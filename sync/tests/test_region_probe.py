"""Unit tests for the region-probe Lambda handler (task-5 brief, amended by
review fix round 1).

``engines/region-probe/handler.py`` is the whole deployment package for a
stdlib-only Lambda -- it lives outside ``portolan_tiles_sync`` on purpose
(global-constraints.md: "this file is the whole deployment package") and is
never imported as a package. Loaded here by file path, exactly as the task
brief specifies, so the suite's cwd (``sync/``, per CI) never matters.

No real network access (global-constraints.md): every test below either
needs no I/O at all (the validation tests) or replaces the handler's two
network seams -- ``_open_connection`` (DNS + connect) and the fake
connection/response objects it then hands back, which exercise the real
``_timed_read``/``_read_bounded`` logic without a real socket. The single
exception, ``test_live_read_of_a_public_archive``, is marked ``network``
and excluded from the default run (``sync/pyproject.toml``'s ``addopts``).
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
# Test doubles: a fake clock (``region_probe.time.monotonic``) and a fake
# connection/response pair standing in for ``http.client``, installed via
# ``region_probe._open_connection`` -- never a real socket.
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


class _FakeResponse:
    def __init__(
        self, status: int, total_bytes: int, *, clock: _FakeClock, read_delay_s: float = 0.0
    ):
        self.status = status
        self._remaining = total_bytes
        self._clock = clock
        self._read_delay_s = read_delay_s

    def read(self, n: int) -> bytes:
        if self._remaining <= 0:
            return b""
        self._clock.advance(self._read_delay_s)
        chunk = min(n, self._remaining)
        self._remaining -= chunk
        return b"x" * chunk

    def isclosed(self) -> bool:
        return self._remaining <= 0


class _FakeConnection:
    """Records every instance created so a test can assert every one of
    them was closed (I1: "no socket is left open after an invocation,
    including on the error paths")."""

    instances: list[_FakeConnection] = []

    def __init__(self, response_factory, *, timeout_s: float):
        self._response_factory = response_factory
        self.timeout_s = timeout_s
        self.closed = False
        self.requests = 0
        _FakeConnection.instances.append(self)

    def request(self, method: str, path: str, headers: dict | None = None) -> None:
        self.requests += 1

    def getresponse(self) -> _FakeResponse:
        return self._response_factory()

    def close(self) -> None:
        self.closed = True


def _install_fake_opener(monkeypatch: pytest.MonkeyPatch, opener) -> None:
    _FakeConnection.instances = []
    monkeypatch.setattr(region_probe, "_open_connection", opener)


# ---------------------------------------------------------------------------
# Validation: pure, no I/O -- a ValueError naming the field, before any read
# is attempted. Each test below replaces ``_open_connection`` with one that
# blows up if it is ever called, proving the rejection happens first.
# ---------------------------------------------------------------------------


def _forbid_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(host, *, timeout_s):
        raise AssertionError("no connection should have been opened")

    _install_fake_opener(monkeypatch, _boom)


def test_rejects_a_non_https_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["http://example.com/a.pmtiles"]}, None)


def test_rejects_a_url_with_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://user@host/x"]}, None)


def test_rejects_an_empty_url_list(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls"):
        region_probe.handler({"urls": []}, None)


def test_rejects_more_than_64_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls"):
        region_probe.handler({"urls": _urls(65)}, None)


def test_rejects_a_url_over_2048_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    long_url = "https://example.com/" + ("a" * 2048)
    with pytest.raises(ValueError, match="urls\\[0\\]") as excinfo:
        region_probe.handler({"urls": [long_url]}, None)
    # Never echoes more than 80 characters of the offending value.
    assert len(str(excinfo.value)) < 200


def test_rejects_an_unknown_top_level_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="sneaky"):
        region_probe.handler({"urls": _urls(1), "sneaky": 1}, None)


def test_rejects_a_non_list_urls_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls"):
        region_probe.handler({"urls": "not-a-list"}, None)


def test_rejects_a_url_with_an_explicit_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://example.com:443/a.pmtiles"]}, None)


def test_rejects_a_literal_ip_address_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://93.184.216.34/a.pmtiles"]}, None)


@pytest.mark.parametrize(
    "host",
    ["2130706433", "127.1", "0x7f.1", "0177.0.0.1", "0X7F.0.0.1"],
)
def test_rejects_legacy_numeric_ip_encodings(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": [f"https://{host}/a.pmtiles"]}, None)


def test_rejects_a_host_with_a_trailing_dot(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://example.com./a.pmtiles"]}, None)


def test_rejects_a_non_ascii_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connections(monkeypatch)
    with pytest.raises(ValueError, match="urls\\[0\\]"):
        region_probe.handler({"urls": ["https://exämple.com/a.pmtiles"]}, None)


def test_accepts_a_punycode_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # A punycode (`xn--`) host is ASCII and must pass validation -- proven
    # by reaching the network seam (recorded as this URL's error, not
    # raised: a per-URL failure never aborts validation of other URLs).
    def opener(host, *, timeout_s):
        raise AssertionError("reached the network seam, as expected")

    _install_fake_opener(monkeypatch, opener)
    result = region_probe.handler({"urls": ["https://xn--nxasmq6b.com/a.pmtiles"]}, None)
    assert "error" in result["results"][0]


@pytest.mark.parametrize(
    ("field", "below", "above"), [("length", 0, 2_000_000), ("deadline_ms", 0, 999_999)]
)
def test_length_and_deadline_ms_are_clamped_not_rejected(
    field: str, below: int, above: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)

    def opener(host, *, timeout_s):
        def factory():
            return _FakeResponse(200, 1, clock=clock)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)

    # Below the minimum and above the maximum: neither is ever rejected.
    below_result = region_probe.handler({"urls": _urls(1), field: below}, None)
    above_result = region_probe.handler({"urls": _urls(1), field: above}, None)
    assert "error" not in below_result["results"][0]
    assert "error" not in above_result["results"][0]


def test_clamps_timeout_and_attempts_to_their_maxima(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)
    opened: list[float] = []

    def opener(host, *, timeout_s):
        opened.append(timeout_s)

        def factory():
            return _FakeResponse(200, 1, clock=clock)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)
    region_probe.handler({"urls": _urls(1), "timeout_ms": 999_999, "attempts": 99}, None)
    # attempts clamped to 3, but a connection is opened once and reused
    # across a URL's own attempts -- so exactly one `_open_connection`
    # call, at the clamped timeout (10000ms -> 10.0s).
    assert opened == [10.0]
    assert _FakeConnection.instances[0].requests == 3


def test_reports_the_fastest_attempt_per_url(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)
    delays = iter([0.050, 0.041])

    def opener(host, *, timeout_s):
        def factory():
            return _FakeResponse(200, 16384, clock=clock, read_delay_s=next(delays))

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)
    result = region_probe.handler({"urls": _urls(1)}, None)
    entry = result["results"][0]
    assert entry["status"] == 200
    assert entry["ms"] == pytest.approx(41.0, abs=0.5)


def test_a_failing_read_is_one_error_entry_not_a_raised_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def opener(host, *, timeout_s):
        raise ConnectionRefusedError("SECRET_MARKER_SHOULD_NEVER_APPEAR")

    _install_fake_opener(monkeypatch, opener)
    result = region_probe.handler({"urls": _urls(1)}, None)
    assert len(result["results"]) == 1
    entry = result["results"][0]
    assert "ms" not in entry
    assert "status" not in entry
    assert "error" in entry
    assert "SECRET_MARKER_SHOULD_NEVER_APPEAR" not in entry["error"]
    assert entry["error"] == "connect: ConnectionRefusedError"
    assert len(entry["error"]) <= 120


def test_error_text_never_includes_the_exception_message_or_server_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I3: a server-supplied reason phrase, or anything from an exception's
    message, must never reach the output -- only the fixed category token
    and (optionally) the exception's class name."""

    class _Boom(OSError):
        pass

    def opener(host, *, timeout_s):
        raise _Boom("reason phrase the remote server sent: evil-marker-xyz")

    _install_fake_opener(monkeypatch, opener)
    result = region_probe.handler({"urls": _urls(1)}, None)
    entry = result["results"][0]
    assert "evil-marker-xyz" not in entry["error"]
    assert entry["error"] == "http-read: _Boom"


def test_remaining_urls_get_error_deadline_once_the_deadline_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)

    def opener(host, *, timeout_s):
        def factory():
            # Exactly one chunk (default `length` 16384 fits in the 65536
            # chunk size), so this completes without hitting the mid-read
            # deadline check -- but the single read's own delay still
            # jumps the clock a million seconds past any deadline, so the
            # *next* URL's pre-check (in `handler`) sees it exceeded.
            return _FakeResponse(200, 16384, clock=clock, read_delay_s=1_000_000.0)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)

    urls = _urls(3)
    result = region_probe.handler({"urls": urls}, None)

    assert len(_FakeConnection.instances) == 1  # only url[0] ever opened a connection
    assert result["results"][0]["status"] == 200
    assert result["results"][1] == {"url": urls[1], "error": "deadline"}
    assert result["results"][2] == {"url": urls[2], "error": "deadline"}
    assert all(conn.closed for conn in _FakeConnection.instances)


def test_a_slow_read_is_cut_off_at_the_deadline_with_a_full_length_result_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)

    def opener(host, *, timeout_s):
        def factory():
            # A huge body, read in 65536-byte chunks that each advance the
            # clock -- with `length` bigger than one chunk, the deadline
            # passes mid-read (between chunks), not only between requests.
            return _FakeResponse(200, 10_000_000, clock=clock, read_delay_s=10.0)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)
    urls = _urls(3)
    result = region_probe.handler(
        {"urls": urls, "length": 200_000, "deadline_ms": 5_000}, None
    )

    assert len(result["results"]) == 3  # full-length results list
    assert result["results"][0] == {"url": urls[0], "error": "deadline"}
    assert result["results"][1] == {"url": urls[1], "error": "deadline"}
    assert result["results"][2] == {"url": urls[2], "error": "deadline"}
    assert all(conn.closed for conn in _FakeConnection.instances)


def test_two_invocations_with_different_timeout_ms_each_get_their_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)
    opened: list[float] = []

    def opener(host, *, timeout_s):
        opened.append(timeout_s)

        def factory():
            return _FakeResponse(200, 1, clock=clock)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)
    region_probe.handler({"urls": _urls(1), "timeout_ms": 2_000}, None)
    region_probe.handler({"urls": _urls(1), "timeout_ms": 7_000}, None)

    assert opened == [2.0, 7.0]  # no leakage/staleness from the first call to the second
    assert all(conn.closed for conn in _FakeConnection.instances)


def test_no_socket_left_open_after_an_invocation_including_on_error_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)
    call_count = {"n": 0}

    def opener(host, *, timeout_s):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise OSError("boom")

        def factory():
            return _FakeResponse(200, 1, clock=clock)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)
    region_probe.handler({"urls": _urls(2)}, None)
    assert all(conn.closed for conn in _FakeConnection.instances)


def test_a_host_resolving_to_a_private_address_is_an_error_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def opener(host, *, timeout_s):
        if host == "internal.example.com":
            raise region_probe._AddressRefused
        raise AssertionError("second URL's connection should still be attempted")

    _install_fake_opener(monkeypatch, opener)
    result = region_probe.handler(
        {"urls": ["https://internal.example.com/a.pmtiles"]},
        None,
    )
    entry = result["results"][0]
    assert entry["error"] == "refused-address"


def test_region_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(region_probe.time, "monotonic", clock.monotonic)
    monkeypatch.setenv("AWS_REGION", "eu-central-1")

    def opener(host, *, timeout_s):
        def factory():
            return _FakeResponse(200, 1, clock=clock)

        return _FakeConnection(factory, timeout_s=timeout_s)

    _install_fake_opener(monkeypatch, opener)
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
