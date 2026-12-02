"""Task-13 group E: URL safety everywhere a publisher or previous-manifest
URL is fetched.

E1 ``styles.fetch_capped`` runs ``urlsafety.ensure_safe_to_fetch`` first and
pins ``follow_redirects=False`` per request; E2 ``basemaps.fetch_listing``
pins it too; E3 a dot-only build or style name is refused; E4 basemaps warn
when a probe dropped ``vector_layers`` items; E5 every outbound-request call
site in the package is on a reviewed allowlist.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest

from portolan_tiles_sync import basemaps, pages, styles, urlsafety
from portolan_tiles_sync.probe import Limiter, ProbeOutcome

PACKAGE = Path(basemaps.__file__).parent


# ---------------------------------------------------------------------------
# E1: styles.fetch_capped
# ---------------------------------------------------------------------------


def _fetch(url: str, handler) -> tuple[styles.FetchResult, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(recording)) as client:
            return await styles.fetch_capped(client, url, limiter=Limiter())

    return asyncio.run(run()), seen


def test_fetch_capped_refuses_a_non_public_url_before_requesting_it():
    result, seen = _fetch("https://localhost/style.json", lambda _r: httpx.Response(200))
    assert result.body is None
    assert "unsafe URL" in (result.error or "")
    assert seen == []


def test_fetch_capped_refuses_a_non_https_url_before_requesting_it():
    result, seen = _fetch("http://pub.example.com/s.json", lambda _r: httpx.Response(200))
    assert result.body is None
    assert seen == []


def test_fetch_capped_refuses_a_url_whose_host_does_not_resolve_publicly(monkeypatch):
    async def private_resolver(_hostname: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr(urlsafety, "DEFAULT_RESOLVER", private_resolver)
    result, seen = _fetch("https://pub.example.com/s.json", lambda _r: httpx.Response(200))
    assert result.body is None
    assert "unsafe URL" in (result.error or "")
    assert seen == []


def test_fetch_capped_still_fetches_a_safe_url():
    result, seen = _fetch(
        "https://pub.example.com/s.json",
        lambda _r: httpx.Response(200, content=b'{"version":8}'),
    )
    assert result.body == b'{"version":8}'
    assert len(seen) == 1


def test_fetch_capped_pins_follow_redirects_false_per_request():
    """A client built with ``follow_redirects=True`` must not make this
    fetch follow a redirect: the flag is pinned on the request itself."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/s.json":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/x.json"})
        return httpx.Response(200, content=b"{}")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as client:
            return await styles.fetch_capped(
                client, "https://pub.example.com/s.json", limiter=Limiter()
            )

    result = asyncio.run(run())
    assert result.body is None
    assert "unexpected status 302" in (result.error or "")
    assert [str(request.url) for request in requests] == ["https://pub.example.com/s.json"]


# ---------------------------------------------------------------------------
# E2: basemaps.fetch_listing
# ---------------------------------------------------------------------------


def test_fetch_listing_pins_follow_redirects_false_per_request():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/x"})
        return httpx.Response(200, content=b"<ListBucketResult/>")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await basemaps.fetch_listing(
                    client, "https://data.example.com/?prefix=tiles/", limiter=Limiter()
                )

    asyncio.run(run())
    assert [str(request.url) for request in requests] == [
        "https://data.example.com/?prefix=tiles/"
    ]


# ---------------------------------------------------------------------------
# E3: dot-only build and style names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("build", [".", "..", "....", "........"])
def test_valid_releases_refuses_a_dot_only_build_id(build):
    valid, warnings = basemaps.valid_releases([build, "2026-11-18.0"])
    assert valid == ["2026-11-18.0"]
    assert len(warnings) == 1


def test_is_safe_build_refuses_any_dot_only_value():
    for value in (".", "..", "...", "." * 64):
        assert basemaps._is_safe_build(value) is False
    assert basemaps._is_safe_build("2026-11-18.0") is True


@pytest.mark.parametrize("name", [".", "..", "...", "." * 10])
def test_every_style_name_pattern_refuses_a_dot_only_name(name):
    assert basemaps.STYLE_NAME_RE.fullmatch(name) is None
    assert pages.BASEMAP_STYLE_NAME_RE.fullmatch(name) is None


def test_every_style_name_pattern_still_accepts_an_ordinary_name():
    for name in ("light", "dark-v2", "basic.1", "a_b~c"):
        assert basemaps.STYLE_NAME_RE.fullmatch(name)
        assert pages.BASEMAP_STYLE_NAME_RE.fullmatch(name)


