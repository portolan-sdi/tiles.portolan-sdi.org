"""Lone surrogates are refused; astral characters (emoji) are kept
(docs/contracts.md §8: "Control characters and lone surrogates
(U+D800–U+DFFF) are stripped; characters outside the BMP (emoji) are
kept. A style document containing a lone surrogate in any string is
rejected. JSON written to the tree never decodes to a lone surrogate").

The previous round got this exactly backwards in two places: the style
check matched the JSON *escape* ``\\udXXX``, which is also how each half of
a legitimate surrogate pair is spelled -- so every style containing an
emoji was rejected, while a lone LOW surrogate was published -- and
``siteio.json_body`` escaped a lone surrogate instead of replacing it, so
the written JSON parsed straight back to one.
"""

from __future__ import annotations

import json
import time

import pytest

from portolan_tiles_sync import crawl, sanitize, siteio, styles

EMOJI = "\U0001f600"  # GRINNING FACE: "😀" in JSON
ROBOT = "\U0001f916"
ASTRAL_LETTER = "\U0001d54f"  # MATHEMATICAL DOUBLE-STRUCK CAPITAL X
HIGH = "\ud83d"  # a lone high surrogate
LOW = "\udfff"  # a lone low surrogate

LONE = [pytest.param(HIGH, id="high"), pytest.param(LOW, id="low")]
ASTRAL = [
    pytest.param(EMOJI, id="emoji"),
    pytest.param(ROBOT, id="robot"),
    pytest.param(ASTRAL_LETTER, id="astral-letter"),
]


def _style(**overrides) -> dict:
    document = {
        "version": 8,
        "name": "Roads",
        "sources": {"src": {"type": "vector", "tiles": ["https://x/{z}/{x}/{y}.mvt"]}},
        "layers": [
            {"id": "roads", "type": "line", "source": "src", "paint": {"line-color": "#fff"}}
        ],
    }
    document.update(overrides)
    return document


# ---------------------------------------------------------------------------
# C2: styles._serialize_style
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("astral", ASTRAL)
def test_a_style_with_an_astral_character_is_published_intact(astral):
    """An emoji is not a lone surrogate. It must survive, and the written
    bytes must decode back to the same character."""
    body, reason = styles._serialize_style(_style(name=f"Roads {astral}"))
    assert reason is None
    assert body is not None
    assert json.loads(body)["name"] == f"Roads {astral}"


def test_an_astral_character_survives_in_a_layer_id_and_a_text_field():
    document = _style(
        name=f"Roads {EMOJI}",
        layers=[
            {
                "id": f"roads-{EMOJI}",
                "type": "symbol",
                "source": "src",
                "layout": {"text-field": ["concat", f"{ROBOT} ", ["get", "name"]]},
            }
        ],
    )
    body, reason = styles._serialize_style(document)
    assert reason is None
    parsed = json.loads(body)
    assert parsed["layers"][0]["id"] == f"roads-{EMOJI}"
    assert parsed["layers"][0]["layout"]["text-field"][1] == f"{ROBOT} "


@pytest.mark.parametrize("surrogate", LONE)
@pytest.mark.parametrize(
    "where",
    ["name", "layer-id", "paint-value", "layout-expression", "object-key", "source-attribution"],
)
def test_a_lone_surrogate_anywhere_rejects_the_style(surrogate, where):
    document = _style()
    if where == "name":
        document["name"] = f"Roads {surrogate}"
    elif where == "layer-id":
        document["layers"][0]["id"] = f"roads{surrogate}"
    elif where == "paint-value":
        document["layers"][0]["paint"]["line-color"] = f"#fff{surrogate}"
    elif where == "layout-expression":
        document["layers"][0]["layout"] = {"text-field": ["concat", f"{surrogate}", "x"]}
    elif where == "object-key":
        document["layers"][0]["paint"][f"line-{surrogate}color"] = "#fff"
    else:
        document["sources"]["src"]["attribution"] = f"Pub {surrogate}"
    body, reason = styles._serialize_style(document)
    assert body is None
    assert reason == "lone surrogate in style text"


def test_a_valid_pair_spelled_as_two_escapes_in_the_source_is_still_one_character():
    """What the publisher sent is irrelevant: ``json.loads`` decodes
    ``"\\ud83d\\ude00"`` to one astral character, and that is what the
    check sees."""
    parsed = json.loads('{"name": "a\\ud83d\\ude00b"}')
    assert parsed["name"] == f"a{EMOJI}b"
    assert styles.has_lone_surrogate(parsed) is False
    lone = json.loads('{"name": "a\\ud83db"}')
    assert styles.has_lone_surrogate(lone) is True


