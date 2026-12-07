"""Tests for ``portolan_raster_data.resolve`` (task 5 brief):
``docs/contracts.md`` §17's two-lookup rule and §18's compact manifest
shape. Pure: ``resolve``/``resolve_preset`` take a plain ``Mapping``, no
I/O, no manifest loader (task 6's problem)."""

from __future__ import annotations

from portolan_raster_data.resolve import Resolution, resolve, resolve_preset


def _manifest(rasters):
    return {"schema": 1, "generated": "2026-12-06T00:00:00Z", "rasters": rasters}


def test_resolve_prefers_the_full_prefix_as_a_raster_id():
    full = {"u": "https://example.com/full.tif", "p": {}}
    truncated = {"u": "https://example.com/truncated.tif", "p": {}}
    manifest = _manifest(
        {
            "wb-fwi/fwi-rp10/fwi": full,
            "wb-fwi/fwi-rp10": truncated,
        }
    )
    # Both the full prefix and the one-segment-shorter prefix resolve to a
    # real record; the full prefix must win, with no asset/variable.
    assert resolve(manifest, ["wb-fwi", "fwi-rp10", "fwi"]) == (full, None)


def test_resolve_falls_back_to_dropping_one_segment_as_an_asset():
    record = {"u": "https://example.com/dem.tif", "k": "cog", "p": {}}
    manifest = _manifest({"copernicus-dem/glo-30-2024-1": record})
    result = resolve(manifest, ["copernicus-dem", "glo-30-2024-1", "dem"])
    assert result == (record, "dem")


def test_resolve_does_exactly_two_lookups_and_never_a_prefix_match():
    calls: list[str] = []

    class CountingDict(dict):
        def get(self, key, default=None):
            calls.append(key)
            return super().get(key, default)

    record = {"u": "https://example.com/dem.tif", "p": {}}
    rasters = CountingDict({"copernicus-dem/glo-30-2024-1": record})
    manifest = {"schema": 1, "rasters": rasters}

    result = resolve(manifest, ["copernicus-dem", "glo-30-2024-1", "dem"])
    assert result == (record, "dem")
    assert calls == [
        "copernicus-dem/glo-30-2024-1/dem",
        "copernicus-dem/glo-30-2024-1",
    ]

    # A miss on both candidates must never try a third, shorter one (e.g.
    # just "copernicus-dem") -- no prefix matching, ever, ruled out by the
    # fixed-length call log below.
    calls.clear()
    miss = resolve(manifest, ["copernicus-dem", "nope", "dem"])
    assert miss is None
    assert calls == ["copernicus-dem/nope/dem", "copernicus-dem/nope"]


def test_resolve_is_case_sensitive():
    record = {"u": "https://example.com/a.tif", "p": {}}
    manifest = _manifest({"wb-fwi/fwi-rp10": record})
    assert resolve(manifest, ["WB-FWI", "fwi-rp10"]) is None
    assert resolve(manifest, ["wb-fwi", "FWI-RP10"]) is None


def test_resolve_returns_none_for_an_unknown_id_without_touching_the_record():
    manifest = _manifest({"wb-fwi/fwi-rp10": {"u": "https://example.com/a.tif", "p": {}}})
    assert resolve(manifest, ["nope", "nope"]) is None
    assert resolve(manifest, ["nope", "nope", "nope"]) is None


def test_resolve_preset_returns_none_for_an_unknown_preset():
    record = {"u": "https://example.com/a.tif", "p": {"fwi": {"n": "viridis"}}}
    assert resolve_preset(record, "missing") is None


def test_resolve_preset_returns_none_when_the_record_has_no_presets_at_all():
    assert resolve_preset({"u": "https://example.com/a.tif"}, "anything") is None


def test_resolve_preset_resolves_an_empty_dict_preset():
    # sync-side task 4: a compact preset may legitimately be an empty dict
    # ({} -- all-defaults, a valid, natural preset, distinct from "no
    # presets at all") -- resolve_preset must never truthy-check the
    # retrieved preset, only check membership.
    record = {"u": "https://example.com/a.tif", "p": {"natural": {}}}
    result = resolve_preset(record, "natural")
    assert result == {}
    assert result is not None


def test_a_collision_fixture_resolves_to_the_manifest_winner_only():
    # contracts.md §18: collisions are resolved before the manifest is
    # ever written -- the loser's key simply never appears. A manifest
    # that reflects that (only "a/b" survives, never also "a/b/c") must
    # resolve both the bare id and the asset-suffixed one correctly with
    # zero raster-data-side collision logic.
    winner = {"u": "https://example.com/winner.tif", "p": {}}
    manifest = _manifest({"a/b": winner})
    assert resolve(manifest, ["a", "b"]) == (winner, None)
    assert resolve(manifest, ["a", "b", "c"]) == (winner, "c")


def test_resolve_handles_a_raster_id_whose_last_segment_equals_one_of_its_own_presets():
    # ledger ruling 2026-12-07 (self-collision): sync's rasters.collisions()
    # does NOT exclude a raster ID whose own last segment repeats one of
    # its own presets' ids -- this test is the reason why that's safe.
    # "wb-fwi/fwi-rp10/fwi" with a "fwi" preset is exactly that shape; the
    # full id always wins lookup 1, so a request for
    # .../wb-fwi/fwi-rp10/fwi/fwi/{z}/{x}/{y}.png (collection id "fwi",
    # preset id "fwi") is parsed by route.py into prefix segments
    # ["wb-fwi", "fwi-rp10", "fwi"] plus preset "fwi" -- resolve() tries
    # the full prefix first and finds the record directly, never falling
    # back to reading "fwi" as an asset/variable segment of a
    # "wb-fwi/fwi-rp10" record.
    record = {"u": "https://example.com/fwi.tif", "p": {"fwi": {"n": "viridis"}}}
    manifest = _manifest({"wb-fwi/fwi-rp10/fwi": record})
    result = resolve(manifest, ["wb-fwi", "fwi-rp10", "fwi"])
    assert result == (record, None)
    preset = resolve_preset(result[0], "fwi")
    assert preset == {"n": "viridis"}


def test_no_resolution_path_ever_builds_a_url_from_the_request():
    record = {"u": "https://example.com/the-one-true-url.tif", "p": {}}
    manifest = _manifest({"a/b": record})
    result = resolve(manifest, ["a", "b", "untrusted-looking-segment"])
    assert result is not None
    resolved_record, asset = result
    # The only URL ever returned is the fixture's own "u" -- untouched,
    # never concatenated with anything from the request.
    assert resolved_record["u"] == "https://example.com/the-one-true-url.tif"
    assert asset == "untrusted-looking-segment"


def test_resolution_carries_the_record_asset_and_preset():
    record = {"u": "https://example.com/a.tif", "p": {"natural": {}}}
    preset = resolve_preset(record, "natural")
    resolution = Resolution(record=record, asset_or_variable="dem", preset=preset)
    assert resolution.record is record
    assert resolution.asset_or_variable == "dem"
    assert resolution.preset == {}
