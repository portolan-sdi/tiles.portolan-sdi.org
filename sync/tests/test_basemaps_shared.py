"""Task 8, review fix round 5: the basemaps step on the shared modules.

After merging the work branch, ``basemaps.py`` must use the package's own
shared helpers rather than local copies of the same rules:

- ``sanitize`` for every publisher/upstream-supplied string (attribution,
  licence, layer ids and fields) and for ``vector_layers`` bounding;
- ``siteio`` as the only writer that puts bytes into the output tree;
- ``urlsafety.ensure_safe_to_fetch`` before every network fetch whose URL
  comes from configuration or from a previous manifest;
- ``manifest.bound_tileset_record`` for the per-record byte budget;
- ``sources``' guarded loader and JSON-Schema reporting for
  ``sources/basemaps.yaml``.

No network: every test here uses ``httpx.MockTransport`` or local files.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from _pmtiles_fixtures import build_archive
from test_basemaps import (
    LISTING_XML,
    good_raw_entry,
    releases_cfg,
    single_cfg,
)
from test_probe import make_range_server

from portolan_tiles_sync import basemaps as basemaps_mod
from portolan_tiles_sync import manifest, sanitize, siteio
from portolan_tiles_sync.basemaps import (
    load_basemaps_config_file,
    normalize_previous_entry,
    resolve_single,
    tilejson_from_entry,
)
from portolan_tiles_sync.probe import Limiter

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()
REPO_ROOT = Path(__file__).parent.parent.parent

# ---------------------------------------------------------------------------
# B: the shared attribution rule (round-4 finding: the guarded import named a
# function that does not exist, so the local fallback was used forever, and
# the local tag regex "<[^>]*>" deleted prose containing "<" ... ">")
# ---------------------------------------------------------------------------


def test_the_module_has_no_local_attribution_helper_and_no_guarded_import():
    source = Path(basemaps_mod.__file__).read_text()
    assert "_plain_text_attribution" not in source
    assert "plain_text_attribution" not in source
    assert "except ImportError" not in source
    assert "sanitize.plain_attribution" in source


def test_attribution_prose_with_comparison_operators_survives():
    # The old local regex "<[^>]*>" deleted everything from the first "<" to
    # the next ">", destroying ordinary prose. sanitize's _TAG_RE requires a
    # tag-like start, so this text survives and is merely escaped.
    entry, _ = normalize_previous_entry(
        "protomaps", good_raw_entry(attribution="A < 100 and B > 50")
    )
    assert entry["attribution"] == "A &lt; 100 and B &gt; 50"


def test_attribution_markup_is_neutralised():
    entry, _ = normalize_previous_entry(
        "protomaps",
        good_raw_entry(attribution='<img src=x onerror="ZZEVILZZ()"> Credit <b>me</b>'),
    )
    assert "ZZEVILZZ" not in json.dumps(entry)
    assert entry["attribution"] == "Credit me"


@pytest.mark.parametrize("value", [None, 123, [], {}, True])
def test_attribution_of_a_non_string_is_what_the_registry_path_yields(value):
    # sanitize.plain_attribution answers "" for anything that is not a
    # string; the registry's own publication path (documents.py/styles.py)
    # stores exactly that, so basemaps does too.
    assert sanitize.plain_attribution(value) == ""
    entry, _ = normalize_previous_entry("protomaps", good_raw_entry(attribution=value))
    assert entry["attribution"] == ""


def test_attribution_round_trips_without_double_escaping():
    # An already-plain attribution carried forward must not be escaped a
    # second time ("&amp;" -> "&amp;amp;" would drift a little further every
    # nightly run).
    first, _ = normalize_previous_entry("protomaps", good_raw_entry(attribution="A & B"))
    assert first["attribution"] == "A &amp; B"
    second, warnings = normalize_previous_entry("protomaps", first)
    assert second == first
    assert warnings == []


def test_attribution_is_capped_in_escaped_json_bytes():
    entry, _ = normalize_previous_entry(
        "protomaps", good_raw_entry(attribution="𝕏" * 50_000)
    )
    assert sanitize.json_len(entry["attribution"]) <= sanitize.MAX_ATTRIBUTION_JSON_BYTES


def test_license_is_capped_in_escaped_json_bytes():
    entry, _ = normalize_previous_entry("protomaps", good_raw_entry(license="𝕏" * 1_000))
    assert entry["license"] is None


# ---------------------------------------------------------------------------
# B: hostile probed metadata -> a bounded record and a bounded TileJSON
# ---------------------------------------------------------------------------


def hostile_metadata_archive() -> bytes:
    layers = [
        {
            "id": f"layer-{index}-" + "x" * 480,
            "description": "d" * 200,
            "minzoom": 0,
            "maxzoom": 15,
            "fields": {f"field-{n}-" + "y" * 180: "z" * 200 for n in range(2)},
        }
        for index in range(1_500)
    ]
    return build_archive(
        metadata={
            "vector_layers": layers,
            "attribution": "𝕏" * 50_000,
            "name": "𝕏" * 5_000,
            "description": "𝕏" * 5_000,
        }
    )


def resolve_single_against(blob: bytes, cfg):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(make_range_server(blob))
        ) as client:
            return await resolve_single(
                cfg,
                previous=None,
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                styles=[],
            )

    return asyncio.run(run())


def test_hostile_probed_metadata_yields_a_bounded_record_and_tilejson():
    cfg = single_cfg()
    entry, gateway_entries, _warnings = resolve_single_against(hostile_metadata_archive(), cfg)
    assert entry is not None
    assert manifest.record_json_bytes(entry) <= manifest.MAX_TILESET_RECORD_BYTES
    document = basemaps_mod.tilejson_for_single(cfg, entry)
    assert manifest.record_json_bytes(document) <= manifest.MAX_TILESET_RECORD_BYTES
    assert gateway_entries
    # The 50,000 non-BMP characters never reach either document: the record
    # holds the config's attribution, not the archive's metadata.
    assert entry["attribution"] == "© OpenStreetMap contributors, Protomaps"
    assert "𝕏" not in json.dumps(entry) and "𝕏" not in json.dumps(document)


def test_metadata_too_large_to_decompress_never_becomes_a_basemap():
    # The layer list above is kept just under pmtiles.py's 4 MiB
    # decompression cap on purpose; a genuinely unbounded one is refused one
    # layer earlier still, by the probe, and the set is left absent rather
    # than published from a half-read archive.
    layers = [
        {
            "id": f"layer-{index}-" + "x" * 480,
            "description": "d" * 2_000,
            "fields": {f"field-{n}-" + "y" * 180: "z" * 400 for n in range(60)},
        }
        for index in range(1_500)
    ]
    blob = build_archive(metadata={"vector_layers": layers})
    entry, gateway_entries, warnings = resolve_single_against(blob, single_cfg())
    assert entry is None
    assert gateway_entries == {}
    assert any("left absent this run" in warning for warning in warnings)


def test_a_hostile_previous_entry_is_bounded_on_carry_forward():
    raw = good_raw_entry(
        vector_layers=[
            {
                "id": f"layer-{index}-" + "x" * 480,
                "fields": {f"f{n}-" + "y" * 180: "z" * 190 for n in range(400)},
            }
            for index in range(1_500)
        ]
    )
    entry, _ = normalize_previous_entry("protomaps", raw)
    assert entry is not None
    bounded, _warning = manifest.bound_tileset_record("basemap 'protomaps'", entry)
    assert manifest.record_json_bytes(bounded) <= manifest.MAX_TILESET_RECORD_BYTES
    # The normalizer itself already bounds the list through sanitize, so the
    # per-record budget has nothing left to do.
    assert manifest.record_json_bytes(entry) <= manifest.MAX_TILESET_RECORD_BYTES
    document = tilejson_from_entry("protomaps", entry)
    assert manifest.record_json_bytes(document) <= manifest.MAX_TILESET_RECORD_BYTES


def test_vector_layers_come_from_the_shared_bounding_function():
    raw = good_raw_entry(
        vector_layers=[{"id": "roads", "source": {"url": "https://evil.example/x"}}]
    )
    entry, _ = normalize_previous_entry("protomaps", raw)
    assert entry["vector_layers"] == [{"id": "roads"}]
    expected, _dropped = sanitize.bounded_vector_layers(raw["vector_layers"])
    assert entry["vector_layers"] == expected


# ---------------------------------------------------------------------------
# B: urlsafety before every configuration/previous-manifest fetch
# ---------------------------------------------------------------------------


class CountingTransport(httpx.AsyncBaseTransport):
    """Counts requests and serves a canned archive; proves a refused URL is
    never requested at all."""

    def __init__(self, blob: bytes) -> None:
        self.requests: list[str] = []
        self._handler = make_range_server(blob)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        return self._handler(request)


UNSAFE_URLS = [
    "http://overturemaps-extras.s3.amazonaws.com/?list-type=2&prefix=tiles/",
    "https://user:pass@overture.example.com/?list-type=2&prefix=tiles/",
    "https://127.0.0.1/?list-type=2&prefix=tiles/",
    "https://localhost/?list-type=2&prefix=tiles/",
    "https://overture.example.com:8443/?list-type=2&prefix=tiles/",
]


@pytest.mark.parametrize("listing_url", UNSAFE_URLS)
def test_an_unsafe_listing_url_is_refused_before_any_request(listing_url):
    transport = CountingTransport(build_archive())
    cfg = releases_cfg(listing_url=listing_url)

    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await basemaps_mod.fetch_releases(
                client, listing_url, limiter=Limiter()
            )

    releases, warnings = asyncio.run(run())
    assert releases == []
    assert warnings and "unsafe URL" in warnings[0]
    assert transport.requests == []
    assert cfg.listing_url == listing_url


def test_an_unsafe_previous_read_url_never_reaches_a_request():
    # A previous manifest's read_url is normalized away before it can be
    # probed (normalize_previous_entry refuses it), so no request is made
    # for it at all.
    transport = CountingTransport(build_archive())
    raw = good_raw_entry(read_url="http://10.0.0.1/evil.pmtiles")
    entry, warnings = normalize_previous_entry("protomaps", raw)
    assert entry is None
    assert warnings
    assert transport.requests == []


def test_an_unsafe_previous_build_url_is_refused_before_any_request():
    transport = CountingTransport(build_archive())
    cfg = releases_cfg(
        themes=("base",), url_template="http://overture.example.com/{release}/{theme}.pmtiles"
    )

    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await basemaps_mod.resolve_releases(
                cfg,
                previous_by_theme={"base": None},
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                style_refs={},
                listing_xml=LISTING_XML,
            )

    full_entries, _gateway, warnings = asyncio.run(run())
    assert full_entries == {"overture-base": None}
    assert transport.requests == []
    assert any("unsafe URL" in warning for warning in warnings)


# ---------------------------------------------------------------------------
# B: every write goes through siteio
# ---------------------------------------------------------------------------


def test_the_basemaps_step_never_writes_outside_siteio():
    # test_siteio.py's AST scanner covers the whole package; this narrows
    # the same property to the two files this task owns, so a regression
    # here names this task. basemaps.py may not write at all; cli.py's
    # basemaps branch writes only through siteio.
    package = Path(siteio.__file__).parent
    basemaps_source = (package / "basemaps.py").read_text()
    cli_source = (package / "cli.py").read_text()
    for forbidden in (".write_text(", ".write_bytes(", "shutil.", "os.replace(", "tempfile."):
        assert forbidden not in cli_source, f"cli.py uses {forbidden}"
    for forbidden in (".write_text(", "shutil.", "os.replace(", "tempfile.", "siteio."):
        assert forbidden not in basemaps_source, f"basemaps.py uses {forbidden}"
    # Every basemap document cli.py writes goes through siteio by key.
    assert 'key = f"basemaps/{set_name}.json"' in cli_source
    assert "siteio.write_json(args.out, key, document)" in cli_source
    assert 'key = f"basemaps/styles/{style_path.name}"' in cli_source
    assert "siteio.write_site_file(out, key, style_path.read_bytes())" in cli_source


def test_the_writer_refuses_a_traversing_basemap_key(tmp_path):
    with pytest.raises(ValueError):
        siteio.write_json(tmp_path, "basemaps/../../evil.json", {"a": 1})
    with pytest.raises(ValueError):
        siteio.write_json(tmp_path, "basemaps/styles/../../evil.json", {"a": 1})


# ---------------------------------------------------------------------------
# C: sources/basemaps.yaml validation at config load
# ---------------------------------------------------------------------------

# A valid config carrying one set of each kind, mutated field by field by the
# tests below. This is a fixture rather than a copy of the live
# `sources/basemaps.yaml`, which publishes no `kind: releases` set since the
# Overture styles were withdrawn (issue #63) -- the schema and loader still
# support `releases` and #63's replacement will want it, so the validation
# rules for that kind have to keep being exercised whether or not any set in
# production uses them. `test_the_committed_basemaps_yaml_loads_without_errors`
# below is the one test here that reads the real file.
GOOD_YAML = """\
schema: 1
sets:
  protomaps:
    kind: single
    href: https://data.source.coop/protomaps/openstreetmap/v4.pmtiles
    read_url: https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/protomaps/openstreetmap/v4.pmtiles
    license: ODbL
    attribution: "© OpenStreetMap contributors, Protomaps"
    flavors: [light, dark, white, grayscale, black]
  example-releases:
    kind: releases
    listing_url: "https://example-tiles.s3.us-west-2.amazonaws.com/?list-type=2&prefix=tiles/&delimiter=/"
    url_template: "https://example-tiles.s3.us-west-2.amazonaws.com/tiles/{release}/{theme}.pmtiles"
    themes: [base, buildings, divisions, transportation, places, addresses]
    license: null
    attribution: "© OpenStreetMap contributors, Example"
