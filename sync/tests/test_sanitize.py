"""Unit tests for sanitize.py (contracts.md §8, last bullet: attribution text
everywhere is plain text). No network, no fixtures needed.
"""

from __future__ import annotations

import pytest

from portolan_tiles_sync import sanitize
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


# --- display_text / display_notes / display_layers (task-6 review fix round 2,
# item 1: one display-text helper applied to every publisher-derived text
# that reaches a page or a public index document) ----------------------------


def test_display_text_cuts_to_limit_with_ellipsis():
    result = sanitize.display_text("x" * 250, 200)
    assert len(result) == 201
    assert result.endswith("…")
    assert result.startswith("x" * 200)


def test_display_text_does_not_touch_a_short_string():
    assert sanitize.display_text("short", 200) == "short"


def test_display_text_non_string_is_empty():
    assert sanitize.display_text(None, 200) == ""
    assert sanitize.display_text(42, 200) == ""


def test_display_text_strips_control_characters():
    assert sanitize.display_text("a\x00b\x1fc\x7fd", 200) == "abcd"


def test_display_text_strips_newlines_by_default():
    # a single-line display position (a title, a license, a layer id) --
    # an embedded newline would make it render oddly, so the default
    # behaviour strips it like any other control character.
    assert sanitize.display_text("a\nb\tc", 200) == "abc"


def test_display_text_preserve_newlines_keeps_newline_tab_cr():
    # review fix round 3 (found while verifying byte-identical live
    # output): a genuinely multi-line field -- a markdown description --
    # must not have its paragraph breaks silently deleted, which
    # previously ran every paragraph together into one unreadable blob.
    text = "Para one.\n\nPara two.\tindented\r\nwindows-style"
    assert sanitize.display_text(text, 200, preserve_newlines=True) == text


def test_display_text_preserve_newlines_still_strips_other_control_chars():
    assert (
        sanitize.display_text("a\x00b\nc", 200, preserve_newlines=True) == "ab\nc"
    )


def test_display_text_preserve_newlines_still_strips_bidi_characters():
    hostile = "a‮b\nc"
    assert sanitize.display_text(hostile, 200, preserve_newlines=True) == "ab\nc"


def test_display_text_strips_bidi_override_and_isolate_characters():
    # U+202E (RIGHT-TO-LEFT OVERRIDE) and U+2066 (LEFT-TO-RIGHT ISOLATE).
    hostile = "safe‮unsafe⁦text"
    assert sanitize.display_text(hostile, 200) == "safeunsafetext"


def test_display_notes_caps_each_note_length():
    result = sanitize.display_notes(["x" * 400])
    assert len(result) == 1
    assert len(result[0]) == 301
    assert result[0].endswith("…")


def test_display_notes_caps_the_count_with_a_remainder_marker():
    notes = [f"note {i}" for i in range(25)]
    result = sanitize.display_notes(notes)
    assert len(result) == 21  # 20 notes + the marker
    assert result[-1] == "+5 more"


def test_display_notes_no_marker_when_under_the_cap():
    result = sanitize.display_notes(["one", "two"])
    assert result == ["one", "two"]


def test_display_notes_non_list_is_empty():
    assert sanitize.display_notes(None) == []
    assert sanitize.display_notes("not a list") == []


def test_display_layers_caps_each_id_length():
    result = sanitize.display_layers(["x" * 300])
    assert len(result) == 1
    assert len(result[0]) == 201


def test_display_layers_caps_the_list_length():
    layers = [f"layer-{i}" for i in range(1500)]
    result = sanitize.display_layers(layers)
    assert len(result) == 1000


def test_display_layers_non_list_is_empty():
    assert sanitize.display_layers(None) == []


# --- decode_plain_attribution_entities (item 4: server/client parity) -------


def test_decode_plain_attribution_entities_round_trips_plain_attribution_output():
    original = 'A & B <c> "d"'
    escaped = plain_attribution(original)
    assert escaped == "A &amp; B &quot;d&quot;"
    decoded = sanitize.decode_plain_attribution_entities(escaped)
    assert decoded == 'A & B "d"'


