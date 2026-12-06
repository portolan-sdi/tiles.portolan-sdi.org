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

import json
import re
from collections.abc import Iterator
from functools import lru_cache
from typing import Any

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

#: task-6 review fix round 2, item 1: every publisher-derived text that
#: reaches a page or a public index document is capped to one of these
#: lengths/counts via ``display_text``/``display_notes``/``display_layers``
#: below. The manifest itself (``manifest/full.json``) is never altered --
#: only the display-building code in ``documents.py``/``pages.py`` applies
#: these.
MAX_TITLE_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 1000
MAX_NOTE_LENGTH = 300
MAX_NOTES_PER_STYLE = 20
MAX_LAYER_ID_LENGTH = 200
MAX_LAYERS_IN_INDEX = 1000
MAX_LICENSE_LENGTH = 100

# ---------------------------------------------------------------------------
# One measure for every text cap: the bytes of the escaped JSON encoding
# (review fix round 5, ruling 1).
#
# Four rounds of caps counted *characters* while the size budgets counted
# the escaped bytes that actually reach a file. One non-BMP character is one
# character, twelve bytes of "\udXXX\udXXX" in JSON and four bytes in UTF-8
# HTML -- so a 200-character cap admitted 2,400 bytes, and the reviewer's
# 1,500 layers of 250 x U+1D54F ids plus a 50,000 x U+1D54F title/
# description/attribution measured a 996,373-byte manifest record where
# 400,000 was the ceiling. Every cap below is now expressed in those bytes,
# at intake (``crawl.py``) and at display (``documents.py``/``pages.py``);
# the character caps above remain as an additional lower bound, but the byte
# caps are the ones that hold for every alphabet.
# ---------------------------------------------------------------------------

MAX_TITLE_JSON_BYTES = 800
MAX_DESCRIPTION_JSON_BYTES = 4000
MAX_LICENSE_JSON_BYTES = 400
MAX_ATTRIBUTION_JSON_BYTES = 2000
MAX_NOTE_JSON_BYTES = 1200
MAX_LAYER_ID_JSON_BYTES = 800
MAX_FIELD_KEY_JSON_BYTES = 800
MAX_FIELD_VALUE_JSON_BYTES = 800

#: Lone surrogates, U+D800-U+DFFF (contracts.md §8 "Bounds": stripped
#: everywhere a control character is). ``json.loads('{"t":"a\\ud800b"}')``
#: yields one happily, and the containing string then has no UTF-8
#: encoding at all -- ``str.encode`` raises ``UnicodeEncodeError``. Left in
#: place, one such character in one publisher's title aborted the whole
#: nightly build in the pages step, after a partial tree had been written
#: (task-13 brief A1). Python's ``re`` matches these code points in a
#: ``str`` pattern like any other, so they simply join the character
#: classes below.
_LONE_SURROGATES = "\ud800-\udfff"

#: ASCII control characters (C0 and DEL) and lone surrogates.
_CONTROL_CHAR_RE = re.compile(f"[\x00-\x1f\x7f{_LONE_SURROGATES}]")
#: The same, but excluding tab/newline/CR -- plain_attribution's own
#: whitespace-collapsing step (below) already turns those into a single
#: space; stripping them first instead would delete them outright and
#: wrongly glue adjacent words together (review fix round 3, item 1c).
_CONTROL_CHAR_EXCEPT_WHITESPACE_RE = re.compile(
    f"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f{_LONE_SURROGATES}]"
)
#: Unicode bidirectional override/isolate characters (task-6 review fix
#: round 2, item 1): embedding/override U+202A-U+202E and isolate
#: U+2066-U+2069. Left in display text, these can make a string render in
#: a visually misleading direction or hide trailing characters.
_BIDI_CONTROL_RE = re.compile("[‪-‮⁦-⁩]")
_ELLIPSIS = "…"
#: The ellipsis's own cost inside a JSON string ("\\u2026").
_ELLIPSIS_JSON_BYTES = 6


