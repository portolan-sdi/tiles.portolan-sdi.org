# Vendored Overture Maps styles

The three files in this directory are an unmodified copy of three MapLibre
style documents from the `overture-pmtiles-styles` repository
(`git@github.com:cholmes/overture-pmtiles-styles.git`, commit
`a512b6e249dc25de597350824643504a98764bb6`, 2026-05-06):

- `style.json` ("Default")
- `style-dark.json` ("Dark")
- `style-positron.json` ("Positron")

`style-satellite.json` is deliberately **not** vendored (task brief): it
layers vector labels/roads over a third-party raster imagery source, which
this service does not proxy or re-host.

As copied, each file points at:

- the Overture Maps Foundation's own tile host
  (`pmtiles://https://tiles.overturemaps.org/{release}/{theme}.pmtiles`,
  pinned in the source repo to release `2026-04-15.0`, which no longer
  exists at the time of writing), and
- OpenFreeMap's glyph host (`https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf`).

`basemaps/build-styles.mjs` rewrites both of those into this service's own
`/basemaps/overture-{theme}.json` TileJSON and `/basemaps/fonts/...` glyph
route and writes the result to `basemaps/styles/overture-{default,dark,positron}.json`
(served at `/basemaps/styles/overture-{default,dark,positron}.json`,
contracts.md §2). These vendored files themselves are never served.

## Licence

Per the source repository's README ("License" section, verbatim):

> The style definition is derived from the [Overture Maps
> Explorer](https://github.com/OvertureMaps/explore-site). Overture Maps
> data is available under the [CDLA Permissive
> 2.0](https://cdla.dev/permissive-2-0/) license.

The source repository does not state a separate licence for the style
JSON/build tooling itself beyond that attribution to the Overture Maps
Explorer.
