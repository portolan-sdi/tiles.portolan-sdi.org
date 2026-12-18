"""Tests over the *committed* basemap style documents in ``basemaps/styles/``
(task 8). These never touch the network: they read the JSON that
``basemaps/build-styles.mjs`` already wrote and committed.

If ``basemaps/node_modules`` happens to be present (a developer ran ``pnpm
install`` locally), one extra test also regenerates the styles into a scratch
directory with Node and diffs the bytes against the committed files, so a
change to the generator or the colour flavors can't drift from what's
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
PORTOLAN_STYLE_IDS = (
    "portolan-positron",
    "portolan-light",
    "portolan-bright",
    "portolan-dark",
    "portolan-hybrid",
)
# portolan-hybrid is an overlay: lines and labels over transparency, for a
# client to draw on top of its own imagery.
PORTOLAN_OVERLAY_STYLE_IDS = ("portolan-hybrid",)
# Sprites are five prebuilt upstream sheets with the ink baked in, so each
# Portolan flavor takes whichever suits it. Only portolan-dark is dark
# enough to need the `dark` sheet; the rest reuse `light`.
PORTOLAN_SPRITE_SHEETS = {"portolan-dark": "dark"}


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
        "028c18f713baecad011301ff7a69acc39bcc2ae7",
        # The palette provenance for portolan-bright/-dark. The vendored
        # style documents these colours were read off are deleted, so this
        # commit is now the only pin on where they came from -- which makes
        # it more load-bearing as a citation, not less.
        "a512b6e249dc25de597350824643504a98764bb6",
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
    sheet = PORTOLAN_SPRITE_SHEETS.get(style_id, "light")
    assert document["sprite"] == f"{PUBLIC_BASE}/basemaps/sprites/v4/{sheet}"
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


# --- full.json's "styles" list: which committed style(s) reference each set -


def test_discover_style_references_against_the_real_committed_styles():
    references = discover_style_references(STYLES_DIR)
    assert references["protomaps"] == sorted(
        [f"protomaps-{f}" for f in PROTOMAPS_FLAVORS] + list(PORTOLAN_STYLE_IDS)
    )
    # `protomaps` is the only set any committed style references: the
    # Overture-sourced styles were withdrawn (issue #63) and nothing has
    # replaced them yet.
    assert set(references) == {"protomaps"}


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


# --- every label collapses to one Formatted section, for OpenLayers --------

#: Operators that may take ``["zoom"]`` as their input, and where their
#: output positions sit. The style spec allows ``["zoom"]`` ONLY as the direct
#: input of one of these at the very top of a property's expression.
_ZOOM_CURVE_OUTPUTS = {
    "step": (1, 2),  # ["step", input, out, stop, out, ...]
    "interpolate": (2, 4),  # ["interpolate", type, input, stop, out, ...]
    "interpolate-hcl": (2, 4),
    "interpolate-lab": (2, 4),
}


def _zoom_curve_output_indices(expression: object) -> list[int] | None:
    """``expression``'s output positions if it is a zoom curve, else None."""
    if not isinstance(expression, list) or not expression:
        return None
    positions = _ZOOM_CURVE_OUTPUTS.get(expression[0])
    if positions is None:
        return None
    input_at, first_output = positions
    if expression[input_at : input_at + 1] != [["zoom"]]:
        return None
    return list(range(first_output, len(expression), 2))


def _text_producing_branches(field: object) -> list[object]:
    """Every sub-expression of ``field`` that actually produces label text.

    For an ordinary field that is the field itself. For a top-level zoom
    curve it is each of the curve's outputs, recursively -- the curve has to
    stay at the top level (see the zoom test below), so it is the branches
    underneath it that carry the ``to-string``.
    """
    outputs = _zoom_curve_output_indices(field)
    if outputs is None:
        return [field]
    branches: list[object] = []
    for index in outputs:
        branches.extend(_text_producing_branches(field[index]))
    return branches


def _symbol_text_fields(document: dict) -> list[tuple[str, object]]:
    return [
        (layer["id"], layer["layout"]["text-field"])
        for layer in document["layers"]
        if layer.get("type") == "symbol" and "text-field" in layer.get("layout", {})
    ]