@lru_cache(maxsize=4096)
def _char_json_bytes(char: str) -> int:
    """How many bytes one character takes inside a JSON string (its escaped
    form: 12 for a non-BMP character, 6 for ``\\u2026``, 2 for ``\\"``, 1
    for a plain ASCII character)."""
    return len(json.dumps(char)) - 2


def json_len(value: str) -> int:
    """The length of ``value``'s JSON encoding -- the bytes that actually get
    written (``json.dumps`` with its default ``ensure_ascii=True``), quotes
    included. The one measure every text cap in this package uses (review
    fix round 5, ruling 1)."""
    return len(json.dumps(value))


def cut_to_json_bytes(text: str, limit: int) -> str:
    """``text`` cut so that ``json_len`` of the result is at most ``limit``.

    Cuts on whole-character boundaries, so it can never split a surrogate
    pair or any other escape sequence, and appends an ellipsis *within* the
    limit when it had to cut (so the result still fits). A limit too small
    for the two quotes and the ellipsis yields ``""``. Idempotent: cutting
    an already-cut value returns it unchanged.
    """
    if json_len(text) <= limit:
        return text
    budget = limit - 2 - _ELLIPSIS_JSON_BYTES
    if budget < 0:
        return ""
    kept: list[str] = []
    used = 0
    for char in text:
        size = _char_json_bytes(char)
        if used + size > budget:
            break
        used += size
        kept.append(char)
    return "".join(kept) + _ELLIPSIS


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

    The 500-character cut is an additional lower bound; what actually holds
    for every alphabet is ``MAX_ATTRIBUTION_JSON_BYTES`` of escaped JSON
    (review fix round 5, ruling 1), applied to the *escaped* result, since
    entity escaping can inflate 500 characters of ``&`` into 2,500. The
    byte-wise cut walks the plain text an entity at a time, so it can no
    more land inside an ``&amp;`` than the character cut could.
    """
    if not isinstance(text, str):
        return ""
    # Review fix round 3, item 1c: control characters (except
    # tab/newline/CR, which the whitespace-collapse step below already
    # turns into a single space) and Unicode bidirectional override/
    # isolate characters are stripped before any other step, so
    # attribution text can't carry either into the one display position
    # that previously had neither.
    stripped = _BIDI_CONTROL_RE.sub("", _CONTROL_CHAR_EXCEPT_WHITESPACE_RE.sub("", text))
    without_tags = _TAG_RE.sub("", stripped)
    collapsed = _WHITESPACE_RE.sub(" ", without_tags).strip()
    cut = collapsed[:MAX_ATTRIBUTION_LENGTH]
    escaped: list[str] = []
    used = 2  # the two quotes json_len counts
    for char in cut:
        entity = _ATTRIBUTION_ESCAPES.get(char, char)
        size = sum(_char_json_bytes(piece) for piece in entity)
        if used + size > MAX_ATTRIBUTION_JSON_BYTES:
            break
        used += size
        escaped.append(entity)
    return "".join(escaped)


#: The escaping ``plain_attribution`` performs, as a per-character map, so
#: the byte-wise cut above can price each character's escaped form without
#: ever cutting inside an entity. Kept in the same order the four chained
#: ``str.replace`` calls applied (``&`` first), which this map makes
#: order-independent anyway: each input character is escaped exactly once.
_ATTRIBUTION_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}


def display_text(
    text: object, limit: int, *, byte_limit: int | None = None, preserve_newlines: bool = False
) -> str:
    """Plain display text for any publisher-derived field that reaches a
    page or a public index document (task-6 review fix round 2, item 1).

    Not a string (including ``None``) -> ``""``. Control characters and
    Unicode bidirectional override/isolate characters are stripped, then
    the result is cut to ``limit`` characters with a trailing ellipsis
    when it was longer. Unlike ``plain_attribution``, this does not strip
    tags or escape HTML-significant characters -- it is for text that a
    template will still auto-escape itself, not for attribution (which a
    map client renders as raw HTML, so it must already be escaped here).

    ``preserve_newlines=True`` (review fix round 3, found while verifying
    byte-identical live output) keeps tab/newline/CR instead of stripping
    them like any other control character -- for a genuinely multi-line
    field such as a markdown description, where deleting every line break
    runs every paragraph together into one unreadable blob. A single-line
    position (a title, a licence, a layer id) should leave this ``False``.

    ``byte_limit`` (review fix round 5, ruling 1) additionally cuts the
    result to that many bytes of escaped JSON via ``cut_to_json_bytes`` --
    the bound that holds for every alphabet, where ``limit`` alone admits
    twelve bytes per non-BMP character. Both are applied; the smaller wins.
    """
    if not isinstance(text, str):
        return ""
    control_re = _CONTROL_CHAR_EXCEPT_WHITESPACE_RE if preserve_newlines else _CONTROL_CHAR_RE
    cleaned = _BIDI_CONTROL_RE.sub("", control_re.sub("", text))
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + _ELLIPSIS
    if byte_limit is not None:
        cleaned = cut_to_json_bytes(cleaned, byte_limit)
    return cleaned


def display_notes(
    notes: object,
    *,
    note_limit: int = MAX_NOTE_LENGTH,
    count_limit: int = MAX_NOTES_PER_STYLE,
    note_byte_limit: int = MAX_NOTE_JSON_BYTES,
) -> list[str]:
    """A style's notes for display (task-6 review fix round 2, item 1):
    each note capped to ``note_limit`` characters and ``note_byte_limit``
    bytes of escaped JSON (review fix round 5, ruling 1), and the list
    itself capped to ``count_limit`` entries with a trailing ``"+N more"``
    marker when there were more. Not a list -> ``[]``."""
    if not isinstance(notes, list):
        return []
    kept = notes[:count_limit]
    capped = [display_text(note, note_limit, byte_limit=note_byte_limit) for note in kept]
    remaining = len(notes) - len(kept)
    if remaining > 0:
        capped.append(f"+{remaining} more")
    return capped


def display_layers(
    layer_ids: object,
    *,
    id_limit: int = MAX_LAYER_ID_LENGTH,
    count_limit: int = MAX_LAYERS_IN_INDEX,
    id_byte_limit: int = MAX_LAYER_ID_JSON_BYTES,
    total_byte_limit: int | None = None,
) -> list[str]:
    """Layer ids for display (task-6 review fix round 2, item 1): each id
    capped to ``id_limit`` characters and ``id_byte_limit`` bytes of escaped
    JSON, and the list itself capped to ``count_limit`` entries and (when
    given) ``total_byte_limit`` bytes of serialized output, whichever comes
    first -- silently; the id list has no natural "+N more" slot the way
    notes do, and its caller carries the true count beside it. Not a list
    -> ``[]``."""
    if not isinstance(layer_ids, list):
        return []
    kept: list[str] = []
    total = 2  # the enclosing "[]"
    for layer_id in layer_ids[:count_limit]:
        shown = display_text(layer_id, id_limit, byte_limit=id_byte_limit)
        if total_byte_limit is not None:
            cost = (0 if not kept else 1) + json_len(shown)
            if total + cost > total_byte_limit:
                break
            total += cost
        kept.append(shown)
    return kept


def bounded_id_list(
    values: object, *, count_limit: int, total_byte_limit: int
) -> list[str]:
    """Whole strings -- never cut -- bounded by count and total written size.

    For a list of *lookup handles* rather than display text (a style key in
    a catalog-index tileset entry, a tileset id in a style entry; task-13
    brief C2): cutting one would leave a key that resolves to nothing,
    which is worse than leaving it out, so an item that does not fit whole
    is dropped whole and the caller carries the true count beside the list.
    Deterministic and order-preserving; anything that is not a string is
    skipped. Not a list -> ``[]``."""
    if not isinstance(values, list):
        return []
    kept: list[str] = []
    total = 2  # the enclosing "[]"
    for value in values:
        if len(kept) >= count_limit:
            break
        if not isinstance(value, str):
            continue
        cost = (0 if not kept else 1) + json_len(value)
        if total + cost > total_byte_limit:
            break
        total += cost
        kept.append(value)
    return kept


def bounded_url_dict(
    pairs: object, *, count_limit: int, total_byte_limit: int
) -> dict[str, str]:
    """``{key: value}`` built from an iterable of ``(key, value)`` string
    pairs -- both whole, never cut -- bounded by count and total written
    size, the dict-shaped twin of ``bounded_id_list`` (task-15 brief: a
    catalog-index tileset entry's ``rendered_urls``). An entry that would
    push the dict's encoded size over ``total_byte_limit`` is dropped
    whole, never truncated, since a cut URL template resolves to nothing;
    the caller measures the real ``json.dumps`` cost rather than guessing
    at one, the same "measure, don't guess" rule every other bound in this
    module follows. Deterministic and order-preserving; anything that
    isn't a ``(str, str)`` pair is skipped. Not a list -> ``{}``."""
    if not isinstance(pairs, list):
        return {}
    kept: dict[str, str] = {}
    total = 2  # the enclosing "{}"
    for item in pairs:
        if len(kept) >= count_limit:
            break
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], str)
            or not isinstance(item[1], str)
        ):
            continue
        key, value = item
        if key in kept:
            continue
        cost = (0 if not kept else 1) + json_len(key) + 1 + json_len(value)
        if total + cost > total_byte_limit:
            break
        total += cost
        kept[key] = value
    return kept


