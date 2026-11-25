"""Read a small text document from a local path or an HTTPS URL.

Shared by ``crawl.py`` (the registry's ``catalogs.json``/``collections.parquet``
sources) and ``manifest.py`` (re-reading ``catalogs.json`` for
``portolan_registry:generated``), which previously each had their own copy
of this logic (review finding).
"""

from __future__ import annotations

from pathlib import Path
from urllib.request import urlopen


def is_http_url(source: str) -> bool:
    """Whether ``source`` is an ``http://``/``https://`` URL rather than a local path."""
    return source.startswith("http://") or source.startswith("https://")


def read_text(source: str) -> str:
    """Read ``source`` as UTF-8 text, whether it's a local path or an HTTPS URL."""
    if is_http_url(source):
        with urlopen(source) as response:  # noqa: S310 - trusted registry URL
            return response.read().decode("utf-8")
    return Path(source).read_text(encoding="utf-8")
