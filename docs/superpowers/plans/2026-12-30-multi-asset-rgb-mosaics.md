# Multi-asset RGB COG Mosaics Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Serve `tge-labs/sentinel-2-quarterly-cloudless-mosaics` as a continuous natural-colour baselayer from one XYZ URL, z0–z14, by compositing per-item single-band COGs into RGB above the overview's ceiling.

**Architecture:** A raster record gains an *ordered list* of `item_assets` keys. Detection grows a second source so a quarter STAC Item — not just a Collection — can carry the item mirror. The mosaic document's `items` becomes polymorphic: a flat array (today, single asset) or an object of parallel per-band href arrays sharing the existing `tiles` index. The engine resolves item *groups*, stacks N single-band reads into one N-band `ImageData`, and merges first-wins as it does now. The overview stays the below-minzoom fallback, so both tiers remain one record and one URL.

**Tech Stack:** Python 3.13, DuckDB (mirror scans), rio-tiler + rasterio (reads), FastAPI (engine), pytest, CDK/TypeScript (infra), Node (edge).

**Spec:** `docs/superpowers/specs/2026-12-29-multi-asset-rgb-mosaics-design.md`

## Global Constraints

- **`docs/contracts.md` wins until code and it change in the same commit.** Every task that alters a documented shape amends its own section in its own commit. Sections in play: §8 (mosaic document, `lookup.json` keying), §17 (overview fallback, zoom ceiling, per-asset failure), §18 (raster id grammar, record shape, preset grammar, overview-preset rule).
- **No new route.** `/raster/*` is routed by `edge/raster-viewer-request.js` (NOT `viewer-request.js`, which sees `/raster/` only for `tilejson.json`). Both gate every segment on `SEG_RE = /^[A-Za-z0-9._~:@-]+$/` via `allValid()`, with no segment-count ceiling beyond `>= 2`. **Verified: `…/mosaics/2025.Q4/mosaic/B04-B03-B02/natural/…` already routes. No edge change, so the edge byte budget is untouched.** Do not edit either edge file; assert the routing in a test instead.
- **Raster id grammar (§18):** `{catalog}/{collection path}/mosaic/{asset key}`, literal `mosaic` segment. Item-level form adds the item id before it. Each segment satisfies `^[A-Za-z0-9._~:@-]{1,64}$`. **Verified by execution:** `rasters.sanitize_asset_key("B04-B03-B02") == "B04-B03-B02"` (11 chars, case preserved) and `ids.sanitize_segment("2025.Q4") == "2025.Q4"`.
- **Single-asset path stays byte-for-byte identical.** 101 `global-data` mosaics plus copernicus-dem, glc-fcs30d, gwl-fcs30d must produce unchanged documents, ids and zoom ranges. A group of one emits today's flat `items` array and today's id (`…/mosaic/B04`, never `…/mosaic/b04`).
- **Latest quarter only.** The machinery enumerates every quarter; exactly one `overrides.yaml` entry turns one on. `MAX_MOSAIC_ITEMS_PER_RUN = 2_000_000`; all 36 quarters × 4 bands would be ~4.3 M.
- **Byte budgets:** `MAX_DOCUMENT_BYTES = 8 MiB` (`documents.py:944`), `MOSAIC_SHARD_TARGET_BYTES = 4 MiB` (`mosaics.py:226`), manifest ≤ 2 MB per 1,000 records, `MAX_RASTER_RECORD_BYTES` (`documents.py:1311`).
- **Item-document fetches are bounded by the override, never by a crawl budget.** `crawl.py` fetches **no** STAC Item documents today (confirmed). An Item is fetched only for an item id an override names. A collection with no item-level override entry costs zero item fetches.
- **Measured facts for 2025.Q4**, to assert rather than approximate: 29,738 items; `gsd` exactly `10.0` → zoom ceiling z14; **158 rows with `xmin > xmax`**, all in MGRS zones 01/59/60; 0 items missing a B04 href.
- **Publisher's documented stretch** (from the overview asset's own `description`): `0..2500` reflectance → `0..255`, **exponent 0.55**, EPSG:3857 grid at zoom 9, mask 0 where no valid observation.
- **Verification before any completion claim** (`AGENTS.md`): `cd sync && uv run pytest && uv run ruff check .`; `cd edge && node --test`; `cd infra && pnpm install --frozen-lockfile && pnpm test`; `cd engines/raster-data && uv run pytest`.
- **Production cannot confirm this yet.** `registry.portolan-sdi.org/collections.parquet` still 404s and the nightly sync has hard-failed since 2026-12-25. Local builds read `raw/bot/catalog-index/collections.parquet`. Task 12 is gated on the registry deploy and is the only task that may be left open.

## Review Focus

Input classes the spec implies but no task's own happy path exercises. Each line's test is assigned to the task that owns the code.

