"""Unit tests for the ``build`` CLI command's basemap wiring (task 8):
``--skip-basemaps``, copying the committed ``basemaps/styles/*.json`` into
the output, and merging ``basemaps.resolve_basemaps``'s result into
full.json/gateway.json. Network-free: ``basemaps.load_basemaps_config`` and
``basemaps.resolve_basemaps`` are substituted, exactly as ``test_cli.py``
substitutes ``manifest.prepare_manifests``.
"""

from __future__ import annotations

import json
from pathlib import Path

from portolan_tiles_sync import basemaps as basemaps_mod
from portolan_tiles_sync import cli, manifest
from portolan_tiles_sync.basemaps import BasemapsConfig, BasemapsResult
from portolan_tiles_sync.manifest import BreakerResult, PrepareResult

STYLES_DIR = Path(__file__).parent.parent.parent / "basemaps" / "styles"


def make_result(*, tripped: bool = False, previous_full: dict | None = None) -> PrepareResult:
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
    breaker = BreakerResult(tripped=tripped, changed_or_removed=0, removed=0, threshold=20)
    return PrepareResult(
        full=full,
        gateway=gateway,
        breaker=breaker,
        status_counts={},
        warnings=full["warnings"],
        previous_full=previous_full,
    )


async def _fake_prepare(**kwargs):
    # The real ``prepare_manifests`` loads the previous manifest itself and
    # hands it back on ``PrepareResult.previous_full``; ``cli.py`` reads it
    # from there rather than from disk a second time, so this stand-in has
    # to do the same.
    return make_result(
        previous_full=manifest.load_previous_full(kwargs.get("previous_path"))
    )


def make_full_basemap_entry(**overrides) -> dict:
    entry = {
        "build": "abcdef012345",
        "read_url": "https://example.com/v4.pmtiles",
        "version": "abcdef012345",
        "header": {
            "tile_type": "mvt",
            "tile_compression": "gzip",
            "minzoom": 0,
            "maxzoom": 15,
            "bounds": [-180, -85, 180, 85],
            "center": [0, 0, 2],
        },
        "vector_layers": [],
        "attribution": "© OpenStreetMap contributors, Protomaps",
        "license": "ODbL",
        "styles": [],
        "previous_build": None,
        "previous_read_url": None,
        "previous_version": None,
        "previous_header": None,
        "previous_last_probed": None,
        "previous_last_ok": None,
    }
    entry.update(overrides)
    return entry


def make_basemaps_result() -> BasemapsResult:
    return BasemapsResult(
        full_basemaps={"protomaps": make_full_basemap_entry()},
        gateway_basemaps={
            "protomaps/abcdef012345": {
                "u": "https://example.com/v4.pmtiles",
                "v": "abcdef012345",
                "t": "mvt",
                "z": [0, 15],
            }
        },
        tilejson={"protomaps": {"tilejson": "3.0.0", "name": "protomaps"}},
        warnings=["basemap set note"],
    )


# --- --skip-basemaps: no basemaps.* call, no network, styles still copied ---


def _never_call(*args, **kwargs):
    raise AssertionError(
        "load_basemaps_config/resolve_basemaps must not be called with --skip-basemaps"
    )


def test_skip_basemaps_with_no_previous_manifest_is_empty(tmp_path, monkeypatch):
    # "with no previous manifest they are empty" (review ruling) -- this is
    # the one case where --skip-basemaps legitimately produces an empty
    # basemaps section, since there is nothing to carry forward.
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config", _never_call)

    async def boom_resolve(*args, **kwargs):
        _never_call()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", boom_resolve)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    assert exit_code == 0
    full = json.loads((tmp_path / "manifest" / "full.json").read_text())
    gateway = json.loads((tmp_path / "manifest" / "gateway.json").read_text())
    assert full["basemaps"] == {}
    assert gateway["basemaps"] == {}