def test_has_lone_surrogate_walks_keys_values_and_nesting():
    assert styles.has_lone_surrogate({"a": {"b": [[{"c": HIGH}]]}}) is True
    assert styles.has_lone_surrogate({HIGH: "x"}) is True
    assert styles.has_lone_surrogate({"a": {"b": [[{"c": EMOJI}]]}}) is False
    assert styles.has_lone_surrogate([1, None, True, 2.5]) is False


def test_has_lone_surrogate_treats_an_over_deep_document_as_unsafe():
    node: object = HIGH
    for _ in range(styles.MAX_WALK_DEPTH + 5):
        node = [node]
    assert styles.has_lone_surrogate(node) is True


# ---------------------------------------------------------------------------
# I5: siteio.json_body
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surrogate", LONE)
def test_written_json_never_decodes_to_a_lone_surrogate(surrogate, tmp_path):
    for key, document in (
        ("a.json", {"title": f"x{surrogate}y"}),
        ("b.json", {f"k{surrogate}": "v"}),
        ("c.json", {"nested": [{"deep": f"{surrogate}"}]}),
    ):
        siteio.write_json(tmp_path, key, document)
        parsed = json.loads((tmp_path / key).read_bytes())
        for value in _strings(parsed):
            assert not sanitize._CONTROL_CHAR_RE.search(value), repr(value)
        assert "�" in json.dumps(parsed, ensure_ascii=False)


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


@pytest.mark.parametrize("astral", ASTRAL)
def test_written_json_keeps_an_astral_character_intact(astral, tmp_path):
    siteio.write_json(tmp_path, "a.json", {"title": f"x{astral}y", f"k{astral}": "v"})
    parsed = json.loads((tmp_path / "a.json").read_bytes())
    assert parsed["title"] == f"x{astral}y"
    assert f"k{astral}" in parsed


def test_json_body_is_pair_aware_for_adjacent_lone_and_paired_surrogates():
    """A lone high surrogate directly before a valid pair must lose only
    itself."""
    body = siteio.json_body({"t": f"{HIGH}{EMOJI}"})
    assert json.loads(body)["t"] == f"�{EMOJI}"
    body = siteio.json_body({"t": f"{EMOJI}{LOW}"})
    assert json.loads(body)["t"] == f"{EMOJI}�"


def test_json_body_leaves_an_ordinary_document_byte_identical():
    document = {"a": 1, "b": "plain ascii", "c": [1.5, None, True]}
    assert siteio.json_body(document) == (
        json.dumps(document, sort_keys=True, indent=2, allow_nan=False) + "\n"
    )


def test_json_body_cost_on_a_large_document(capsys):
    """The replacement must not make writing a 20 MB manifest expensive.
    A document with no surrogate escape at all skips the regex entirely
    (two substring searches); one full of emoji pays for the scan. What is
    timed here is the pass this round ADDED, not ``json.dumps`` around it."""
    plain = {"tilesets": {f"cat/{i:06d}": {"title": "a" * 180} for i in range(100_000)}}
    emoji = {"tilesets": {f"cat/{i:06d}": {"title": EMOJI * 45} for i in range(100_000)}}

    measured = {}
    for label, document in (("no surrogate escape", plain), ("all astral", emoji)):
        text = json.dumps(document, sort_keys=True, indent=2, allow_nan=False) + "\n"
        assert len(text) > 20_000_000
        start = time.perf_counter()
        result = siteio._replace_lone_surrogate_escapes(text)
        measured[label] = time.perf_counter() - start
        assert result == text  # nothing unpaired, so nothing changes
        measured[f"{label} MB"] = len(text) / 1e6

    assert json.loads(siteio.json_body(emoji))["tilesets"]["cat/000000"]["title"] == EMOJI * 45
    # The skip path has to be cheap in absolute terms, not merely cheaper.
    assert measured["no surrogate escape"] < 0.1
    with capsys.disabled():
        if __import__("os").environ.get("PORTOLAN_PRINT_MEASUREMENTS"):
            print(
                f"\n_replace_lone_surrogate_escapes: "
                f"{measured['no surrogate escape'] * 1000:.1f} ms on "
                f"{measured['no surrogate escape MB']:.1f} MB with no surrogate escape; "
                f"{measured['all astral'] * 1000:.0f} ms on "
                f"{measured['all astral MB']:.1f} MB of {45 * 100_000} astral characters"
            )


