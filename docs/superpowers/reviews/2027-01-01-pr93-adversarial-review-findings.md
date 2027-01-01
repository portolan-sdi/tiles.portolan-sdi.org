# PR #93 (temporal raster support) — post-merge adversarial review: findings handoff

Date: 2027-01-01. Reviewed state: `main` @ `0849424` — i.e. PR #93
(`21a924a`) **plus** its three merged follow-ups, whose fixes are already
applied and must not be re-reported:

- #94 `ids.collapse_dot_runs` in `rasters.sanitize_asset_key` (no `..` in raster IDs)
- #95 `MosaicCache` eviction made true LRU (separate `_last_used`; cache *size* deliberately unchanged)
- #96 warning-truncation / month-label SQL helper dedup

Seven independent reviewers ran (deep correctness, security, performance,
architecture/contracts, data integrity, simplicity, agent-native). Each
verified its claims against code; the correctness reviewer confirmed its main
finding with a hand-built DuckDB repro. **No P1 findings.** Test suites were
run green by reviewers during verification (sync 3445+, edge 294, raster-data
266 subset, infra untouched).

All paths below are relative to the repo root. Line numbers are against
`main` @ `0849424`.

---

## 0. OPERATIONAL — the nightly sync is currently broken (unrelated to the review findings; triage first)

The Sync workflow run of **2026-12-31 13:15 UTC failed** (run id
`52971360490`) and no successful sync has happened since. It died in the
**registry crawl**, before anything was written:

```
Registry could not be read: 'utf-8' codec can't decode byte 0xb5 in position 15: invalid start byte
```

Exit 1 from `cli.py:789` (`RegistryUnreadableError`, raised at
`sync/src/portolan_tiles_sync/manifest.py:3473` wrapping
`crawl.fetch_catalogs_document` / `crawl.crawl`).

Evidence gathered 2027-01-01 ~07:50 UTC:

- `https://registry.portolan-sdi.org/v0.1/catalogs.json` now serves clean
  UTF-8 JSON, 479,816 B, `last-modified: 2027-01-01 04:32:47` (the registry
  regenerated after the failure).
- `https://registry.portolan-sdi.org/v0.1/collections.parquet` now serves
  HTTP 200, valid `PAR1` magic, **64,970,222 B**. Two cautions: (a) memory of
  a past incident where a registry-side ~50 MB gate 404'd this file and
  silently broke the sync — the file is well past 50 MB now; (b) it is within
  ~3 % of `textio.MAX_TEXT_BYTES` (64 MiB = 67,108,864) — if any code path
  ever reads it through `textio.read_text`, it will hit the size cap soon.
- A UTF-8 decode error "at position 15" means some *text* reader decoded a
  *binary* body — consistent with the registry mid-deploy yesterday serving
  parquet (or a compressed body) where JSON was expected. Likely transient.

**Recommended first action**: re-run the Sync workflow. If it fails the same
way, instrument `crawl.fetch_catalogs_document`/`crawl.crawl` to log *which
URL* was being decoded. Separately: the error message does not name the URL
even though the `RegistryUnreadableError` docstring claims reads raise "a
plain OSError/ValueError naming the URL" — a raw `UnicodeDecodeError` carries
no URL. Worth fixing the message while in there.

Also note: the delete-guard trip predicted by PR #93's own notes (finding 3
below) has **not happened yet** — the first post-conversion `--delete` run
never reached publish (it died at build). It is still waiting to happen on
the first successful run.

---

## 1. P2 — `classify` turns a hive-glob mirror of a STEPPED catalog into SCENES and drops the whole collection (regression vs pre-#93)

*Found independently by the correctness and architecture reviewers; repro-confirmed.*

- `sync/src/portolan_tiles_sync/temporal.py:424-426` (rule 2:
  `keys and distinct_bbox > 1 and distinct_time > 1 → SCENES`, computed as a
  whole-table aggregate), consumed at
  `sync/src/portolan_tiles_sync/manifest.py:1930-1943` (`_plan_time_axis`
  declines) and `manifest.py:2126-2130` (SCENES → no record, no documents).