def test_decode_plain_attribution_entities_handles_all_four_entities():
    assert sanitize.decode_plain_attribution_entities("&amp;&lt;&gt;&quot;") == '&<>"'


def test_decode_plain_attribution_entities_leaves_plain_text_alone():
    assert sanitize.decode_plain_attribution_entities("Plain text") == "Plain text"


# --- decode_plain_attribution_entities: single-pass, not recursive
# (review fix round 3, item 2: sequential .replace("&amp;", "&") FIRST
# then .replace("&lt;", "<") etc. re-scans text the first replacement
# just introduced, decoding a second time. "&amp;lt;script&amp;gt;" --
# representing attribution text that already contains literal "&lt;"/
# "&gt;" as plain characters, escaped once by plain_attribution -- must
# decode to "&lt;script&gt;" (one layer undone), never to "<script>" (two
# layers undone, which would inject a real tag into the page).) ---------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("&lt;script&gt;", "<script>"),
        ("&amp;lt;b&amp;gt;", "&lt;b&gt;"),
        ('x &quot; y', 'x " y'),
        ('A & B <c> "d"', 'A & B <c> "d"'),  # no entities present -> unchanged
        ("&amp;amp;", "&amp;"),
    ],
)
def test_decode_plain_attribution_entities_is_single_pass(raw, expected):
    assert sanitize.decode_plain_attribution_entities(raw) == expected


# --- plain_attribution strips control/bidi characters too (review fix
# round 3, item 1c) -----------------------------------------------------


def test_plain_attribution_strips_control_characters():
    assert sanitize.plain_attribution("a\x00b\x1fc") == "abc"


def test_plain_attribution_strips_bidi_override_and_isolate_characters():
    hostile = "safe‮unsafe⁦text"
    assert sanitize.plain_attribution(hostile) == "safeunsafetext"


# --- bounded_vector_layers (review fix round 3, item 1a/1b: the probe
# input boundary) -------------------------------------------------------


def test_bounded_vector_layers_keeps_a_well_formed_layer():
    layers, dropped = sanitize.bounded_vector_layers(
        [{"id": "roads", "description": "Roads", "minzoom": 0, "maxzoom": 12,
          "fields": {"name": "String"}}]
    )
    assert dropped == 0
    assert layers == [
        {"id": "roads", "description": "Roads", "minzoom": 0, "maxzoom": 12,
         "fields": {"name": "String"}}
    ]


def test_bounded_vector_layers_not_a_list_is_empty():
    layers, dropped = sanitize.bounded_vector_layers(None)
    assert layers == []
    assert dropped == 0


def test_bounded_vector_layers_drops_a_non_object_item():
    layers, dropped = sanitize.bounded_vector_layers(["not an object", {"id": "ok"}])
    assert layers == [{"id": "ok"}]
    assert dropped == 1


def test_bounded_vector_layers_drops_an_item_with_no_valid_id():
    layers, dropped = sanitize.bounded_vector_layers([{"id": 42}, {"no_id": True}, {"id": "ok"}])
    assert layers == [{"id": "ok"}]
    assert dropped == 2


def test_bounded_vector_layers_caps_the_id_length_and_strips_control_chars():
    layers, dropped = sanitize.bounded_vector_layers([{"id": ("x" * 600) + "\x00"}])
    assert dropped == 0
    assert layers[0]["id"] == "x" * 500


def test_bounded_vector_layers_caps_the_description_length():
    layers, _dropped = sanitize.bounded_vector_layers([{"id": "x", "description": "y" * 2000}])
    assert len(layers[0]["description"]) == 1001
    assert layers[0]["description"].endswith("…")


def test_bounded_vector_layers_drops_a_boolean_minzoom():
    layers, _dropped = sanitize.bounded_vector_layers([{"id": "x", "minzoom": True}])
    assert "minzoom" not in layers[0]


