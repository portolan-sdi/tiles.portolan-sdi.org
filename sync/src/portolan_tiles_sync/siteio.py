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
import shutil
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

#: Lone surrogates (U+D800-U+DFFF). ``str.encode("utf-8")`` has no encoding
#: for one and raises ``UnicodeEncodeError``; before task-13's group A, one
#: in one publisher's title aborted the whole nightly build here, in the
#: pages step, after a partial tree had already been written. Every intake
#: function now strips them (``sanitize``), and this is the last line of
#: defence: whatever reaches the writer is written, with any surviving lone
#: surrogate replaced by U+FFFD rather than raising.
_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def encode_text(text: str) -> bytes:
    """``text`` as UTF-8 bytes, with every lone surrogate replaced by
    U+FFFD (task-13 brief A1). Never raises ``UnicodeEncodeError``."""
    return _LONE_SURROGATE_RE.sub("�", text).encode("utf-8")


#: A surrogate escape in ``json.dumps(..., ensure_ascii=True)`` output: an
#: escaped backslash FIRST (``\\\\`` in the JSON text -- a literal
#: backslash character, doubled by the encoder; fix round 2, M1), then a
#: valid PAIR (a high escape immediately followed by a low one, which is
#: how every astral character -- an emoji -- is spelled), then a single
#: surrogate escape. Checking the escaped backslash first matters: without
#: it, a value that merely *contains* the literal characters ``\ud800`` --
#: a Windows path fragment, a regex, anything -- is encoded with its
#: backslash doubled, and the second half of that doubled escape was
#: mistaken for the start of a fresh ``\u`` escape, corrupting a harmless
#: string. Consuming ``\\\\`` as its own token first means the character
#: after it is never re-examined as if it followed a single backslash.
_JSON_SURROGATE_ESCAPE_RE = re.compile(
    r"\\\\"
    r"|\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[dD][89abcdefABCDEF][0-9a-fA-F]{2}"
)

#: The JSON escape for U+FFFD, which is what a lone surrogate becomes.
_REPLACEMENT_ESCAPE = "\\ufffd"

#: The cheap pre-check: ``ensure_ascii=True`` spells every surrogate half as
#: ``\ud…`` or ``\uD…``, so a document with neither substring cannot contain
#: one and skips the scan entirely. That keeps the common case (a 20 MB
#: manifest of ASCII text) at one substring search rather than a full regex
#: pass -- see ``tests/test_surrogates.py``'s measurement.
_SURROGATE_ESCAPE_HINTS = ("\\ud", "\\uD")


def _replace_lone_surrogate_escapes(text: str) -> str:
    """``text`` (already ``ensure_ascii=True`` JSON) with every UNPAIRED
    surrogate escape replaced by the escape for U+FFFD, and every valid
    pair left exactly as it was.

    contracts.md §8: "JSON written to the tree never decodes to a lone
    surrogate." Escaping one is not enough -- ``json.loads`` of ``\\ud800``
    yields the lone surrogate straight back, which is how fix round 0's
    "last line of defence" missed every JSON document it wrote.
    """
    if not any(hint in text for hint in _SURROGATE_ESCAPE_HINTS):
        return text

    def _sub(match: re.Match[str]) -> str:
        token = match.group()
        # An escaped backslash (2 chars) or a valid surrogate pair (12
        # chars) is left exactly as it was; only a lone 6-char surrogate
        # escape is replaced.
        if token == "\\\\" or len(token) == 12:
            return token
        return _REPLACEMENT_ESCAPE

    return _JSON_SURROGATE_ESCAPE_RE.sub(_sub, text)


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
    body = encode_text(data) if isinstance(data, str) else data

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


#: The file whose presence makes a directory a previous build of this job.
PREVIOUS_BUILD_MARKER = "manifest/full.json"


def is_empty(out_dir: Path) -> bool:
    """Whether ``out_dir`` does not exist or holds nothing at all."""
    out_dir = Path(out_dir)
    if not out_dir.exists():
        return True
    if not out_dir.is_dir():
        return False
    return not any(out_dir.iterdir())


def looks_like_a_previous_build(out_dir: Path) -> bool:
    """Whether ``out_dir`` holds a previous build of this job, which is the
    only thing ``build --overwrite`` may empty (contracts.md §6)."""
    return (Path(out_dir) / PREVIOUS_BUILD_MARKER).is_file()


def empty_site_dir(out_dir: Path) -> None:
    """Remove everything inside ``out_dir``, leaving the directory itself.

    Lives here because ``siteio`` is the one module allowed to touch the
    output tree -- the same reason nothing else may write into it. A
    missing directory is a no-op.

    Refuses a target that is not somewhere a build output could plausibly
    be: a filesystem root, a path with no parent, or a symlink. Deleting is
    the one operation in this package with no undo, so it does not rely on
    its caller having checked.
    """
    out_dir = Path(out_dir)
    if not out_dir.exists():
        return
    if out_dir.is_symlink():
        raise ValueError(f"refusing to empty a symlink: {out_dir}")
    if not out_dir.is_dir():
        raise ValueError(f"refusing to empty a non-directory: {out_dir}")
    resolved = out_dir.resolve()
    if resolved.parent == resolved:
        raise ValueError(f"refusing to empty a filesystem root: {out_dir}")
    for entry in resolved.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def json_body(data: Any) -> str:
    """The exact text ``write_json`` writes for ``data``: deterministic JSON
    with sorted keys, a two-space indent, a trailing newline and
    ``allow_nan=False`` (contracts.md §8: unchanged documents must not
    re-upload nightly, and a non-finite number must never reach a published
    document).

    Separate from ``write_json`` so a caller that must know a document's
    size *before* deciding to write it (``documents.py``'s
    ``MAX_DOCUMENT_BYTES`` net) measures the very bytes that would be
    written, rather than its own second guess at the encoding.

    Every unpaired surrogate escape is replaced by the escape for U+FFFD,
    so the written document never DECODES to a lone surrogate
    (contracts.md §8); an astral character's surrogate pair is left
    untouched and decodes back to the same character."""
    return _replace_lone_surrogate_escapes(
        json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n"
    )


def compact_json_body(data: Any) -> str:
    """``json_body``'s own determinism guarantees (sorted keys,
    ``allow_nan=False``, no lone surrogates) with NO pretty-printing --
    for a document whose size is dominated by a large array of small
    numbers, where the 2-space indent's own per-element newline is most
    of the byte cost (measured live: task-17's ``mosaic.json``, up to
    ~1.7x over ``documents.MAX_DOCUMENT_BYTES`` under ``json_body``,
    comfortably under it compact). Never a trailing newline either (no
    caller needs one -- unlike ``json_body``, this is not meant to also
    read nicely with ``cat``).

    Still fully deterministic (same input -> same bytes, every run), so
    contracts.md §8's "unchanged documents must not re-upload nightly"
    holds exactly as it does for ``json_body``'s own output -- this is
    purely a byte-count optimization for documents a human is not meant
    to read directly, never a change to what determinism means."""
    return _replace_lone_surrogate_escapes(
        json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )


def write_json(out_dir: Path, key: str, data: Any) -> Path:
    """Write ``data`` as deterministic JSON (``json_body``) through
    ``write_site_file``."""
    return write_site_file(out_dir, key, json_body(data))
