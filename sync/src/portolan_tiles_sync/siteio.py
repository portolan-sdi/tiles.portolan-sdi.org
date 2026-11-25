"""The one writer every part of the sync job uses to put bytes into the
built output tree (contracts.md §8, task-6 brief part A).

``site_path`` validates a site-bucket key (contracts.md §2: a key equals a
URL path without the leading slash) and resolves it to a real filesystem
path, refusing anything that could escape ``out_dir`` -- an absolute key, an
empty/``.``/``..`` segment, a backslash, a control character, a non-NFC
form, a key over 1024 characters or a segment over 240 UTF-8 bytes, or a
resolved path (following any symlink in the way) that lands outside
``out_dir``. These length limits bound the *key* only, not the resulting
absolute path: if ``out_dir`` itself is deeply nested or has a very long
path of its own, a key within every limit above can still make the
combined absolute path exceed the operating system's own path-length
limit, which surfaces as an ``OSError`` (e.g. ``ENAMETOOLONG``) from the
filesystem call itself, not a ``ValueError`` from here -- the limits catch
the case this module can see (the key), not every possible ``out_dir``.
``write_site_file`` writes through it atomically: a temporary file is
created in the destination's own directory and then renamed over the final
path, so a reader never observes a partially written file and a crash
mid-write never leaves a corrupt destination behind; any ``OSError`` during
the write (including the long-combined-path case above) is re-raised
unchanged after that cleanup, never swallowed or wrapped.

No other module in this package may open a file for writing under the
output directory; ``tests/test_siteio.py`` enforces that with an
AST-based scanner (not a text/regex grep) over the rest of the package,
resolving import aliases and flagging ``.write_text``/``.write_bytes``,
``open(...)``/``.open(...)`` with a writing or non-literal mode,
``shutil.copy*``/``move``, ``os.replace``/``rename``/``link``/``symlink``,
and any ``tempfile.*`` call -- so every write into the tree goes through
here.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

#: ASCII control characters (C0 and DEL), disallowed anywhere in a key.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

#: Review fix round 1, item 5: refuse an over-long key (or segment) with a
#: clean ValueError before any filesystem call, rather than letting the
#: OS fail the write with an OSError (e.g. ENAMETOOLONG) partway through.
_MAX_KEY_LENGTH = 1024
_MAX_SEGMENT_BYTES = 240


def _validate_key(key: str) -> None:
    """Raise ``ValueError`` for a site-bucket key that is unsafe on its face
    (before any filesystem resolution): absolute, or with an empty, ``.``
    or ``..`` segment, a backslash, a control character, a non-NFC form,
    or a key/segment that is too long (contracts.md §8; review fix round 1)."""
    if not key:
        raise ValueError("empty site-bucket key")
    if key.startswith("/"):
        raise ValueError(f"site-bucket key must not be absolute: {key!r}")
    if "\\" in key:
        raise ValueError(f"site-bucket key must not contain a backslash: {key!r}")
    if _CONTROL_CHAR_RE.search(key):
        raise ValueError(f"site-bucket key must not contain a control character: {key!r}")
    if len(key) > _MAX_KEY_LENGTH:
        raise ValueError(f"site-bucket key longer than {_MAX_KEY_LENGTH} characters: {key!r}")
    if unicodedata.normalize("NFC", key) != key:
        raise ValueError(f"site-bucket key is not in Unicode NFC: {key!r}")
    for segment in key.split("/"):
        if segment in ("", ".", ".."):
            raise ValueError(f"site-bucket key has an empty, '.' or '..' segment: {key!r}")
        if len(segment.encode("utf-8")) > _MAX_SEGMENT_BYTES:
            raise ValueError(
                f"site-bucket key has a segment longer than {_MAX_SEGMENT_BYTES} "
                f"UTF-8 bytes: {key!r}"
            )


def site_path(out_dir: Path, key: str) -> Path:
    """The filesystem path for site-bucket ``key`` under ``out_dir``.

    Raises ``ValueError`` for a key that fails ``_validate_key``, or whose
    resolved path (following any symlink along the way) is not inside the
    resolved ``out_dir`` -- so a symlink planted inside the tree can never
    be used to write outside it.
    """
    _validate_key(key)
    out_dir = Path(out_dir)
    base = out_dir.resolve()
    candidate = (out_dir / key).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        raise ValueError(
            f"site-bucket key resolves outside the output directory: {key!r}"
        ) from None
    return candidate


def write_site_file(out_dir: Path, key: str, data: str | bytes) -> Path:
    """Write ``data`` to site-bucket ``key`` under ``out_dir``, atomically.

    ``data`` may be ``str`` (encoded as UTF-8) or ``bytes``. Parent
    directories are created as needed. The write goes through a temporary
    file created in the destination's own directory, then ``os.replace``;
    the temporary file is removed if anything goes wrong before the
    replace completes, so a failure never leaves a stray temp file or a
    partially written destination. Any ``OSError`` raised during the
    write (a full disk, a permissions problem, ...) is re-raised
    unchanged after that cleanup -- it is never swallowed or wrapped.
    """
    path = site_path(out_dir, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = data.encode("utf-8") if isinstance(data, str) else data

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    return path


def json_body(data: Any) -> str:
    """The exact text ``write_json`` writes for ``data``: deterministic JSON
    with sorted keys, a two-space indent, a trailing newline and
    ``allow_nan=False`` (contracts.md §8: unchanged documents must not
    re-upload nightly, and a non-finite number must never reach a published
    document).

    Separate from ``write_json`` so a caller that must know a document's
    size *before* deciding to write it (``documents.py``'s
    ``MAX_DOCUMENT_BYTES`` net) measures the very bytes that would be
    written, rather than its own second guess at the encoding."""
    return json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n"


def write_json(out_dir: Path, key: str, data: Any) -> Path:
    """Write ``data`` as deterministic JSON (``json_body``) through
    ``write_site_file``."""
    return write_site_file(out_dir, key, json_body(data))
