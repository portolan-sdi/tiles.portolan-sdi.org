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

from collections.abc import Sequence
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


def _glob_rows(
    *,
    bboxes: int,
    quarters: Sequence[str],
    per_quarter_days: int = 1,
    partition_value: str | None = "",
) -> list[dict]:
    """A WHOLE-COLLECTION hive glob of quarterly mosaics
    (``.../quarter=*/items.parquet``): ``bboxes`` footprints in each of
    ``quarters``, and ``per_quarter_days`` distinct timestamps inside each
    quarter -- one day being the mosaic shape (every footprint of a
    quarter at that quarter's one instant), more being the scene-archive
    shape.

    ``partition_value`` is what the ``quarter`` COLUMN holds: ``""``
    (the default) writes the quarter itself, and ``None`` writes a NULL
    for every row -- a column that is present and says nothing."""
    return [
        {
            "id": f"{quarter}-tile-{index}-{day}",
            "bbox": (float(index), 0.0, float(index + 1), 1.0),
            "assets": {"data": f"https://example.com/{quarter}-{index}-{day}.tif"},
            "datetime": (
                f"{quarter[:4]}-{int(quarter[-1]) * 3:02d}-{day + 1:02d}T00:00:00Z"
            ),
            **({} if partition_value is None else {"quarter": partition_value or quarter}),
        }
        for quarter in quarters
        for index in range(bboxes)
        for day in range(per_quarter_days)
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


def test_a_whole_collection_glob_of_quarterly_mosaics_is_stepped(tmp_path):
    """The shape a quarterly-mosaic catalog has when its mirror is the
    whole-collection glob (``.../quarter=*/items.parquet``): many
    footprints AND many timestamps in the TABLE, but exactly one
    timestamp inside each partition. Judged as a whole it read as a scene
    archive and the collection was declined outright -- no tiles, no
    TileJSON, no WMTS layer -- where pre-#93 it built a plain mosaic. The
    partition column is present, so the verdict is per partition."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _glob_rows(bboxes=4, quarters=("2025.Q1", "2025.Q2", "2025.Q3")),
        temporal_columns=("datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    original = _collection_original(partition_keys=["quarter"], partition_strategy="temporal")
    shape, warnings = temporal.classify(str(items), original)
    assert shape is temporal.Shape.STEPPED
    assert warnings == []


def test_a_hive_glob_mirror_is_classified_through_its_derived_column(tmp_path):
    """The same verdict over the REAL glob shape, where the quarter is a
    DIRECTORY and no column of any one file: DuckDB derives the hive key
    as a column, which is the same column the per-partition rule reads
    (and the same one ``mosaics.step_labels`` takes its labels from)."""
    for quarter in ("2025.Q3", "2025.Q4"):
        partition = tmp_path / f"quarter={quarter}"
        partition.mkdir()
        rows = [
            {**row, "datetime": f"{quarter[:4]}-{int(quarter[-1]) * 3:02d}-01T00:00:00Z"}
            for row in _tiled_rows(count=4)
        ]
        for index, row in enumerate(rows):
            row["id"] = f"{quarter}-tile-{index}"
        _write_items_parquet(partition / "items.parquet", rows, temporal_columns=("datetime",))
    glob = str(tmp_path / "quarter=*" / "items.parquet")
    original = _collection_original(partition_keys=["quarter"], partition_strategy="temporal")
    shape, warnings = temporal.classify(glob, original)
    assert shape is temporal.Shape.STEPPED
    assert warnings == []


def test_a_partition_column_whose_partition_spans_many_timestamps_is_scenes(tmp_path):
    """The other half of the per-partition rule, and the reason SCENES
    still exists: the same glob shape where ONE partition holds many
    distinct timestamps is a scene archive, and is still declined."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _glob_rows(bboxes=4, quarters=("2025.Q1", "2025.Q2"), per_quarter_days=3),
        temporal_columns=("datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    original = _collection_original(partition_keys=["quarter"], partition_strategy="temporal")
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.SCENES


def test_a_partition_column_holding_only_nulls_is_judged_as_a_whole(tmp_path):
    """A column that is PRESENT and says nothing: there are no partitions
    to judge one at a time, and the per-partition rule would be comparing
    zero against zero and calling every such table a step. The
    whole-table rule decides instead, which for many footprints at many
    timestamps is the scene archive it was before."""
    items = tmp_path / "items.parquet"
    _write_items_parquet(
        items,
        _glob_rows(
            bboxes=4,
            quarters=("2025.Q1", "2025.Q2"),
            per_quarter_days=3,
            partition_value=None,
        ),
        temporal_columns=("datetime",),
        extra_columns={"quarter": "VARCHAR"},
    )
    original = _collection_original(partition_keys=["quarter"], partition_strategy="temporal")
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


# ---------------------------------------------------------------------------
# step_url_overrides: a catalog whose partitions are separate files (R9)
# ---------------------------------------------------------------------------


_MIRROR = "https://data.example.com/s2/quarter=2025.Q4/items.parquet"


def _partitioned(values: list[Any] | None = None) -> dict[str, Any]:
    """The headline quarterly collection: a temporal ``quarter``
    partition key plus a temporal dimension whose ``values`` are the
    partition's own labels (the spec's own SHOULD for this layout)."""
    dimension: dict[str, Any] = {"type": "temporal", "extent": ["2017-01-01T00:00:00Z", None]}
    if values is not None:
        dimension["values"] = values
    return _collection_original(
        partition_keys=["quarter"], cube_dimensions={"time": dimension}
    )


def test_a_partition_per_file_mirror_names_its_own_step():
    """Mechanism bullet 1: with no declared values the axis is the ONE
    label the mirror's own path spells, pointing back at the mirror
    itself."""
    urls, warnings = temporal.step_url_overrides(_MIRROR, _partitioned())

    assert urls == {"2025.Q4": _MIRROR}
    assert warnings == []


def test_declared_values_substitute_into_the_partition_segment():
    """Mechanism bullet 2: each declared value's items URL is the mirror
    URL with its ``<key>=<label>`` segment substituted -- no globbing, no
    listing, and the same host every time."""
    urls, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["2025.Q2", "2025.Q3", "2025.Q4"])
    )

    assert urls == {
        "2025.Q2": "https://data.example.com/s2/quarter=2025.Q2/items.parquet",
        "2025.Q3": "https://data.example.com/s2/quarter=2025.Q3/items.parquet",
        "2025.Q4": _MIRROR,
    }
    assert warnings == []


