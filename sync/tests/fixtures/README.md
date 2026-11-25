# Test fixtures

`collections-sample.parquet` and `catalogs-sample.json` are small, offline
cuts of the two live registry files named in the task brief:

- `https://registry.portolan-sdi.org/v0.1/collections.parquet`
- `https://registry.portolan-sdi.org/v0.1/catalogs.json`

They were built once, on 2026-11-25, with network access; the committed unit
tests only ever read these local files and never touch the network.

## `collections-sample.parquet`

60 rows (58 `type = 'Collection'`, 2 `type = 'Catalog'`), picked with DuckDB
1.4 against the live parquet file. Eight rows are explicit, chosen to cover
every case called out in the task brief; the rest is a deterministic
"smallest `original` documents" padding sample, to keep the file small while
still exercising ordinary single-archive, relative-href collections. Two
`Catalog`-type rows are included so `crawl.py`'s `type = 'Collection'` filter
is actually exercised by a fixture that has both types in it, like the real
file does.

```sql
INSTALL httpfs;
LOAD httpfs;

CREATE OR REPLACE TEMP TABLE required AS
SELECT * FROM read_parquet('https://registry.portolan-sdi.org/v0.1/collections.parquet')
WHERE type = 'Collection' AND (
    ("portolan_registry:id" = 'hydroatlas-mirror' AND id = 'hydroatlas/basinatlas')
    -- 12 pmtiles links + 13 pmtiles assets (one asset has no matching link):
    -- covers the many-archive collection AND the "PMTiles asset without a link" case.
 OR ("portolan_registry:id" = 'unosat' AND id = 'tropical-cyclones/2018/tc20180209ton/tc20180209ton-other-polygons')
    -- four-level ID with a numeric segment ("2018"); single, relative pmtiles href.
 OR ("portolan_registry:id" = 'geoconnex' AND id = 'wwdh:usbr:rise')
    -- ID contains ':' (twice); single, absolute pmtiles href.
 OR ("portolan_registry:id" = 'global-data' AND id = 'wri_trazo_ml_2023')
    -- two pmtiles archives; three styles, one with role "default".
 OR ("portolan_registry:id" = 'trazofields' AND id = 'trazo3-fields')
    -- one style asset (key "styles/default") whose roles do NOT include "default".
 OR ("portolan_registry:id" = 'catalog-1781203130384' AND id = 'ign_bahra_base_antartica')
    -- single archive, absolute pmtiles href, one default style.
 OR ("portolan_registry:id" = 'pergamino-ide' AND id = 'imagenes/ortofotos_10cm_2022')
    -- a COG asset (type starting "image/tiff"), no pmtiles at all.
 OR ("portolan_registry:id" = 'ftw-global-data-2e' AND id = 's2-planting-harvest-composites-zarr')
    -- a Zarr asset (type containing "zarr"), no pmtiles at all.
);

CREATE OR REPLACE TEMP TABLE catalog_rows AS
SELECT * FROM read_parquet('https://registry.portolan-sdi.org/v0.1/collections.parquet')
WHERE type = 'Catalog' AND "portolan_registry:id" IN ('hydroatlas-mirror', 'baden-wuerttemberg-lgl')
ORDER BY len(original) ASC, "portolan_registry:id", id
LIMIT 2;

CREATE OR REPLACE TEMP TABLE padding AS
SELECT * FROM read_parquet('https://registry.portolan-sdi.org/v0.1/collections.parquet')
WHERE type = 'Collection'
  AND NOT (
    ("portolan_registry:id" = 'hydroatlas-mirror' AND id = 'hydroatlas/basinatlas') OR
    ("portolan_registry:id" = 'unosat' AND id = 'tropical-cyclones/2018/tc20180209ton/tc20180209ton-other-polygons') OR
    ("portolan_registry:id" = 'geoconnex' AND id = 'wwdh:usbr:rise') OR
    ("portolan_registry:id" = 'global-data' AND id = 'wri_trazo_ml_2023') OR
    ("portolan_registry:id" = 'trazofields' AND id = 'trazo3-fields') OR
    ("portolan_registry:id" = 'catalog-1781203130384' AND id = 'ign_bahra_base_antartica') OR
    ("portolan_registry:id" = 'pergamino-ide' AND id = 'imagenes/ortofotos_10cm_2022') OR
    ("portolan_registry:id" = 'ftw-global-data-2e' AND id = 's2-planting-harvest-composites-zarr')
  )
ORDER BY len(original) ASC, "portolan_registry:id", id
LIMIT 50;

COPY (
  SELECT * FROM required
  UNION ALL
  SELECT * FROM catalog_rows
  UNION ALL
  SELECT * FROM padding
) TO 'sync/tests/fixtures/collections-sample.parquet' (FORMAT parquet);
```

Note: the task brief's measured count for `hydroatlas-mirror/hydroatlas/basinatlas`
is "12 archives". As crawled today this collection actually has 12 `pmtiles`
links plus 13 `pmtiles`-typed assets (12 of which repeat a link's href, one —
`BasinATLAS_v10_cleaned.pmtiles` — does not), so the link/asset union yields
13 distinct archives, not 12. This is used deliberately in the tests below as
the "PMTiles asset without a link" fixture case; the discrepancy with the
brief is almost certainly the registry index having moved on since the brief
was measured, not a bug in the union/dedup logic.

## `catalogs-sample.json`

A trimmed copy of the live `catalogs.json`, keeping only the top-level fields
and the `rel: child` links for the catalogs referenced by
`collections-sample.parquet`, plus `bot-open-data` (`portolan_registry:status:
"removed"`) to cover the "a catalog that is not valid" case:

```python
import json

full = json.load(open("catalogs-full.json"))  # curl -s https://registry.portolan-sdi.org/v0.1/catalogs.json
children = [l for l in full["links"] if l.get("rel") == "child"]
by_id = {l["portolan_registry:id"]: l for l in children}

needed = [
    "catalog-1781203130384", "ftw-global-data-2e", "geoconnex", "global-data",
    "hydroatlas-mirror", "karstgrundwasser-v2", "pergamino-ide",
    "phl-housing-demo", "planet-disasterdata", "trazofields", "unosat",
    "catalog", "bot-open-data",
]

sample = {
    "type": full["type"], "stac_version": full["stac_version"], "id": full["id"],
    "title": full["title"], "description": full["description"],
    "links": [by_id[i] for i in needed],
    "portolan_registry:generated": full["portolan_registry:generated"],
    "portolan_registry:count": len(needed),
    "stac_extensions": full["stac_extensions"],
}
json.dump(sample, open("sync/tests/fixtures/catalogs-sample.json", "w"), indent=2, ensure_ascii=False)
```

`karstgrundwasser-v2`, `phl-housing-demo`, `planet-disasterdata` and `catalog`
are included only because the padding sample above happened to draw
collections from them; they carry no special case of their own.
