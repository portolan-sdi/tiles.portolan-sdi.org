# basemaps/

Builds and fetches everything served under `/basemaps/styles/*.json`,
`/basemaps/fonts/*` and `/basemaps/sprites/*` (task 8, `docs/contracts.md`
§2). This file records, for each ingredient, where it comes from, exactly
which version/commit is pinned, and its licence.

| Ingredient | Origin | Pinned at | Licence |
|---|---|---|---|
| `@protomaps/basemaps` (npm) | `github.com/protomaps/basemaps` | `5.7.2` (`basemaps/package.json`) | **BSD-3-Clause** (the installed package's own `package.json` `"license"` field) |
| Fonts (`fonts/`) | `github.com/protomaps/basemaps-assets` | commit `028c18f713baecad011301ff7a69acc39bcc2ae7` (2025-10-31), fetched by `fetch-assets.sh` | **SIL Open Font License 1.1** (full text at `build/basemaps-licenses/OFL.txt`, outside the site tree -- see "What's generated vs. vendored vs. fetched" below; Copyright 2022 The Noto Project Authors, `github.com/notofonts`) |
| Sprites (`sprites/v4/`) | `github.com/protomaps/basemaps-assets` | same commit as fonts | Derived from **MIT**-licensed `tangrams/icons` (`github.com/tangrams/icons/blob/master/LICENSE.md`), per that repository's own README |
| Map data: Protomaps/OpenStreetMap | `data.source.coop/protomaps/openstreetmap/v4.pmtiles` | n/a (read live; `sources/basemaps.yaml`) | **ODbL** (© OpenStreetMap contributors) |
| Colour palettes: `portolan-bright`, `portolan-dark` | Overture Maps Explorer styles via `overture-pmtiles-styles` (`github.com/cholmes/overture-pmtiles-styles`, `style.json` and `style-dark.json`) | commit `a512b6e249dc25de597350824643504a98764bb6` (2026-05-06) | Style definitions derived from the Overture Maps Explorer; no separate licence stated for the style JSON itself beyond that attribution. **Colour values only** — not a layer list, not a style document; see `portolan-flavors.mjs` |

## What's generated vs. vendored vs. fetched

- **Generated and committed**: `basemaps/styles/*.json` (10 files), written by
  `node build-styles.mjs` (see `package.json`'s `"build"` script). Five
  Protomaps flavors from `@protomaps/basemaps`, plus five of this service's
  own colour flavors over the same Protomaps source
  (`portolan-{positron,light,bright,dark,hybrid}`, defined in
  `basemaps/portolan-flavors.mjs`).
  The five `portolan-*` styles are colour tokens only: they are fed to the
  same upstream `layers()` generator as the five named flavors, so the layer
  list, filters and zoom ramps come from `@protomaps/basemaps` and track it
  across version bumps. None of them adds a font or a sprite sheet -- all
  reuse the existing glyph route, and all but `portolan-dark` the upstream
  `v4/light` sprites (`portolan-dark` takes `v4/dark`, since the `light`
  sheet's POI glyphs are dark marks that vanish on a dark land fill).

  All ten styles, the Protomaps flavors included, get one transform on top of
  whatever the generator emitted: every symbol `text-field` is collapsed to a
  single-section `Formatted` by wrapping it in `to-string`
  (`withStringTextFields`). This is for renderers other than MapLibre.
  Upstream emits each label as a `format` expression with one section per
  script, so it can request a script-specific face. `ol-mapbox-style` turns a
  Formatted with more than one section into an OpenLayers **rich-text array**
  of text/font pairs; for `symbol-placement: line` that routes to the
  text-on-path renderer, whose `measureAndCacheTextWidth` calls
  `text.split('\n')` and throws `TypeError: e.split is not a function` —
  inside the render loop, so one such label blanks the whole map rather than
  itself. That is why only the line-placement layers trigger it
  (`roads_labels_major` at minzoom 11, `roads_labels_minor`,
  `water_waterway_label`); every other placement goes through `createLabel`,
  which handles the array. (It is *not* about the numeric `shield_text` /
  `addr_housenumber` properties — the spec stringifies a non-string
  text-field into a single section on its own, so those two layers were never
  at fault. OpenLayers 10.5.0 also added a guard that flattens the array, so
  a consumer on a newer `ol` loses the per-section fonts instead of crashing;
  one on 10.4.x or older still goes blank.)

  The wrap is lossless here: the text, newlines included, is byte-identical,
  and the only thing it flattens is that per-section `text-font`, which this
  service cannot honour anyway (the edge maps every fontstack onto Noto Sans
  Regular/Italic/Medium — contracts.md §5).

  The `to-string` cannot simply go round the whole field.
  `places_region`'s text-field is a top-level `["step", ["zoom"], …]`, and the
  style spec allows `["zoom"]` only as the direct input of a top-level `step`
  or `interpolate` — burying the curve inside a `to-string` makes the
  document invalid, and `maplibre-gl` validates on load and refuses to apply
  an invalid style at all (a permanently blank map, with `style.load` never
  firing). So the wrap goes on each of the curve's output branches instead.
  `basemaps/build-styles.test.mjs` pins both properties by evaluating the
  real upstream expressions, before and after, across the zooms and property
  sets that reach each branch; `basemaps/validate-styles.mjs` (`pnpm run
  validate`, and a CI step) runs the real style-spec validator over the
  committed documents.

  `portolan-hybrid` is additionally marked `overlayOnly`, which drops every
  `background` and `fill` layer from the generated list, so the style is
  transparent apart from its lines and labels. It ships no imagery source:
  this service does not proxy or re-host third-party imagery, and
  contracts.md §8's URL backstop would reject a foreign host in a style
  anyway, so the client supplies the imagery underneath.
- **Vendored and committed**: nothing, as of the withdrawal of the
  Overture-sourced styles (see below).
- **Fetched, never committed**: `fonts/` and `sprites/v4/`, written by
  `fetch-assets.sh` into `build/site/basemaps/` (gitignored). Re-run
  `basemaps/fetch-assets.sh` to refresh them locally; nothing under
  `build/` is ever checked in. Only the shapes the routes actually serve
  are written -- `fonts/{family}/{start}-{end}.pbf` and
  `sprites/v4/*.{json,png}` (review I3) -- so a future pin of
  `basemaps-assets` adding any other file under `fonts/` or `sprites/v4/`
  (an index, a `.woff2`, an extensionless file) is simply never selected,
  rather than blocking the whole publish with an unrecognised suffix.
  `LICENSES.txt` and the archive's own `fonts/OFL.txt` (when the pinned
  commit carries one) are written to `build/basemaps-licenses/` instead --
  a sibling of `build/site/`, never served and never published, since
  neither is reachable by any route.

## Withdrawn: the Overture-sourced styles

`overture-{default,dark,positron}` used to be published here, rewritten
from three style documents vendored under `basemaps/vendor/overture/`. They
were withdrawn, along with the `overture` set in `sources/basemaps.yaml` and
the vendored tree, because the underlying Overture PMTiles return 502 `tile
exceeds the size limit` against this service's 4 MiB gateway limit across
z4-z7 -- the continent-to-region range a basemap is used at most. Those
archives are built for analysis, not for cartographic tile serving.

An Overture-sourced basemap is still wanted; the work is tracked in
[issue #63](https://github.com/portolan-sdi/tiles.portolan-sdi.org/issues/63),
which is about producing Overture tiles that behave like Protomaps' do.
Nothing was removed that #63 would have to rebuild: the generic
`kind: releases` support in `schema/sources-basemaps.schema.json` and
`sync/src/portolan_tiles_sync/basemaps.py` is kept and still tested (against
fixtures -- no set in `sources/basemaps.yaml` is of that kind today).

The two palettes live on: `portolan-bright` and `portolan-dark` are ports of
the Overture Explorer default and dark flavors onto the Protomaps schema, so
the cartography survived the tiles. See the provenance comments in
`basemaps/portolan-flavors.mjs`.

## Verifying the URL backstop

Both `build-styles.mjs` (Node, `findForeignUrls`) and
`sync/src/portolan_tiles_sync/styles.py` (Python, `find_disallowed_urls` --
contracts.md §8's own backstop, which `basemaps.py` re-exports as
`find_foreign_urls` for its callers) implement the same check -- no string
anywhere in a generated style
document (key or value) may parse to a URL whose scheme/host is anything
other than `https://tiles.portolan-sdi.org` -- and `node build-styles.mjs`
fails the build (non-zero exit) if one survives. Run `node --test` in this
directory (or `pnpm test`) for the Node side's own committed regression
tests; `sync/tests/test_basemaps_styles.py` covers the Python side and the
committed output together.