def test_an_illegal_declared_label_is_warned_and_dropped():
    urls, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["../etc", "2025.Q3", 7, "2025.Q4"])
    )

    assert list(urls) == ["2025.Q3", "2025.Q4"]
    assert any("'../etc'" in w and "legal URL segment" in w for w in warnings), warnings
    # Review finding M6: the JSON number ``7`` is dropped for being a
    # non-string, not for its characters, and says so -- "7 is not a legal
    # URL segment" reads as a lie about the cause.
    numeric = [w for w in warnings if "7" in w and "not strings" in w]
    assert numeric, warnings
    assert "JSON numbers?" in numeric[0]
    assert "legal URL segment" not in numeric[0]


def test_a_declaration_that_omits_the_mirrors_own_partition_still_serves_it():
    urls, warnings = temporal.step_url_overrides(_MIRROR, _partitioned(["2025.Q2"]))

    assert list(urls) == ["2025.Q2", "2025.Q4"]
    assert any("2025.Q4" in w and "declared" in w for w in warnings), warnings


def test_the_mirrors_own_partition_is_inserted_in_sorted_position():
    """Appending it last made the OLDEST step the default: the last label
    is ``default_step`` (the step every request with no step segment
    serves), so a mirror holding 2024.Q4 under a declaration of 2025.Q1
    to Q3 served a year-old quarter by default -- and ``_capped_steps``,
    which keeps the tail, would then protect the wrong end of the axis.
    Both live label grammars (``YYYY-MM``, ``YYYY.Qn``) sort
    chronologically as strings, so its own position is computable without
    opening a single partition. The DECLARED labels are still never
    reordered."""
    mirror = "https://data.example.com/s2/quarter=2024.Q4/items.parquet"
    urls, warnings = temporal.step_url_overrides(
        mirror, _partitioned(["2025.Q1", "2025.Q2", "2025.Q3"])
    )

    assert list(urls) == ["2024.Q4", "2025.Q1", "2025.Q2", "2025.Q3"]
    assert urls["2024.Q4"] == mirror
    assert any("2024.Q4" in w and "declared" in w for w in warnings), warnings
    # And nothing claims the declaration is out of order, because it is
    # not: inserting in position is what keeps it sorted.
    assert not any("ascending order" in w for w in warnings), warnings


def test_a_mirror_with_no_partition_segment_has_no_per_file_steps():
    """A whole-collection mirror: its steps are a COLUMN, which is the
    path ``mosaics.step_labels`` already serves."""
    urls, warnings = temporal.step_url_overrides(
        "https://data.example.com/s2/items.parquet", _partitioned(["2025.Q3"])
    )

    assert urls is None
    assert warnings == []


