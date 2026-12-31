# Temporal Raster Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A STAC collection whose items are time steps publishes **one** raster
record carrying a time axis, served as `/raster/{id}/{preset}/{step}/{z}/{x}/{y}.png`,
so a client can step or animate through the series and pin one step as a stable
URL — and a pure time series stops being flattened into a first-wins quadkey
mosaic that renders only its oldest month.

**Architecture:** Detection is a new `temporal.py` that classifies a collection
**per partition** and derives ordered step labels. A temporal record carries
`steps` + `default_step`; the compact record carries them under a new letter
`t`. Serving needs no new route and no cache-policy change: the step is a path
segment the existing edge grammar already forwards, and the engine resolves it
by swapping `record["u"]` **before** the render path runs — the same move
`_overview_target` already makes — so the renderer stays request-blind.

**Tech Stack:** Python 3.14 (`portolan_tiles_sync`, `portolan_raster_data`),
DuckDB + httpfs (real parquet fixtures, never mocked), FastAPI + rio-tiler,
`xml.etree.ElementTree` (WMTS), pytest, ruff, `node --test` (edge).

**Spec:** `docs/superpowers/specs/2026-12-30-temporal-raster-support-design.md`

## Global Constraints

- **`docs/contracts.md` is binding.** If code and it disagree, it wins until both
  change in the same commit. §2's route table is also the edge allowlist.
- **No query strings, anywhere.** §2: "The cache key is the path only: no query
  strings, headers or cookies anywhere." `edge/raster-viewer-request.js:137`
  does `request.querystring = {}`. The step is a **path segment**; nothing in
  this plan adds a query parameter, a cache policy or an origin-request policy.
- **Error bodies are fixed strings.** §17 / `respond.py:141-145`: `reason` must
  be one of the engine's own generic constants, "never a URL, host, dataset
  path, preset id or upstream error text". An unknown step is **404
  `{"error": "not found"}`** — the same answer an unknown preset already gets
  (`app.py:654-656`). No new status, no new constant.
- **Two edge functions, two budgets.** `edge/raster-viewer-request.js` is
  generated at 2,952 B with **7,288 B of headroom** (floor
  `RASTER_MIN_HEADROOM_BYTES = 7000`, so ~288 B of slack). The *shared*
  `edge/viewer-request.js` is at 9,711 B with **529 B, only 17 B above its 512 B
  floor** — and it carries every `*.json` path including raster TileJSON.
  **Nothing in this plan may add a branch, literal or grammar rule to the shared
  function.** That is why there is no per-step TileJSON route: the step list
  goes inside the existing TileJSON document.
- **`MAX_RASTER_RECORD_BYTES = 65_536`** (`documents.py:1315`) on the compact
  record; `MAX_DOCUMENT_BYTES = 8 MiB`; `MAX_RASTERS_PER_CATALOG = 1000`;
  `MAX_MOSAIC_ITEMS = 1_000_000`; `MAX_MOSAIC_ITEMS_PER_RUN = 2_000_000`.
- **`schema/manifest-full.schema.json` `$defs/raster` is
  `additionalProperties: false`** and enumerates every key. A new record field
  that is not added there fails every `jsonschema.validate(result.full, …)`
  test in the suite. Same for `schema/manifest-raster.schema.json`.
- **The edge grammar is deliberately duplicated** between
  `edge/raster-viewer-request.js:75` and
  `engines/raster-data/src/portolan_raster_data/route.py:123`, with a stated
  no-sharing rule in both. A grammar change must be made twice.
- **Step labels must be percent-free.** `route.py`'s `_is_malformed` rejects any
  path containing `%`, and `SEGMENT_RE = ^[A-Za-z0-9._~:@-]+$` governs a
  segment. `2025-Q4` and `2000-01` pass; a full ISO timestamp with `:` passes
  the regex but is not used — labels are granularity-normalised, not timestamps.
- **Verification:** `cd sync && uv run pytest && uv run ruff check .`;
  `cd edge && node --test`; `cd infra && pnpm install --frozen-lockfile && pnpm test`;
  `cd engines/raster-data && uv run pytest`.
- **Engine tests are hermetic against a conda shell.** This machine's shell
  auto-activates a conda env whose activate scripts export
  `PROJ_DATA`/`GDAL_DATA`/`GDAL_DRIVER_PATH`, which poisons rasterio's bundled
  PROJ (`DATABASE.LAYOUT.VERSION.MINOR = 5` vs `>= 6` expected).
  `engines/raster-data/tests/conftest.py` now pops those variables before
  anything imports rasterio, and the full suite passes locally (184 passed).
  Do not remove that guard; production is unaffected (the Lambda image owns
  those variables via `gdalenv.py`).

## Review Focus

Input classes the spec implies that no task's own happy-path tests exercise.
Each line names the test that pins it and the task that owns it.

1. **A step label that collides with a preset id.** A publisher partition named
   `natural` would make `/raster/{id}/natural/natural/{z}/{x}/{y}.png`
   ambiguous, and worse, `/raster/{id}/natural/{z}/{x}/{y}.png` could resolve as
   either. Pinned in Task 7 (`test_a_step_label_equal_to_a_preset_id_is_refused_at_build`)
   and refused at build time in Task 3, not at request time.
2. **A collection with exactly one time step.** `distinct_time > 1` is false, so
   it must stay a plain mosaic/COG and must NOT grow a degenerate one-entry time
   axis. Pinned in Task 1.
3. **A step whose own mosaic came back empty** (all items refused by the host
   allowlist, or zero rows). The label must not appear in `steps`, or the
   engine 404s on an advertised step. Pinned in Task 2.