1. **158 antimeridian rows per quarter (`xmin > xmax`), dropped per spec call 4** — a user panning to the dateline at z10+ finds a hole where the z0–z9 overview showed imagery. Expected: dropped with a *counted* warning naming the total, never silently, and the count is asserted. → Task 4.
2. **One band of an item is missing, 404s, or times out** — expected: the tile still renders from the remaining items (§17's per-asset failure rule), never a 500 and never a 1- or 2-band image rendered as if it were RGB. → Task 9.
3. **`nodata: -32768` never reaching a mosaic read** — `_render_mosaic_tile` takes no `preset` argument at all today. Expected: partial coverage is transparent, not black. → Task 9.
4. **An override names an asset key the collection does not declare** (`B4` for `B04`) — expected: a build warning naming the key, group dropped, never a crash and never a silently short band list. → Task 3.
5. **The raised mosaic floor re-shards the 101 existing `global-data` mosaics** — expected: every existing mosaic's `quadkey_zoom`, `minzoom`, `maxzoom` and `prefix_len` are byte-identical before and after. → Task 6.

---

### Task 1: Declare a band group in `overrides.yaml`

**Files:**
- Modify: `schema/sources-overrides.schema.json` (`$defs.raster_override`, which is `additionalProperties: false`)
- Modify: `sync/src/portolan_tiles_sync/sources.py:500-528` (`RasterOverrideEntry`), `:580-591` (the raster parse loop)
- Test: `sync/tests/test_sources_raster_overrides.py`

**Interfaces:**
- Produces: `RasterOverrideEntry.assets: tuple[str, ...] | None` — `None` when the key is absent, never `()`. Ordered as written; the order *is* the band order.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_raster_override_carries_an_ordered_assets_list(tmp_path: Path):
    # The order IS the band order: first key -> band 1 -> red.
    result = sources.load_overrides_file(_write({"rasters": {
        "c/coll/mosaic/B04-B03-B02": {"mosaic": True, "assets": ["B04", "B03", "B02"]}}}, tmp_path))
    assert result.overrides.rasters["c/coll/mosaic/B04-B03-B02"].assets == ("B04", "B03", "B02")

def test_an_override_without_assets_has_none_not_an_empty_tuple(tmp_path: Path):
    result = sources.load_overrides_file(_write({"rasters": {"c/coll/mosaic/B04": {"mosaic": True}}}, tmp_path))
    assert result.overrides.rasters["c/coll/mosaic/B04"].assets is None

def test_an_empty_assets_list_is_a_schema_error(tmp_path: Path):
    result = sources.load_overrides_file(_write({"rasters": {"c/coll/mosaic/x": {"assets": []}}}, tmp_path))
    assert result.schema_errors

def test_an_assets_entry_that_is_not_a_segment_is_a_schema_error(tmp_path: Path):
    result = sources.load_overrides_file(_write({"rasters": {"c/coll/mosaic/x": {"assets": ["B04/B03"]}}}, tmp_path))
    assert result.schema_errors
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_sources_raster_overrides.py -k assets -v`
Expected: FAIL — `TypeError: RasterOverrideEntry.__init__() got an unexpected keyword argument 'assets'`, and the two schema tests pass vacuously or error on the missing field.

- [ ] **Step 3: Add `assets` to the schema**

In `$defs.raster_override.properties`, a string array with `minItems: 1` whose items match `^[A-Za-z0-9._~:@-]{1,64}\Z` — the same pattern the preset ids already use. The spec's §6 asks whether this should be a closed enum of the collection's `item_assets`; it cannot be (the schema never sees the STAC), so it is a plain array here and Task 3 warns on a key the collection does not declare.

- [ ] **Step 4: Add the field and parse it**

`assets: tuple[str, ...] | None = None` on the frozen dataclass, after `mosaic`. In the loop, `tuple(entry["assets"]) if entry.get("assets") else None`.

- [ ] **Step 5: Run the tests and the suite**

Run: `cd sync && uv run pytest tests/test_sources_raster_overrides.py -v && uv run ruff check .`
Expected: PASS, no lint findings.

- [ ] **Step 6: Commit**

```bash
git add schema/sources-overrides.schema.json sync/src/portolan_tiles_sync/sources.py sync/tests/test_sources_raster_overrides.py
git commit -m "feat(sources): a raster override can declare an ordered band group"
```

---

### Task 2: Synthesize and guard the band-group id segment

**Files:**
- Modify: `sync/src/portolan_tiles_sync/mosaics.py` (new function beside `candidates_for`)
- Test: `sync/tests/test_mosaics.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `def band_group_segment(asset_keys: Sequence[str], declared_keys: AbstractSet[str]) -> tuple[str | None, list[str]]` — the sanitized segment and warnings. `None` means drop the group. A group of one returns `rasters.sanitize_asset_key(key)` unchanged.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_band_group_segment_joins_the_keys_in_order_and_keeps_case():
    segment, warnings = mosaics.band_group_segment(("B04", "B03", "B02"), {"B02", "B03", "B04", "B08"})
    assert (segment, warnings) == ("B04-B03-B02", [])

def test_a_group_of_one_keeps_the_existing_single_asset_segment():
    # The 101 global-data mosaics depend on this being byte-identical.
    assert mosaics.band_group_segment(("B04",), {"B04"})[0] == "B04"

def test_a_segment_colliding_with_a_real_item_asset_key_is_dropped_never_renamed():
    segment, warnings = mosaics.band_group_segment(("B04", "B03"), {"B04", "B03", "B04-B03"})
    assert segment is None
    assert any("B04-B03" in w for w in warnings)

def test_a_group_whose_join_exceeds_sixty_four_characters_is_dropped():
    keys = tuple(f"BAND{n:02d}" for n in range(12))  # 12 * 7 - 1 = 83 chars
    segment, warnings = mosaics.band_group_segment(keys, set(keys))
    assert segment is None
    assert any("64" in w for w in warnings)
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k band_group_segment -v`
Expected: FAIL with `AttributeError: module 'portolan_tiles_sync.mosaics' has no attribute 'band_group_segment'`.

- [ ] **Step 3: Implement `band_group_segment`**

Join with `-`, pass through `rasters.sanitize_asset_key`. Drop (return `None` plus a warning) when the joined segment is in `declared_keys`, or when the pre-sanitize join exceeds `rasters.MAX_ASSET_KEY_LENGTH` — check the length *before* sanitizing, because `sanitize_asset_key` truncates with a hash suffix rather than refusing, which would silently produce a segment no override author typed.

- [ ] **Step 4: Run the tests**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k band_group_segment -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/mosaics.py sync/tests/test_mosaics.py
git commit -m "feat(mosaics): synthesize and guard a band-group id segment"
```

---

### Task 3: Item-level mirror detection

The spec's §1 says detection "gains a second, clearly separated source". It does not name the function that has to change, and that function has a defect for this id shape: `manifest.py:1744-1748` parses an override id with `marker = f"{prefix}/mosaic/"` and requires **no further `/`** in the remainder. An item-level id puts the quarter *before* `/mosaic/`, so it never matches and falls through to "names no known collection's items asset; skipped" — the escape hatch cannot express the only thing it exists to express.

**Files:**
- Modify: `sync/src/portolan_tiles_sync/mosaics.py` (new `item_mirror_assets`)
- Modify: `sync/src/portolan_tiles_sync/manifest.py:1649-1664` (`_MosaicTarget`), `:1665` (`_mosaic_targets`)
- Test: `sync/tests/test_mosaics.py`, `sync/tests/test_manifest_rasters.py`

**Interfaces:**
- Consumes: `RasterOverrideEntry.assets` (Task 1); `band_group_segment` (Task 2).
- Produces: `def item_mirror_assets(item_document: Mapping[str, Any], item_href: str) -> tuple[str | None, str | None]` — `(mirror href, overview href)`, each absolute or `None`, resolved by role (`data`/`collection-mirror` for the mirror, `OVERVIEW_ROLE` for the overview) exactly as the collection-level resolvers do.
- Produces: `_MosaicTarget` gains `item_id: str | None = None` and `asset_keys: tuple[str, ...]`; `asset_key` becomes a derived property returning `asset_keys[0]` so untouched call sites keep working.

- [ ] **Step 1: Write the failing tests**

```python
def test_item_mirror_assets_resolves_the_mirror_and_overview_by_role(tmp_path: Path):
    doc = {"type": "Feature", "id": "2025.Q4", "assets": {
        "data": {"href": "./items.parquet", "type": "application/vnd.apache.parquet", "roles": ["data"]},
        "overview": {"href": "./overview.tif", "type": "image/tiff; application=geotiff", "roles": ["overview", "visual"]},
        "thumbnail": {"href": "./t.webp", "type": "image/webp", "roles": ["thumbnail"]}}}
    mirror, overview = mosaics.item_mirror_assets(doc, "https://e.com/q=2025.Q4/2025.Q4.json")
    assert mirror == "https://e.com/q=2025.Q4/items.parquet"
    assert overview == "https://e.com/q=2025.Q4/overview.tif"

def test_an_item_level_override_id_resolves_to_its_collection_and_band_group():
    # The regression this task exists for: the quarter sits BEFORE /mosaic/.
    targets = manifest._mosaic_targets([_collection("s2", "mosaics")], {
        "s2/mosaics/2025.Q4/mosaic/B04-B03-B02": sources.RasterOverrideEntry(
            title=None, attribution=None, presets=None, mosaic=True, assets=("B04", "B03", "B02"))},
        warnings=[])
    assert [(t.raster_id, t.item_id, t.asset_keys) for t in targets] == [
        ("s2/mosaics/2025.Q4/mosaic/B04-B03-B02", "2025.Q4", ("B04", "B03", "B02"))]

def test_an_override_naming_an_undeclared_band_warns_and_drops_the_group():
    warnings: list[str] = []
    targets = manifest._mosaic_targets([_collection("s2", "mosaics")], {
        "s2/mosaics/2025.Q4/mosaic/B4-B03-B02": sources.RasterOverrideEntry(
            title=None, attribution=None, presets=None, mosaic=True, assets=("B4", "B03", "B02"))},
        warnings=warnings)
    assert targets == []
    assert any("B4" in w for w in warnings)

def test_detection_fetches_no_item_document_for_a_collection_with_no_item_override():
    # The crawl fetches zero item documents today; this must stay true for
    # the other 460 collections.
    fetches: list[str] = []
    manifest._mosaic_targets([_collection("other", "coll")], {}, warnings=[], fetch_item=fetches.append)
    assert fetches == []
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py tests/test_manifest_rasters.py -k "item_mirror or item_level or undeclared or no_item_document" -v`
Expected: FAIL — `item_mirror_assets` missing, and the override test shows the id skipped with "names no known collection's items asset".

- [ ] **Step 3: Implement `item_mirror_assets` in `mosaics.py`**

Resolve each href against `item_href` with the same joining `_resolve_item_href` uses. Reuse `_is_mirror_asset` for the mirror, falling back to key `data` when no asset carries `collection-mirror` (this publisher roles it `["data"]`), and `_is_overview_asset` for the overview.

- [ ] **Step 4: Teach `_mosaic_targets` the item-level id form**

Add an `fetch_item: Callable[[str], Mapping[str, Any]] = ...` parameter defaulting to a `textio.read_text` + `json.loads` reader, so tests inject. For each override id with `mosaic is True` that the existing `{prefix}/mosaic/` marker does not claim, try the item form: split on `/mosaic/`, require the left side to be `{prefix}/{one segment}` and the right to hold no `/`. Resolve the item's href from `mosaics.item_bases(collection.original, collection.href)` — the collection's own `rel="item"` links, which the crawl already has in memory — and fetch **only** then. Warn and drop when `entry.assets` names a key absent from the collection's `item_assets`, and when `band_group_segment` returns `None` or a segment that is not the override id's own last segment.

- [ ] **Step 5: Run the tests**

Run: `cd sync && uv run pytest tests/test_mosaics.py tests/test_manifest_rasters.py -v`
Expected: PASS, including every pre-existing collection-level detection test unchanged.

- [ ] **Step 6: Amend `docs/contracts.md` §18**

Add the item-level id form `{catalog}/{collection path}/{item id}/mosaic/{asset key}` beside the collection-level one, stating that an Item document is fetched only for an item id an override names.

- [ ] **Step 7: Commit**

```bash
git add sync/src/portolan_tiles_sync/mosaics.py sync/src/portolan_tiles_sync/manifest.py sync/tests docs/contracts.md
git commit -m "feat(mosaics): detect an item mirror on a quarter Item, not just a Collection"
```

---

### Task 4: `mosaic_for` reads a band group

**Files:**
- Modify: `sync/src/portolan_tiles_sync/mosaics.py:1100-1109` (signature), `:1202-1218` (the scan), `:1369-1379` (the document dict)
- Test: `sync/tests/test_mosaics.py`

**Interfaces:**
- Consumes: `band_group_segment` (Task 2).
- Produces: `mosaic_for`'s second parameter becomes `asset_keys: Sequence[str]`. A document whose group has one key keeps `items: list[str]`; a group of several emits `items: dict[str, list[str]]` keyed by raw asset key, plus `assets: list[str]` giving band order. `tiles` is unchanged in both.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_single_asset_group_emits_todays_flat_items_array(tmp_path: Path):
    # Byte-for-byte back-compat for the 101 global-data mosaics.
    document, _ = mosaics.mosaic_for(str(_two_band_parquet(tmp_path)), ["dem"], None)
    assert isinstance(document["items"], list)
    assert "assets" not in document

def test_a_band_group_emits_parallel_href_arrays_sharing_one_tiles_index(tmp_path: Path):
    document, _ = mosaics.mosaic_for(str(_two_band_parquet(tmp_path)), ["dem", "hem"], None)
    assert document["assets"] == ["dem", "hem"]
    assert set(document["items"]) == {"dem", "hem"}
    assert len(document["items"]["dem"]) == len(document["items"]["hem"])
    # One index addresses the same item in every band array.
    index = next(iter(document["tiles"].values()))[0]
    assert document["items"]["dem"][index].endswith("_DEM.tif")
    assert document["items"]["hem"][index].endswith("_HEM.tif")

def test_an_item_missing_one_band_is_dropped_from_every_band_array(tmp_path: Path):
    # A short band array would silently mis-align the shared tiles index.
    document, warnings = mosaics.mosaic_for(str(_parquet_with_missing_hem(tmp_path)), ["dem", "hem"], None)
    assert len(document["items"]["dem"]) == len(document["items"]["hem"])
    assert any("hem" in w for w in warnings)

def test_antimeridian_rows_are_dropped_with_one_counted_warning(tmp_path: Path):
    # Review Focus 1. quadkeys_for_bbox is not written for xmin > xmax;
    # clamping would index a band across the globe and poison first-wins.
    document, warnings = mosaics.mosaic_for(str(_parquet_with_n_antimeridian_rows(tmp_path, 3)), ["dem"], None)
    assert document["item_count"] == 1
    assert any("3" in w and "antimeridian" in w for w in warnings)
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k "flat_items or band_group or missing_one_band or antimeridian" -v`
Expected: FAIL — `mosaic_for` takes a `str` asset key, so a list produces a malformed `assets."['dem', 'hem']".href` identifier and DuckDB raises a Binder Error.

- [ ] **Step 3: Widen the scan to one href column per band**

Build `, assets.{_quoted_ident(key)}.href` per key in order, keeping the existing `gsd_select` suffix and the single `ORDER BY id` scan — one query, never one per band. Shift `gsd_at`'s base offset from `6` to `5 + len(asset_keys)`.

- [ ] **Step 4: Drop incomplete and antimeridian rows, then build the polymorphic document**

A row is admitted only when every band's href resolves (spec call 3's intersection, applied at index time so the shared `tiles` index can never mis-align) and `xmin <= xmax`. Count both rejection reasons and emit one warning each naming the total, not one per row.

- [ ] **Step 5: Run the tests, then the whole mosaics suite**

Run: `cd sync && uv run pytest tests/test_mosaics.py -v`
Expected: PASS, every pre-existing test included.

- [ ] **Step 6: Amend `docs/contracts.md` §8**

Document `items` as polymorphic — array (one asset) or object of equal-length parallel arrays plus a sibling `assets` band order — and state that `tiles` indexes every band array at once.

- [ ] **Step 7: Commit**

```bash
git add sync/src/portolan_tiles_sync/mosaics.py sync/tests/test_mosaics.py docs/contracts.md
git commit -m "feat(mosaics): scan a band group into parallel per-band href arrays"
```

---

### Task 5: Shard a band-group document

**Files:**
- Modify: `sync/src/portolan_tiles_sync/mosaics.py:1473` (`shard_mosaic`), `:1522-1531` (the root dict)
- Test: `sync/tests/test_mosaics.py`

**Interfaces:**
- Consumes: Task 4's document shape.
- Produces: the root carries `assets` when the mosaic has a band group, so a reader knows band order before fetching a shard. Shards carry `items`/`tiles` in whichever shape the root declares.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_sharded_band_group_root_declares_band_order():
    root, shards = mosaics.shard_mosaic(_band_group_mosaic(n_items=5000), target_bytes=4096)
    assert root["assets"] == ["B04", "B03", "B02"]
    assert all(set(shard["items"]) == {"B04", "B03", "B02"} for shard in shards.values())

def test_prefix_len_accounts_for_three_bands_of_hrefs():
    # Sentinel-2's own shape: 29,738 items x 3 bands. Measured, not assumed.
    _, shards = mosaics.shard_mosaic(_band_group_mosaic(n_items=29_738))
    assert all(len(json.dumps(s).encode()) <= mosaics.MOSAIC_SHARD_TARGET_BYTES for s in shards.values())

def test_a_single_asset_mosaic_shards_exactly_as_before():
    assert mosaics.shard_mosaic(_single_asset_mosaic(n_items=29_738)) == _EXPECTED_SINGLE_ASSET_SHARDING
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k "shard" -v`
Expected: FAIL — the root omits `assets`, and shard slicing indexes `items` as a list.

- [ ] **Step 3: Slice each band array per shard and carry `assets` into the root**

`prefix_len` is already chosen by measuring serialized size, so widening the payload should fall out; the point of step 1's second test is to prove it at the real shape rather than assume it.

- [ ] **Step 4: Run the tests**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k "shard" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/mosaics.py sync/tests/test_mosaics.py
git commit -m "feat(mosaics): shard a band-group document and declare band order in the root"
```

---

### Task 6: A per-record mosaic floor

The design calls this "the riskiest change in the document" because `MOSAIC_QUADKEY_ZOOM` and `mosaic_minzoom` reach every mosaic. **Recon narrowed it:** `MOSAIC_QUADKEY_ZOOM = 8` exists only at `sync/mosaics.py:246`; the engine defines no such constant and reads `quadkey_zoom` out of the document (`resolve_hrefs`). So the floor moves per record, in the document, with the global constant untouched — the spec's own preferred branch.

**Files:**
- Modify: `sync/src/portolan_tiles_sync/mosaics.py:554` (`mosaic_minzoom`), `:1100-1109`, `:1369-1379`
- Test: `sync/tests/test_mosaics.py`

**Interfaces:**
- Produces: `def mosaic_minzoom(bbox: Sequence[float], *, floor: int = MOSAIC_QUADKEY_ZOOM) -> int`; `mosaic_for` gains `quadkey_zoom: int = MOSAIC_QUADKEY_ZOOM` and writes it into the document's `quadkey_zoom` and uses it as the `mosaic_minzoom` floor.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_global_bbox_item_serves_from_the_records_own_floor(tmp_path: Path):
    document, _ = mosaics.mosaic_for(str(_global_bbox_parquet(tmp_path)), ["B04"], None, quadkey_zoom=10)
    assert document["quadkey_zoom"] == 10
    assert document["minzoom"] == 10

def test_the_default_floor_is_unchanged_at_eight(tmp_path: Path):
    document, _ = mosaics.mosaic_for(str(_global_bbox_parquet(tmp_path)), ["B04"], None)
    assert (document["quadkey_zoom"], document["minzoom"]) == (8, 8)

def test_the_global_constant_is_still_eight():
    # Review Focus 5: nothing about the 101 existing mosaics may move.
    assert mosaics.MOSAIC_QUADKEY_ZOOM == 8
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_mosaics.py -k "floor or quadkey_zoom" -v`
Expected: FAIL — `mosaic_for() got an unexpected keyword argument 'quadkey_zoom'`.

- [ ] **Step 3: Thread the floor through**

Keyword-only, defaulting to the existing constant, so every current call site is unchanged.

- [ ] **Step 4: Prove no existing mosaic moved (Review Focus 5)**

Build the full manifest on the local index before and after this task's commit and diff every `cog-mosaic` record's `quadkey_zoom`, `z` and the root documents' `prefix_len`.

Run: `cd sync && uv run portolan-tiles-sync build --out /tmp/after && diff <(jq -S '.rasters|with_entries(select(.value.k=="cog-mosaic"))|map_values({z,u})' /tmp/before/manifest/raster.json) <(jq -S '.rasters|with_entries(select(.value.k=="cog-mosaic"))|map_values({z,u})' /tmp/after/manifest/raster.json)`
Expected: empty diff. **If it is not empty, stop and report rather than proceeding** — the spec requires the before/after ranges to come back for a decision.

- [ ] **Step 5: Commit**

```bash
git add sync/src/portolan_tiles_sync/mosaics.py sync/tests/test_mosaics.py
git commit -m "feat(mosaics): let one record raise its own quadkey floor"
```

---

### Task 7: Carry the band group into the record, the compact form and `lookup.json`

**Files:**
- Modify: `sync/src/portolan_tiles_sync/rasters.py:564-646` (`mosaic_record`)
- Modify: `sync/src/portolan_tiles_sync/documents.py:1213-1247` (`_compact_raster_record`), `:407-433` (`raster_lookup_href`), `:436-461` (`_raster_lookup_entry`)
- Modify: `sync/src/portolan_tiles_sync/manifest.py:1850` (`_build_mosaics`), `:1902-1912` (`_attach_raster_mosaics`)
- Test: `sync/tests/test_rasters.py`, `sync/tests/test_documents_raster.py`

**Interfaces:**
- Consumes: `_MosaicTarget.asset_keys` (Task 3).
- Produces: `mosaic_record` takes `asset_keys: Sequence[str]` in place of `asset_key` and stores `"asset_key": list(asset_keys)` when there are several, a bare `str` when there is one. The compact `"a"` is correspondingly polymorphic — the spec's §6 prefers reusing `"a"`, and it costs no manifest bytes.
- Produces: `raster_lookup_href` returns the item mirror URL as today **plus** the collection href, so the record is reachable from both (spec call 5). `_by_raster_href_map` gains the second key.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_band_group_record_carries_the_ordered_key_list():
    record = rasters.mosaic_record(catalog="s2", collection_id="mosaics", collection_href="h",
                                   asset_keys=("B04", "B03", "B02"), title=None, description=None,
                                   license=None, attribution=None, previous_record=None, now=NOW_ISO)
    assert record["asset_key"] == ["B04", "B03", "B02"]

def test_a_single_asset_mosaic_record_keeps_a_bare_string():
    record = rasters.mosaic_record(..., asset_keys=("B04",), ...)
    assert record["asset_key"] == "B04"

def test_the_compact_record_carries_the_band_order_in_a():
    assert documents._compact_raster_record({**_MOSAIC, "asset_key": ["B04", "B03", "B02"]})["a"] == ["B04", "B03", "B02"]

def test_a_band_group_record_is_reachable_from_both_the_mirror_and_the_collection():
    # Spec call 5: the browser holds the collection URL, and
    # "B04-B03-B02" is no asset key it knows.
    keys = documents.raster_lookup_hrefs({**_MOSAIC, "items_url": "https://e/items.parquet",
                                          "collection_href": "https://e/collection.json"})
    assert keys == ["https://e/collection.json", "https://e/items.parquet"]
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_rasters.py tests/test_documents_raster.py -k "band_group or compact_record or reachable or bare_string" -v`
Expected: FAIL — `mosaic_record()` has no `asset_keys` parameter; `raster_lookup_hrefs` does not exist.

- [ ] **Step 3: Widen the record and the compact form**

Rename the parameter; store a list only when `len(asset_keys) > 1`.

- [ ] **Step 4: Return two lookup keys**

Replace `raster_lookup_href` with `raster_lookup_hrefs(record) -> list[str]`, sorted and deduplicated, and update `_by_raster_href_map` to append the entry under each. The entry's own `asset_key` already distinguishes several records sharing one mirror URL.

- [ ] **Step 5: Run the sync suite**

Run: `cd sync && uv run pytest && uv run ruff check .`
Expected: PASS.

- [ ] **Step 6: Amend `docs/contracts.md` §8 and §18**

§18: `"a"` may be a string or an ordered list of asset keys. §8: a `cog-mosaic` is keyed in `lookup.json` under both its item-mirror URL and its collection URL.

- [ ] **Step 7: Commit**

```bash
git add sync/src/portolan_tiles_sync sync/tests docs/contracts.md
git commit -m "feat(rasters): carry an ordered band group through the record and lookup"
```

---

### Task 8: The engine resolves item groups

**Files:**
- Modify: `engines/raster-data/src/portolan_raster_data/mosaic.py:65` (the cap), `:104-147` (`hrefs_for_tile`), `:233-302` (`resolve_hrefs`)
- Modify: `engines/raster-data/src/portolan_raster_data/app.py:288-335` (`_poison_timed_out_entries`)
- Test: `engines/raster-data/tests/test_app_mosaic.py`

**Interfaces:**
- Consumes: Task 4/5's document shape.
- Produces: `resolve_hrefs(cache, root_url, x, y, z) -> list[tuple[str, ...]] | None` — a single-asset document yields 1-tuples, so the shape is uniform. `MAX_MOSAIC_ASSETS_PER_TILE` is renamed `MAX_MOSAIC_ITEMS_PER_TILE` (still 8) and counts **items**, not hrefs.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_single_asset_document_resolves_to_one_tuples(tmp_path: Path):
    assert mosaic.resolve_hrefs(_cache(_flat_doc(tmp_path)), _url, X, Y, Z) == [("a.tif",), ("b.tif",)]

def test_a_band_group_document_resolves_to_one_tuple_per_item_in_band_order(tmp_path: Path):
    assert mosaic.resolve_hrefs(_cache(_group_doc(tmp_path)), _url, X, Y, Z) == [
        ("a_B04.tif", "a_B03.tif", "a_B02.tif"), ("b_B04.tif", "b_B03.tif", "b_B02.tif")]

def test_the_per_tile_cap_counts_items_not_hrefs(tmp_path: Path):
    # The design's named anti-goal: an 8-href cap would become 2.67 items
    # and thin coverage silently.
    groups = mosaic.resolve_hrefs(_cache(_group_doc(tmp_path, n_items=20)), _url, X, Y, Z)
    assert len(groups) == mosaic.MAX_MOSAIC_ITEMS_PER_TILE == 8

def test_a_timed_out_mosaic_read_poisons_every_href_of_every_group(tmp_path: Path):
    ...
    assert poisoned == {("a_B04.tif", None, None), ("a_B03.tif", None, None), ("a_B02.tif", None, None)}
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd engines/raster-data && uv run pytest tests/test_app_mosaic.py -k "one_tuples or band_order or counts_items or poisons" -v`
Expected: FAIL — `resolve_hrefs` returns `list[str]`, so the first assertion compares strings to tuples.

- [ ] **Step 3: Return groups from `hrefs_for_tile` and `resolve_hrefs`**

Read the root's `assets` to learn band order; for an object-shaped `items`, build each tuple by indexing every band array with the same integer. Keep a flat `items` producing 1-tuples. Truncate with `indices[:MAX_MOSAIC_ITEMS_PER_TILE]` **before** materialising tuples, so the cap counts items. Preserve all three outcomes exactly: `None` (never loaded → 502), `[]` (loaded, no coverage → 204), non-empty.

- [ ] **Step 4: Poison every href in every group**

`_poison_timed_out_entries` re-derives the same `resolve_hrefs` call; iterate the groups and poison `(href, None, None)` for each href. This answers the spec's open question in the only way that is safe: which href actually blocked is not observable from there, which is the reason the existing code poisons every constituent.

- [ ] **Step 5: Run the engine suite**

Run: `cd engines/raster-data && uv run pytest`
Expected: PASS.

- [ ] **Step 6: Amend `docs/contracts.md` §17**

Rename the cap and state that one item may cost N range reads.

- [ ] **Step 7: Commit**

```bash
git add engines/raster-data docs/contracts.md
git commit -m "feat(raster-data): resolve mosaic item groups and cap by item"
```

---

### Task 9: Stack bands and plumb nodata

Nothing in this repo stacks `ImageData` — it is never imported, and `mosaic_reader` merges pixel-wise, not band-wise. `_render_mosaic_tile(cache, mosaic_cache, record, z, x, y, timings)` takes **no `preset` argument at all**, so `_part_args`' `nodata`/`indexes`/`resampling_method` reach the single-asset path only. Both halves are this task.

**Files:**
- Modify: `engines/raster-data/src/portolan_raster_data/app.py:479-524` (`_render_mosaic_tile`), `:525-553` (`_render_tile`'s dispatch)
- Test: `engines/raster-data/tests/test_app_mosaic.py`, `engines/raster-data/tests/fixtures/make_fixtures.py`

**Interfaces:**
- Consumes: `resolve_hrefs`'s group return (Task 8).
- Produces: `_render_mosaic_tile(cache, mosaic_cache, record, preset, z, x, y, timings)` — `preset` inserted to match `_render_single_reader_tile`'s parameter order.

- [ ] **Step 1: Add a single-band COG fixture**

`write_single_band_cog(path, *, value: int, nodata: int = -32768)` in `make_fixtures.py`, int16, so three of them stack into a known RGB triple.

- [ ] **Step 2: Write the failing tests**

```python
def test_three_single_band_cogs_stack_into_one_rgb_tile(tmp_path: Path):
    image = _read_mosaic_tile(tmp_path, bands=[(10, "B04"), (20, "B03"), (30, "B02")])
    assert image.array.shape[0] == 3
    assert [int(image.array[b].compressed()[0]) for b in range(3)] == [10, 20, 30]

def test_a_preset_nodata_reaches_the_constituent_reads(tmp_path: Path):
    # Review Focus 3. Without this, -32768 renders black, not transparent.
    image = _read_mosaic_tile(tmp_path, bands=[(-32768, "B04"), (20, "B03"), (30, "B02")],
                              preset={"d": -32768, "r": [[0, 2500]]})
    assert bool(image.array.mask[0].all())

def test_a_pixel_is_valid_only_where_every_band_is_valid(tmp_path: Path):
    # Spec call 3: intersection of masks, then first-wins on the stacked item.
    image = _read_mosaic_tile(tmp_path, bands=[(-32768, "B04"), (20, "B03"), (30, "B02")],
                              preset={"d": -32768})
    assert bool(image.array.mask.all())

def test_an_item_whose_band_cannot_be_read_degrades_to_the_remaining_items(tmp_path: Path):
    # Review Focus 2: §17's per-asset failure rule, at group granularity.
    resp = _request_mosaic_tile(tmp_path, groups=[("missing.tif", "also_missing.tif", "x.tif"),
                                                  _good_group(tmp_path)])
    assert resp.status_code == 200

def test_a_group_that_cannot_produce_every_band_is_never_rendered_short(tmp_path: Path):
    # A 2-band image rendered as RGB would silently recolour the world.
    with pytest.raises(Exception):
        _stack_groups([_two_band_group(tmp_path)], expected_bands=3)
```

- [ ] **Step 3: Run them and confirm they fail**

Run: `cd engines/raster-data && uv run pytest tests/test_app_mosaic.py -k "stack or nodata or every_band or degrades or short" -v`
Expected: FAIL — `_render_mosaic_tile()` takes 7 positional arguments; the stacking helper does not exist.

- [ ] **Step 4: Stack a group inside `_read_one`**

Open each href in the group through the existing `ReaderCache` under its own `(href, None, None)` key, call `reader.tile(x, y, z, tilesize=256, **_part_args(preset))` on each, then combine into one `numpy.ma.MaskedArray` whose band count equals `len(group)` and whose mask is the **union** of the per-band masks (a pixel is valid only where every band is). Raise when any band is missing so `mosaic_reader`'s `allowed_exceptions` degrades to the next item rather than rendering a short image. Pass the group list to `mosaic_reader` in place of the href list.

- [ ] **Step 5: Thread `preset` into the mosaic branch**

Add the parameter and pass `compact_preset` at `_render_tile`'s `cog-mosaic` call site.

- [ ] **Step 6: Run the engine suite**

Run: `cd engines/raster-data && uv run pytest && uv run ruff check .`
Expected: PASS. Note `test_a_cog_mosaic_tile_renders_real_pixels_through_a_preset` passes `{"i": [1, 2, 3]}` and asserts only a 200 — with `_part_args` now reaching the read, confirm it still passes and tighten it to assert the band count.

- [ ] **Step 7: Amend `docs/contracts.md` §17**

State that a mosaic read now receives the preset's read-time arguments, and that a stacked pixel is valid only where every band is.

- [ ] **Step 8: Commit**

```bash
git add engines/raster-data docs/contracts.md
git commit -m "feat(raster-data): stack a band group into one image and honour preset nodata"
```

---

### Task 10: A colour-formula preset field

The design's §5 matches the two sides of the handoff "by construction" with `rescale [[0, 2500]]` **and exponent 0.55**. §18's compact preset letters are exhaustively `i/r/m/n/d/s/e` and `_render_args` emits only `rescale` and `colormap`, so the exponent has nowhere to live and the item side would be a linear stretch against an overview with 0.55 baked in — a guaranteed colour step at exactly the handoff the anti-goals forbid. **This is a call made while planning, not in the spec:** add one field rather than accept the step. Verified available: `rio_tiler.models.ImageData.apply_color_formula(color_formula: str | None)`.

**Files:**
- Modify: `schema/sources-overrides.schema.json` (`$defs.preset`)
- Modify: `sync/src/portolan_tiles_sync/documents.py:1142-1151` (`_COMPACT_PRESET_KEYS`), `sync/src/portolan_tiles_sync/presets.py` (the `Preset` dataclass)
- Modify: `engines/raster-data/src/portolan_raster_data/app.py:192-200` (`_render_args`)
- Test: `sync/tests/test_documents_raster.py`, `engines/raster-data/tests/test_app.py`

**Interfaces:**
- Produces: preset field `color_formula: str | None`, compact letter `"f"`, applied by the engine after rescale.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_colour_formula_survives_into_the_compact_preset():
    assert documents.compact_preset(presets.Preset(rescale=[[0, 2500]], color_formula="gamma rgb 0.55"))["f"] == "gamma rgb 0.55"

def test_the_engine_applies_a_colour_formula_after_rescale(tmp_path: Path):
    linear = _render(tmp_path, preset={"r": [[0, 2500]]})
    gamma = _render(tmp_path, preset={"r": [[0, 2500]], "f": "gamma rgb 0.55"})
    assert linear != gamma

def test_an_absent_colour_formula_renders_exactly_as_before(tmp_path: Path):
    assert _render(tmp_path, preset={"r": [[0, 2500]]}) == _render_at_base_commit
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest -k colour_formula -v; cd ../engines/raster-data && uv run pytest -k colour_formula -v`
Expected: FAIL — `Preset` has no `color_formula`; `"f"` is dropped from the compact form.

- [ ] **Step 3: Add the field end to end**

Schema property, `Preset` field, `("color_formula", "f")` appended to `_COMPACT_PRESET_KEYS`, and in `_render_args` return the formula under a key `_render_tile` applies via `image.apply_color_formula(...)` *after* `render_image`'s rescale — not as a `render_image` kwarg, which does not accept one.

- [ ] **Step 4: Run both suites**

Run: `cd sync && uv run pytest && cd ../engines/raster-data && uv run pytest`
Expected: PASS.

- [ ] **Step 5: Amend `docs/contracts.md` §18**

Add `"f"` to the exhaustive letter list — the section says a new field means amending that list in the same commit.

- [ ] **Step 6: Commit**

```bash
git add schema sync engines/raster-data docs/contracts.md
git commit -m "feat(presets): add a colour-formula field so a stretch can carry an exponent"
```

---

### Task 11: Attach the overview and declare the 2025.Q4 group

**Files:**
- Modify: `sync/src/portolan_tiles_sync/manifest.py:2285-2291` (`_attach_mosaic_overviews`)
- Modify: `sources/overrides.yaml`
- Test: `sync/tests/test_manifest_rasters.py`

**Interfaces:**
- Consumes: Tasks 3, 7, 10.
- Produces: the record's `"o"` carries the **quarter Item's own** `overview.tif`, with `"z"` equal to the record's raised floor.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_band_group_record_takes_its_overview_from_its_own_item():
    # Not the collection-level overview, which is pinned to the newest quarter.
    record = _attach(_band_group_record(item_id="2025.Q4"))
    assert record["overview_href"].endswith("quarter=2025.Q4/overview.tif")

def test_the_overview_switch_zoom_equals_the_records_raised_floor():
    assert _attach(_band_group_record(quadkey_zoom=10))["o"]["z"] == 10

def test_the_overrides_entry_declares_the_quarter_group():
    overrides = sources.load_overrides_file(Path("sources/overrides.yaml")).overrides
    entry = overrides.rasters["sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02"]
    assert entry.mosaic is True
    assert entry.assets == ("B04", "B03", "B02")
    assert entry.presets["natural"]["rescale"] == [[0, 2500], [0, 2500], [0, 2500]]
    assert entry.presets["natural"]["color_formula"] == "gamma rgb 0.55"
    assert entry.presets["natural"]["nodata"] == -32768
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `cd sync && uv run pytest tests/test_manifest_rasters.py -k "own_item or raised_floor or overrides_entry" -v`
Expected: FAIL — `KeyError` on the override id; the overview resolver reads only collection-level assets.

- [ ] **Step 3: Resolve the overview per item**

For an item-level target, take the overview from `item_mirror_assets` (Task 3) rather than `overview_asset_href`, and set `"z"` from the record's own floor rather than the global constant.

- [ ] **Step 4: Write the override entry**

Four bands' worth of lines under `rasters:`, with `rescale` and `color_formula` taken from the publisher's documented transform, not estimated. **Then check the claim against the pixels**, as the spec requires, by sampling the overview and a representative item over the same populated extent. If the stretch does not reproduce, fall back to probing the overview's per-band statistics, and only then to `[[0, 3000]]` with a warning — and say which was used.

- [ ] **Step 5: Run the sync suite**

Run: `cd sync && uv run pytest && uv run ruff check .`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add sync sources/overrides.yaml
git commit -m "feat(sync): serve 2025.Q4 natural colour from its own overview and bands"
```

---

### Task 12: Prove it end to end

**Files:**
- Modify: `infra/test/raster-data-stack.test.ts`
- Test: `edge/test/` (routing assertion), `sync/tests/test_raster_engine_seam.py`

- [ ] **Step 1: Assert the IAM globs reach a deep mosaic key**

`MOSAIC_OBJECT_KEY_PATTERN = "raster/*/mosaic.json"` must match `raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/mosaic.json`. IAM `*` spans `/`, so it should — assert it rather than reason about it, since §18 makes extending those globs a named constraint.

- [ ] **Step 2: Assert the edge routes the id without change**

A `node --test` case feeding `/raster/sentinel-2-quarterly-cloudless-mosaics/mosaics/2025.Q4/mosaic/B04-B03-B02/natural/10/512/340.png` through `routeRaster` and expecting the URI back unchanged. Confirms the Global Constraint rather than trusting it.

- [ ] **Step 3: Run every gate**

```bash
cd sync && uv run pytest && uv run ruff check .
cd ../edge && node --test
cd ../infra && pnpm install --frozen-lockfile && pnpm test
cd ../engines/raster-data && uv run pytest
```
Expected: all green. `infra` is the only thing that checks the edge byte budget.

- [ ] **Step 4: Build the site and confirm the artefacts land**

Build with the local index (`raw/bot/catalog-index/collections.parquet`), then confirm `raster/…/B04-B03-B02/natural/tilejson.json` is in the output tree with the right content type, its `minzoom`/`maxzoom` are 0 and 14, and the root and shard documents exist at the keys the engine derives.

- [ ] **Step 5: Serve the tiles locally and check the handoff**

Fetch z2, z8, z9, z10, z13 and z15 over a populated area. Expected 200, 200, 200, 200, 200, 204. Compare the two zooms either side of the raised floor for a resolution or colour step; per §5 a colour step is a defect in the derived stretch, not something to tune by hand.

- [ ] **Step 6: Measure the read amplification against the budget**

p95 tile latency at the handoff zoom must stay inside `TILE_TIMEOUT_S` (default 25 s, `config.py:16`) with the headroom single-asset mosaics have today, measured at the raised floor over a populated area, **not at z8**. Lowering the per-tile item cap is explicitly **not** an acceptable fix — if the measurement misses the bar, report it for a decision.

- [ ] **Step 7: Confirm the layer appears in portolan-browser**

Load `#/external/data.source.coop/tge-labs/sentinel-2-quarterly-cloudless-mosaics/mosaics/collection.json` against the local manifest and confirm `by_raster_href` and `preferredVisualAssets` surface the record. Spec call 5 is a guess about a synthesized asset key the browser has never seen; the success condition is the layer on the page, not a 200 from curl.

- [ ] **Step 8: Commit**

```bash
git add infra/test edge/test sync/tests
git commit -m "test: pin the band-group id through IAM, the edge and the engine seam"
```

**Gated:** steps 5–7 cannot run against production until `registry.portolan-sdi.org/collections.parquet` serves again. Run them locally; leave the production confirmation open and say so.