def test_bounded_vector_layers_drops_an_out_of_range_zoom():
    layers, _dropped = sanitize.bounded_vector_layers([{"id": "x", "minzoom": -1, "maxzoom": 31}])
    assert "minzoom" not in layers[0]
    assert "maxzoom" not in layers[0]


def test_bounded_vector_layers_keeps_an_in_range_zoom():
    layers, _dropped = sanitize.bounded_vector_layers([{"id": "x", "minzoom": 0, "maxzoom": 30}])
    assert layers[0]["minzoom"] == 0
    assert layers[0]["maxzoom"] == 30


def test_bounded_vector_layers_caps_fields_count_and_length():
    fields = {f"key-{i}" * 50: f"value-{i}" * 50 for i in range(600)}
    layers, _dropped = sanitize.bounded_vector_layers([{"id": "x", "fields": fields}])
    kept_fields = layers[0]["fields"]
    assert len(kept_fields) == 500
    for key, value in kept_fields.items():
        assert len(key) <= 200
        assert len(value) <= 200


def test_bounded_vector_layers_drops_a_non_string_field_entry():
    layers, _dropped = sanitize.bounded_vector_layers(
        [{"id": "x", "fields": {"a": "String", "b": 42, 7: "String"}}]
    )
    assert layers[0]["fields"] == {"a": "String"}


def test_bounded_vector_layers_caps_the_layer_count_at_1000():
    many = [{"id": f"layer-{i}"} for i in range(1500)]
    layers, dropped = sanitize.bounded_vector_layers(many)
    assert len(layers) == 1000
    assert dropped == 500


# --- bounded_layer_ids (review fix round 3, item 1a/1b: default_layers) ----


def test_bounded_layer_ids_keeps_valid_strings():
    assert sanitize.bounded_layer_ids(["roads", "water"]) == ["roads", "water"]


def test_bounded_layer_ids_not_a_list_is_empty():
    assert sanitize.bounded_layer_ids(None) == []


def test_bounded_layer_ids_drops_non_string_items():
    assert sanitize.bounded_layer_ids(["roads", 42, None, "water"]) == ["roads", "water"]


def test_bounded_layer_ids_caps_each_id_length_and_strips_control_chars():
    result = sanitize.bounded_layer_ids([("x" * 600) + "\x00"])
    assert result == ["x" * 500]


def test_bounded_layer_ids_caps_the_list_at_1000():
    many = [f"layer-{i}" for i in range(1500)]
    assert len(sanitize.bounded_layer_ids(many)) == 1000


def test_bounded_layer_ids_drops_an_empty_string():
    assert sanitize.bounded_layer_ids(["", "roads"]) == ["roads"]


# --- bounded_url (review fix round 3, item 1a/1b) ---------------------------


def test_bounded_url_keeps_a_well_formed_url():
    url = "https://example.org/data/archive.pmtiles"
    assert sanitize.bounded_url(url) == url


def test_bounded_url_rejects_non_string():
    assert sanitize.bounded_url(None) is None
    assert sanitize.bounded_url(42) is None


def test_bounded_url_rejects_empty_string():
    assert sanitize.bounded_url("") is None


def test_bounded_url_rejects_over_2048_characters():
    assert sanitize.bounded_url("https://example.org/" + "x" * 2048) is None


def test_bounded_url_accepts_exactly_2048_characters():
    url = "https://example.org/" + "x" * (2048 - len("https://example.org/"))
    assert len(url) == 2048
    assert sanitize.bounded_url(url) == url


def test_bounded_url_rejects_control_characters():
    assert sanitize.bounded_url("https://example.org/\x00x") is None


def test_bounded_url_rejects_whitespace():
    assert sanitize.bounded_url("https://example.org/ x") is None
    assert sanitize.bounded_url("https://example.org/\tx") is None
    assert sanitize.bounded_url("https://example.org/\nx") is None