4. **More steps than the record can hold.** 264 months is real; a daily series
   would be 8,000. `MAX_STEPS_PER_RASTER` truncation must keep the *most recent*
   steps and warn, never the oldest, and `default_step` must stay valid. Pinned
   in Task 3.
5. **A non-temporal layer asked for with a step segment.** Must be a 404 from
   the resolve, not a 500 and not a silent render of the default. Pinned in
   Task 7.

---

## File Structure

| File | Responsibility |
|---|---|
| `sync/src/portolan_tiles_sync/temporal.py` **(new)** | Classify a collection (series / stepped-mosaic / scene-archive / plain) and derive ordered step labels. Pure functions over a parquet URL + the collection dict. Nothing else knows the classification rules. |
| `sync/src/portolan_tiles_sync/mosaics.py` | Build **per-step** mosaic documents; skip the quadkey index entirely for a pure series. |
| `sync/src/portolan_tiles_sync/rasters.py` | `mosaic_record` / `_build_record` carry `steps` + `default_step`. |
| `sync/src/portolan_tiles_sync/manifest.py` | `_attach_raster_mosaics` phase 4 applies the step list; enforces caps and the preset-collision refusal. |
| `sync/src/portolan_tiles_sync/documents.py` | Compact letter `t`; per-step keys in `by_raster_href`; `steps` in raster TileJSON. |
| `sync/src/portolan_tiles_sync/wmts.py` | `<Dimension>` on a temporal layer; the shared eligibility oracle. |
| `sync/src/portolan_tiles_sync/ogcapi.py` | `datetime` extent on a temporal raster collection. |
| `engines/raster-data/.../route.py` | Parse the optional step segment. |
| `engines/raster-data/.../resolve.py` | `resolve_step`: label → the record to render. |
| `engines/raster-data/.../app.py` | Wire it, mirroring `_overview_target`'s record swap. |
| `edge/test/raster-viewer-request.test.js` | **Test only, no code change** — lock in that a step path forwards. |
| `schema/manifest-full.schema.json`, `schema/manifest-raster.schema.json` | New fields. |
| `docs/contracts.md` | §2 route row, §17, §18. |

### Decisions this plan makes (the builder does not re-litigate these)

- **Compact letter is `t`**, a sub-object like `o`: `{"s": [labels…], "d": default}`,
  plus `"m": {label: read_url}` **only** when the per-step URL is not derivable.
  Free letters were `d e f g h i j m n q r s t w x y`; `t` is for time.
- **A stepped mosaic derives its per-step URL** as
  `raster/{raster_id}/{step}/mosaic.json` — no `m` map, so 36 quarters cost ~36
  short strings. **A pure series carries `m`**, because its per-step hrefs are
  arbitrary publisher URLs and nothing can derive them. 264 months × ~100 B
  ≈ 26 KB, inside the 65,536 B compact-record cap.
- **`MAX_STEPS_PER_RASTER = 400`**, newest-first truncation. 264 fits; a daily
  series truncates to its most recent 400 days with a warning rather than
  blowing the record cap.
- **No new `kind`.** A stepped mosaic stays `cog-mosaic`; a pure series is
  `kind: "cog"` with a `t.m` map. `k` already tells the engine how to read the
  swapped `u`, so the engine gains one lookup, not a new branch.

---

## Task 1: Classify a collection, per partition

**Files:**
- Create: `sync/src/portolan_tiles_sync/temporal.py`
- Test: `sync/tests/test_temporal.py` (new)

**Interfaces:**
- Consumes: `mosaics._connect`, `mosaics._present_columns`, `mosaics._quoted_literal`.
- Produces:
  - `TEMPORAL_COLUMNS = ("datetime", "start_datetime", "end_datetime")`
  - `class Shape(StrEnum)`: `PLAIN`, `SERIES`, `STEPPED`, `SCENES`
  - `classify(items_url: str, collection_original: Mapping[str, Any]) -> tuple[Shape, list[str]]`
    — returns the shape and the warnings; does **not** derive labels.
    **Checks the declaration first and returns without scanning when it finds
    one** (see `declared_shape`).
  - `declared_shape(collection_original: Mapping[str, Any]) -> Shape | None`
    — reads a `cube:dimensions` entry whose `type` is `"temporal"`. Returns
    `SERIES` or `STEPPED` (the latter when `partition_keys` is non-empty),
    `None` when nothing is declared.
  - `partition_keys(collection_original: Mapping[str, Any]) -> list[str]`
    — the `partition:keys` names, `[]` when absent. Reads `partition:keys`
    entries' `name`, tolerating both the dict-list form the reference catalogs
    use and a bare string list.

- [ ] **Step 1: Write the failing tests**

Real parquet fixtures, written with DuckDB exactly as `test_mosaics.py:66`
does (`_write_items_parquet`); extend that helper's `extra_fields` opt-in with a
`temporal_columns=` parameter rather than inventing a second writer.

