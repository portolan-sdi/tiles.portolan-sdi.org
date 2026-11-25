"""Unit tests for ``urlsafety.py``: the shared URL-safety checks used
before every outbound request this task's code makes.

No real DNS is ever used here: every resolver test injects its own fake
resolver (global-constraints.md: unit tests must not touch the network).
"""

from __future__ import annotations

import asyncio

import pytest

from portolan_tiles_sync.urlsafety import (
    assert_resolves_public,
    ensure_safe_to_fetch,
    unsafe_url_reasons,
)

# --- unsafe_url_reasons: syntactic layer ------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://b.example/",
        "https://sub.example.com/a/b/c.pmtiles",
        "HtTpS://b.example/",
        "https://xn--bcher-kva.example/",
        # fix round 2, finding 2: a reserved name is only refused as the
        # TLD (last label) -- it's an ordinary, valid label anywhere else.
        "https://test.example.com/",
        "https://home.example.org/",
        "https://tiles.local.example.com/",
        "https://internal.example.com/",
        "https://corp.example.com/",
    ],
)
def test_unsafe_url_reasons_accepts_safe_urls(url: str):
    assert unsafe_url_reasons(url) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://x.internal/",
        "https://a.b.local/",
        "https://metadata.google.internal/",
        "https://foo.arpa/",
        "https://bar.onion/",
    ],
)
def test_unsafe_url_reasons_rejects_a_reserved_top_level_label(url: str):
    assert unsafe_url_reasons(url) != []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/catalog.json",
        "https://user:pass@example.com/catalog.json",
        "https://127.0.0.1/catalog.json",
        "https://[::1]/catalog.json",
        "https://localhost/catalog.json",
        "https://localhost:8080/catalog.json",
        "https://internal/catalog.json",
        "ftp://example.com/catalog.json",
        "not a url",
        # the reviewer's hostile loopback/private-name set:
        "https://127.1/",
        "https://127.0.1/",
        "https://0x7f.1/",
        "https://0177.0.0.1/",
        "https://localhost./",
        "https://1.1/",
        "https://x.internal/",
        "https://x.local/",
        "https://metadata.google.internal/",
        "https://%6cocalhost./",
        "https://b.example:22/",
        "https://.b.example/",
        "https://[::ffff:127.0.0.1]/",
        "https://2130706433/",
        "https://017700000001/",
        "https://169.254.169.254/",
        "https://LOCALHOST/",
        "https://user@b.example/",
        "https://b.example:443/",
        "https://bücher.example/",  # raw Unicode IDN
        "https://a.b.example./",
    ],
)
def test_unsafe_url_reasons_rejects_unsafe_urls(url: str):
    assert unsafe_url_reasons(url) != []


# --- assert_resolves_public: resolution layer -------------------------------------


def _resolver(addresses: list[str]):
    async def resolve(_hostname: str) -> list[str]:
        return addresses

    return resolve


def _raising_resolver(exc: Exception):
    async def resolve(_hostname: str):
        raise exc

    return resolve


@pytest.mark.parametrize(
    "address",
    [
        "93.184.216.34",  # public
    ],
)
def test_assert_resolves_public_accepts_a_public_address(address: str):
    reasons = asyncio.run(
        assert_resolves_public("example.com", resolver=_resolver([address]))
    )
    assert reasons == []


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",  # loopback
        "10.0.0.5",  # RFC 1918
        "172.16.0.5",
        "192.168.1.5",
        "169.254.1.1",  # link-local
        "100.64.0.1",  # CGNAT
        "::1",  # loopback v6
        "fc00::1",  # unique-local v6
        "fe80::1",  # link-local v6
    ],
)
def test_assert_resolves_public_rejects_non_public_addresses(address: str):
    reasons = asyncio.run(
        assert_resolves_public("example.com", resolver=_resolver([address]))
    )
    assert reasons != []


def test_assert_resolves_public_rejects_when_any_address_is_private():
    reasons = asyncio.run(
        assert_resolves_public("example.com", resolver=_resolver(["93.184.216.34", "10.0.0.1"]))
    )
    assert reasons != []


def test_assert_resolves_public_rejects_nat64_embedding_a_private_address():
    # 64:ff9b::a00:1 -- NAT64 well-known prefix embedding 10.0.0.1.
    reasons = asyncio.run(
        assert_resolves_public("example.com", resolver=_resolver(["64:ff9b::a00:1"]))
    )
    assert reasons != []


def test_assert_resolves_public_accepts_nat64_embedding_a_public_address():
    # 64:ff9b::5db8:d822 -- NAT64 well-known prefix embedding 93.184.216.34.
    reasons = asyncio.run(
        assert_resolves_public("example.com", resolver=_resolver(["64:ff9b::5db8:d822"]))
    )
    assert reasons == []


def test_assert_resolves_public_rejects_when_resolution_fails():
    reasons = asyncio.run(
        assert_resolves_public("example.com", resolver=_raising_resolver(OSError("nope")))
    )
    assert reasons != []


def test_assert_resolves_public_rejects_empty_resolution():
    reasons = asyncio.run(assert_resolves_public("example.com", resolver=_resolver([])))
    assert reasons != []


def test_assert_resolves_public_times_out_on_a_resolver_that_never_returns():
    # Fix round 2, item 3: a hanging resolver is a failure, not a hang.
    # Sleeps far longer than the timeout given below -- bounded so this
    # test itself can never take more than a fraction of a second, even
    # before the fix exists to actually cancel it.
    async def never_returns(_hostname: str) -> list[str]:
        await asyncio.sleep(60)
        return ["93.184.216.34"]  # pragma: no cover - never reached in time

    async def run():
        return await asyncio.wait_for(
            assert_resolves_public("example.com", resolver=never_returns, timeout=0.05),
            timeout=2.0,
        )

    reasons = asyncio.run(run())
    assert reasons != []


# --- ensure_safe_to_fetch: combined entry point -----------------------------------


def test_ensure_safe_to_fetch_rejects_before_resolving_when_syntactically_unsafe():
    calls = {"n": 0}

    async def resolver(_hostname: str) -> list[str]:
        calls["n"] += 1
        return ["93.184.216.34"]

    reasons = asyncio.run(ensure_safe_to_fetch("http://example.com/x", resolver=resolver))
    assert reasons != []
    assert calls["n"] == 0  # never resolved -- the syntactic check failed first


def test_ensure_safe_to_fetch_resolves_when_syntactically_safe():
    reasons = asyncio.run(
        ensure_safe_to_fetch("https://example.com/x", resolver=_resolver(["93.184.216.34"]))
    )
    assert reasons == []


def test_ensure_safe_to_fetch_rejects_when_resolution_is_private():
    reasons = asyncio.run(
        ensure_safe_to_fetch("https://example.com/x", resolver=_resolver(["127.0.0.1"]))
    )
    assert reasons != []