# ---------------------------------------------------------------------------
# M1 (fix round 2): a literal backslash-u-d-8-0-0 sequence is not an escape.
#
# ``_replace_lone_surrogate_escapes`` scanned the serialized JSON TEXT for
# the substring an unpaired surrogate escape would produce. A value that
# merely CONTAINS the literal characters ``\``, ``u``, ``d``, ``8``, ``0``,
# ``0`` (a Windows-ish path fragment, a regex, anything) is encoded by
# ``json.dumps`` with its backslash doubled (``\\``), and the second half of
# that doubled escape was then mistaken for the start of a fresh ``\u``
# escape -- turning a harmless literal string into mangled text. The fix
# consumes an escaped backslash (``\\\\`` in the JSON text) as its own
# token, before the surrogate-escape alternatives ever see the characters
# after it.
# ---------------------------------------------------------------------------


def _expected_after_replacement(value: str) -> str:
    """The independent oracle: every LONE surrogate *code point* in
    ``value`` becomes U+FFFD; a matched high+low pair, and every ordinary
    character (including the literal text ``\\ud800``, which is just six
    ordinary characters), is left exactly as it was."""
    out: list[str] = []
    i = 0
    while i < len(value):
        code = ord(value[i])
        next_is_low = i + 1 < len(value) and 0xDC00 <= ord(value[i + 1]) <= 0xDFFF
        if 0xD800 <= code <= 0xDBFF and next_is_low:
            out.append(value[i : i + 2])
            i += 2
            continue
        if 0xD800 <= code <= 0xDFFF:
            out.append("�")
            i += 1
            continue
        out.append(value[i])
        i += 1
    return "".join(out)


def test_json_body_does_not_corrupt_the_reviewers_literal_backslash_u_repro():
    """The exact repro quoted in the fix-round-2 finding."""
    assert json.loads(siteio.json_body({"v": "\\ud800"}))["v"] == "\\ud800"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("\\ud800", id="literal-backslash-ud800"),
        pytest.param("\\\\ud800", id="literal-double-backslash-ud800"),
        pytest.param("\\\\\\ud800", id="literal-triple-backslash-ud800"),
        pytest.param("x\\ud800y", id="literal-backslash-ud800-embedded"),
        pytest.param("\\u00e9", id="literal-backslash-u00e9-not-a-surrogate-pattern"),
        pytest.param(HIGH, id="real-lone-high"),
        pytest.param(LOW, id="real-lone-low"),
        pytest.param(EMOJI, id="real-pair-emoji"),
        pytest.param(f"\\{HIGH}", id="literal-backslash-before-real-high"),
        pytest.param(f"\\{EMOJI}", id="literal-backslash-before-real-pair"),
        pytest.param(f"\\ud800{HIGH}", id="literal-text-then-real-high"),
        pytest.param(f"{HIGH}\\ud800", id="real-high-then-literal-text"),
        pytest.param(f"\\\\{HIGH}", id="literal-double-backslash-before-real-high"),
        pytest.param(f"\\\\{EMOJI}", id="literal-double-backslash-before-real-pair"),
    ],
)
def test_json_body_round_trips_every_backslash_u_combination(value):
    result = json.loads(siteio.json_body({"v": value}))["v"]
    assert result == _expected_after_replacement(value)


# ---------------------------------------------------------------------------
# I4: attribution_from_providers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surrogate", LONE)
def test_attribution_from_providers_strips_a_lone_surrogate(surrogate):
    attribution = crawl.attribution_from_providers(
        {"providers": [{"name": f"Provider{surrogate} X"}, {"name": "Y"}]}
    )
    assert attribution == "Provider X; Y"


def test_attribution_from_providers_strips_control_characters():
    attribution = crawl.attribution_from_providers(
        {"providers": [{"name": "Pro\x00vi\x1fder\x7f"}]}
    )
    assert attribution == "Provider"


@pytest.mark.parametrize("astral", ASTRAL)
def test_attribution_from_providers_keeps_an_astral_character(astral):
    attribution = crawl.attribution_from_providers({"providers": [{"name": f"Pub {astral}"}]})
    assert attribution == f"Pub {astral}"


def test_attribution_from_providers_leaves_ordinary_text_alone():
    assert crawl.attribution_from_providers(
        {"providers": [{"name": "City of Portland"}, {"name": "TriMet"}]}
    ) == "City of Portland; TriMet"