```python
def test_one_bbox_and_many_timestamps_is_a_series(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    shape, warnings = temporal.classify(str(items), _collection_original())
    assert shape is temporal.Shape.SERIES
    assert warnings == []

def test_many_bboxes_at_one_timestamp_under_a_partition_key_is_stepped(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    original = _collection_original(partition_keys=["quarter"])
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.STEPPED

def test_many_bboxes_and_many_timestamps_under_a_partition_key_is_a_scene_archive(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _scene_rows(count=6), temporal_columns=("datetime",))
    original = _collection_original(partition_keys=["year"])
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.SCENES

# REVIEW FOCUS 2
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

def test_a_declared_temporal_dimension_wins_over_inference(tmp_path):
    # The data here would infer PLAIN (one timestamp); the declaration says otherwise
    # and must not be overridden. This is the design's "zero publisher action to be
    # correct today, declaration is an authoritative override" goal.
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _tiled_rows(count=4), temporal_columns=("start_datetime",))
    original = _collection_original(cube_dimensions={
        "time": {"type": "temporal", "extent": ["2000-01-01", "2022-01-01"],
                 "step": "P1M", "sampling": "area"}})
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.SERIES

def test_inference_never_downgrades_a_declared_axis(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _scene_rows(count=6), temporal_columns=("datetime",))
    original = _collection_original(partition_keys=["quarter"], cube_dimensions={
        "time": {"type": "temporal", "extent": ["2024-01-01", "2025-12-31"]}})
    shape, _ = temporal.classify(str(items), original)
    assert shape is temporal.Shape.STEPPED    # not SCENES

def test_partition_keys_reads_both_the_dict_and_the_string_form():
    assert temporal.partition_keys({"partition:keys": [{"name": "quarter"}]}) == ["quarter"]
    assert temporal.partition_keys({"partition:keys": ["year"]}) == ["year"]
    assert temporal.partition_keys({}) == []
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_temporal.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'portolan_tiles_sync.temporal'`

- [ ] **Step 3: Implement `temporal.py`**

`classify` issues ONE aggregate over the mirror, after a `_present_columns`
probe so a missing column is never selected:

```sql
SELECT count(*),
       count(DISTINCT (bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax)),
       count(DISTINCT CAST(coalesce(datetime, start_datetime) AS VARCHAR))
FROM read_parquet(<url>)
```

`CAST(... AS VARCHAR)` is required: DuckDB raises `ModuleNotFoundError: pytz`
on timestamp aggregates in this environment. Decision table, in order:

`declared_shape` is consulted **before** the scan; when it answers, `classify`
returns that answer and issues no SQL at all. Inference runs only when nothing
is declared, and never downgrades a declared axis. Otherwise:

| condition (first match wins; `temporal_partition` means `partition_keys`
is non-empty AND `partition:strategy == "temporal"` — a spatially partitioned
collection, e.g. keys `[zone]`, must never reach the partition rows) | shape |
|---|---|
| no temporal column present | `PLAIN` |
| `temporal_partition` and `distinct_bbox > 1` and `distinct_time > 1` | `SCENES` |
| `temporal_partition` and `distinct_bbox > 1` | `STEPPED` |
| `distinct_time <= 1` | `PLAIN` |
| `distinct_bbox == 1` | `SERIES` |
| otherwise | `PLAIN` |

