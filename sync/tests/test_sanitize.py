"""Unit tests for sanitize.py (contracts.md §8, last bullet: attribution text
everywhere is plain text). No network, no fixtures needed.
"""

from __future__ import annotations

import pytest

from portolan_tiles_sync.sanitize import plain_attribution


def test_plain_attribution_removes_a_simple_tag():
    assert plain_attribution("<b>Someone</b>") == "Someone"


def test_plain_attribution_strips_img_onerror_payload():
    assert plain_attribution('<img src=x onerror=alert(1)>Caption') == "Caption"


def test_plain_attribution_strips_script_tags_leaving_inert_text():
    result = plain_attribution("<script>alert('xss')</script>after")
    assert "<script" not in result
    assert "</script" not in result
    assert result.endswith("after")


def test_plain_attribution_handles_nested_tags():
    # "<<script>>" -- the regex consumes "<<script>" as one tag, leaving ">".
    result = plain_attribution("<<script>>text")
    assert "<" not in result
    assert "script" not in result.lower() or "&lt;" in result


def test_plain_attribution_handles_an_unterminated_tag():
    # No closing ">" at all: nothing to strip, so the "<" must be escaped.
    result = plain_attribution("<div this never closes")
    assert "<" not in result
    assert "&lt;" in result


def test_plain_attribution_escapes_ampersand_lt_gt_quote():
    result = plain_attribution('A & B < C > "D"')
    assert result == "A &amp; B &lt; C &gt; &quot;D&quot;"


def test_plain_attribution_does_not_escape_single_quote():
    assert plain_attribution("O'Brien") == "O'Brien"


def test_plain_attribution_collapses_whitespace():
    assert plain_attribution("A\n\n  B\t\tC") == "A B C"


def test_plain_attribution_strips_leading_and_trailing_whitespace():
    assert plain_attribution("   spaced   ") == "spaced"


def test_plain_attribution_cuts_to_500_characters():
    text = "x" * 600
    result = plain_attribution(text)
    assert len(result) == 500


def test_plain_attribution_empty_input_is_empty_string():
    assert plain_attribution("") == ""
    assert plain_attribution("   ") == ""
    assert plain_attribution("<b></b>") == ""


def test_plain_attribution_non_string_input_is_empty_string():
    assert plain_attribution(None) == ""
    assert plain_attribution(42) == ""
    assert plain_attribution(["a"]) == ""


def test_plain_attribution_bare_url_stays_as_inert_text():
    # Attribution is exempt from the URL backstop (contracts.md §8); a bare
    # URL is legitimate attribution content and must survive as plain text.
    assert plain_attribution("Data by Example (https://example.org)") == (
        "Data by Example (https://example.org)"
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Plain text", "Plain text"),
        ("<a href=\"https://x\">Link</a> text", "Link text"),
    ],
)
def test_plain_attribution_examples(raw, expected):
    assert plain_attribution(raw) == expected


def test_plain_attribution_cuts_before_escaping_not_mid_entity():
    # Fix round 2, item 6: if a "&" (which escapes to the 5-character
    # "&amp;") sits right at the cut boundary, cutting the RAW text first
    # and escaping afterward can never leave a truncated entity like "&am"
    # in the output -- the "&" always escapes whole, or is dropped whole.
    text = ("x" * 499) + "&" + ("y" * 50)
    result = plain_attribution(text)
    # The raw text was cut to 500 chars ("x"*499 + "&"), so the lone "&"
    # survives the cut and is then escaped in full.
    assert result == ("x" * 499) + "&amp;"
    assert "&am" not in result.replace("&amp;", "")


def test_plain_attribution_cut_boundary_mid_tag_still_escapes_cleanly():
    # A cut that lands inside what would have been a tag (after tags are
    # already removed, so this exercises a "<" surviving an unterminated
    # tag right at the boundary) must still produce a safe, fully escaped
    # result, never a half-written "&lt" or similar.
    text = ("x" * 499) + "<" + "not-a-real-tag" * 10
    result = plain_attribution(text)
    assert result.startswith("x" * 499)
    assert "<" not in result
    assert len(result) <= 500 + len("&lt;")  # escaping may grow the length a little, never crash
