"""Tests over the *committed* basemap style documents in ``basemaps/styles/``
(task 8). These never touch the network: they read the JSON that
``basemaps/build-styles.mjs`` already wrote and committed.

If ``basemaps/node_modules`` happens to be present (a developer ran ``pnpm
install`` locally), one extra test also regenerates the styles into a scratch
directory with Node and diffs the bytes against the committed files, so a
change to the generator or the vendored styles can't drift from what's
checked in (task brief).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from portolan_tiles_sync.basemaps import PUBLIC_BASE, discover_style_references, find_foreign_urls

REPO_ROOT = Path(__file__).parent.parent.parent
BASEMAPS_DIR = REPO_ROOT / "basemaps"
STYLES_DIR = BASEMAPS_DIR / "styles"
PUBLIC_HOST = "tiles.portolan-sdi.org"
# find_foreign_urls is now styles.find_disallowed_urls (review fix round 5,
# ruling E): contracts.md §8's own backstop, which judges against
# PUBLIC_BASE by parsing and needs no host argument.

PROTOMAPS_FLAVORS = ("light", "dark", "white", "grayscale", "black")
# This service's own hand-authored colour flavors over the same protomaps
# source (basemaps/portolan-flavors.mjs).
PORTOLAN_STYLE_IDS = ("portolan-positron", "portolan-light", "portolan-hybrid")
# portolan-hybrid is an overlay: lines and labels over transparency, for a
# client to draw on top of its own imagery.
PORTOLAN_OVERLAY_STYLE_IDS = ("portolan-hybrid",)
OVERTURE_STYLE_IDS = ("overture-default", "overture-dark", "overture-positron")
OVERTURE_THEMES = ("base", "buildings", "divisions", "transportation")


def _load(style_id: str) -> dict:
    return json.loads((STYLES_DIR / f"{style_id}.json").read_text())


# --- no foreign URLs anywhere in basemaps/styles/*.json ----------------------


def test_no_foreign_urls_in_any_committed_basemap_style():
    style_files = sorted(STYLES_DIR.glob("*.json"))
    assert style_files, "expected committed style documents under basemaps/styles/"
    for style_file in style_files:
        document = json.loads(style_file.read_text())
        violations = find_foreign_urls(document)
        assert violations == [], f"{style_file.name} has foreign URL(s): {violations}"


def test_find_foreign_urls_checks_a_url_shaped_source_key():
    # Review finding: a URL smuggled in as an object *key* (e.g. a bogus
    # "source" entry) must be caught, not just one in a value.
    document = {"sources": {"https://evil.example.com/x": {"type": "vector"}}}
    assert find_foreign_urls(document) == [
        "https://evil.example.com/x"
    ]


def test_find_foreign_urls_checks_a_nested_paint_key():
    document = {"layers": [{"paint": {"https://evil.example.com/y": "red"}}]}
    assert find_foreign_urls(document) == [
        "https://evil.example.com/y"
    ]


# --- the Protomaps flavor list must agree between the two sides -------------


def test_basemaps_readme_documents_every_ingredients_license():
    # Review finding 6: no committed documentation of @protomaps/basemaps's
    # own licence (or the other ingredients it ships alongside).
    readme = (BASEMAPS_DIR / "README.md").read_text()
    for expected in (
        "@protomaps/basemaps",
        "BSD-3-Clause",
        "5.7.2",
        "SIL Open Font License",
        "tangrams/icons",
        "ODbL",
        "Overture Maps Foundation",
        "a512b6e249dc25de597350824643504a98764bb6",
        "028c18f713baecad011301ff7a69acc39bcc2ae7",
    ):
        assert expected in readme, f"basemaps/README.md is missing {expected!r}"


def test_build_styles_js_flavor_list_matches_sources_basemaps_yaml():
    import re

    import yaml

    config = yaml.safe_load((REPO_ROOT / "sources" / "basemaps.yaml").read_text())
    yaml_flavors = config["sets"]["protomaps"]["flavors"]

    script = (BASEMAPS_DIR / "build-styles.mjs").read_text()
    match = re.search(r"PROTOMAPS_FLAVORS\s*=\s*\[([^\]]*)\]", script)
    assert match, "could not find PROTOMAPS_FLAVORS in build-styles.mjs"
    js_flavors = [
        item.strip().strip("\"'") for item in match.group(1).split(",") if item.strip()
    ]

    assert js_flavors == yaml_flavors == list(PROTOMAPS_FLAVORS)


# --- Protomaps styles: the three URLs (source, glyphs, sprite) ---------------


@pytest.mark.parametrize("flavor", PROTOMAPS_FLAVORS)
def test_protomaps_style_has_the_three_expected_urls(flavor):
    document = _load(f"protomaps-{flavor}")
    source = document["sources"]["protomaps"]
    assert source["type"] == "vector"
    assert source["url"] == f"{PUBLIC_BASE}/basemaps/protomaps.json"
    assert document["glyphs"] == f"{PUBLIC_BASE}/basemaps/fonts/{{fontstack}}/{{range}}.pbf"
    assert document["sprite"] == f"{PUBLIC_BASE}/basemaps/sprites/v4/{flavor}"
    assert len(document["layers"]) > 0


def test_protomaps_styles_are_valid_json_with_layers():
    for flavor in PROTOMAPS_FLAVORS:
        document = _load(f"protomaps-{flavor}")
        assert document["version"] == 8
        assert isinstance(document["layers"], list)
        assert len(document["layers"]) > 0


# --- Portolan styles: same protomaps source, own colours --------------------


@pytest.mark.parametrize("style_id", PORTOLAN_STYLE_IDS)
def test_portolan_style_has_the_three_expected_urls(style_id):
    document = _load(style_id)
    source = document["sources"]["protomaps"]
    assert source["type"] == "vector"
    assert source["url"] == f"{PUBLIC_BASE}/basemaps/protomaps.json"
    assert document["glyphs"] == f"{PUBLIC_BASE}/basemaps/fonts/{{fontstack}}/{{range}}.pbf"
    # Sprites are five prebuilt upstream sheets; these two reuse `light`.
    assert document["sprite"] == f"{PUBLIC_BASE}/basemaps/sprites/v4/light"
    assert document["version"] == 8
    assert len(document["layers"]) > 0


@pytest.mark.parametrize("style_id", PORTOLAN_OVERLAY_STYLE_IDS)
def test_portolan_overlay_style_draws_no_areas(style_id):
    """An overlay style must be transparent wherever it does not draw a
    line or a label: no background, no area fills, and nothing but the
    protomaps vector source (never a raster imagery source, which
    contracts.md §8's URL backstop would reject anyway)."""
    document = _load(style_id)
    types = {layer["type"] for layer in document["layers"]}
    assert "background" not in types
    assert "fill" not in types
    assert types <= {"line", "symbol"}
    assert set(document["sources"]) == {"protomaps"}
    assert document["sources"]["protomaps"]["type"] == "vector"


@pytest.mark.parametrize(
    "style_id", [s for s in PORTOLAN_STYLE_IDS if s not in PORTOLAN_OVERLAY_STYLE_IDS]
)
def test_portolan_style_layers_match_the_protomaps_layer_structure(style_id):
    """These are colour flavors fed to the same upstream `layers()`
    generator, so their layer ids must track protomaps-light exactly. If
    this fails after a @protomaps/basemaps bump, the flavors are fine --
    just rerun `node build-styles.mjs` and commit."""
    portolan = [layer["id"] for layer in _load(style_id)["layers"]]
    reference = [layer["id"] for layer in _load("protomaps-light")["layers"]]
    assert portolan == reference


# --- Overture styles: rewritten sources + glyphs, no pmtiles:// survives -----


@pytest.mark.parametrize("style_id", OVERTURE_STYLE_IDS)
def test_overture_style_sources_point_at_our_own_tilejson(style_id):
    document = _load(style_id)
    assert document["glyphs"] == f"{PUBLIC_BASE}/basemaps/fonts/{{fontstack}}/{{range}}.pbf"
    sources = document["sources"]
    assert set(sources) == set(OVERTURE_THEMES)
    for theme, source in sources.items():
        assert source == {"type": "vector", "url": f"{PUBLIC_BASE}/basemaps/overture-{theme}.json"}


@pytest.mark.parametrize("style_id", OVERTURE_STYLE_IDS)
def test_overture_style_layers_only_reference_surviving_sources(style_id):
    document = _load(style_id)
    sources = set(document["sources"])
    for layer in document["layers"]:
        if "source" in layer:
            message = f"{style_id}: layer {layer['id']!r} has a dangling source"
            assert layer["source"] in sources, message


# --- full.json's "styles" list: which committed style(s) reference each set -


def test_discover_style_references_against_the_real_committed_styles():
    references = discover_style_references(STYLES_DIR)
    assert references["protomaps"] == sorted(
        [f"protomaps-{f}" for f in PROTOMAPS_FLAVORS] + list(PORTOLAN_STYLE_IDS)
    )
    for theme in OVERTURE_THEMES:
        assert references[f"overture-{theme}"] == sorted(OVERTURE_STYLE_IDS)
    # places/addresses are not referenced by any vendored Overture style.
    assert "overture-places" not in references
    assert "overture-addresses" not in references


# --- optional regeneration check (only when node_modules is present) --------


@pytest.mark.skipif(
    not (BASEMAPS_DIR / "node_modules").is_dir(),
    reason="basemaps/node_modules not installed; skip the Node regeneration check",
)
def test_regenerating_styles_produces_identical_bytes(tmp_path):
    scratch = tmp_path / "styles"
    node = shutil.which("node")
    assert node is not None, "node is required to run this check"
    subprocess.run(
        [node, "build-styles.mjs", str(scratch)],
        cwd=BASEMAPS_DIR,
        check=True,
        capture_output=True,
        text=True,
    )
    committed_files = sorted(p.name for p in STYLES_DIR.glob("*.json"))
    regenerated_files = sorted(p.name for p in scratch.glob("*.json"))
    assert regenerated_files == committed_files
    for name in committed_files:
        assert (scratch / name).read_bytes() == (STYLES_DIR / name).read_bytes(), (
            f"{name} differs from the committed output; rerun "
            "`node build-styles.mjs` in basemaps/ and commit the result"
        )


@pytest.mark.parametrize("style_id", PORTOLAN_STYLE_IDS)
def test_portolan_styles_set_place_labels_in_mixed_case(style_id):
    """Upstream puts country, region, neighbourhood and ocean labels in
    all caps; `withMixedCaseLabels` takes the transform off. Pinned
    because an upstream release that adds another uppercase layer would
    otherwise reintroduce the caps silently."""
    document = _load(style_id)
    shouting = [
        layer["id"]
        for layer in document["layers"]
        if layer.get("layout", {}).get("text-transform") == "uppercase"
    ]
    assert shouting == []


@pytest.mark.parametrize("style_id", PORTOLAN_OVERLAY_STYLE_IDS)
def test_portolan_overlay_shields_are_not_painted_in_the_road_label_colour(style_id):
    """The generator paints shield text with `roads_label_major`, which an
    overlay needs to keep white so road names read over imagery -- but the
    shield sprite is a white pill, so white text renders every shield
    blank. `withShieldTextColor` overrides that one layer, and keys on the
    literal id, so this also catches an upstream rename turning the
    override into a silent no-op."""
    layers = {layer["id"]: layer for layer in _load(style_id)["layers"]}
    assert "roads_shields" in layers, "the override keys on this id"
    shield = layers["roads_shields"]["paint"]["text-color"]
    assert shield != layers["roads_labels_major"]["paint"]["text-color"]


@pytest.mark.parametrize("style_id", PORTOLAN_OVERLAY_STYLE_IDS)
def test_portolan_overlay_layers_track_the_protomaps_layer_structure(style_id):
    """The non-overlay flavors are compared against protomaps-light
    directly. An overlay drops the areas, so it is compared against the
    same list filtered the way `toOverlayLayers` filters it -- which keeps
    the "tracks upstream" guarantee the palette-only design rests on."""
    overlay = [layer["id"] for layer in _load(style_id)["layers"]]
    reference = [
        layer["id"]
        for layer in _load("protomaps-light")["layers"]
        if layer["type"] in ("line", "symbol")
    ]
    assert overlay == reference