The partition rows come **first**: the mirror a stepped collection declares is
one partition's parquet, so its scan shows one timestamp, and a
`distinct_time <= 1` row evaluated earlier would make `STEPPED` unreachable
(found by Task 1's implementer — ruling R8).

A `STEPPED` verdict is reached on the whole-collection aggregate here; Task 2
confirms it per partition when it builds. `SCENES` is reported so the caller can
decline, matching the design's non-goal.

- [ ] **Step 4: Run them and confirm they pass**

Run: `cd sync && uv run pytest tests/test_temporal.py -v && uv run ruff check .`
Expected: PASS, `All checks passed!`

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/temporal.py sync/tests/test_temporal.py sync/tests/test_mosaics.py
git commit -m "feat(temporal): classify a collection's shape per partition"
```

---

## Task 2: Build per-step mosaics, and no index for a pure series

**Files:**
- Modify: `sync/src/portolan_tiles_sync/mosaics.py` (`mosaic_for` ~1100-1380, `documents_for`/`iter_documents_for` ~1535)
- Test: `sync/tests/test_mosaics.py`

**Interfaces:**
- Consumes: `temporal.Shape`, `temporal.classify`, `temporal.partition_keys`.
- Produces:
  - `step_labels(items_url: str, *, partition_key: str | None) -> tuple[list[str], list[str]]`
    — ordered labels oldest-first, and warnings. From the partition value where
    one exists (`quarter=2025.Q4` → `2025.Q4`), else `start_datetime`/`datetime`
    normalised to month (`2000-01`).
  - `series_steps(items_url: str, asset_key: str) -> tuple[dict[str, str], dict[str, Any], list[str]]`
    — `(label → the item's own asset href, meta, warnings)` for a `SERIES`.
    `meta` carries `bounds`, `minzoom`, `maxzoom`, computed exactly as
    `mosaic_for` computes them (`mosaic_minzoom(bbox)`, `zoom_for_gsd`), since
    the scan already reads the columns. **No quadkey index.**
  - `mosaic_for(..., step: str | None = None, step_column: str | None = None)`
    — unchanged behaviour when `step is None`; when given, adds
    `WHERE <step_column> = <step>` to the one scan (`_quoted_ident` for the
    column, `_quoted_literal` for the value, never f-string interpolation).
  - `step_document_key(raster_id: str, step: str) -> str` →
    `f"raster/{raster_id}/{step}/mosaic.json"`

- [ ] **Step 1: Write the failing tests**

```python
def test_series_steps_returns_one_href_per_label_and_builds_no_tiles(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _series_rows(months=3), temporal_columns=("start_datetime",))
    steps, meta, warnings = mosaics.series_steps(str(items), "data")
    assert warnings == []
    assert set(meta) >= {"bounds", "minzoom", "maxzoom"}
    assert list(steps) == ["2000-01", "2000-02", "2000-03"]
    assert all(href.endswith(".tif") for href in steps.values())

def test_step_labels_prefer_the_partition_value_over_the_timestamp(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _quarter_rows(), temporal_columns=("start_datetime",),
                         extra_columns={"quarter": "VARCHAR"})
    labels, _ = mosaics.step_labels(str(items), partition_key="quarter")
    assert labels == ["2025.Q3", "2025.Q4"]

def test_step_document_key_nests_the_step_under_the_raster_id():
    assert mosaics.step_document_key("cat/col/mosaic/visual", "2025.Q4") == \
        "raster/cat/col/mosaic/visual/2025.Q4/mosaic.json"

# REVIEW FOCUS 3
def test_a_step_whose_mosaic_is_empty_is_left_out_of_the_labels(tmp_path):
    items = tmp_path / "items.parquet"
    _write_items_parquet(items, _quarter_rows_with_one_empty(), temporal_columns=("start_datetime",),
                         extra_columns={"quarter": "VARCHAR"})
    labels, warnings = mosaics.step_labels(str(items), partition_key="quarter")
    assert "2025.Q3" not in labels
    assert any("2025.Q3" in w for w in warnings)
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k "series_steps or step_labels or step_document_key or step_whose_mosaic" -v`
Expected: FAIL — `AttributeError: module 'portolan_tiles_sync.mosaics' has no attribute 'series_steps'`

- [ ] **Step 3: Implement**

`mosaic_for` gains `step`, adding `WHERE <partition_key> = <literal>` to the one
scan at `mosaics.py:1208-1218` (quote with `_quoted_literal`, never f-string
interpolation of the raw value). `series_steps` reads `id`, the asset href and
the temporal column with no bbox/quadkey work at all. `iter_documents_for`
yields one document per step for a `STEPPED` record, keyed by
`step_document_key`, and yields **nothing** for a `SERIES` record.

- [ ] **Step 4: Run the full mosaic suite**

Run: `cd sync && uv run pytest tests/test_mosaics.py -q && uv run ruff check .`
Expected: PASS — every pre-existing mosaic test still passes unchanged, since
`step=None` is the default and the no-step path is untouched.

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/mosaics.py sync/tests/test_mosaics.py
git commit -m "feat(mosaics): per-step documents, and no quadkey index for a series"
```

---

## Task 3: The record carries its time axis

**Files:**
- Modify: `sync/src/portolan_tiles_sync/rasters.py` (`mosaic_record` 564-644), `sync/src/portolan_tiles_sync/manifest.py` (`_attach_raster_mosaics` phase 4, 2183-2282)
- Modify: `schema/manifest-full.schema.json` (`$defs/raster`)
- Test: `sync/tests/test_manifest_rasters.py`

**Interfaces:**
- Consumes: Task 1's `temporal.Shape`, Task 2's `step_labels` / `series_steps`.
- Produces: two new record fields, on `cog` and `cog-mosaic` alike —
  `steps: list[str] | None` (oldest first), `default_step: str | None` (the last
  of `steps`), and `step_urls: dict[str, str] | None` — set **only** for a
  `SERIES`, where per-step hrefs are arbitrary publisher URLs and nothing can
  derive them; `None` for a `STEPPED` mosaic, whose per-step URL is
  `raster/{raster_id}/{step}/mosaic.json`. `MAX_STEPS_PER_RASTER = 400` in
  `rasters.py`. All three go in `$defs/raster`.
  **A `SERIES` record's `read_url` is `step_urls[default_step]`** and its
  `bounds`/`minzoom`/`maxzoom` come from `series_steps`' meta — so a no-step
  URL renders the newest step through the existing `kind: "cog"` path with no
  engine special-casing, and the engine's step swap only ever *replaces* `u`.

- [ ] **Step 1: Write the failing tests**

Follow `test_manifest_rasters.py`'s offline recipe exactly: `_write_items_parquet`,
`_collection_original`, `overrides.yaml` as literal YAML, `_run(_prepare(...))`,
then assert on `result.full["rasters"][...]` **and** validate the schema.

```python
def test_a_quarterly_collection_records_its_steps_newest_last(tmp_path):
    result = _run(_prepare_quarterly(tmp_path, quarters=["2025.Q3", "2025.Q4"]))
    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["2025.Q3", "2025.Q4"]
    assert record["default_step"] == "2025.Q4"
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))

def test_a_non_temporal_mosaic_carries_no_time_axis(tmp_path):
    result = _run(_prepare_plain_mosaic(tmp_path))
    record = result.full["rasters"]["synthcat/grid/mosaic/dem"]
    assert record["steps"] is None
    assert record["default_step"] is None
    jsonschema.validate(result.full, _load_schema("manifest-full.schema.json"))

# REVIEW FOCUS 4
def test_more_steps_than_the_cap_keeps_the_most_recent_and_warns(tmp_path, monkeypatch):
    monkeypatch.setattr(rasters, "MAX_STEPS_PER_RASTER", 3)
    result = _run(_prepare_quarterly(tmp_path, quarters=["a", "b", "c", "d", "e"]))
    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] == ["c", "d", "e"]
    assert record["default_step"] == "e"
    assert any("step" in w for w in result.full["warnings"])

def test_a_scene_archive_gets_no_mosaic_record_at_all(tmp_path):
    result = _run(_prepare_scene_archive(tmp_path))
    assert "synthcat/scenes/mosaic/visual" not in result.full["rasters"]
    assert any("scene" in w.lower() for w in result.full["warnings"])