def test_skip_basemaps_carries_forward_previous_basemaps_unchanged(tmp_path, monkeypatch):
    # The review's core finding for this item: --skip-basemaps must not
    # erase basemaps a previous run already published. Nothing in
    # basemaps_mod may be called -- the carry-forward is rebuilt purely
    # from the previous full.json, per the ruling.
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config", _never_call)

    async def boom_resolve(*args, **kwargs):
        _never_call()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", boom_resolve)

    previous_entry = make_full_basemap_entry(
        previous_build="111111111111",
        previous_read_url="https://example.com/old.pmtiles",
        previous_version="111111111111",
        previous_header=make_full_basemap_entry()["header"],
        previous_last_probed="2026-11-24T00:00:00+00:00",
        previous_last_ok="2026-11-24T00:00:00+00:00",
    )
    previous_full_path = tmp_path / "previous-full.json"
    previous_full_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-11-24T00:00:00+00:00",
                "registry_generated": None,
                "catalogs": {},
                "tilesets": {},
                "styles": {},
                "basemaps": {"protomaps": previous_entry},
                "warnings": [],
            }
        )
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path / "out"),
            "--skip-basemaps",
            "--previous",
            str(previous_full_path),
        ]
    )

    assert exit_code == 0
    full = json.loads((tmp_path / "out" / "manifest" / "full.json").read_text())
    gateway = json.loads((tmp_path / "out" / "manifest" / "gateway.json").read_text())

    assert full["basemaps"] == {"protomaps": previous_entry}
    assert set(gateway["basemaps"]) == {"protomaps/abcdef012345", "protomaps/111111111111"}

    # The output tree stays complete: TileJSON is re-emitted from the
    # carried-forward data, with no config/network involved.
    tilejson_path = tmp_path / "out" / "basemaps" / "protomaps.json"
    assert tilejson_path.is_file()
    tilejson = json.loads(tilejson_path.read_text())
    assert tilejson["tiles"] == [
        "https://tiles.portolan-sdi.org/basemaps/tiles/protomaps/abcdef012345/{z}/{x}/{y}.mvt"
    ]