# --- total output budgets (review fix round 4, item 1a/1b) -----------------
#
# The per-field caps above bound one field at a time; nothing bounded the
# *total*. The reviewer's measurement: 1,000 layers x (500-char id +
# 1,000-char description + 500 fields of 200-char keys and values) all pass
# the per-field caps unchanged and serialize to 205.6MB. These tests pin the
# total budget, measured against the WORST input the per-field bounds admit.


def _worst_case_vector_layers(count: int = 1500) -> list[dict]:
    """The worst input the per-field bounds admit (controller's item 1d):
    1,500 layers, each a 600-character id, a 2,000-character description
    and 600 fields of 300-character keys and values."""
    return [
        {
            "id": f"{index:05d}" + "L" * 595,
            "description": "D" * 2000,
            "fields": {f"{i:04d}" + "k" * 296: "v" * 300 for i in range(600)},
        }
        for index in range(count)
    ]


def _compact(value) -> int:
    import json

    return len(json.dumps(value, separators=(",", ":")))


def _pretty(value) -> int:
    import json

    return len(json.dumps(value, sort_keys=True, indent=2))


def test_bounded_vector_layers_total_output_stays_within_the_budget():
    layers, dropped = sanitize.bounded_vector_layers(_worst_case_vector_layers())
    assert _compact(layers) <= sanitize.VECTOR_LAYERS_BUDGET_BYTES
    # the budget is an upper bound on the encoding siteio actually writes
    # (sorted keys, two-space indent), not only on the compact one.
    assert _pretty(layers) <= sanitize.VECTOR_LAYERS_BUDGET_BYTES
    assert dropped > 0


def test_bounded_vector_layers_counts_everything_it_refuses():
    raw = _worst_case_vector_layers()
    layers, dropped = sanitize.bounded_vector_layers(raw)
    assert len(layers) < len(raw)
    # every layer the budget refused is counted, plus the field entries
    # refused inside the last layer it did accept.
    assert dropped >= len(raw) - len(layers)


def test_bounded_vector_layers_never_emits_a_layer_without_an_id():
    layers, _dropped = sanitize.bounded_vector_layers(_worst_case_vector_layers())
    assert layers
    for layer in layers:
        assert layer["id"]


def test_bounded_vector_layers_never_emits_a_layer_it_cannot_emit_whole():
    # five layers each with a full 500-entry fields map (the per-field caps'
    # worst case) exhaust the budget partway through; the layers after that
    # point -- including a last one whose 500-character id alone would not
    # fit in what is left -- are dropped whole, never emitted with a
    # truncated id or a half-filled fields map they did not declare.
    raw = [
        {
            "id": f"F{index:03d}",
            "fields": {f"{i:04d}" + "k" * 196: "v" * 200 for i in range(500)},
        }
        for index in range(5)
    ] + [{"id": "Z" * 500}]
    layers, dropped = sanitize.bounded_vector_layers(raw)
    kept_ids = [layer["id"] for layer in layers]
    assert kept_ids == [f"F{index:03d}" for index in range(len(kept_ids))]
    assert len(kept_ids) < len(raw)
    assert "Z" * 500 not in kept_ids
    assert dropped >= len(raw) - len(kept_ids)
    assert _compact(layers) <= sanitize.VECTOR_LAYERS_BUDGET_BYTES
    assert _pretty(layers) <= sanitize.VECTOR_LAYERS_BUDGET_BYTES


def test_bounded_vector_layers_is_deterministic_and_order_preserving():
    # ids only, long enough that the budget (not the 1,000-layer cap) is
    # what stops the list, so the kept prefix is visibly a prefix.
    raw = [{"id": f"{index:05d}" + "L" * 595} for index in range(1500)]
    first, first_dropped = sanitize.bounded_vector_layers(raw)
    second, second_dropped = sanitize.bounded_vector_layers(raw)
    assert first == second
    assert first_dropped == second_dropped
    assert 0 < len(first) < len(raw)
    expected_prefix = [
        layer["id"][: sanitize.MAX_VECTOR_LAYER_ID_LENGTH] for layer in raw[: len(first)]
    ]
    assert [layer["id"] for layer in first] == expected_prefix
    assert first_dropped == len(raw) - len(first)