def _committed_styles() -> list[tuple[Path, dict]]:
    style_files = sorted(STYLES_DIR.glob("*.json"))
    assert style_files, "expected committed style documents under basemaps/styles/"
    return [(path, json.loads(path.read_text())) for path in style_files]


def test_every_committed_style_collapses_its_text_fields_to_one_section():
    """Every symbol ``text-field`` must evaluate to a single-section
    ``Formatted``.

    Upstream emits each label as a multi-section ``format`` expression, one
    section per script so it can ask for a script-specific face. The style
    spec stringifies a non-string ``text-field`` into a single-section
    ``Formatted`` on its own, and ol-mapbox-style takes
    ``textField.toString()`` when there is one section -- so a single section
    is fine for OpenLayers. SEVERAL sections are not: ol-mapbox-style turns
    those into an OpenLayers rich-text array, which the text-on-path renderer
    that ``symbol-placement: line`` layers use cannot handle, and the throw
    lands inside the render loop and blanks the whole map rather than one
    label. ``withStringTextFields`` wraps each text-producing branch in
    ``to-string``, which collapses it to one section.

    Pinned over the committed output, for every style and not just the
    Portolan ones, so an upstream release that adds a symbol layer fails here
    instead of quietly shipping a style that blanks an OpenLayers map from
    the zoom its first label appears at.
    """
    for path, document in _committed_styles():
        for layer_id, field in _symbol_text_fields(document):
            for branch in _text_producing_branches(field):
                ok = isinstance(branch, str) or (
                    isinstance(branch, list) and branch and branch[0] == "to-string"
                )
                assert ok, (
                    f"{path.name}: layer {layer_id} has a text-field branch that can "
                    f"evaluate to several Formatted sections: {json.dumps(branch)[:80]}"
                )


def test_every_committed_style_keeps_zoom_at_the_top_of_its_text_field():
    """``["zoom"]`` may appear only as the direct input of a TOP-LEVEL
    ``step``/``interpolate``.

    This is a hard style-spec rule, and breaking it is not cosmetic:
    maplibre-gl's ``Style._load`` validates by default and refuses to apply a
    document with an error-severity finding, so the map never renders at all
    and ``style.load`` never fires -- including on this service's own basemap
    pages, which wait on that event. ``places_region``'s text-field is a
    top-level ``["step", ["zoom"], ...]``, so wrapping the field as a whole in
    ``to-string`` would bury the curve and invalidate all ten styles; the
    wrap goes on the curve's branches instead.

    ``basemaps/validate-styles.mjs`` runs the real validator over the same
    files in CI. This is the same invariant, checked here with no Node
    toolchain, for the layer that actually has a zoom curve.
    """
    for path, document in _committed_styles():
        for layer_id, field in _symbol_text_fields(document):
            outputs = _zoom_curve_output_indices(field)
            scopes = (
                [field[index] for index in outputs] if outputs is not None else [field]
            )
            for scope in scopes:
                assert not _mentions_zoom(scope), (
                    f"{path.name}: layer {layer_id} uses ['zoom'] somewhere other than "
                    f"the input of a top-level step/interpolate, which makes the whole "
                    f"style invalid: {json.dumps(field)[:80]}"
                )


def _mentions_zoom(node: object) -> bool:
    if isinstance(node, list):
        if node == ["zoom"]:
            return True
        return any(_mentions_zoom(value) for value in node)
    if isinstance(node, dict):
        return any(_mentions_zoom(value) for value in node.values())
    return False


def test_places_region_still_steps_on_zoom():
    """Guards the two tests above against passing vacuously.

    They would both hold trivially if the generator stopped emitting a zoom
    curve here -- and that is exactly the case the regression hid in.
    """
    for path, document in _committed_styles():
        fields = dict(_symbol_text_fields(document))
        if "places_region" not in fields:
            continue  # portolan-hybrid drops fills, not this label; be tolerant
        field = fields["places_region"]
        assert _zoom_curve_output_indices(field) is not None, (
            f"{path.name}: places_region's text-field is no longer a top-level zoom "
            f"curve -- re-check whether the branch-wrapping above is still needed"
        )