#: The exact four entities ``plain_attribution`` introduces, and nothing
#: else (review fix round 3, item 2).
_ATTRIBUTION_ENTITY_RE = re.compile(r"&amp;|&lt;|&gt;|&quot;")
_ATTRIBUTION_ENTITY_MAP = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"'}


def decode_plain_attribution_entities(text: str) -> str:
    """Reverse exactly the four entities ``plain_attribution`` introduces,
    in a single left-to-right pass (task-6 review fix round 2, item 4;
    fixed for real in review fix round 3, item 2).

    ``plain_attribution``'s output is entity-escaped because a TileJSON
    consumer (a map client) renders attribution as HTML. A page that
    renders the same text through a template with autoescaping on would
    otherwise escape it a *second* time (showing a literal "&amp;"
    instead of "&"); decoding first, here, means the page and a DOM
    ``textContent`` assignment on the client both show identical
    characters, without either ever marking the text "safe" to skip its
    own escaping.

    Chaining four separate ``str.replace`` calls (the original
    implementation) is **not** a single pass: replacing ``&amp;`` -> ``&``
    first can turn ``&amp;lt;`` into ``&lt;``, which the *next* ``.replace
    ("&lt;", "<")`` call then finds and decodes a second time, over-
    unescaping ``&amp;lt;script&amp;gt;`` (attribution text that already
    contained the literal characters ``&lt;script&gt;``, escaped once)
    all the way down to a real ``<script>`` tag -- a stored-XSS bug, not
    a cosmetic one. A single ``re.sub`` with an alternation of all four
    entities decodes each one exactly once, in its original position,
    and never rescans text a replacement just produced.
    """
    return _ATTRIBUTION_ENTITY_RE.sub(lambda match: _ATTRIBUTION_ENTITY_MAP[match.group(0)], text)


# ---------------------------------------------------------------------------
# input-boundary bounding (task-6 review fix round 3, item 1)
#
# Three rounds of review capped individual *output* positions (a title
# here, a note there) one at a time, and each round the reviewer found
# another uncapped one -- because the real gap was never any single
# output position, it was that nothing unbounded is stopped at the point
# it *enters* the manifest. These functions are the input-boundary layer:
# ``bounded_vector_layers``/``bounded_layer_ids`` are applied where
# ``probe.py`` and ``crawl.py`` first read archive metadata and registry
# data; ``bounded_url`` the same, for every publisher URL. The output caps
# above stay as a second layer (defense in depth, and because a URL still
# needs truncated *display* text even once it's known to be well-formed).
# ---------------------------------------------------------------------------

#: bounded_vector_layers (review fix round 3, item 1a).
MAX_VECTOR_LAYERS = 1000
MAX_VECTOR_LAYER_ID_LENGTH = 500
MAX_VECTOR_LAYER_DESCRIPTION_LENGTH = 1000
MAX_VECTOR_LAYER_FIELDS = 500
MAX_FIELD_KEY_LENGTH = 200
MAX_FIELD_VALUE_LENGTH = 200
MIN_ZOOM_BOUND = 0
MAX_ZOOM_BOUND = 30

#: bounded_layer_ids (review fix round 3, item 1a).
MAX_LAYER_IDS = 1000
MAX_LAYER_ID_RAW_LENGTH = 500

#: Total serialized-output budgets (review fix round 4, item 1a/1b). The
#: per-field caps above bound one field at a time; multiplied out they still
#: admitted a 205.6MB ``vector_layers`` list (1,000 layers x 500 fields of
#: 200-character keys and values), so each of the two list-shaped bounding
#: functions below also accumulates the size of what it has accepted and
#: stops accepting once the next item would take the total past its budget.
VECTOR_LAYERS_BUDGET_BYTES = 262_144
LAYER_IDS_BUDGET_BYTES = 65_536

#: Per JSON item (an object, an array, a member, an array element) added to
#: the running total on top of its compact ``json.dumps`` length, so the
#: total is an upper bound on the *indented* encoding ``siteio.write_json``
#: actually writes (``sort_keys=True, indent=2``), not only on the compact
#: one: indenting adds at most a newline, eight spaces of indentation and
#: the space after a colon per item (ten bytes) at the deepest nesting
#: these structures reach, so this allowance is never too small.
_JSON_INDENT_ALLOWANCE = 24

#: bounded_url (review fix round 3, item 1a).
MAX_URL_LENGTH = 2048

#: And the same bound in WRITTEN bytes (contracts.md §8, amended; fix round
#: 1, I9): the character cap admitted a 2,048-character non-BMP URL worth
#: 24,576 written bytes, which pushed a catalog-index entry to 70,198 B
#: against its 64,000 B ceiling. Measured without the two JSON quotes, so a
#: 2,048-character ASCII URL -- the real-world maximum -- still passes.
MAX_URL_JSON_BYTES = 2048

_WHITESPACE_CHAR_RE = re.compile(r"\s")


def strip_control_chars(value: object) -> str:
    """``value`` with every ASCII control character and lone surrogate
    removed, and nothing else changed (contracts.md §8 "Bounds").

    For an identifier that must be kept verbatim apart from characters that
    can never legitimately appear in one -- a STAC collection id, which is
    a manifest lookup key, not display text, so it is neither cut nor
    ellipsized here. Anything that is not a string becomes ``""``."""
    if not isinstance(value, str):
        return ""
    return _CONTROL_CHAR_RE.sub("", value)


def _clean_id(value: str, limit: int) -> str:
    """Control characters stripped, then cut to ``limit`` characters (no
    ellipsis -- this is an input-boundary id, not display text)."""
    return _CONTROL_CHAR_RE.sub("", value)[:limit]


