"""Shared fixtures for the whole test suite.

global-constraints.md: unit tests must not touch the network. The autouse
fixture below patches ``urlsafety.DEFAULT_RESOLVER`` -- the production
default DNS resolver used by ``urlsafety.ensure_safe_to_fetch`` (and so,
transitively, by ``sources.py`` and ``probe.py``'s safety checks) -- so no
test in this suite ever performs a real DNS lookup. The production
default itself is never weakened; this only replaces it for the duration
of a test. Tests that specifically exercise resolver behaviour (e.g.
``test_urlsafety.py``) inject their own resolver explicitly, which takes
precedence over this fixture either way.
"""

from __future__ import annotations

import pytest

from portolan_tiles_sync import urlsafety

#: A documented, real public IP address (example.com, RFC 5737/real
#: allocation), used only so a resolved hostname looks globally routable
#: to ``assert_resolves_public`` without this fixture caring what the
#: fake hostnames in various tests "actually" resolve to.
_PUBLIC_TEST_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def _fake_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolver(_hostname: str) -> list[str]:
        return [_PUBLIC_TEST_ADDRESS]

    monkeypatch.setattr(urlsafety, "DEFAULT_RESOLVER", _resolver)