"""
FLAVORS_LINE = "flavors: [light, dark, white, grayscale, black]"
THEMES_LINE = "themes: [base, buildings, divisions, transportation, places, addresses]"


def write_yaml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "basemaps.yaml"
    path.write_text(text)
    return path


def test_the_good_yaml_fixture_is_itself_valid(tmp_path):
    """Every mutation test below asserts that *breaking* this text produces
    an error, which proves nothing unless the unbroken text is clean."""
    result = load_basemaps_config_file(write_yaml(tmp_path, GOOD_YAML))
    assert result.errors == ()
    assert [cfg.name for cfg in result.config.single] == ["protomaps"]
    assert [cfg.name for cfg in result.config.releases] == ["example-releases"]


def test_the_committed_basemaps_yaml_loads_without_errors(tmp_path):
    committed = (REPO_ROOT / "sources" / "basemaps.yaml").read_text()
    result = load_basemaps_config_file(write_yaml(tmp_path, committed))
    assert result.errors == ()
    assert [cfg.name for cfg in result.config.single] == ["protomaps"]


BAD_SET_NAMES = [
    "Protomaps",
    "proto maps",
    "-proto",
    "proto/maps",
    "",
    "p" * 33,
    "..",
    "proto_maps",
]


@pytest.mark.parametrize("name", BAD_SET_NAMES)
def test_an_unsafe_set_name_is_an_error_naming_the_file_and_key(tmp_path, name):
    text = GOOD_YAML.replace("\n  protomaps:\n", f"\n  {name!r}:\n", 1)
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors, name
    assert all(error.startswith("basemaps.yaml") for error in result.errors)


@pytest.mark.parametrize("flavor", ["li ght", "light/dark", "", "f" * 65, "light#dark"])
def test_an_unsafe_style_name_is_an_error(tmp_path, flavor):
    text = GOOD_YAML.replace(FLAVORS_LINE, f"flavors: [{flavor!r}]")
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors, flavor
    assert all(error.startswith("basemaps.yaml") for error in result.errors)


def test_a_duplicate_flavor_is_an_error(tmp_path):
    text = GOOD_YAML.replace(
        FLAVORS_LINE, "flavors: [light, light]"
    )
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert any("flavors" in error for error in result.errors)


def test_a_duplicate_theme_is_an_error(tmp_path):
    text = GOOD_YAML.replace(
        THEMES_LINE,
        "themes: [base, base]",
    )
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert any("themes" in error for error in result.errors)


def test_a_duplicate_set_name_is_an_error(tmp_path):
    text = GOOD_YAML + "\n  protomaps:\n    kind: single\n"
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors
    assert any("basemaps.yaml" in error for error in result.errors)


def test_an_unknown_key_is_an_error(tmp_path):
    text = GOOD_YAML.replace("    license: ODbL\n", "    license: ODbL\n    surprise: 1\n")
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert any("surprise" in error for error in result.errors)


def test_an_unknown_top_level_key_is_an_error(tmp_path):
    result = load_basemaps_config_file(write_yaml(tmp_path, GOOD_YAML + "\nsurprise: 1\n"))
    assert any("surprise" in error for error in result.errors)


def test_a_wrong_type_is_an_error(tmp_path):
    text = GOOD_YAML.replace(FLAVORS_LINE, "flavors: light")
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert any("flavors" in error for error in result.errors)


def test_an_unknown_kind_is_an_error(tmp_path):
    text = GOOD_YAML.replace("    kind: single\n", "    kind: surprising\n", 1)
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors


def test_a_non_https_href_is_an_error(tmp_path):
    text = GOOD_YAML.replace(
        "href: https://data.source.coop/protomaps/openstreetmap/v4.pmtiles",
        "href: http://data.source.coop/protomaps/openstreetmap/v4.pmtiles",
    )
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors


def test_a_theme_that_would_make_an_unsafe_set_name_is_an_error(tmp_path):
    text = GOOD_YAML.replace(
        THEMES_LINE,
        "themes: [BASE]",
    )
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors


def test_a_url_template_without_both_placeholders_is_an_error(tmp_path):
    text = GOOD_YAML.replace("/tiles/{release}/{theme}.pmtiles", "/tiles/{release}/base.pmtiles")
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors


def test_a_malformed_file_is_an_error_line_not_a_traceback(tmp_path):
    result = load_basemaps_config_file(write_yaml(tmp_path, "sets: [not, a, mapping\n"))
    assert result.errors
    assert all(isinstance(error, str) for error in result.errors)


def test_the_guarded_loader_never_raises(tmp_path):
    missing = tmp_path / "nope.yaml"
    config, errors = basemaps_mod.load_basemaps_config_guarded(missing)
    assert config.single == () and config.releases == ()
    assert errors


def test_a_set_name_that_would_traverse_is_rejected_at_config_load(tmp_path):
    text = GOOD_YAML.replace("\n  protomaps:\n", "\n  '../../evil':\n", 1)
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert result.errors
    assert not any(cfg.name == "../../evil" for cfg in result.config.single)


def test_the_json_schema_rejects_what_the_loader_rejects(tmp_path):
    import jsonschema
    import yaml

    schema = json.loads((REPO_ROOT / "schema" / "sources-basemaps.schema.json").read_text())
    bad = yaml.safe_load(GOOD_YAML.replace("\n  protomaps:\n", "\n  Protomaps:\n", 1))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft7Validator(schema).validate(bad)
    bad_flavors = yaml.safe_load(
        GOOD_YAML.replace(FLAVORS_LINE, "flavors: [light, light]")
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft7Validator(schema).validate(bad_flavors)


# ---------------------------------------------------------------------------
# C: validate-sources reports basemaps.yaml alongside the other sources files
# ---------------------------------------------------------------------------


def test_validate_sources_reports_basemaps_yaml_errors(tmp_path, capsys):
    from portolan_tiles_sync import cli

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "basemaps.yaml").write_text("schema: 1\nsets:\n  Protomaps:\n    kind: single\n")
    exit_code = cli.main(["validate-sources", "--sources", str(sources_dir)])
    out = capsys.readouterr().out
    assert exit_code == 1
    assert "basemaps.yaml" in out


def test_validate_sources_is_clean_for_the_committed_sources_dir(capsys):
    from portolan_tiles_sync import cli

    exit_code = cli.main(["validate-sources", "--sources", str(REPO_ROOT / "sources")])
    out = capsys.readouterr().out
    assert exit_code == 0, out
    assert "basemaps.yaml" not in out


def test_a_marker_inside_the_layer_id_cap_is_kept_as_data():
    # The shared rule treats a layer id as *data*, bounded and
    # control-stripped: it is never a path segment, a URL or raw HTML, and a
    # registry tileset's layer ids are carried exactly the same way. So an
    # id short enough to survive the 500-character cut is kept verbatim --
    # this test exists so that property is a decision on the record, not an
    # accident of a fixture.
    entry, _ = normalize_previous_entry(
        "protomaps", good_raw_entry(vector_layers=[{"id": "ZZDATAZZ-layer"}])
    )
    assert entry["vector_layers"] == [{"id": "ZZDATAZZ-layer"}]


# ---------------------------------------------------------------------------
# D: build order, exit codes, and basemap warnings in the run summary
# ---------------------------------------------------------------------------


@pytest.fixture
def staged_build(monkeypatch, tmp_path):
    """``build`` with every collaborator faked, recording the order the
    steps ran in. Returns ``(run, calls, state)``."""
    from portolan_tiles_sync import cli
    from portolan_tiles_sync import documents as documents_mod
    from portolan_tiles_sync import manifest as manifest_mod
    from portolan_tiles_sync import pages as pages_mod
    from portolan_tiles_sync import styles as styles_mod
    from portolan_tiles_sync.manifest import BreakerResult, PrepareResult

    calls: list[str] = []
    state: dict = {
        "tripped": False,
        "basemaps_warnings": ["basemap 'overture-base': kept previous build"],
        "documents_raises": False,
        "config_errors": [],
    }

    def make_prepare_result() -> PrepareResult:
        full = {
            "schema": 1,
            "generated": "2026-11-25T00:00:00+00:00",
            "registry_generated": "2026-11-24T00:00:00+00:00",
            "catalogs": {},
            "tilesets": {},
            "styles": {},
            "basemaps": {},
            "warnings": [],
        }
        gateway = {"schema": 1, "generated": full["generated"], "vector": {}, "basemaps": {}}
        return PrepareResult(
            full=full,
            gateway=gateway,
            breaker=BreakerResult(
                tripped=state["tripped"], changed_or_removed=0, removed=0, threshold=20
            ),
            status_counts={},
            warnings=full["warnings"],
            previous_full=None,
        )

    async def fake_prepare(**kwargs):
        calls.append("prepare")
        return make_prepare_result()

    def fake_config(path):
        calls.append("config")
        return basemaps_mod.EMPTY_BASEMAPS_CONFIG, list(state["config_errors"])

    async def fake_resolve(config, **kwargs):
        calls.append("basemaps")
        return basemaps_mod.BasemapsResult(
            full_basemaps={},
            gateway_basemaps={},
            tilejson={},
            warnings=list(state["basemaps_warnings"]),
        )

    def fake_carry_forward(previous_full, *, warnings=()):
        calls.append("basemaps-carry-forward")
        return basemaps_mod.BasemapsResult(
            full_basemaps={},
            gateway_basemaps={},
            tilejson={},
            warnings=[*warnings, *state["basemaps_warnings"]],
        )

    async def fake_build_styles(**kwargs):
        calls.append("styles")
        return {}

    real_write_manifest = manifest_mod.write_manifest_json

    def fake_write_manifest(out_dir, key, data):
        calls.append(f"write:{key}")
        return real_write_manifest(out_dir, key, data)

    def fake_write_documents(**kwargs):
        calls.append("documents")
        if state["documents_raises"]:
            raise documents_mod.DocumentTooLargeError("index.json is far too large")
        return documents_mod.DocumentsWritten(keys=[], warnings=[])

    def fake_write_pages(**kwargs):
        calls.append("pages")
        return pages_mod.PagesWritten(keys=[], warnings=[])

    monkeypatch.setattr(manifest_mod, "prepare_manifests", fake_prepare)
    monkeypatch.setattr(manifest_mod, "write_manifest_json", fake_write_manifest)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config_guarded", fake_config)
    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", fake_resolve)
    monkeypatch.setattr(basemaps_mod, "carry_forward_basemaps", fake_carry_forward)
    monkeypatch.setattr(styles_mod, "build_styles", fake_build_styles)
    monkeypatch.setattr(documents_mod, "write_documents", fake_write_documents)
    monkeypatch.setattr(pages_mod, "write_pages", fake_write_pages)

    def run(*extra_args: str) -> int:
        calls.clear()
        return cli.main(["build", "--out", str(tmp_path), *extra_args])

    return run, calls, state


def test_build_runs_its_steps_in_the_contracted_order(staged_build):
    run, calls, _state = staged_build
    assert run() == 0
    # contracts.md §6 (amended, fix round 1 I6): the two manifest files are
    # written LAST, after every style, document and page -- a run that stops
    # early then leaves no manifest and cannot be published.
    assert calls == [
        "prepare",
        "config",
        "basemaps",
        "styles",
        "documents",
        "pages",
        "write:manifest/full.json",
        "write:manifest/gateway.json",
    ]


def test_skip_basemaps_carries_forward_in_the_same_position(staged_build):
    run, calls, _state = staged_build
    assert run("--skip-basemaps") == 0
    assert calls.index("basemaps-carry-forward") < calls.index("styles")
    assert "config" not in calls
    assert "basemaps" not in calls


def test_skip_styles_leaves_the_rest_of_the_order_intact(staged_build):
    run, calls, _state = staged_build
    assert run("--skip-styles") == 0
    assert "styles" not in calls
    assert calls.index("basemaps") < calls.index("write:manifest/full.json")


def test_skip_pages_leaves_the_rest_of_the_order_intact(staged_build):
    run, calls, _state = staged_build
    assert run("--skip-pages") == 0
    assert "pages" not in calls
    assert calls[-2:] == ["write:manifest/full.json", "write:manifest/gateway.json"]
    assert calls.index("documents") < calls.index("write:manifest/full.json")


def test_a_tripped_circuit_breaker_still_exits_2_and_writes_nothing(staged_build, capsys):
    run, calls, state = staged_build
    state["tripped"] = True
    assert run() == 2
    assert not any(call.startswith("write:") for call in calls)
    assert "documents" not in calls and "pages" not in calls
    assert "Circuit breaker tripped" in capsys.readouterr().out


def test_a_document_too_large_still_exits_4_before_any_page(staged_build, capsys):
    run, calls, state = staged_build
    state["documents_raises"] = True
    assert run() == 4
    assert "pages" not in calls
    assert "Documents step failed" in capsys.readouterr().out


def test_basemap_warnings_are_printed_in_the_run_summary(staged_build, capsys):
    run, _calls, state = staged_build
    state["basemaps_warnings"] = ["basemap 'overture-base': probe failed; kept previous build"]
    assert run() == 0
    out = capsys.readouterr().out
    assert "Warnings (1):" in out
    assert "basemap 'overture-base': probe failed; kept previous build" in out


def test_a_malformed_basemaps_config_carries_forward_and_never_aborts(staged_build, capsys):
    run, calls, state = staged_build
    state["config_errors"] = ["basemaps.yaml (sets/Protomaps): does not match"]
    assert run() == 0
    assert "basemaps" not in calls
    assert "basemaps-carry-forward" in calls
    assert "basemaps.yaml (sets/Protomaps): does not match" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# B: the shape the basemaps step writes is the shape documents/pages read
# ---------------------------------------------------------------------------


def test_documents_and_pages_read_the_basemaps_section_this_step_writes(tmp_path):
    from portolan_tiles_sync import documents as documents_mod
    from portolan_tiles_sync import pages as pages_mod

    cfg = single_cfg()
    entry, gateway_entries, _warnings = resolve_single_against(build_archive(), cfg)
    assert entry is not None
    entry = {**entry, "styles": ["protomaps-light", "protomaps-dark"]}

    releases = releases_cfg(themes=("base",))

    async def run_releases():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(make_range_server(build_archive()))
        ) as client:
            return await basemaps_mod.resolve_releases(
                releases,
                previous_by_theme={"base": None},
                client=client,
                limiter=Limiter(),
                now_iso=NOW_ISO,
                style_refs={"overture-base": ["overture-default"]},
                listing_xml=LISTING_XML,
            )

    theme_entries, theme_gateway, _ = asyncio.run(run_releases())

    full = {
        "schema": 1,
        "generated": NOW_ISO,
        "registry_generated": NOW_ISO,
        "catalogs": {},
        "tilesets": {},
        "styles": {},
        "basemaps": {},
        "warnings": [],
    }
    gateway = {"schema": 1, "generated": NOW_ISO, "vector": {}, "basemaps": {}}
    manifest.set_basemaps(
        full, {cfg.name: entry, "overture-base": theme_entries["overture-base"]}
    )
    manifest.set_gateway_basemaps(
        gateway, {**gateway_entries, **theme_gateway["overture-base"]}
    )

    documents = documents_mod.write_documents(out_dir=tmp_path, full=full, gateway=gateway)
    rendered = pages_mod.write_pages(out_dir=tmp_path, full=full)
    assert documents.warnings == []
    # basemapmeta deliberately no longer describes any overture-* style
    # (coordinator note, 2026-12-17: Overture is dropped from the
    # /basemaps/ pages entirely) -- "overture-default" here still gets a
    # page, through the safe fallback, with exactly the one warning that
    # fallback records.
    assert len(rendered.warnings) == 1
    assert "overture-default" in rendered.warnings[0]

    index = json.loads((tmp_path / "index.json").read_text())
    assert index["endpoints"]["basemap_tilejson"].endswith("/basemaps/{set}.json")
    assert index["endpoints"]["basemap_style"].endswith("/basemaps/styles/{name}.json")

    # The root page no longer lists basemap styles itself (basemaps-pages
    # design doc) -- it just links to /basemaps/, which does, Portolan/
    # Protomaps styles through basemapmeta and "overture-default" through
    # the fallback, each with its own detail page.
    landing = (tmp_path / "index.html").read_text()
    assert 'href="/basemaps/"' in landing

    basemaps_index = (tmp_path / "basemaps" / "index.html").read_text()
    for style_name in ("protomaps-light", "protomaps-dark", "overture-default"):
        assert f'data-style-name="{style_name}"' in basemaps_index
        assert (tmp_path / "basemaps" / style_name / "index.html").exists()

    # The set name itself (operator/publisher-chosen, like any other
    # display text) shows up on each style's own detail page, in its
    # "Basemap set(s)" row.
    protomaps_detail = (tmp_path / "basemaps" / "protomaps-light" / "index.html").read_text()
    assert cfg.name in protomaps_detail
    overture_detail = (tmp_path / "basemaps" / "overture-default" / "index.html").read_text()
    assert "overture-base" in overture_detail


def test_an_unlinkable_basemap_style_name_gets_no_link(tmp_path):
    from portolan_tiles_sync import pages as pages_mod

    cfg = single_cfg()
    entry, _gateway, _warnings = resolve_single_against(build_archive(), cfg)
    # A name the landing page's own rule refuses. normalize_previous_entry
    # would never let one through, so this proves the reader is defended too.
    entry = {**entry, "styles": ["ok-style", "../../evil"]}
    full = {
        "schema": 1,
        "generated": NOW_ISO,
        "registry_generated": NOW_ISO,
        "catalogs": {},
        "tilesets": {},
        "styles": {},
        "basemaps": {cfg.name: entry},
        "warnings": [],
    }
    rendered = pages_mod.write_pages(out_dir=tmp_path, full=full)
    # The root page no longer lists styles itself; /basemaps/ and
    # "ok-style"'s own detail page do (basemaps-pages design doc).
    basemaps_index = (tmp_path / "basemaps" / "index.html").read_text()
    assert "/basemaps/styles/ok-style.json" in basemaps_index
    assert "evil" not in basemaps_index
    ok_style_detail = (tmp_path / "basemaps" / "ok-style" / "index.html").read_text()
    assert "/basemaps/styles/ok-style.json" in ok_style_detail
    # "ok-style" has no entry in basemapmeta.STYLE_META, so it gets the one
    # fallback warning that is expected whenever that happens -- not zero.
    assert len(rendered.warnings) == 1
    assert "ok-style" in rendered.warnings[0]


def test_one_broken_set_does_not_suppress_a_sibling_whose_name_it_prefixes(tmp_path):
    text = GOOD_YAML.replace(
        "\n  example-releases:\n",
        "\n  protomaps-extra:\n"
        "    kind: single\n"
        "    href: https://example.com/a.pmtiles\n"
        "    read_url: https://example.com/a.pmtiles\n"
        "    license: null\n"
        "    attribution: x\n"
        "    flavors: [light]\n"
        "  overture:\n",
        1,
    ).replace("flavors: [light, dark, white, grayscale, black]", "flavors: light", 1)
    result = load_basemaps_config_file(write_yaml(tmp_path, text))
    assert any("sets/protomaps/flavors" in error for error in result.errors)
    names = {cfg.name for cfg in result.config.single}
    assert "protomaps" not in names
    assert "protomaps-extra" in names
