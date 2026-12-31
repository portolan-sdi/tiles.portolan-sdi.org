"""Tests for ``portolan_raster_data.resolve`` (task 5 brief):
``docs/contracts.md`` §17's two-lookup rule and §18's compact manifest
shape. Pure: ``resolve``/``resolve_preset`` take a plain ``Mapping``, no
I/O, no manifest loader (task 6's problem)."""

from __future__ import annotations

from portolan_raster_data.resolve import Resolution, resolve, resolve_preset, resolve_step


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


# --- task 7: resolving one step of a temporal record (contracts.md §18's
#     compact "t"). Pure, exactly as every test above: no I/O, and never a
#     third manifest lookup -- `resolve_step` is handed the record the
#     two-lookup rule already produced.


def _stepped_mosaic(**overrides):
    # The one shape sync ever writes (contracts.md §6/§18): the record's
    # own read URL is the DEFAULT step's document, never a bare root.
    record = {
        "u": "raster/cat/col/2025.Q4/mosaic.json",
        "k": "cog-mosaic",
        "t": {"s": ["2025.Q3", "2025.Q4"], "d": "2025.Q4"},
        "p": {"natural": {}},
    }
    record.update(overrides)
    return record


def test_a_known_step_swaps_the_read_url_and_leaves_the_kind_alone():
    record = _stepped_mosaic()
    swapped = resolve_step(record, "2025.Q3")
    assert swapped["u"] == "raster/cat/col/2025.Q3/mosaic.json"
    assert swapped["k"] == "cog-mosaic"
    # Everything else the render path and the zoom gates read is the
    # record's own, unchanged -- only "u" moves.
    assert swapped["p"] == {"natural": {}}
    assert swapped["t"] == record["t"]
    # Never mutated in place: the manifest store's own document is shared
    # across every concurrent request in the process.
    assert record["u"] == "raster/cat/col/2025.Q4/mosaic.json"


def test_the_default_step_resolves_to_the_record_s_own_document():
    # The default step's document IS the record's read URL, so naming the
    # default is the identity -- never a second nesting under it.
    swapped = resolve_step(_stepped_mosaic(), "2025.Q4")
    assert swapped["u"] == "raster/cat/col/2025.Q4/mosaic.json"


def test_a_bare_root_read_url_refuses_every_step():
    # Review round 1, R11. A stepped record NEVER has a bare root read URL
    # -- §6: sync "publishes no document at its bare root key" for one --
    # so appending the step to a root would name a document that cannot
    # exist. Worse, the old append fallback misfired whenever "d" happened
    # to equal the record's own last ID segment (u =
    # "raster/cat/col/mosaic.json", d = "col" produced
    # "raster/cat/{step}/mosaic.json", a different raster entirely).
    # Refusing is a 404, which is honest; inventing a URL is not.
    assert resolve_step(_stepped_mosaic(u="raster/cat/col/mosaic.json"), "2025.Q3") is None
    # Requiring the WHOLE `/{t.d}/mosaic.json` tail is what removes that
    # misfire: a "u" is only ever read as the default step's document
    # when it actually ends in that step's own segment, so there is no
    # root-shaped URL left for a collection segment to be mistaken for a
    # step in.
    assert resolve_step(_stepped_mosaic(u="raster/cat/col/mosaic/visual.json"), "2025.Q3") is None


def test_a_read_url_naming_some_other_step_refuses():
    # Only the DEFAULT step's own document is a shape this can derive the
    # rest of the axis from: a "u" nested under any other step would make
    # every derived URL one segment too deep.
    record = _stepped_mosaic(u="raster/cat/col/2025.Q3/mosaic.json")
    assert resolve_step(record, "2025.Q3") is None


def test_a_series_step_url_comes_from_the_manifest_s_own_map():
    record = {
        "u": "https://example.com/latest.tif",
        "k": "cog",
        "t": {
            "s": ["2024", "2025"],
            "d": "2025",
            "m": {
                "2024": "https://example.com/2024.tif",
                "2025": "https://example.com/latest.tif",
            },
        },
        "p": {"natural": {}},
    }
    swapped = resolve_step(record, "2024")
    # A series' per-step URL is never derived -- each one is a declared
    # item href, and only "m" knows it.
    assert swapped["u"] == "https://example.com/2024.tif"
    assert swapped["k"] == "cog"


def test_a_series_step_the_url_map_does_not_hold_is_none():
    record = {
        "u": "https://example.com/latest.tif",
        "k": "cog",
        "t": {"s": ["2024", "2025"], "d": "2025", "m": {"2025": "https://example.com/latest.tif"}},
        "p": {},
    }
    # Listed in "s" but missing from "m": a malformed record, never a
    # URL derived from a "cog" record's own "u" (which names no
    # mosaic.json to slot a step into).
    assert resolve_step(record, "2024") is None


def test_an_unknown_step_is_none_not_an_exception():
    record = _stepped_mosaic()
    assert resolve_step(record, "1999-01") is None
    assert resolve_step(record, "") is None
    assert resolve_step(record, "2025") is None  # a prefix of a real step, never a match


def test_a_record_with_no_time_axis_has_no_step_at_all():
    record = {"u": "raster/cat/col/2025.Q4/mosaic.json", "k": "cog-mosaic", "p": {"natural": {}}}
    assert resolve_step(record, "2025.Q4") is None
    # Nor does a malformed "t" resolve anything.
    assert resolve_step({**record, "t": None}, "2025.Q4") is None
    assert resolve_step({**record, "t": {"s": "2025.Q4"}}, "2025.Q4") is None


def test_a_stepped_record_whose_url_is_not_a_mosaic_document_is_none():
    # The derivation is defined only against a "u" that ends in
    # `/{t.d}/mosaic.json` (contracts.md §18): with neither "m" nor that
    # shape there is no URL to build, and this builds none.
    record = _stepped_mosaic(u="raster/cat/col/2025.Q4/items.json")
    assert resolve_step(record, "2025.Q3") is None


def test_the_step_written_into_the_url_is_the_manifest_s_own_label():
    record = _stepped_mosaic()
    swapped = resolve_step(record, "2025.Q3")
    assert swapped is not None
    # §17: nothing request-derived ever reaches a URL -- membership in
    # the record's own "s" is checked before any string is built, so the
    # only label that can land in "u" is one the manifest lists.
    labels = record["t"]["s"]
    assert any(swapped["u"].endswith(f"/{label}/mosaic.json") for label in labels)


def test_the_real_shape_sync_writes_resolves_every_step_including_the_default():
    # The read URL of a STEPPED mosaic is the DEFAULT step's own document
    # (`manifest.py`: `read_url = mosaics.step_document_key(raster_id,
    # default_step)`; pinned sync-side by
    # `test_a_quarterly_collection_records_its_steps_newest_last`) -- the
    # bare `raster/{id}/mosaic.json` root is never published for such a
    # record. So the step segment is REPLACED, never appended twice.
    record = {
        "u": "raster/synthcat/grid/mosaic/visual/2025.Q4/mosaic.json",
        "k": "cog-mosaic",
        "t": {"s": ["2025.Q3", "2025.Q4"], "d": "2025.Q4"},
        "p": {"natural": {}},
    }
    assert (
        resolve_step(record, "2025.Q3")["u"]
        == "raster/synthcat/grid/mosaic/visual/2025.Q3/mosaic.json"
    )
    # Asking for the default by name is the identity, not a second nesting.
    assert resolve_step(record, "2025.Q4")["u"] == record["u"]
