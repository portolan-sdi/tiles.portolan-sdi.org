# tiles.portolan-sdi.org

A public CDN and tile service for catalogs in the [Portolan registry](https://registry.portolan-sdi.org/).

Portolan data needs no server: clients can read the published PMTiles, COG,
GeoParquet and Zarr files directly. This service is a convenience layer over
those same public files for clients that want cached XYZ tiles, WMTS or OGC API
- Tiles instead.

Status: under construction. See `docs/plan.md` for the design and
`docs/contracts.md` for the interfaces.