def test_bounded_vector_layers_leaves_a_well_behaved_input_untouched():
    raw = [
        {"id": "roads", "description": "Road centrelines", "minzoom": 0, "maxzoom": 14,
         "fields": {"name": "String", "class": "String"}},
        {"id": "stops", "fields": {}},
    ]
    layers, dropped = sanitize.bounded_vector_layers(raw)
    assert layers == raw
    assert dropped == 0


def test_bounded_layer_ids_total_output_stays_within_its_budget():
    raw = ["L" * 600 for _ in range(1500)]
    kept = sanitize.bounded_layer_ids(raw)
    assert _compact(kept) <= sanitize.LAYER_IDS_BUDGET_BYTES
    assert _pretty(kept) <= sanitize.LAYER_IDS_BUDGET_BYTES
    assert 0 < len(kept) < len(raw)


def test_bounded_layer_ids_leaves_a_well_behaved_input_untouched():
    assert sanitize.bounded_layer_ids(["roads", "stops"]) == ["roads", "stops"]


# --- one measure everywhere: escaped-JSON bytes (review fix round 5) -------
#
# Every cap above counted *characters* while the budgets counted the escaped
# bytes that actually get written. One non-BMP character is 1 character, 12
# bytes of "\udXXX\udXXX" in JSON and 4 bytes in UTF-8 HTML, so a 200-
# character cap admitted 2,400 bytes: 1,500 layers of 250 x U+1D54F ids and
# a 50,000 x U+1D54F title/description/attribution measured a 996,373-byte
# manifest record and a 279,657-byte catalog-index entry.

NON_BMP = "\U0001d54f"  # MATHEMATICAL DOUBLE-STRUCK CAPITAL X


def test_json_len_is_the_written_encoding_length():
    import json as _json

    for value in ["abc", NON_BMP, 'a"b', "a\\b", "…", "é", "line\nbreak"]:
        assert sanitize.json_len(value) == len(_json.dumps(value))


def test_json_len_counts_a_non_bmp_character_as_twelve_bytes():
    assert sanitize.json_len(NON_BMP) == 14  # 12 + the two quotes


def test_cut_to_json_bytes_keeps_a_value_already_within_the_limit():
    assert sanitize.cut_to_json_bytes("abc", 800) == "abc"


def test_cut_to_json_bytes_cuts_non_bmp_text_to_the_byte_limit():
    text = NON_BMP * 1000
    cut = sanitize.cut_to_json_bytes(text, 800)
    assert sanitize.json_len(cut) <= 800
    assert cut.endswith("…")
    # whole characters only: no half of a \udXXX\udXXX pair survives.
    assert set(cut[:-1]) == {NON_BMP}


def test_cut_to_json_bytes_never_splits_an_escape():
    text = '"' * 1000  # each character is two bytes of JSON ('\\"')
    cut = sanitize.cut_to_json_bytes(text, 100)
    assert sanitize.json_len(cut) <= 100
    assert cut.count('"') == (100 - 2 - 6) // 2


def test_cut_to_json_bytes_with_a_limit_too_small_for_the_ellipsis():
    assert sanitize.cut_to_json_bytes(NON_BMP * 10, 4) == ""


def test_cut_to_json_bytes_is_idempotent():
    once = sanitize.cut_to_json_bytes(NON_BMP * 500, 800)
    assert sanitize.cut_to_json_bytes(once, 800) == once


def test_display_text_applies_the_byte_limit_as_well_as_the_character_limit():
    text = NON_BMP * 500
    result = sanitize.display_text(text, 200, byte_limit=800)
    assert sanitize.json_len(result) <= 800
    # the character limit alone would have let 200 characters (2,400 bytes).
    assert len(result) < 200