# REVIEW FOCUS 1
def test_a_step_label_equal_to_a_preset_id_is_refused_at_build(tmp_path):
    result = _run(_prepare_quarterly(tmp_path, quarters=["natural"], presets=("natural",)))
    record = result.full["rasters"]["synthcat/grid/mosaic/visual"]
    assert record["steps"] is None
    assert any("natural" in w and "preset" in w for w in result.full["warnings"])
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_manifest_rasters.py -k "steps or time_axis or step_label" -v`
Expected: FAIL — `KeyError: 'steps'`

- [ ] **Step 3: Implement**

Seed both fields `None` in `rasters.mosaic_record` and `rasters._build_record`,
add them to `$defs/raster` (the schema is `additionalProperties: false`, so this
is not optional), and fill them in `_attach_raster_mosaics`' phase 4 beside the
existing `record["mosaic"] = mosaic_doc` assignment. The preset-collision
refusal drops the whole axis and warns — a collision is a publisher error that
must not produce a half-addressable layer.

A `Shape.SCENES` verdict **declines the mosaic entirely**: no record, no
documents, one warning naming the collection. That is the design's non-goal
made executable. No live catalog reaches it today
(`tge-labs/s2-stac-geoparquet` carries no collection-level mirror asset, so
`candidates_for` already finds nothing), but the rule must exist before one
does — a 30-million-item first-wins mosaic is exactly the failure this whole
change exists to prevent.

- [ ] **Step 4: Run the raster manifest suite and the schema gate**

Run: `cd sync && uv run pytest tests/test_manifest_rasters.py tests/test_rasters.py -q && uv run ruff check .`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/rasters.py sync/src/portolan_tiles_sync/manifest.py schema/manifest-full.schema.json sync/tests/test_manifest_rasters.py
git commit -m "feat(rasters): carry steps and default_step on a temporal record"
```

---

## Task 4: The compact record, and contracts.md §18

**Files:**
- Modify: `sync/src/portolan_tiles_sync/documents.py` (`_compact_raster_record` 1213-1247)
- Modify: `schema/manifest-raster.schema.json`, `docs/contracts.md` (§18)
- Test: `sync/tests/test_documents_raster.py`

**Interfaces:**
- Produces: compact key `"t"` → `{"s": [labels], "d": default}`, plus `"m"` only
  for a `SERIES`. Omitted entirely when the record has no axis. Every other
  letter is unchanged.

- [ ] **Step 1: Write the failing tests**

Follow `test_documents_raster.py:93`'s exact assert-the-whole-dict style.

```python
def test_a_stepped_mosaic_compacts_its_steps_without_a_url_map():
    record = _mosaic_record(mosaic={...}, steps=["2025.Q3", "2025.Q4"], default_step="2025.Q4")
    compact = documents._compact_raster_record(record)
    assert compact["t"] == {"s": ["2025.Q3", "2025.Q4"], "d": "2025.Q4"}
    assert "m" not in compact["t"]

def test_a_series_compacts_its_per_step_hrefs():
    record = _series_record(steps=["2000-01"], default_step="2000-01",
                            step_urls={"2000-01": "https://example.com/jan.tif"})
    assert documents._compact_raster_record(record)["t"] == {
        "s": ["2000-01"], "d": "2000-01",
        "m": {"2000-01": "https://example.com/jan.tif"},
    }

def test_a_record_with_no_time_axis_has_no_t_key():
    assert "t" not in documents._compact_raster_record(_raster_record())
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_documents_raster.py -k compact -v`
Expected: FAIL — `KeyError: 't'`

- [ ] **Step 3: Implement the `t` branch, and amend §18 in the same commit**

§18's record shape block (`docs/contracts.md:1779-1784`) gains `"t": time axis`,
with the sub-object documented beneath it the way `"o"` already is at
`docs/contracts.md:1798-1810`. The compact schema is a contract: the doc and the
code change together or neither does.

- [ ] **Step 4: Run and confirm**

Run: `cd sync && uv run pytest tests/test_documents_raster.py -q && uv run ruff check .`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/documents.py schema/manifest-raster.schema.json docs/contracts.md sync/tests/test_documents_raster.py
git commit -m "feat(documents): compact the time axis under 't', and document it"
```

---

## Task 5: Lookup by each step's overview href, and steps in TileJSON

**Files:**
- Modify: `sync/src/portolan_tiles_sync/documents.py` (`raster_lookup_href` 407-432, `_by_raster_href_map` 463, raster TileJSON builder)
- Test: `sync/tests/test_documents_raster.py`

**Interfaces:**
- Produces:
  - `raster_lookup_hrefs(record) -> list[str]` — replaces the single-href
    `raster_lookup_href` at its call site in `_by_raster_href_map`. Returns
    every href **a client can discover in STAC** that this record serves tiles
    for: the item-mirror URL, `record["overview_href"]` when set (today that
    href is *not* keyed — the actual gap the widget hit), and for a `SERIES`
    every `step_urls` value (≤ `MAX_STEPS_PER_RASTER`). Per-step overview COGs
    of a stepped mosaic are **not** keyed: they are not declared in STAC, so no
    client can ever look one up. Keep `raster_lookup_href` as-is.
  - Raster TileJSON gains `"steps"` and `"default_step"` when present.

**Why:** `cng-map-widgets` resolves a collection-level overview COG **by href**
against `lookup/{shard}.json` and prefers server tiles when it hits (its own
comment records checking nine scene hrefs on 2026-12-15, all absent). Keyed only
by `items_url`, per-step overviews are invisible to that check and the widget
silently falls back to client-rendering a 1.5 GB COG — a performance regression
with no error anywhere. This task is the reason that does not happen.

- [ ] **Step 1: Write the failing tests**

```python
def test_the_declared_overview_href_is_keyed_into_the_lookup():
    record = _overview_mosaic_record()          # overview_href set
    hrefs = documents.raster_lookup_hrefs(record)
    assert record["overview_href"] in hrefs
    assert record["items_url"] in hrefs