def test_the_schema_style_name_pattern_refuses_a_dot_only_name():
    import json

    schema = json.loads(
        (PACKAGE.parents[2] / "schema" / "sources-basemaps.schema.json").read_text()
    )
    pattern = re.compile(schema["$defs"]["styleName"]["pattern"])
    for name in (".", "..", "..."):
        assert pattern.fullmatch(name) is None
    assert pattern.fullmatch("light")


def test_normalize_styles_drops_a_dot_only_style_name():
    kept, dropped = basemaps._normalize_styles(["light", "..", "."])
    assert kept == ["light"]
    assert dropped == 2


# ---------------------------------------------------------------------------
# E4: basemaps warn about dropped vector_layers items
# ---------------------------------------------------------------------------


def _single_config() -> basemaps.SingleSetConfig:
    return basemaps.SingleSetConfig(
        name="protomaps",
        href="https://pub.example.com/p.pmtiles",
        read_url="https://pub.example.com/p.pmtiles",
        license="ODbL-1.0",
        attribution="Protomaps",
        flavors=("light",),
    )


def _ok_outcome(url: str, *, dropped: int) -> ProbeOutcome:
    from _pmtiles_fixtures import build_archive

    from portolan_tiles_sync import pmtiles

    return ProbeOutcome(
        href=url,
        read_url=url,
        ok=True,
        status_code=206,
        accept_ranges=True,
        etag='"e"',
        last_modified=None,
        size=1,
        header=pmtiles.parse_header(build_archive()),
        version="abcdef012345",
        vector_layers=[{"id": "l"}],
        fail_reason=None,
        vector_layers_dropped=dropped,
    )


def _resolve_single(dropped: int, monkeypatch) -> list[str]:
    cfg = _single_config()

    async def fake_probe(_client, url, **_kwargs):
        return _ok_outcome(url, dropped=dropped)

    monkeypatch.setattr(basemaps, "probe_archive", fake_probe)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(404))
        ) as client:
            _entry, _gw, warnings = await basemaps.resolve_single(
                cfg,
                previous=None,
                client=client,
                limiter=Limiter(),
                now_iso="2026-11-25T04:31:07Z",
                styles=[],
            )
            return warnings

    return asyncio.run(run())


def test_a_basemap_probe_that_dropped_vector_layers_items_warns(monkeypatch):
    warnings = _resolve_single(7, monkeypatch)
    dropped = [w for w in warnings if "vector_layers" in w]
    assert len(dropped) == 1
    assert "7" in dropped[0]
    assert "protomaps" in dropped[0]


def test_a_clean_basemap_probe_warns_about_nothing(monkeypatch):
    assert _resolve_single(0, monkeypatch) == []


# ---------------------------------------------------------------------------
# E5: every outbound-request call site is on a reviewed allowlist
# ---------------------------------------------------------------------------
#
# The substring version that used to live here could not see a new
# unguarded call site (`c = client; c.get(url)`, `client.post(url)`,
# `httpx.AsyncClient().get(url)`, `getattr(client, "get")(url)`,
# `client.send(request)` all passed it), so it was replaced by the
# AST-based scan in `test_fetch_call_sites.py`, which proves by mutation
# that each of those five spellings now fails. What stays here are the two
# properties that are about the modules rather than the call sites.

#: The modules that make an outbound request, and whether they are expected
#: to guard it with ``urlsafety.ensure_safe_to_fetch``. ``textio`` is the
#: exception: its one ``urlopen`` reads the operator-configured registry URL.
FETCHING_MODULES = {
    "probe.py": True,
    "styles.py": True,
    "basemaps.py": True,
    "sources.py": True,
    "textio.py": False,
}


def test_every_fetching_module_except_textio_imports_the_safety_check():
    for module, guarded in FETCHING_MODULES.items():
        text = (PACKAGE / module).read_text(encoding="utf-8")
        assert ("ensure_safe_to_fetch" in text) is guarded, module


def test_every_stream_call_pins_follow_redirects():
    """Pinned on the request, never left to how a caller built its client."""
    for module in FETCHING_MODULES:
        text = (PACKAGE / module).read_text(encoding="utf-8")
        for match in re.finditer(re.escape("client.stream("), text):
            window = text[match.start() : match.start() + 400]
            assert "follow_redirects=False" in window, (module, window[:120])
