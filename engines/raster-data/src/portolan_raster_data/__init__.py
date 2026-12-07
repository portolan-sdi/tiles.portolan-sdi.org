"""raster-data: the /raster path-parsing and manifest-resolution service for
tiles.portolan-sdi.org.

This package's first task (task 5, ``docs/contracts.md`` §2's ``/raster``
rows and §17/§18) is a pure, dependency-free layer: parsing a ``/raster``
request path (``route.py``) and resolving it against the compact runtime
manifest (``resolve.py``), with no I/O, no titiler, no rasterio and no
network dependency at all -- so this layer's own tests run in milliseconds
and cannot be broken by a GDAL build. The manifest loader, the FastAPI
app and the actual tile rendering are later tasks' problem.
"""

from __future__ import annotations

__all__: list[str] = []