def test_a_series_keys_every_steps_item_href():
    record = _series_record(steps=["2000-01", "2000-02"], default_step="2000-02",
                            step_urls={"2000-01": "https://ex.com/jan.tif",
                                       "2000-02": "https://ex.com/feb.tif"})
    hrefs = documents.raster_lookup_hrefs(record)
    assert {"https://ex.com/jan.tif", "https://ex.com/feb.tif"} <= set(hrefs)

def test_a_step_overview_href_resolves_to_the_raster_through_the_shards(tmp_path):
    full, gateway = _full_with_rasters({_MOSAIC_RASTER_ID: _overview_mosaic_record(...)})
    shards = documents.build_lookup_shards(full, gateway, NOW_ISO)
    prefix = documents.href_shard_prefix(record["overview_href"])
    entries = shards[prefix]["by_raster_href"][record["overview_href"]]
    assert entries[0]["id"] == _MOSAIC_RASTER_ID

def test_raster_tilejson_carries_the_step_list_so_one_fetch_is_enough(tmp_path):
    ...
    doc = json.loads((tmp_path / f"raster/{_MOSAIC_RASTER_ID}/natural/tilejson.json").read_text())
    assert doc["steps"] == ["2025.Q3", "2025.Q4"]
    assert doc["default_step"] == "2025.Q4"
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_documents_raster.py -k "lookup or tilejson" -v`
Expected: FAIL — `AttributeError: … has no attribute 'raster_lookup_hrefs'`

- [ ] **Step 3: Implement**

The TileJSON carrying the whole step list is what makes animation one fetch
instead of N, and is why no per-step TileJSON **route** exists — that route
would land in the shared edge function, which has 17 B of headroom.

- [ ] **Step 4: Run and confirm**

Run: `cd sync && uv run pytest tests/test_documents_raster.py tests/test_documents.py -q && uv run ruff check .`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/documents.py sync/tests/test_documents_raster.py
git commit -m "feat(documents): key each step's overview href, and list steps in TileJSON"
```

---

## Task 6: The engine parses the step segment

**Files:**
- Modify: `engines/raster-data/src/portolan_raster_data/route.py` (`RasterPath` 54-72, `parse_raster_path` 123)
- Test: `engines/raster-data/tests/test_route.py`, `edge/test/raster-viewer-request.test.js`

**Interfaces:**
- Produces: **no change to `RasterPath`'s fields.** The one right-anchored
  reading already carries everything: for a step path, `parsed.preset` holds the
  candidate step and `parsed.prefix_segments[-1]` the real preset, so Task 7
  derives the step reading as
  `(prefix_segments[:-1], prefix_segments[-1], preset)` and picks by lookup,
  exactly as §17's two-lookup rule already decides asset-vs-collection-path.
  This task pins that behaviour in tests (the step path must keep parsing, and
  the derivation must stay possible) and locks the edge forward. If
  `parse_raster_path` turns out to reject any valid step path (for example on a
  segment-count floor), fix the floor; otherwise this task adds no engine code.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_step_segment_is_offered_as_a_candidate_without_being_assumed():
    parsed = route.parse_raster_path("/raster/cat/col/natural/2025.Q4/8/1/2.png")
    assert parsed is not None and parsed.kind == "tile"
    assert parsed.preset == "2025.Q4"
    assert parsed.prefix_segments == ("cat", "col", "natural")

def test_a_path_with_no_step_parses_exactly_as_it_does_today():
    parsed = route.parse_raster_path("/raster/cat/col/natural/8/1/2.png")
    assert parsed.preset == "natural" and parsed.prefix_segments == ("cat", "col")
```

And the edge test — **no edge code change**, this locks in behaviour verified by
running the current function:

```js
test('a step-segment raster tile path is forwarded unchanged', async () => {
  await expectForward('GET', '/raster/cat/col/natural/2025-Q4/8/1/2.png',
                            '/raster/cat/col/natural/2025-Q4/8/1/2.png', {});
});
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd engines/raster-data && uv run pytest tests/test_route.py -v` (see the
Global Constraints note: if the PROJ import error fires, fix the env or record
that CI is the gate — do not skip the test) and `cd edge && node --test`.
Expected: route FAIL on `parsed.step`; the edge test PASSES immediately, which
is the point — it documents existing behaviour so a later grammar tightening
cannot silently break temporal tiles.

- [ ] **Step 3: Implement**

Nothing in `edge/raster-viewer-request.js` changes. Confirmed by running the
current function: `/raster/cat/col/natural/2025-Q4/8/1/2.png` → FORWARD, because
`idSegs = segs.slice(0, n - 4)` accepts any prefix of ≥2 valid segments.

- [ ] **Step 4: Run and confirm**

Run: `cd engines/raster-data && uv run pytest tests/test_route.py -q`; `cd edge && node --test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add engines/raster-data/src/portolan_raster_data/route.py engines/raster-data/tests/test_route.py edge/test/raster-viewer-request.test.js
git commit -m "feat(raster-data): parse an optional step segment, and lock the edge forward"
```

---

## Task 7: Resolve a step, or 404

**Files:**
- Modify: `engines/raster-data/src/portolan_raster_data/resolve.py`, `app.py` (`tile()` 644-709)
- Test: `engines/raster-data/tests/test_resolve.py`, `tests/test_app_mosaic.py`

**Interfaces:**
- Consumes: Task 4's compact `"t"`.
- Produces: `resolve_step(record, candidate_step) -> Mapping[str, Any] | None`
  — the record to render, with `"u"` swapped for that step's URL; `None` when
  the label is not in `t.s`. A record with no `"t"` returns `None` for any
  candidate. The URL comes from `t.m` when present; otherwise it is derived
  **from `u` itself** — `u` ends in `mosaic.json`, and the step slots in before
  it: `u[: -len("mosaic.json")] + step + "/mosaic.json"` — because the engine
  has the record, not the raster id.

- [ ] **Step 1: Write the failing tests**

Follow `test_app_mosaic.py`'s `_make_app` / `_request_path` idiom and its real
COG fixtures.

```python
def test_a_known_step_swaps_the_read_url_and_leaves_the_kind_alone():
    record = {"u": "raster/cat/col/mosaic.json", "k": "cog-mosaic",
              "t": {"s": ["2025.Q3", "2025.Q4"], "d": "2025.Q4"}, "p": {"natural": {}}}
    swapped = resolve.resolve_step(record, "2025.Q3")
    assert swapped["u"] == "raster/cat/col/2025.Q3/mosaic.json"
    assert swapped["k"] == "cog-mosaic"

