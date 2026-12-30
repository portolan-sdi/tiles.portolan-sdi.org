"""Tests for ``temporal.classify`` and friends: what shape a collection
has, per partition (task 1 of the temporal-raster plan;
``docs/superpowers/specs/2026-12-30-temporal-raster-support-design.md``).

Offline only, and never mocked: every items table read here is a real,
tiny parquet file written with DuckDB by ``test_mosaics``'
``_write_items_parquet`` (a sibling-test import, this suite's own idiom --
see ``test_manifest``'s ``from test_probe import make_client``), so the
column-presence probe and the aggregate run against real parquet
metadata.
"""

from __future__ import annotations

from typing import Any

from test_mosaics import _write_items_parquet

from portolan_tiles_sync import temporal


def _collection_original(
    *,
    partition_keys: list[str] | None = None,
    partition_strategy: str | None = "temporal",
    cube_dimensions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A collection document shaped like a registry one, carrying only
    the three fields classification reads.

    ``partition_strategy`` is written only alongside ``partition_keys``
    (a strategy with no keys is not a thing a catalog writes) and
    defaults to ``"temporal"``, which is what both reference catalogs
    declare; pass ``"spatial"`` or ``None`` for a plain partitioned
    collection."""
    original: dict[str, Any] = {"id": "example", "type": "Collection"}
    if partition_keys is not None:
        original["partition:keys"] = [{"name": name} for name in partition_keys]
        if partition_strategy is not None:
            original["partition:strategy"] = partition_strategy
    if cube_dimensions is not None:
        original["cube:dimensions"] = cube_dimensions
    return original


def _series_rows(*, months: int) -> list[dict]:
    """One footprint, one item per month -- a pure time series of single
    rasters (``openlandmap``'s LST)."""
    return [
        {
            "id": f"lst-2024-{month:02d}",
            "bbox": (-180.0, -90.0, 180.0, 90.0),
            "assets": {"data": f"https://example.com/lst-2024-{month:02d}.tif"},
            "start_datetime": f"2024-{month:02d}-01T00:00:00Z",
        }
        for month in range(1, months + 1)
    ]


def _tiled_rows(*, count: int) -> list[dict]:
    """Many footprints at ONE timestamp -- one complete view at one
    instant, which is what a single quarterly-mosaic partition holds."""
    return [
        {
            "id": f"tile-{index}",
            "bbox": (float(index), 0.0, float(index + 1), 1.0),
            "assets": {"data": f"https://example.com/tile-{index}.tif"},
            "start_datetime": "2025-10-01T00:00:00Z",
        }
        for index in range(count)
    ]


def _scene_rows(*, count: int) -> list[dict]:
    """Many footprints AND many timestamps -- overlapping acquisitions,
    which is what a single ``s2-stac-geoparquet`` year partition holds."""
    return [
        {
            "id": f"scene-{index}",
            "bbox": (float(index), 0.0, float(index + 2), 2.0),
            "assets": {"data": f"https://example.com/scene-{index}.tif"},
            "datetime": f"2025-06-{index + 1:02d}T10:3{index}:00Z",
        }
        for index in range(count)
    ]


# ---------------------------------------------------------------------------
# classify: inference
# ---------------------------------------------------------------------------


def test_one_bbox_and_many_timestamps_is_a_series(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    shape, warnings = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.SERIES
    assert warnings == []


def test_many_bboxes_at_one_timestamp_under_a_partition_key_is_stepped(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    original = _collection_original(partition_keys=["quarter"], partition_strategy="temporal")
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.STEPPED


def test_a_spatial_partition_key_is_not_a_step_axis(tmp_path):
    """The same table and the same ``partition:keys`` shape, partitioned
    SPATIALLY: zones are not time steps, so this stays the plain mosaic
    it is today rather than being given a fabricated time axis."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    original = _collection_original(partition_keys=["zone"], partition_strategy="spatial")
    shape, warnings = temporal.classify(str(items), original)
    assert shape is temporal.Shape.PLAIN
    assert warnings == []


def test_a_partition_key_with_no_declared_strategy_is_not_a_step_axis(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    original = _collection_original(partition_keys=["zone"], partition_strategy=None)
    assert "partition:strategy" not in original
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.PLAIN


def test_a_spatially_partitioned_scene_archive_is_not_scenes_either(tmp_path):
    """The SCENES row is gated on the same strategy check as STEPPED."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _scene_rows(count=6), temporal_columns=("datetime",))
    original = _collection_original(partition_keys=["zone"], partition_strategy="spatial")
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.PLAIN


def test_many_bboxes_and_many_timestamps_under_a_partition_key_is_a_scene_archive(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _scene_rows(count=6), temporal_columns=("datetime",))
    original = _collection_original(partition_keys=["year"], partition_strategy="temporal")
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.SCENES


def test_a_single_time_step_stays_plain(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    shape, _ = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.PLAIN


def test_no_temporal_column_at_all_is_plain(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4))
    shape, _ = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.PLAIN


def test_many_bboxes_and_many_timestamps_without_a_partition_key_stays_plain(tmp_path):
    """No ``partition:keys`` means no axis to step along, whatever the
    timestamps look like: inference never promotes a plain spatial mosaic
    it cannot serve."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _scene_rows(count=6), temporal_columns=("datetime",))
    shape, _ = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.PLAIN


def test_datetime_wins_over_start_datetime_when_both_are_present(tmp_path):
    """A mirror carrying both columns is read through ``coalesce``, so a
    collection whose ``start_datetime`` is constant but whose ``datetime``
    varies is still seen to vary."""
    rows = [{**row, "start_datetime": "2024-01-01T00:00:00Z"} for row in _series_rows(months=3)]
    for index, row in enumerate(rows):
        row["datetime"] = f"2024-0{index + 1}-15T00:00:00Z"
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, rows, temporal_columns=("datetime", "start_datetime"))
    shape, warnings = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.SERIES
    assert warnings == []


def test_an_unreadable_mirror_is_plain_and_warns(tmp_path):
    items = tmp_path / "items.parquet"
    items.write_bytes(b"not a parquet file")
    shape, warnings = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.PLAIN
    assert len(warnings) == 1
    assert "could not classify" in warnings[0]


# ---------------------------------------------------------------------------
# classify: the declaration wins
# ---------------------------------------------------------------------------


def test_a_declared_temporal_dimension_wins_over_inference(tmp_path):
    # The data here would infer PLAIN (one timestamp); the declaration says otherwise
    # and must not be overridden. This is the design's "zero publisher action to be
    # correct today, declaration is an authoritative override" goal.
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    original = _collection_original(
        cube_dimensions={
            "time": {
                "type": "temporal",
                "extent": ["2000-01-01", "2022-01-01"],
                "step": "P1M",
                "sampling": "area",
            }
        }
    )
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.SERIES


def test_inference_never_downgrades_a_declared_axis(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _scene_rows(count=6), temporal_columns=("datetime",))
    original = _collection_original(
        partition_keys=["quarter"],
        partition_strategy="temporal",
        cube_dimensions={"time": {"type": "temporal", "extent": ["2024-01-01", "2025-12-31"]}},
    )
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.STEPPED  # not SCENES


def test_a_declaration_is_answered_without_reading_the_mirror():
    """``classify`` returns on the declaration alone, issuing no SQL --
    so a URL that could not possibly be read is never touched."""
    original = _collection_original(
        cube_dimensions={"time": {"type": "temporal", "extent": ["2000-01-01", None]}}
    )
    shape, warnings = temporal.classify("https://example.invalid/items.parquet", original)
    assert shape is temporal.Shape.SERIES
    assert warnings == []


def test_a_non_temporal_cube_dimension_declares_nothing():
    original = _collection_original(
        cube_dimensions={
            "x": {"type": "spatial", "axis": "x", "extent": [-180, 180]},
            "bands": {"type": "bands", "values": ["red"]},
        }
    )
    assert temporal.declared_shape(original) is None


def test_declared_shape_is_stepped_only_when_the_partitioning_is_temporal():
    declaration = {"time": {"type": "temporal", "extent": ["2024-01-01", "2025-12-31"]}}
    assert (
        temporal.declared_shape(_collection_original(cube_dimensions=declaration))
        is temporal.Shape.SERIES
    )
    assert (
        temporal.declared_shape(
            _collection_original(
                partition_keys=["quarter"],
                partition_strategy="temporal",
                cube_dimensions=declaration,
            )
        )
        is temporal.Shape.STEPPED
    )
    # A declared time axis over a SPATIALLY partitioned collection is a series:
    # its partitions are zones, so they cannot be its steps.
    assert (
        temporal.declared_shape(
            _collection_original(
                partition_keys=["zone"],
                partition_strategy="spatial",
                cube_dimensions=declaration,
            )
        )
        is temporal.Shape.SERIES
    )


def test_declared_shape_tolerates_a_malformed_declaration():
    assert temporal.declared_shape({}) is None
    assert temporal.declared_shape({"cube:dimensions": None}) is None
    assert temporal.declared_shape({"cube:dimensions": []}) is None
    assert temporal.declared_shape({"cube:dimensions": {"time": "temporal"}}) is None
    assert temporal.declared_shape({"cube:dimensions": {"time": {"type": 7}}}) is None


# ---------------------------------------------------------------------------
# partition_keys
# ---------------------------------------------------------------------------


def test_partition_keys_reads_both_the_dict_and_the_string_form():
    assert temporal.partition_keys({"partition:keys": [{"name": "quarter"}]}) == ["quarter"]
    assert temporal.partition_keys({"partition:keys": ["year"]}) == ["year"]
    assert temporal.partition_keys({}) == []


def test_partition_keys_reports_the_keys_whatever_the_strategy():
    """``partition_keys`` answers what the collection declares; only the
    shape deciders care whether the strategy is temporal."""
    spatial = {"partition:keys": [{"name": "zone"}], "partition:strategy": "spatial"}
    assert temporal.partition_keys(spatial) == ["zone"]


def test_partition_keys_skips_entries_with_no_usable_name():
    original = {
        "partition:keys": [{"name": "quarter"}, {"description": "no name"}, {"name": 7}, "", None]
    }
    assert temporal.partition_keys(original) == ["quarter"]
    assert temporal.partition_keys({"partition:keys": "quarter"}) == []
