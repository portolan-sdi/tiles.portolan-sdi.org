"""Shared text sanitizing helpers (contracts.md §8, last bullet).

``plain_attribution`` turns a publisher-supplied attribution string (which
may contain arbitrary HTML) into safe plain text: no markup survives, and
the characters that matter for safe embedding (``&``, ``<``, ``>``, ``"``)
are entity-escaped. Used by ``styles.py`` for a rewritten source's
``attribution``; later tasks (TileJSON, pages) reuse it for the same field
wherever attribution text appears, which is why it lives in its own module
rather than inside ``styles.py``.
"""

from __future__ import annotations

import re

#: Matches one HTML tag, open or close: "<", an optional "/", then a letter
#: or "!" (so a comment/doctype counts too), up to the next ">". Requiring a
#: tag-like start (not just any "<...>" span) means literal "<"/">" used as
#: comparison text (e.g. "A < B") are left as plain text here and escaped
#: below, rather than mistaken for markup. An unterminated "<" with no
#: following ">" never matches either, and is also caught by escaping.
_TAG_RE = re.compile(r"</?[a-zA-Z!][^>]*>")
_WHITESPACE_RE = re.compile(r"\s+")

#: contracts.md §8: attribution text is cut to this many characters.
MAX_ATTRIBUTION_LENGTH = 500


def plain_attribution(text: object) -> str:
    """Plain, safe attribution text (contracts.md §8).

    Tags removed, whitespace collapsed, cut to 500 characters, **then**
    ``&``, ``<``, ``>``, ``"`` escaped (in that order, so the ``&amp;`` this
    introduces is never re-escaped) -- fix round 2, item 6: cutting before
    escaping means the cut can never land in the middle of an entity this
    function itself just introduced (e.g. a truncated ``&amp`` with no
    trailing ``;``); any character the cut keeps is then escaped whole.
    Anything that is not a string (including ``None``) becomes ``""``;
    callers omit the field entirely when this returns ``""``.
    """
    if not isinstance(text, str):
        return ""
    without_tags = _TAG_RE.sub("", text)
    collapsed = _WHITESPACE_RE.sub(" ", without_tags).strip()
    cut = collapsed[:MAX_ATTRIBUTION_LENGTH]
    return (
        cut.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )
