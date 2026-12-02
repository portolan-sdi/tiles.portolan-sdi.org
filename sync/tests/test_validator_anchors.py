"""Every identifier/name validator matches the WHOLE string
(docs/contracts.md §1: "Every pattern in this section is matched against
the whole string (a trailing newline never passes)").

Python's ``$`` also matches immediately before a final ``\\n``, and
``re.match`` only anchors the start -- so a pattern written ``^…$`` and
used with ``.match`` accepts ``"trimet\\n"``. That value then reached
``siteio``, which refuses a key with a control character in it, and the
whole build aborted *after* ``lookup.json`` and ``index.json`` had been
written -- a tree ``publish`` would then accept.

One parametrised test per validator, fed its valid sample plus every
control-character prefix and suffix.
"""

from __future__ import annotations

import re

import pytest

from portolan_tiles_sync import basemaps, ids, pages, sanitize, sources, urlsafety

#: The characters that must never slip past the end (or start) of a pattern.
TRAILERS = ["\n", "\r", "\x00", "\r\n", "\n\n", "\x0b", "\x0c", "\x85", " "]

#: ``(name, predicate, a sample the predicate accepts)`` for every
#: validator in the package that decides whether a string may become an
#: identifier, a name, a segment, a stem, a build, a version or a host.
VALIDATORS = [
    ("ids.is_valid_catalog_id", ids.is_valid_catalog_id, "trimet"),
    ("sources.is_valid_stem", sources.is_valid_stem, "coolmaps"),
    ("basemaps._is_safe_build", basemaps._is_safe_build, "2026-11-18.0"),
    ("basemaps._is_safe_version", basemaps._is_safe_version, "abcdef012345"),
    (
        "basemaps.SET_NAME_RE",
        lambda value: bool(basemaps.SET_NAME_RE.fullmatch(value)),
        "protomaps",
    ),
    (
        "basemaps.STYLE_NAME_RE",
        lambda value: bool(basemaps.STYLE_NAME_RE.fullmatch(value)),
        "light",
    ),
    (
        "pages.BASEMAP_STYLE_NAME_RE",
        lambda value: bool(pages.BASEMAP_STYLE_NAME_RE.fullmatch(value)),
        "light",
    ),
    (
        "urlsafety.unsafe_url_reasons",
        lambda value: not urlsafety.unsafe_url_reasons(value),
        "https://example.com/a.pmtiles",
    ),
    (
        "urlsafety hostname pattern",
        lambda value: bool(urlsafety._HOSTNAME_PATTERN.fullmatch(value)),
        "example.com",
    ),
    ("sanitize.bounded_url", lambda value: sanitize.bounded_url(value) is not None,
     "https://example.com/a.pmtiles"),
]

IDS = [name for name, _predicate, _sample in VALIDATORS]


@pytest.mark.parametrize(("name", "predicate", "sample"), VALIDATORS, ids=IDS)
def test_the_valid_sample_is_accepted(name, predicate, sample):
    """The samples below have to be genuinely valid, or the refusal tests
    would pass for the wrong reason."""
    assert predicate(sample) is True, name


@pytest.mark.parametrize("trailer", TRAILERS)
@pytest.mark.parametrize(("name", "predicate", "sample"), VALIDATORS, ids=IDS)
def test_a_trailing_control_character_is_refused(name, predicate, sample, trailer):
    assert predicate(sample + trailer) is False, f"{name} accepted {sample + trailer!r}"


@pytest.mark.parametrize("trailer", TRAILERS)
@pytest.mark.parametrize(("name", "predicate", "sample"), VALIDATORS, ids=IDS)
def test_a_leading_control_character_is_refused(name, predicate, sample, trailer):
    assert predicate(trailer + sample) is False, f"{name} refused nothing for a prefix"


@pytest.mark.parametrize("trailer", TRAILERS)
@pytest.mark.parametrize(("name", "predicate", "sample"), VALIDATORS, ids=IDS)
def test_an_embedded_control_character_is_refused(name, predicate, sample, trailer):
    middle = sample[: len(sample) // 2] + trailer + sample[len(sample) // 2 :]
    assert predicate(middle) is False, f"{name} accepted {middle!r}"


def test_no_validator_pattern_relies_on_a_dollar_anchor():
    """``$`` is the whole class of bug: a pattern that ends in ``$`` and is
    used with ``.match`` or ``.search`` accepts a trailing newline. Every
    anchored pattern in the package is now matched with ``fullmatch`` and
    uses ``\\Z`` inside any lookahead, so none of them needs ``$`` at all."""
    patterns = [
        ids._CATALOG_ID_RE,
        ids._DOT_ONLY_SEGMENT,
        basemaps._SAFE_SEGMENT_RE,
        basemaps.SET_NAME_RE,
        basemaps.STYLE_NAME_RE,
        basemaps._VERSION_RE,
        pages.BASEMAP_STYLE_NAME_RE,
        urlsafety._HOSTNAME_PATTERN,
    ]
    for pattern in patterns:
        assert "$" not in pattern.pattern, pattern.pattern


def test_sanitize_segment_never_returns_a_control_character():
    """``sanitize_segment`` is a sanitizer rather than a validator, so it
    must *produce* a safe segment from an unsafe input."""
    for trailer in TRAILERS:
        segment = ids.sanitize_segment(f"roads{trailer}")
        assert not re.search(r"[\x00-\x1f\x7f\u0085  ]", segment), repr(segment)