def test_a_spatial_partition_key_derives_no_step_urls():
    """The one home of "a temporal partition key, and only a temporal
    one" gates this too: a ``zone=`` segment is not a time axis."""
    original = _collection_original(
        partition_keys=["zone"],
        partition_strategy="spatial",
        cube_dimensions={"time": {"type": "temporal", "values": ["a", "b"]}},
    )
    urls, warnings = temporal.step_url_overrides(
        "https://data.example.com/z/zone=a/items.parquet", original
    )

    assert urls is None
    assert warnings == []


def test_a_label_can_never_move_the_url_off_the_mirrors_host():
    """Every derived URL keeps the mirror's scheme and authority, which
    is what makes the host gates reach the same verdict on it: the
    character class a legal segment is drawn from holds no ``/``, ``%``,
    ``@`` or ``..``."""
    urls, _ = temporal.step_url_overrides(
        _MIRROR, _partitioned(["2025.Q3", "evil.com/x", "a@b", "..", "a%2Fb"])
    )

    assert list(urls) == ["2025.Q3", "2025.Q4"]
    assert all(url.startswith("https://data.example.com/s2/quarter=") for url in urls.values())


def test_a_glob_mirror_falls_through_silently():
    """Review of R9, minor 1: ``quarter=*`` is no label, and the column
    path serves that mirror's steps perfectly -- so the fall-through says
    nothing rather than announcing a failure that did not happen."""
    urls, warnings = temporal.step_url_overrides(
        "https://data.example.com/s2/quarter=*/items.parquet",
        _partitioned(["2025.Q3", "2025.Q4"]),
    )

    assert urls is None
    assert warnings == []


def test_declared_values_are_capped_before_any_url_is_built(monkeypatch):
    """A collection document may be 64 MiB, so ``values`` is as long as
    the publisher made it -- and every declared value used to be
    validated and turned into its own URL before anything capped
    anything. Only the last ``MAX_STEPS_PER_RASTER`` (the newest, which
    are the ones served) are considered at all now, with one warning
    naming how many were dropped."""
    monkeypatch.setattr(temporal.rasters_mod, "MAX_STEPS_PER_RASTER", 2)
    # The first value is ILLEGAL as a URL segment. It is outside the kept
    # tail, so nothing may validate it or report it: that is what "before
    # anything is validated or built" means, and a warning about it would
    # prove the cap ran too late.
    urls, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["../etc", "2025.Q2", "2025.Q3", "2025.Q4"])
    )

    assert list(urls) == ["2025.Q3", "2025.Q4"]
    assert not any("legal URL segment" in w for w in warnings), warnings
    assert not any("../etc" in w for w in warnings), warnings
    capped = [w for w in warnings if "MAX_STEPS_PER_RASTER" in w]
    assert len(capped) == 1, warnings
    assert "4 declared step value(s)" in capped[0]
    assert "the 2 newest declared value(s) are served" in capped[0]
    assert "2 older one(s) are not" in capped[0]


def test_a_reported_label_is_truncated_in_the_warning():
    """The labels a warning names are exactly the ones that FAILED
    validation -- unbounded third-party strings -- and the warning lands
    in ``full.json``. Up to five are named, each one clipped."""
    urls, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["/" + "x" * 5000, "2025.Q4"])
    )

    assert list(urls) == ["2025.Q4"]
    assert len(warnings) == 1, warnings
    assert len(warnings[0]) < 400, len(warnings[0])
    assert "x" * 50 in warnings[0]


def test_duplicate_declared_values_collapse_to_one_step():
    """First wins, the declaration's own order kept -- and the
    membership test is a set, not a scan of everything kept so far."""
    urls, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["2025.Q2", "2025.Q3", "2025.Q2", "2025.Q4"])
    )

    assert list(urls) == ["2025.Q2", "2025.Q3", "2025.Q4"]
    assert warnings == []


def test_declared_values_out_of_order_are_warned_about_and_kept_as_written():
    """Ruled on review of R9, minor 2: ascending lexicographic order IS
    chronological for every hive label scheme in play, so a declaration
    out of it is near-certainly a publisher error -- and it decides
    ``default_step``. Warn, naming the collection; never reorder."""
    urls, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["2025.Q4", "2025.Q2", "2025.Q3"])
    )

    assert list(urls) == ["2025.Q4", "2025.Q2", "2025.Q3"]
    assert any(
        "not in ascending order" in w and "'example'" in w and "'2025.Q3'" in w
        for w in warnings
    ), warnings


def test_declared_values_in_order_say_nothing_about_order():
    _, warnings = temporal.step_url_overrides(
        _MIRROR, _partitioned(["2025.Q2", "2025.Q3", "2025.Q4"])
    )
    assert warnings == []