- Scenario: a collection registered with the whole-collection glob mirror
  (`.../quarter=*/items.parquet`, or one parquet holding all quarters) and
  `partition:strategy: temporal`, **no** `cube:dimensions` declaration. The
  whole-table aggregate sees many bboxes AND many timestamps → SCENES → the
  collection gets *nothing*: no tiles, no TileJSON, no WMTS layer, no OGC
  collection. Pre-#93 the same collection built a plain first-wins mosaic.
  Repro (run, not reasoned): 4 bboxes × 3 quarters, one datetime per quarter
  → `classify` returns `SCENES`.
- Two docstrings shipped in #93 assert the opposite behavior
  (`mosaics.py:1638-1644`, `temporal.py:244-252` — "the column path serves
  its steps perfectly"): the column path (`step_labels`) is unreachable for
  an inferred shape because inference never returns STEPPED for a
  multi-timestamp table. Without a declaration, inference can essentially
  never produce a multi-step STEPPED axis at all.
- Latent today (no registry catalog has this shape), but it is the first
  shape any future quarterly-mosaic registration will have, and it is the
  only place in the raster pipeline where a new classification *removes* a
  previously served layer.
- Fix options, in reviewer preference order:
  1. When the step partition key is a column of the table
     (`_present_columns`), classify per partition in the one existing probe
     query — e.g. `count(DISTINCT (key, time)) == count(DISTINCT key)` →
     STEPPED; SCENES only if some single partition spans >1 timestamps.
  2. Or make SCENES degrade to PLAIN (keep the mosaic, warn no time axis)
     instead of dropping the record.
  3. At minimum correct the two docstrings and pin the glob shape's intended
     answer with a test (`test_temporal.py` has
     `test_a_glob_mirror_falls_through_silently` for `step_url_overrides`,
     nothing for `classify` over a glob table).
  Also reword the SCENES warning ("inside one temporal partition" is wrong
  for a glob mirror).

## 2. P2 — Record still over 64 KiB after step-trimming is dropped from `manifest/raster.json` while TileJSON/WMTS/OGC keep advertising it (persistent advertise-then-404)

*Data-integrity reviewer; the correctness reviewer found the same residue from the other side.*

- `sync/src/portolan_tiles_sync/documents.py:1379-1386`
  (`build_raster_manifest`'s `MAX_RASTER_RECORD_BYTES` skip) vs
  `documents.py:1453-1456` (`trim_raster_time_axes` docstring admits the
  backstop remains).
- Scenario: a record over the cap for any reason other than a trimmable
  multi-step axis — the documented real case is oversized classification
  colormaps in `presets` (`documents.py:1381-1383`), or a single-step record
  — is skipped from the runtime manifest with only a warning, while
  `renderable_rasters` (`documents.py:1341-1355`, whose docstring claims the
  writers "can never disagree") still includes it: its TileJSON, WMTS layer
  and OGC collection are written and published. Every advertised request
  404s, persistently, every sync, until the record shrinks. Exactly the
  taboo R14 was added to remove; R14 closed it only for the
  trimmable-steps cause. (Partially pre-existing — the skip predates #93 —
  but #93 established the invariant and documented the residue without
  closing it.)
- Second half (correctness reviewer): for a presets-driven oversize, the trim
  loop (`documents.py:1440-1472`, stops only at `len(steps) <= 1`) mutilates
  the axis down to one step *for nothing* (record still skipped), and the
  run's "every step still advertised is still servable" report is then false.
- Fix: after `trim_raster_time_axes`, if a record's compact form still
  exceeds the cap, remove it from `full["rasters"]` in the same pass
  (manifest.py) so full.json, TileJSON, WMTS and OGC stop advertising it
  together; keep the `build_raster_manifest` check as a pure assertion. And
  make the trim loop break when an iteration does not reduce `size`, so a
  non-step-driven oversize falls straight through without destroying the
  axis.

## 3. P2 — Delete guard does not converge after the temporal conversion; a refused run leaves a worse state than "no deletions"

*Data-integrity reviewer. #93's own PR notes predict the first trip; nothing bounds it to one run. Has not fired yet (see §0).*

- `sync/src/portolan_tiles_sync/publish.py:836-847` (guard computed),
  `:901-914` (refusal path, exit 3), `:415-418`
  (`check_delete_guard`, `DELETE_GUARD_FRACTION = 0.10`).
- Scenario: converted collections' old plain-mosaic trees
  (`raster/{id}/mosaic.json` + shards) are deletion candidates. The candidate
  set is constant across runs (old keys stay in published.json/bucket, never
  in the local tree), so while it exceeds 10 % of the index, **every**
  nightly `--delete` run exits 3 — after `upload_many` of all ordinary
  objects but **before** `manifest/full.json` / `published.json` /
  `gateway.json` upload and **before** `create_invalidation`. Per refused
  run: (a) gateway/vector manifests frozen — unrelated new tilesets never go
  live; (b) changed raster TileJSONs / step docs / `manifest/raster.json`
  ARE uploaded (ordinary batch) and the engine picks them up in ~60 s, but
  no `/raster/*` invalidation is created, so CDN-cached tiles
  (s-maxage=86400) serve the OLD default step for up to a day while misses
  serve the NEW one — the mixed-date inconsistency the invalidation exists to
  prevent; (c) published.json never advances → full re-upload nightly. Never
  self-heals; needs a human `--force`.
- Fix: on guard refusal, skip only the deletions — still upload the three
  manifest objects and still create the invalidation for what was uploaded
  (the "manifest never visible before its documents" ordering is satisfied
  either way since uploads succeeded). Separately document / plan the
  one-time `--force` after the conversion deploy.

## 4. P2 — Single-table STEPPED builds do N serial full passes where one grouped scan would do

*Performance reviewer. Latent until finding 1 is fixed (inference can't currently produce this shape), then immediately relevant.*

- `sync/src/portolan_tiles_sync/manifest.py:2153-2201` (STEPPED branch)
  calling `mosaics.mosaic_for` (`mosaics.py:1296`) once per label: each call
  pays a fresh DuckDB connection + httpfs handshake, a full-column-scan
  `count(*)`, a `LIMIT 0` footer probe, and the `ORDER BY id` scan —
  measured 1.2–3.7 s per call, latency-dominated. A 400-step record ≈ 8–25
  min, serial inside ONE of the 16 pool workers. The row budget never sees
  this: `admit_within_budget` charges `item_count * scan_count`
  (`mosaics.py:1202`) — rows, not round trips (a 100-row × 400-step mirror
  charges 40,000 "items" but costs ~13 min of latency).
- Fix: for the one-table case, one scan
  `SELECT <step_col>, id, bbox.*, href, <gsd> ... ORDER BY <step_col>, id`
  partitioned into per-step payloads in Python (the per-row gating/quadkey
  code in `mosaic_for` is reusable); memory bounded by the same
  `MAX_MOSAIC_ITEMS` the plain path already materializes. Makes
  `scan_count` honest (1). The partition-per-file path (R9,
  `plan.step_urls`) genuinely needs one fetch per file and is fine.

## 5. P2 — contracts.md §8 raster-TileJSON "Exact shape" omits `steps`/`default_step`

*Architecture reviewer. Doc-only; contracts.md is the binding spec and the bullet claims exhaustiveness ("and nothing more").*

- `docs/contracts.md` §8, the `raster/{id}/{preset}/tilejson.json` bullet
  (~line 913–926) vs `sync/src/portolan_tiles_sync/documents.py:1530-1533`,
  which appends `steps` (oldest-first) and `default_step` for temporal
  records. §8's own time-slider passage and llms.txt rely on these members.
- Fix: amend the bullet with the two optional members (present only when the
  record has a time axis; `steps` oldest-first; `default_step` = last),
  mirroring §6/§18 wording.

## 6. P2 — llms.txt misstates step-label provenance for SERIES records

*Agent-native reviewer.*

- `sync/src/portolan_tiles_sync/llmstxt.py:154-155` says "The step labels
  are the publisher's own partition values" — true only for STEPPED; for a
  SERIES (openlandmap LST) labels are derived `YYYY-MM` month strings from
  item datetimes (`mosaics.py:1633-1648`). An agent that trusts the sentence
  and constructs a step from a known partition value 404s.
- Fix: one line — "the publisher's own partition values where declared, else
  derived YYYY-MM month labels". While in the file, also append (P3, same
  reviewer): "A step not in the TileJSON list 404s; the TileJSON list is
  exhaustive (very long histories are trimmed oldest-first)" — today an
  agent cannot distinguish a trimmed step's 404 from a typo's.

## 7. P2 — OGC API is a discovery dead end for step values, with a misleading `{datetime}` placeholder

*Agent-native reviewer.*

- `sync/src/portolan_tiles_sync/ogcapi.py:563-577`: item links are templated
  with a literal `{datetime}` segment, but valid values are step labels
  (`2025.Q4`, `2025-01`), not RFC 3339 — the name invites substituting
  `2025-10-01T00:00:00Z` and 404ing. And nothing in the OGC documents
  enumerates the values: `extent.temporal` is deliberately omitted
  (`ogcapi.py:602-609`, reasonable) and collection `links`
  (`ogcapi.py:631-640`) carry no link to the preset TileJSON that holds
  `steps` — an OGC-JSON agent must fall back to parsing WMTS XML.
- Fix: add a `describedby` link per preset to
  `raster/{id}/{preset}/tilejson.json` in `_raster_collection_entry`
  (small). Renaming the placeholder touches contracts.md §16 + tests —
  defer or just document.

---

## P3 findings (ordered by value)

- **P3-a Security — `mosaics.step_labels` materializes an unbounded GROUP BY
  with no row/size guard** (`mosaics.py:1726-1740`). `mosaic_for` and
  `series_steps` both count-guard first (the latter citing the 2026-12-30
  OOM); `step_labels` has neither, and a declared
  `partition:strategy: temporal` short-circuits `classify` so no inference
  counts run either. A registry-admitted catalog with millions of distinct,
  arbitrarily long labels OOMs the sync. Fix: `count(DISTINCT label)` guard
  (small multiple of `MAX_STEPS_PER_RASTER`) and/or `LIMIT` + `substr(label,
  1, 201)` in SQL.
- **P3-b Security — `temporal.step_url_overrides` O(n²) dedupe + full URL
  map before capping** (`temporal.py:284` list-membership per value;
  `temporal.py:327` builds a URL per declared value before `_capped_steps`).
  A collection document may be 64 MiB (`textio.py:31`), so millions of
  declared `values` hang a pool worker (whole sync waits) and cost hundreds
  of MB. Fix: set-based dedupe; process only the last
  `MAX_STEPS_PER_RASTER` values before validating/building URLs, one warning.
- **P3-c Security — `_named_steps` (`mosaics.py:790`) reprs up to 5 labels
  but never truncates each**; the labels it reports are exactly the ones
  that failed `is_valid_segment`, i.e. unbounded third-party strings →
  multi-MB warning lines in full.json. Fix: truncate each to ~80 chars.
- **P3-d Data integrity / correctness — `trim_raster_time_axes` doesn't trim
  `step_mosaics`** (`documents.py:1453-1463` vs `mosaics.py:2253-2262`):
  trimmed steps' whole per-step document trees are still built and published
  every run — unreachable (engine refuses steps absent from `t.s`), pure
  dead weight. Near-unreachable today (a STEPPED compact record ≈ 5 KB).
  Fix: pop trimmed labels from `step_mosaics` in the trim loop (fold into
  finding 2's change).
- **P3-e Data integrity — `manifest/raster.json` uploads in the ordinary
  concurrent batch, before the documents it references**
  (`publish.py:292-297` sort + `:652-682`): engine can load a manifest
  advertising step documents not yet uploaded → transient 404/502 during the
  upload phase. Contradicts the module's own gateway.json-last principle;
  #93 widens the window (hundreds of step roots+shards per converted
  record). Fix: upload it in the late manifest phase alongside FULL/GATEWAY
  (two-line ordering change; fold into finding 3's publish.py work).
- **P3-f Correctness — `step_url_overrides` can make the OLDEST step the
  default** (`temporal.py:299-305`): when declared `values` omit the
  mirror's own partition, that label is appended LAST and `default_step` =
  last (`manifest.py:2791`) — e.g. declared Q1–Q3 2025, mirror holds
  2024.Q4 → 2024.Q4 served as the default; `_capped_steps` (keeps the tail)
  then protects the wrong end. Fix: insert `own` in sorted position among
  declared labels, or derive `default_step` as `max(labels)` when the
  declaration is out of order; at minimum pin current behavior with a test.
- **P3-g Performance — per-step tables counted twice** (`manifest.py:
  2621-2626` prices, then `mosaic_for` re-runs `count(*)`,
  `mosaics.py:1423-1425`; ~0.6 s/call → ~22 s duplicate per Sentinel-2-shaped
  record per asset key). Fix: thread a `known_count` kwarg into `mosaic_for`.
- **P3-h Performance — `classify` re-scans every candidate mirror every run**
  (`temporal.py:398-426` from `manifest.py:2591`, before pricing): a real
  DISTINCT row scan per mirror (~450 × 1–3 s nightly), re-paid forever even
  for budget-deferred candidates. Fix: persist (mirror ETag → Shape) in the
  previous manifest like ADMIT_SERVING, or classify only candidates past a
  first-pass admission.
- **P3-i Performance — WMTS capabilities cliff**: `wmts.py:789-796` one
  `<Value>` per step per layer; at `MAX_DOCUMENT_BYTES` (8 MiB) the WHOLE
  catalog's capabilities is dropped (`wmts.py:905`, warning only). Measured
  live: openlandmap 1.88 MB / 7,252 values today; one more big family could
  silently remove a catalog's WMTS. Fix: trim/split before the cap.
- **P3-j Architecture (pre-existing, not #93) — engine never validates
  lookup-2's leftover segment**: `/raster/{id}/{junk}/{preset}/{z}/{x}/{y}.png`
  renders 200 → unbounded CDN cache-key aliases per tile. §17 as written
  permits it. #93 legitimately consumes that slot as the step, so any
  tightening applies only when the first (step-less) reading resolves.
  File as its own issue.
- **P3-k Agent-native — catalog index has no temporal signal**
  (`documents.py:1555-1590`): finding temporal rasters means fetching one
  TileJSON per (record, preset). A `"temporal": true` (or
  `step_count`/`default_step`) per entry is cheap. Plus a line in llms.txt's
  catalog-index bullet.
- **P3-l — `_refuse_colliding_step_axes` writes `record["bounds"] =
  payload.get("bounds")`** (`manifest.py:3414`) which can write `None` where
  other paths guarantee a list.

## Simplicity findings (behavior-preserving refactors; P2/P3; separate PR)

- **S-1 (~45 LOC)**: `mosaics.series_steps` (~1905–1995) copy-pastes
  `mosaic_for`'s entire per-row href gate (~1484–1605) — NULL skip,
  `_resolve_item_href`, https/denied-host checks, allowlist bookkeeping,
  gsd/zoom fold, three summary warnings. Extract a gate helper; keep warning
  strings byte-identical (tests pin them). Same drift class #96 fixed for SQL.
- **S-2 (~28 LOC)**: fold `SET TimeZone='UTC'` into `mosaics._connect`,
  delete `_set_utc` (called at only 2 of the query sites;
  `temporal.classify` casts timestamps without it — harmless there, but the
  invariant becomes unconditional).
- **S-3 (~12 LOC)**: drop `_capped_steps`'s `max_steps` parameter plumbing —
  read `rasters_mod.MAX_STEPS_PER_RASTER` inside the body
  (`_build_one_mosaic` already does; monkeypatching still works).
- **S-4 (~9 LOC)**: `_build_one_mosaic`'s dropped-steps warning re-implements
  `_named_steps` inline with a hardcoded 5; `admit_within_budget` computes
  `count*max(1,scan_count)` twice.
- **S-5 (~12 LOC)**: `temporal.py:53-66` `TEMPORAL_COLUMNS` re-export has
  zero external readers — drop it.
- **S-6 (conditional, ~35 LOC)**: the `steps`/`default_step`/`step_urls:
  None` seeding in `rasters._build_record`/`mosaic_record` — only if
  `test_manifest_rasters.py` doesn't pin the nulls in full.json.
- **Arch P3-2 (cosmetic)**: `temporal.py` imports five underscore-private
  `mosaics` helpers (`temporal.py:42-49`); consider a tiny shared `_sql.py`.

## Verified clean — do NOT re-hunt

- Byte-cap trim vs writer skip: same comparator, same encoder — no
  off-by-one; trim measures with default separators vs the smaller written
  form, conservative in the safe direction; `kept[0]` can't IndexError.
- Step sorting is chronological (`min(coalesced_time)`), label only a
  tiebreak; `series_steps` insertion order genuinely oldest-first.
- Step labels never reach SQL/URLs/keys unsanitized: `ids.is_valid_segment`
  gates every producer; `_quoted_literal`/`_quoted_ident` at every SQL site;
  WMTS via ElementTree; TileJSON/OGC via json.dumps. No #94-class hole.
- No injection/SSRF/traversal: engine route parsing rejects `..`, `//`,
  `\`, `%`, >1024 chars, enforces tile-coord bounds; `resolve_step`
  membership-checks against the manifest's own `t.s` before building any
  string; derived step URLs provably keep the mirror's scheme/authority and
  face the same host gates.
- MAX_STEPS_PER_RASTER=400 enforced on all three axis sources; 64 KiB
  trimming in lockstep for `steps`+`step_urls`; oversized WMTS dropped by
  the byte gate (see P3-i for the cliff).
- Engine 204/404 semantics match §17 exactly, incl. `z == switch_zoom`
  boundary, default step byte-identical to step-less URL, no cross-date
  pixels under a 200 (overview gated off for non-default steps), derived-doc
  failure → 502.
- Edge: step paths genuinely need no edge change — `raster-viewer-request.js`
  `idSegs = segs.slice(0, n-4)` grammar already forwards them; the test pin
  matches the real logic; neither edge source file changed; byte budgets
  untouched.
- Step/preset ambiguity: `_refuse_colliding_step_axes` + `rasters.collisions`
  rule (a) exclude every misresolution shape traced.
- Step-discovery consistency: TileJSON/WMTS/OGC/llms.txt/compact `t` all
  read the same record AFTER trim (manifest.py:3752 ordering) — they cannot
  disagree (modulo finding 2's manifest skip).
- Default-step lifecycle: any changed raster/*.json triggers the single
  `/raster/*` invalidation purging tiles+TileJSON together (modulo finding
  3's refusal path); MosaicCache TTL 300 s.
- Step→document lifecycle: unadvertise lands before deletion; skipped
  failed writes are excluded from deletion candidates; SERIES publishes no
  documents, no orphans.
- Engine runtime: default-step requests take zero new per-request cost;
  `resolve_step` is a ≤400-entry scan; no lock contention under Lambda's
  model. MosaicCache size-vs-400-steps deferral stands (no runtime evidence).
- Registry compact `t` block matches both schemas; validated in tests.
- Trimming loop re-serialization is O(steps²) bytes but capped — milliseconds.
- Agent/user parity: pages expose no step UI; agents see more than humans.

## Context the next agent should know

- The headline Sentinel-2 quarterly catalog, as currently registered (one
  partition's parquet as the mirror, no `cube:dimensions`), gets NO time
  axis by design (single label → PLAIN, `temporal.py:184-186`). **No live
  registry record exercises the stepped path end to end today** — SERIES
  (openlandmap LST, 264 steps) is the only live temporal shape.
- `admit_within_budget`'s docstring overstates the one-table stepped case
  (`mosaics.py:1160-1168`): `largest = count` is the whole mirror there, so
  a 1.5M-row × 30-step mirror is refused outright. Pre-existing behavior,
  noted not filed.
- Suggested batching if fixing: (A) temporal.py/mosaics.py — findings 1,
  P3-a, P3-b, P3-c, P3-f; (B) manifest.py/documents.py — finding 2, P3-d,
  P3-l, P3-k; (C) publish.py — finding 3, P3-e; (D) docs/agent surface —
  findings 5, 6, 7 (describedby link only); defer finding 4, P3-g/h/i/j and
  the simplicity batch to their own PRs/issues. Batches touch disjoint
  regions but A/B share manifest.py — sequence them.
- Repo norms: conventional commits; contracts.md changes in the same commit
  as the behavior they bind; issues via `gh issue create` need the form's
  `###` headings, a Priority (P0–P3), `--label` for the type, `--body-file`.
- Gates before claiming anything works: `cd sync && uv run pytest && uv run
  ruff check .`; `cd edge && node --test`; `cd infra && pnpm install
  --frozen-lockfile && pnpm test` (the only check of the edge byte budget);
  plus a real `build --out build/site` smoke.