def test_an_unknown_step_is_none_not_an_exception():
    ...
    assert resolve.resolve_step(record, "1999-01") is None

# REVIEW FOCUS 5
def test_a_step_segment_on_a_non_temporal_layer_is_404(tmp_path):
    app = _make_app(tmp_path, _mosaic_doc(...))   # record has no "t"
    resp = TestClient(app).get("/raster/cat/col/mosaic/default/2025.Q4/8/1/2.png")
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}

def test_an_unknown_step_is_404_with_the_fixed_body_naming_nothing(tmp_path):
    app = _make_app(tmp_path, _mosaic_doc(...), steps=["2025.Q4"])
    resp = TestClient(app).get("/raster/cat/col/mosaic/natural/1999-01/8/1/2.png")
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}
    assert "1999-01" not in resp.text    # §17: never request-derived text
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd engines/raster-data && uv run pytest tests/test_resolve.py tests/test_app_mosaic.py -v`
Expected: FAIL — `AttributeError: … has no attribute 'resolve_step'`

- [ ] **Step 3: Implement, mirroring `_overview_target`**

The swap happens in `tile()` **before** the `_render_tile` dispatch at
`app.py:693-709`, the same place and the same way `_overview_target` swaps
`(record, compact_preset)` at `app.py:679-681`. The render path keeps receiving
a plain record and stays request-blind; `_render_mosaic_tile` is not touched.
Resolution order in `tile()`: try the no-step reading first (preset = segment
`n-4`); if that preset is unknown **and** the record has a `"t"`, retry with the
step reading. That ordering makes every existing URL cost exactly one lookup, as
today.

- [ ] **Step 4: Run the engine suite**

Run: `cd engines/raster-data && uv run pytest -q`
Expected: PASS. If the PROJ env fault blocks it, say so explicitly and name CI
as the gate — do not report a pass that did not run.

- [ ] **Step 5: Commit**

```bash
git add engines/raster-data/src/portolan_raster_data/resolve.py engines/raster-data/src/portolan_raster_data/app.py engines/raster-data/tests/
git commit -m "feat(raster-data): render a requested step, 404 an unknown one"
```

---

## Task 8: Advertise the axis — WMTS TIME and OGC datetime

**Files:**
- Modify: `sync/src/portolan_tiles_sync/wmts.py` (`_layer_record_for_raster` 558, `_add_layer` 725), `sync/src/portolan_tiles_sync/ogcapi.py` (`_raster_collection_entry` 587, `_raster_item_links` 549)
- Test: `sync/tests/test_wmts.py`, `sync/tests/test_ogcapi.py`

**Interfaces:**
- Consumes: Task 3's `steps` / `default_step`.
- Produces: the layer record dict gains an optional `"dimensions"` key; `_add_layer`
  emits `<Dimension>` from it.

- [ ] **Step 1: Write the failing tests**

Follow `test_wmts.py:482`'s convention — assert on `wmts.layer_records(...)`
dicts, and on XML only where structure is the point.

```python
def test_a_temporal_raster_layer_advertises_a_time_dimension():
    full = _minimal_full(tilesets={}, styles={}, rasters={
        "trimet/imagery": _raster(presets={"natural": {}},
                                  steps=["2025.Q3", "2025.Q4"], default_step="2025.Q4")})
    record = wmts.layer_records(full, "trimet")[0]
    assert record["dimensions"] == [
        {"identifier": "TIME", "default": "2025.Q4", "values": ["2025.Q3", "2025.Q4"]}]

def test_the_dimension_element_sits_after_format_and_before_tilematrixsetlink():
    xml = wmts.capabilities_xml([_layer_record_with_dimension()], title="t", truncated_total=None)
    layer = ET.fromstring(xml).find(".//{*}Layer")
    tags = [child.tag.rsplit("}", 1)[-1] for child in layer]
    assert tags.index("Dimension") > tags.index("Format")
    assert tags.index("Dimension") < tags.index("TileMatrixSetLink")