def test_skip_basemaps_still_copies_committed_styles(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    committed = sorted(p.name for p in STYLES_DIR.glob("*.json"))
    copied = sorted(p.name for p in (tmp_path / "basemaps" / "styles").glob("*.json"))
    assert copied == committed
    for name in committed:
        assert (tmp_path / "basemaps" / "styles" / name).read_bytes() == (
            STYLES_DIR / name
        ).read_bytes()


# --- basemaps enabled: merges into full.json/gateway.json, writes TileJSON --


def test_build_merges_basemaps_result_into_manifests_and_writes_tilejson(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    # cli.py's build command calls ``load_basemaps_config_guarded`` (which
    # returns a ``(config, errors)`` pair), not the unguarded
    # ``load_basemaps_config`` -- see ``test_build_passes_basemaps_config_path_through``
    # below for the same substitution. Patching the unguarded function left
    # the real guarded loader in place, which tried to read the (absent)
    # default ``sources/basemaps.yaml`` relative to the test's cwd, hit
    # ``FileNotFoundError``, and fell back to an empty carried-forward
    # basemaps section instead of calling ``resolve_basemaps`` at all.
    monkeypatch.setattr(
        basemaps_mod,
        "load_basemaps_config_guarded",
        lambda path: (BasemapsConfig(single=(), releases=()), []),
    )

    captured = {}

    async def fake_resolve(config, **kwargs):
        captured.update(kwargs)
        captured["config"] = config
        return make_basemaps_result()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", fake_resolve)

    exit_code = cli.main(["build", "--out", str(tmp_path)])

    assert exit_code == 0
    full = json.loads((tmp_path / "manifest" / "full.json").read_text())
    gateway = json.loads((tmp_path / "manifest" / "gateway.json").read_text())
    assert full["basemaps"]["protomaps"]["build"] == "abcdef012345"
    assert "basemap set note" in full["warnings"]
    assert "protomaps/abcdef012345" in gateway["basemaps"]

    tilejson = json.loads((tmp_path / "basemaps" / "protomaps.json").read_text())
    assert tilejson == {"tilejson": "3.0.0", "name": "protomaps"}

    assert isinstance(captured["config"], BasemapsConfig)
    assert captured["previous_full"] is None


def test_build_breaker_tripped_writes_no_basemaps_tilejson(tmp_path, monkeypatch):
    async def fake_prepare_tripped(**kwargs):
        return make_result(tripped=True)

    monkeypatch.setattr(manifest, "prepare_manifests", fake_prepare_tripped)
    monkeypatch.setattr(
        basemaps_mod, "load_basemaps_config", lambda path: BasemapsConfig(single=(), releases=())
    )

    async def fake_resolve(config, **kwargs):
        return make_basemaps_result()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", fake_resolve)

    exit_code = cli.main(["build", "--out", str(tmp_path)])

    assert exit_code == 2
    assert not (tmp_path / "manifest" / "full.json").exists()
    assert not (tmp_path / "basemaps" / "protomaps.json").exists()
    # contracts.md §7 / task-13 brief B4: a tripped breaker writes NOTHING
    # -- not even the committed basemap style documents, which used to be
    # copied unconditionally and left the tree part-written.
    assert list(tmp_path.rglob("*")) == []


def test_build_passes_basemaps_config_path_through(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    captured_path = {}

    def fake_load(path):
        captured_path["path"] = path
        return BasemapsConfig(single=(), releases=()), []

    async def fake_resolve(config, **kwargs):
        return make_basemaps_result()

    monkeypatch.setattr(basemaps_mod, "load_basemaps_config_guarded", fake_load)
    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", fake_resolve)

    cli.main(
        ["build", "--out", str(tmp_path), "--basemaps-config", "custom/basemaps.yaml"]
    )

    assert captured_path["path"] == Path("custom/basemaps.yaml")


# --- --skip-basemaps tolerates a malformed previous basemaps section --------
# (review round 2 finding 1d)


def test_skip_basemaps_drops_a_malformed_entry_but_keeps_a_well_formed_one(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config", _never_call)

    async def boom_resolve(*args, **kwargs):
        _never_call()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", boom_resolve)

    well_formed = make_full_basemap_entry()
    previous_full_path = tmp_path / "previous-full.json"
    previous_full_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-11-24T00:00:00+00:00",
                "registry_generated": None,
                "catalogs": {},
                "tilesets": {},
                "styles": {},
                "basemaps": {
                    "protomaps": well_formed,
                    "overture-base": {"license": "ODbL"},  # missing build/read_url/etc.
                },
                "warnings": [],
            }
        )
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path / "out"),
            "--skip-basemaps",
            "--previous",
            str(previous_full_path),
        ]
    )

    assert exit_code == 0
    full = json.loads((tmp_path / "out" / "manifest" / "full.json").read_text())
    assert full["basemaps"] == {"protomaps": well_formed}
    assert any(
        "overture-base" in w and "malformed" in w for w in full["warnings"]
    )
    assert (tmp_path / "out" / "basemaps" / "protomaps.json").is_file()
    assert not (tmp_path / "out" / "basemaps" / "overture-base.json").exists()


def test_skip_basemaps_treats_a_non_object_basemaps_section_as_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config", _never_call)

    async def boom_resolve(*args, **kwargs):
        _never_call()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", boom_resolve)

    previous_full_path = tmp_path / "previous-full.json"
    previous_full_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-11-24T00:00:00+00:00",
                "registry_generated": None,
                "catalogs": {},
                "tilesets": {},
                "styles": {},
                "basemaps": "not-an-object",
                "warnings": [],
            }
        )
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path / "out"),
            "--skip-basemaps",
            "--previous",
            str(previous_full_path),
        ]
    )

    assert exit_code == 0
    full = json.loads((tmp_path / "out" / "manifest" / "full.json").read_text())
    assert full["basemaps"] == {}
    assert any("malformed" in w for w in full["warnings"])


