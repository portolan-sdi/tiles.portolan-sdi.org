# basemaps/

Builds and vendors everything served under `/basemaps/styles/*.json`,
`/basemaps/fonts/*` and `/basemaps/sprites/*` (task 8, `docs/contracts.md`
§2). This file records, for each ingredient, where it comes from, exactly
which version/commit is pinned, and its licence.

| Ingredient | Origin | Pinned at | Licence |
|---|---|---|---|
| Overture style definitions | `overture-pmtiles-styles` (owner's own repo; vendored into `basemaps/vendor/overture/`, see its own `README.md`) | commit `a512b6e249dc25de597350824643504a98764bb6` (2026-05-06) | Style JSON derived from the Overture Maps Explorer; no separate licence stated for the style JSON/build tooling itself beyond that attribution |
| `@protomaps/basemaps` (npm) | `github.com/protomaps/basemaps` | `5.7.2` (`basemaps/package.json`) | **BSD-3-Clause** (the installed package's own `package.json` `"license"` field) |
| Fonts (`fonts/`) | `github.com/protomaps/basemaps-assets` | commit `028c18f713baecad011301ff7a69acc39bcc2ae7` (2025-10-31), fetched by `fetch-assets.sh` | **SIL Open Font License 1.1** (full text at `build/basemaps-licenses/OFL.txt`, outside the site tree -- see "What's generated vs. vendored vs. fetched" below; Copyright 2022 The Noto Project Authors, `github.com/notofonts`) |
| Sprites (`sprites/v4/`) | `github.com/protomaps/basemaps-assets` | same commit as fonts | Derived from **MIT**-licensed `tangrams/icons` (`github.com/tangrams/icons/blob/master/LICENSE.md`), per that repository's own README |
| Map data: Protomaps/OpenStreetMap | `data.source.coop/protomaps/openstreetmap/v4.pmtiles` | n/a (read live; `sources/basemaps.yaml`) | **ODbL** (© OpenStreetMap contributors) |
| Map data: Overture Maps | `overturemaps-extras-us-west-2` S3 bucket | n/a (read live; `sources/basemaps.yaml`) | Overture Maps Foundation (see Overture's own terms; this service's attribution string is `© OpenStreetMap contributors, Overture Maps Foundation`, per `sources/basemaps.yaml`) |

## What's generated vs. vendored vs. fetched

- **Generated and committed**: `basemaps/styles/*.json` (11 files), written by
  `node build-styles.mjs` (see `package.json`'s `"build"` script). Five
  Protomaps flavors from `@protomaps/basemaps`, three of this service's own
  colour flavors over the same Protomaps source
  (`portolan-{positron,light,hybrid}`, defined in `basemaps/portolan-flavors.mjs`),
  plus three rewritten Overture styles (`overture-{default,dark,positron}`).
  The three `portolan-*` styles are colour tokens only: they are fed to the
  same upstream `layers()` generator as the five named flavors, so the layer
  list, filters and zoom ramps come from `@protomaps/basemaps` and track it
  across version bumps. None of them adds a font or a sprite sheet -- all
  reuse the existing glyph route and the upstream `v4/light` sprites.
  `portolan-hybrid` is additionally marked `overlayOnly`, which drops every
  `background` and `fill` layer from the generated list, so the style is
  transparent apart from its lines and labels. It ships no imagery source:
  this service does not proxy or re-host third-party imagery, and
  contracts.md §8's URL backstop would reject a foreign host in a style
  anyway, so the client supplies the imagery underneath.
- **Vendored and committed**: `basemaps/vendor/overture/{style.json,
  style-dark.json,style-positron.json}`, an unmodified copy of three style
  documents from the `overture-pmtiles-styles` repository (see that
  directory's own `README.md` for the full licence text quoted verbatim).
  `style-satellite.json` is deliberately not vendored (it layers vector
  labels over third-party raster imagery this service does not proxy).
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