def _in_zoom_range(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and (
        MIN_ZOOM_BOUND <= value <= MAX_ZOOM_BOUND
    )


def _field_pairs(value: object) -> Iterator[tuple[str, str] | None]:
    """The bounded ``(key, value)`` pairs of one layer's ``fields`` map, in
    input order, with ``None`` for each input pair that was refused.

    At most ``MAX_VECTOR_LAYER_FIELDS`` entries; keys and values are
    control-stripped, cut to 200 characters and to
    ``MAX_FIELD_KEY_JSON_BYTES``/``MAX_FIELD_VALUE_JSON_BYTES`` bytes of
    escaped JSON (review fix round 5, ruling 1 -- 200 characters of non-BMP
    text is 2,400 bytes). A pair that is not a string pair, whose key is
    empty after stripping, or whose key collides with one already yielded
    (first occurrence wins -- a later one would silently overwrite it, and
    charging the budget for a member that never appears in the output is
    how the budget drifts from the truth) is refused: the generator yields
    ``None`` so the caller can count it exactly (ruling 8). The caller
    decides how many of the surviving pairs the total budget leaves room
    for."""
    if not isinstance(value, dict):
        return
    seen: set[str] = set()
    for key, field_value in list(value.items())[:MAX_VECTOR_LAYER_FIELDS]:
        if not isinstance(key, str) or not isinstance(field_value, str):
            yield None
            continue
        safe_key = cut_to_json_bytes(
            _clean_id(key, MAX_FIELD_KEY_LENGTH), MAX_FIELD_KEY_JSON_BYTES
        )
        if not safe_key or safe_key in seen:
            yield None
            continue
        seen.add(safe_key)
        yield safe_key, cut_to_json_bytes(
            _clean_id(field_value, MAX_FIELD_VALUE_LENGTH), MAX_FIELD_VALUE_JSON_BYTES
        )


def _compact_length(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def _member_cost(key: str, value: object, *, first: bool = False) -> int:
    """The exact number of bytes adding ``key: value`` to an object adds to
    its compact encoding (the separating comma, the quoted key, the colon
    and the encoded value), plus one indentation allowance."""
    return (
        (0 if first else 1)
        + _compact_length(key)
        + 1
        + _compact_length(value)
        + _JSON_INDENT_ALLOWANCE
    )


def bounded_vector_layers(value: object) -> tuple[list[dict[str, Any]], int]:
    """Rebuild an archive's ``vector_layers`` metadata into new, bounded
    layer dicts (review fix round 3, item 1a): the probe input boundary.

    Each kept layer is built fresh with only: ``id`` (required -- a
    string, control characters stripped, cut to 500 characters; an item
    without a usable ``id`` is dropped), optional ``description`` (a
    string, cut to 1,000 characters), optional ``minzoom``/``maxzoom``
    (a plain ``int`` -- never ``bool`` -- from 0 to 30, dropped
    otherwise), optional ``fields`` (rebuilt string -> string, at most
    500 entries, each key and value control-stripped, cut to 200
    characters and to 800 bytes of escaped JSON, colliding keys refused).
    A non-object item, or one with no usable ``id``, is
    dropped. At most 1,000 layers are kept overall. Not a list -> ``([],
    0)``.

    On top of those per-field caps the function accumulates the serialized
    size of everything it has accepted and stops once the next item would
    take the total past ``VECTOR_LAYERS_BUDGET_BYTES`` (review fix round 4,
    item 1a): first further ``fields`` entries within the layer being
    built, then every further layer. The running total is an exact byte
    computation over the compact encoding plus a per-item indentation
    allowance, so it is an upper bound on the serialized length of the
    returned list in either encoding. A layer is never emitted
    half-valid -- it always carries its ``id``; a layer whose ``id`` alone
    would not fit in what is left of the budget is dropped whole. The
    function is deterministic and order-preserving: the same input always
    yields the same prefix of layers, in input order.

    Returns ``(bounded_layers, dropped_count)``, where the count is exactly
    the number of refused items (review fix round 5, ruling 8): one for each
    layer that is not emitted, one for each ``fields`` entry that is not
    emitted (whether refused on its own merits -- not a string pair, an
    empty key, a key colliding with one already kept -- or refused by the
    budget), and one for each ``description``/``minzoom``/``maxzoom`` member
    a layer offered and did not get. A layer that is not emitted at all
    counts once, not once per member it would have had. The count becomes a
    probe note (never a probe failure) when it is nonzero.
    """
    if not isinstance(value, list):
        return [], 0

    kept: list[dict[str, Any]] = []
    dropped = 0
    total = 2  # the enclosing "[]"
    for index, item in enumerate(value):
        if len(kept) >= MAX_VECTOR_LAYERS:
            dropped += len(value) - index
            break
        if not isinstance(item, dict):
            dropped += 1
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str):
            dropped += 1
            continue
        clean_id = _clean_id(raw_id, MAX_VECTOR_LAYER_ID_LENGTH)
        if not clean_id:
            dropped += 1
            continue

        layer: dict[str, Any] = {"id": clean_id}
        # the layer object itself, its "id" member, and the comma that
        # separates it from the layer before it.
        cost = (
            (0 if not kept else 1)
            + _compact_length(layer)
            + 2 * _JSON_INDENT_ALLOWANCE
        )
        if total + cost > VECTOR_LAYERS_BUDGET_BYTES:
            dropped += len(value) - index
            break
        total += cost

        # Everything this layer offers, in a fixed order, so that what is
        # refused can be counted exactly (review fix round 5, ruling 8).
        optional: list[tuple[str, Any]] = []
        description = item.get("description")
        if isinstance(description, str):
            optional.append(
                ("description", display_text(description, MAX_VECTOR_LAYER_DESCRIPTION_LENGTH))
            )
        for key in ("minzoom", "maxzoom"):
            zoom = item.get(key)
            if _in_zoom_range(zoom):
                optional.append((key, zoom))
        offers_fields = "fields" in item
        pairs: list[tuple[str, str] | None] = (
            list(_field_pairs(item.get("fields"))) if offers_fields else []
        )
        # a pair refused on its own merits (not a string pair, an empty key,
        # or a key that collides with one already kept) is refused whatever
        # the budget does.
        dropped += sum(1 for pair in pairs if pair is None)
        usable_pairs = [pair for pair in pairs if pair is not None]

        exhausted = False
        emitted_optional = 0
        for key, member in optional:
            cost = _member_cost(key, member)
            if total + cost > VECTOR_LAYERS_BUDGET_BYTES:
                exhausted = True
                break
            total += cost
            layer[key] = member
            emitted_optional += 1
        dropped += len(optional) - emitted_optional

        emitted_pairs = 0
        if offers_fields:
            # the "fields" member plus the (so far empty) object it holds.
            cost = _member_cost("fields", {}) + _JSON_INDENT_ALLOWANCE
            if exhausted or total + cost > VECTOR_LAYERS_BUDGET_BYTES:
                exhausted = True
            else:
                total += cost
                fields: dict[str, str] = {}
                for field_key, field_value in usable_pairs:
                    cost = _member_cost(field_key, field_value, first=not fields)
                    if total + cost > VECTOR_LAYERS_BUDGET_BYTES:
                        exhausted = True
                        break
                    total += cost
                    fields[field_key] = field_value
                    emitted_pairs += 1
                layer["fields"] = fields
        dropped += len(usable_pairs) - emitted_pairs

        kept.append(layer)
        if exhausted:
            dropped += len(value) - index - 1
            break

    return kept, dropped


def bounded_layer_ids(value: object) -> list[str]:
    """Bound a ``default_layers``/``pmtiles:layers`` list (review fix
    round 3, item 1a): each item must be a non-empty string (control
    characters stripped, cut to 500 characters); anything else is
    dropped silently (this is a registry-crawl-time bound, not a probe
    outcome, so there is no run to attach a note to). At most 1,000 ids
    are kept, and -- review fix round 4, item 1b -- no more than
    ``LAYER_IDS_BUDGET_BYTES`` of serialized output in total: the running
    total is computed the same exact way ``bounded_vector_layers`` computes
    its own, so it is an upper bound on the serialized length of the
    returned list, and the first id that would take the total past the
    budget stops the list there (deterministic, order-preserving). Not a
    list -> ``[]``."""
    if not isinstance(value, list):
        return []
    kept: list[str] = []
    total = 2  # the enclosing "[]"
    for item in value:
        if len(kept) >= MAX_LAYER_IDS:
            break
        if not isinstance(item, str):
            continue
        clean = _clean_id(item, MAX_LAYER_ID_RAW_LENGTH)
        if not clean:
            continue
        cost = (
            (0 if not kept else 1) + _compact_length(clean) + _JSON_INDENT_ALLOWANCE
        )
        if total + cost > LAYER_IDS_BUDGET_BYTES:
            break
        total += cost
        kept.append(clean)
    return kept


def bounded_url(value: object) -> str | None:
    """A publisher URL, bounded at the point it enters the manifest
    (review fix round 3, item 1a): a string of at most 2,048 characters
    with no control character and no whitespace, else ``None`` -- this
    rejects outright rather than truncating, since a URL cut mid-string
    is not a shorter version of the same URL, it is a different,
    probably-broken one."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) > MAX_URL_LENGTH:
        return None
    if json_len(value) - 2 > MAX_URL_JSON_BYTES:
        return None
    if _CONTROL_CHAR_RE.search(value) or _WHITESPACE_CHAR_RE.search(value):
        return None
    return value