def test_display_text_byte_limit_leaves_ascii_within_both_limits_alone():
    assert sanitize.display_text("roads", 200, byte_limit=800) == "roads"


def test_display_layers_applies_the_id_byte_limit():
    ids = [NON_BMP * 500]
    result = sanitize.display_layers(ids, id_byte_limit=800)
    assert sanitize.json_len(result[0]) <= 800


def test_display_layers_stops_at_a_total_byte_limit():
    ids = [NON_BMP * 60 for _ in range(100)]
    result = sanitize.display_layers(ids, id_byte_limit=800, total_byte_limit=16_384)
    import json as _json

    assert len(_json.dumps(result)) <= 16_384
    assert 0 < len(result) < 100


def test_display_notes_applies_the_note_byte_limit():
    notes = sanitize.display_notes([NON_BMP * 500], note_byte_limit=1200)
    assert sanitize.json_len(notes[0]) <= 1200


def test_plain_attribution_is_capped_in_bytes_after_escaping():
    # 500 characters of "&" escape to 2,500 characters of "&amp;"; the byte
    # cap applies to the escaped result, and never cuts inside an entity.
    result = sanitize.plain_attribution("&" * 1000)
    assert sanitize.json_len(result) <= sanitize.MAX_ATTRIBUTION_JSON_BYTES
    assert result == "&amp;" * (len(result) // 5)
    non_bmp = sanitize.plain_attribution(NON_BMP * 5000)
    assert sanitize.json_len(non_bmp) <= sanitize.MAX_ATTRIBUTION_JSON_BYTES


# --- bounded_vector_layers minors (review fix round 5, item 8) -------------


def test_bounded_vector_layers_caps_field_keys_and_values_in_bytes():
    layers, _dropped = sanitize.bounded_vector_layers(
        [{"id": "a", "fields": {NON_BMP * 300: NON_BMP * 300}}]
    )
    (key, value), = layers[0]["fields"].items()
    assert sanitize.json_len(key) <= sanitize.MAX_FIELD_KEY_JSON_BYTES
    assert sanitize.json_len(value) <= sanitize.MAX_FIELD_VALUE_JSON_BYTES


def test_bounded_vector_layers_refuses_a_colliding_field_key_and_counts_it():
    # two input keys that are the same after control-stripping: the first
    # occurrence wins, the second is refused before it is charged to the
    # budget, and counted as dropped.
    layers, dropped = sanitize.bounded_vector_layers(
        [{"id": "a", "fields": {"name": "first", "na\x00me": "second"}}]
    )
    assert layers[0]["fields"] == {"name": "first"}
    assert dropped == 1


def test_bounded_vector_layers_drop_count_is_exactly_the_refused_items():
    # one layer whose fields exhaust the budget mid-way, then layers that
    # cannot be emitted at all. The count must equal: each refused field
    # entry, each refused optional member, and each refused layer.
    raw = [
        {
            "id": f"F{index:03d}",
            "description": "d" * 100,
            "minzoom": 0,
            "maxzoom": 14,
            "fields": {f"{i:04d}" + "k" * 196: "v" * 200 for i in range(500)},
        }
        for index in range(4)
    ]
    layers, dropped = sanitize.bounded_vector_layers(raw)
    emitted_fields = sum(len(layer.get("fields") or {}) for layer in layers)
    emitted_optional = sum(
        1 for layer in layers for key in ("description", "minzoom", "maxzoom") if key in layer
    )
    offered_fields = 500 * len(raw)
    offered_optional = 3 * len(raw)
    refused_layers = len(raw) - len(layers)
    # every layer that was not emitted counts once (its own members are not
    # counted again); the partially-built one counts each refused item.
    expected = refused_layers + (
        (offered_fields - emitted_fields - 500 * refused_layers)
        + (offered_optional - emitted_optional - 3 * refused_layers)
    )
    assert dropped == expected
