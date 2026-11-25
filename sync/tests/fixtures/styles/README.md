# Style fixtures

Real MapLibre GL style documents cut from the live registry on 2026-11-25,
one per source form named in the task brief plus a couple of other real
cases worth pinning down. Each was fetched once, with network access, and
saved verbatim (`json.dump(..., indent=2)`); the committed unit tests only
ever read these local files and never touch the network.

| File | Catalog / collection | Source URL | Why it's here |
|---|---|---|---|
| `bare-relative.json` | `euskadi-geoeuskadi` / `ingurumena/korridore-ekologikoak` | `https://storage.googleapis.com/carto-open-catalogs/euskadi-geoeuskadi/main/ingurumena/korridore-ekologikoak/styles/default.json` | `url: "../CORREDORES_CAPV.pmtiles"` -- the bare relative form (the Portolan spec's own convention); single source, no `glyphs`, three layers all on `source-layer: "CORREDORES_CAPV"`. Hosted on `storage.googleapis.com`, used for the manual live-run check. |
| `pmtiles-scheme-relative-glyphs-mismatch.json` | `pergamino-ide` / `seguridad/zonas_seguridad` | `https://data.source.coop/nlebovits/pergamino-ide/seguridad/zonas_seguridad/styles/default.json` | `url: "pmtiles://../zonas_seguridad.pmtiles"` -- the `pmtiles://` + relative form. Also one of the few real styles with its own (different) `glyphs` value, so it covers "glyphs replaced". |
| `pmtiles-scheme-absolute.json` | `trazofields` / `trazo3-fields` | `https://data.source.coop/wri-data-lab/trazofields/trazo3-fields/styles/default.json` | `url: "pmtiles://https://data.source.coop/wri-data-lab/trazofields/trazo3-fields/trazo3.pmtiles"` -- the `pmtiles://https://host/...` form. |
| `tiles-array-pmtiles.json` | `overture-portolan` / `land` | `https://nlebovits.github.io/overture-portolan/base/land/styles/by_class.json` | `tiles: ["pmtiles://https://.../base.pmtiles/{z}/{x}/{y}"]` -- the `tiles` array form. |
| `neither-url-nor-tiles-single-archive.json` | `summerland-open-data` / `base-layers/building-footprints-2018` | `https://data.source.coop/jbants/summerland-open-data/base-layers/building-footprints-2018/styles/footprint-size.json` | `{"type": "vector"}`, neither `url` nor `tiles` -- the collection has exactly one PMTiles archive (1 `pmtiles` link + 1 matching asset), so the fallback resolves. |
| `foreign-raster-and-cog-only.json` | `global-surface-water` / `seasonality` | `https://data.source.coop/portolan-mirrors/global-surface-water/seasonality/style.json` | Two sources, both foreign: a third-party raster XYZ basemap (`tiles: ["https://services.arcgisonline.com/.../{z}/{y}/{x}"]`) and a `cog://` raster source -- neither is PMTiles. Real-world case for "foreign raster source dropped" *and* "no vector source resolved" / "no layers left" rejection. |
| `multi-archive-explicit-url.json` | `hydroatlas-mirror` / `hydroatlas/basinatlas` | `https://storage.googleapis.com/hydroatlas-mirror/hydroatlas/basinatlas/styles/default.json` | `url: "pmtiles://../BasinATLAS_v10_cleaned_BasinATLAS_v10_lev01.pmtiles"`; this collection has 13 PMTiles archives (see `../README.md`'s note on `hydroatlas-mirror`), so the test using this fixture supplies all 13 as `catalog_archives` and checks the style matches the one named by its (relative) URL, not any other. |

None of the 82-style sample taken while writing the task brief declared a
`sprite`, so the "sprite removed" case has no real fixture; the
corresponding test builds a small synthetic MapLibre v8 document inline
instead (see `test_styles.py`), clearly marked as such.