def test_skip_basemaps_normalizes_the_old_nested_previous_build_shape(tmp_path, monkeypatch):
    """(4) --skip-basemaps, the fourth reachable path for the reviewer's
    exact nested-dict previous_build example (review round 3)."""
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config", _never_call)

    async def boom_resolve(*args, **kwargs):
        _never_call()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", boom_resolve)

    previous_entry = make_full_basemap_entry()
    previous_entry["previous_build"] = {  # the old, pre-flattening shape
        "build": "old-release",
        "read_url": "https://example.com/old.pmtiles",
        "version": "old-version",
        "header": make_full_basemap_entry()["header"],
    }
    previous_full_path = tmp_path / "previous-full.json"
    previous_full_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-11-24T00:00:00+00:00",
                "registry_generated": None,
                "catalogs": {},
                "tilesets": {},
                "styles": {},
                "basemaps": {"protomaps": previous_entry},
                "warnings": [],
            }
        )
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path / "out"),
            "--skip-basemaps",
            "--previous",
            str(previous_full_path),
        ]
    )

    assert exit_code == 0
    full = json.loads((tmp_path / "out" / "manifest" / "full.json").read_text())
    gateway = json.loads((tmp_path / "out" / "manifest" / "gateway.json").read_text())
    tilejson = json.loads((tmp_path / "out" / "basemaps" / "protomaps.json").read_text())
    assert full["basemaps"]["protomaps"]["previous_build"] is None
    assert any("malformed" in w for w in full["warnings"])
    assert "old-release" not in json.dumps(full)
    assert "old-release" not in json.dumps(gateway)
    assert "old-release" not in json.dumps(tilejson)


# --- --skip-basemaps: a hostile previous entry reaches nothing we write ----
# (review round 4: every value normalize_previous_entry lets through is
# rebuilt from validated primitives or dropped, on this path too)

MARKER = "ZZHOSTILEZZ"


def hostile_entry() -> dict:
    """MARKER in every position review round 4 names, in an otherwise
    well-formed entry (so it is carried forward rather than dropped whole)."""
    return make_full_basemap_entry(
        header={
            "tile_type": "mvt",
            "tile_compression": "gzip",
            "minzoom": 0,
            "maxzoom": 15,
            "bounds": f"{MARKER}-not-a-list",
            "center": [0, 0, 2],
        },
        attribution=f"<img src=x onerror={MARKER}>Attribution",
        license="L" * 101 + MARKER,
        styles=[f"../../{MARKER}"],
        vector_layers=[
            MARKER,
            {"id": "roads", "source": {"url": f"https://evil.example/{MARKER}"}},
            {"id": "x" * 500 + MARKER},
        ],
        previous_build="111111111111",
        previous_read_url="https://example.com/old.pmtiles",
        previous_version="111111111111",
        previous_header={
            "tile_type": "mvt",
            "tile_compression": f"<script>{MARKER}</script>",
            "minzoom": 0,
            "maxzoom": 15,
        },
        previous_last_probed=MARKER,
        previous_last_ok="2026-11-24T00:00:00+00:00",
    )


def test_skip_basemaps_strips_every_hostile_value_from_a_previous_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(basemaps_mod, "load_basemaps_config", _never_call)

    async def boom_resolve(*args, **kwargs):
        _never_call()

    monkeypatch.setattr(basemaps_mod, "resolve_basemaps", boom_resolve)

    entry = hostile_entry()
    entry[f"mystery-{MARKER}"] = MARKER
    previous_full_path = tmp_path / "previous-full.json"
    previous_full_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "generated": "2026-11-24T00:00:00+00:00",
                "registry_generated": None,
                "catalogs": {},
                "tilesets": {},
                "styles": {},
                "basemaps": {"protomaps": entry},
                "warnings": [],
            }
        )
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path / "out"),
            "--skip-basemaps",
            "--previous",
            str(previous_full_path),
        ]
    )

    assert exit_code == 0
    full_text = (tmp_path / "out" / "manifest" / "full.json").read_text()
    gateway_text = (tmp_path / "out" / "manifest" / "gateway.json").read_text()
    tilejson_text = (tmp_path / "out" / "basemaps" / "protomaps.json").read_text()
    assert MARKER not in full_text
    assert MARKER not in gateway_text
    assert MARKER not in tilejson_text

    full = json.loads(full_text)
    carried = full["basemaps"]["protomaps"]
    assert carried["build"] == "abcdef012345"  # the set itself is still carried
    assert carried["styles"] == []
    assert carried["license"] is None
    assert carried["previous_build"] is None  # hostile previous header dropped it
    assert "bounds" not in carried["header"]
