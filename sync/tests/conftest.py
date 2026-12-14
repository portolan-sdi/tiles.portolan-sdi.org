"""Shared fixtures for the whole test suite.

global-constraints.md: unit tests must not touch the network. The autouse
fixtures below are how that is enforced for the two paths that could
otherwise reach it:

* ``_fake_public_dns`` patches ``urlsafety.DEFAULT_RESOLVER`` -- the
  production default DNS resolver used by ``urlsafety.ensure_safe_to_fetch``
  (and so, transitively, by ``sources.py`` and ``probe.py``'s safety
  checks) -- so no test in this suite ever performs a real DNS lookup.
  The production default itself is never weakened; this only replaces it
  for the duration of a test. Tests that specifically exercise resolver
  behaviour (e.g. ``test_urlsafety.py``) inject their own resolver
  explicitly, which takes precedence over this fixture either way.
* ``_no_duckdb_http`` (#39) closes the one gap that is NOT an ``httpx``
  request and therefore reaches past every ``MockTransport`` a test
  installs: ``duckdb``'s own ``httpfs`` reads in ``mosaics._connect``.
  Mosaic candidates are auto-detected from a collection's own metadata
  now (#36 G2a), and ``tests/fixtures/collections-sample.parquet`` is a
  real registry sample -- three of its collections declare a real
  ``https`` item mirror, so without this fixture, every test that calls
  ``prepare_manifests`` over that sample would quietly fetch real
  ``items.parquet`` files from ``data.source.coop``. A refused read is a
  plain ``duckdb.Error``, which ``mosaics.mosaic_for`` already reports as
  one warning and skips, so a test gets exactly the "mosaic not built"
  outcome an offline run should see. A test that genuinely wants a
  mosaic built points the mirror at a LOCAL parquet file, which this
  fixture lets through untouched.
"""

from __future__ import annotations

import duckdb
import pytest

from portolan_tiles_sync import mosaics, urlsafety
from portolan_tiles_sync.textio import is_http_url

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


@pytest.fixture(autouse=True)
def _no_duckdb_http(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse ``duckdb``'s own HTTP reads of a mosaic's item mirror (see
    the module docstring). Skipped for a ``network``-marked test, which
    the default run deselects anyway (``pyproject.toml``'s ``addopts``)."""
    if request.node.get_closest_marker("network") is not None:
        return
    real_connect = mosaics._connect

    def _connect(url: str):
        if is_http_url(url):
            raise duckdb.Error(
                f"offline test suite: refused a duckdb HTTP read of {url!r} "
                "(tests/conftest.py::_no_duckdb_http)"
            )
        return real_connect(url)

    monkeypatch.setattr(mosaics, "_connect", _connect)