def test_a_non_temporal_raster_layer_has_no_dimension_element():
    ...
    assert "Dimension" not in wmts.capabilities_xml(...)
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_wmts.py -k dimension -v`
Expected: FAIL — `KeyError: 'dimensions'`

- [ ] **Step 3: Implement**

`<Dimension>` goes between the `<Format>` loop (ends `wmts.py:762`) and the
`TileMatrixSetLink` loop (starts `wmts.py:764`): WMTS 1.0.0's `LayerType` fixes
that order, and `_add_layer:726-732` records that getting this order wrong has
already broken this file once. The `ResourceURL@template` gains the step segment
only for a temporal layer — this service is RESTful-WMTS only
(`wmts.py:819-820`), so a KVP `TIME=` is not available and the dimension must be
in the path. Note `documents.raster_tile_url` (`documents.py:279-288`) is the
single source of that template for WMTS, OGC and TileJSON alike: give it an
optional step rather than reshaping the string at three call sites.

- [ ] **Step 4: Run and confirm**

Run: `cd sync && uv run pytest tests/test_wmts.py tests/test_ogcapi.py -q && uv run ruff check .`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/wmts.py sync/src/portolan_tiles_sync/ogcapi.py sync/tests/test_wmts.py sync/tests/test_ogcapi.py
git commit -m "feat(wmts): advertise TIME as a dimension on a temporal raster layer"
```

---

## Task 9: contracts.md, and prove it end to end

**Files:**
- Modify: `docs/contracts.md` (§2 route table, §17)
- Test: the whole suite, plus a real site build

- [ ] **Step 1: Amend §2 and §17**

§2's `/raster/{catalog}/{collection path}[/{asset or variable}]/{preset}/{z}/{x}/{y}.{ext}`
row gains the optional `[/{step}]` after `{preset}`, and the note gains: the
step, like the asset-vs-collection-path question the row already describes, is
decided **only** by exact lookup in `manifest/raster.json`, never by counting
segments. §17 gains the step's 404 and the explicit statement that it adds no
query parameter — `GET /api` must still list no parameter outside `{z}`, `{x}`,
`{y}` and the path parameters.

- [ ] **Step 2: Run every gate**

```bash
cd sync && uv run pytest && uv run ruff check .
cd ../edge && node --test
cd ../infra && pnpm install --frozen-lockfile && pnpm test
cd ../engines/raster-data && uv run pytest
```
Expected: all PASS. `infra` is the only gate that checks the edge byte budget —
it must run, and the raster function's headroom must still clear
`RASTER_MIN_HEADROOM_BYTES = 7000`. This plan adds no edge bytes, so the number
should be unchanged at ~7,288; if it moved, something added edge code that was
not supposed to.

- [ ] **Step 3: Build the site and confirm the documents actually land**

```bash
uv run --project sync portolan-tiles-sync build --out build/site
```
Then confirm, against the real output tree: a temporal record's per-step mosaic
documents exist at `raster/{id}/{step}/mosaic.json`; its TileJSON carries
`steps`; a step's overview href resolves through `lookup/{prefix}.json`; and —
the measured win — the `openlandmap-ecodatacube` LST collections no longer emit
a 45.8 MB first-wins index. Record the before/after byte count: the design
claims 37 documents holding 59% of that catalog's mosaic bytes go away.

- [ ] **Step 4: Commit**

```bash
git add docs/contracts.md
git commit -m "docs(contracts): the optional step segment, and its 404"
```

---

## Task 10: Steps for a partition-per-file catalog (ruling R9)

Added mid-execution. Task 3's review proved the headline quarterly case inert
as built: the catalog's **declared mirror is one partition's parquet**
(`…/quarter=2025.Q4/items.parquet`), the `quarter` column exists only as a hive
directory name, so `step_labels` on the mirror finds nothing and the record
falls through — safely — to today's plain single-quarter mosaic with no axis.
Multi-quarter steps need per-step URLs, and nothing can list a remote prefix.

**Files:**
- Modify: `sync/src/portolan_tiles_sync/temporal.py` (or `manifest.py`'s
  `_build_one_mosaic` — implementer's call, one home), tests beside the code
  they pin.

**Interfaces:**
- Consumes: Task 3's `_build_one_mosaic` flow, `temporal.declared_shape`,
  the record's mirror URL.
- Produces: `step_url_overrides(items_url, collection_original) ->
  dict[str, str] | None` — label → that step's own items URL, or `None` when
  the shape doesn't apply.

**The mechanism, decided:**
- When classify answers STEPPED and the mirror URL's path contains
  `<temporal key>=<label>` (the hive convention), that label is the mirror's
  own step.
- A `cube:dimensions` temporal dimension whose `values` enumerate the
  partition's own labels extends the axis: each value's items URL is the
  mirror URL with its `<key>=<label>` path segment substituted. No globbing,
  no listing, no new dependencies. Labels failing `ids.is_valid_segment` are
  warned and dropped.
- Each step builds via `mosaic_for` against its own URL (no `step`/
  `step_column` filter — the table IS the step), each charged against the run
  budget through the existing count machinery; a step whose URL 404s drops
  out through the H3 intersection with a warning, so a declaration listing a
  quarter that does not exist yet degrades to the quarters that do.
- Without a declaration, the axis is the mirror's own single label → the
  single-step rule keeps the record PLAIN, exactly as today.

**Companion (outside this repo, controller-owned):** spec PR #341 gains a
sentence: when the collection is partitioned by the temporal key, the
dimension's `values` SHOULD be the partition's own labels. The s2 quarterly
catalog PR then declares `values: ["2017.Q1", …, "2025.Q4"]`.

Steps follow the plan's TDD shape: failing tests for the three bullets
(mirror's own label; substitution across values; 404 step drops out), then
implementation, suite, commit.
