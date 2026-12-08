"""The fixed GDAL environment raster-data opens every dataset under (task 6
brief; ``docs/contracts.md`` §17).

``GDAL_ENV`` is titiler's own documented "recommended configuration for
dynamic tiling" (titiler docs, ``docs/src/advanced/performance_tuning.md`` /
the AWS deployment ``config.py`` defaults), confirmed against the installed
``titiler.core==2.5.0`` docs via Context7 rather than assumed from memory:
merge adjacent HTTP range requests, skip directory listings on open (the
single biggest GET/LIST-count win for a cloud-hosted COG/Zarr store), cap
GDAL's own block cache, and prefer HTTP/2 + multiplexing against CloudFront.

Deliberately **not** present: any ``AWS_*`` credential variable. Every
raster record's ``read_url`` (``docs/contracts.md`` §18's ``"u"`` key) is a
plain HTTPS URL this process reads with no S3 API and no credentials of its
own -- ``test_the_gdal_environment_contains_no_credential_key`` is this
module's whole job statement, not an afterthought.
"""

from __future__ import annotations

from types import MappingProxyType

#: Fixed, never extended at runtime: ``create_app`` passes this dict
#: verbatim to ``rasterio.Env(**GDAL_ENV)`` around every dataset open and
#: read, COG and Zarr alike. A ``MappingProxyType`` so nothing downstream
#: can mutate the module-level dict in place.
GDAL_ENV = MappingProxyType(
    {
        # The single biggest win for a cloud-hosted COG/Zarr store: skip
        # the GET/LIST GDAL would otherwise issue to list the "directory"
        # an HTTPS URL appears to live in before opening it.
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        # Merge adjacent byte-range GET requests into one.
        "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
        # Only COG/Zarr-shaped URLs are ever opened; narrowing the
        # extensions VSI curl will treat as raster-openable costs nothing
        # here and matches titiler's own recommended default.
        #
        # KEEP IN STEP WITH infra/lib/raster-data-stack.ts: that stack sets
        # this same key as a Lambda-process-level environment variable
        # (rasterDataEnvironment's own "KEEP IN STEP" comment), as a floor
        # for any GDAL call made outside this module's
        # `rasterio.Env(**GDAL_ENV)` wrap. The two values must match
        # exactly, including the uppercase `.TIF` entry.
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.TIF,.tiff",
        # GDAL's own block cache, in MB. An actual int, not a numeric
        # string: confirmed locally that rasterio.Env's config setter
        # rejects a string here with "TypeError: an integer is required"
        # even though every other numeric-looking GDAL option above takes
        # a string fine -- GDAL_CACHEMAX alone is special-cased.
        "GDAL_CACHEMAX": 200,
        # Per-file-handle VSI cache, bytes.
        "VSI_CACHE": "TRUE",
        "VSI_CACHE_SIZE": "5000000",
        # Both only matter against an HTTP/2-capable origin (CloudFront
        # is); harmless no-ops otherwise.
        "GDAL_HTTP_MULTIPLEX": "YES",
        "GDAL_HTTP_VERSION": "2",
    }
)

#: Names that would be a credential leak if ``GDAL_ENV`` ever grew one --
#: this app reads every dataset over plain HTTPS, never the S3 API, so none
#: of GDAL's own ``AWS_*``/``GS_*``/``AZURE_*`` configuration options belong
#: here at all. ``test_the_gdal_environment_contains_no_credential_key``
#: checks every key against this, not just a literal ``AWS_`` prefix match,
#: so a differently-cased or differently-prefixed addition still trips it.
CREDENTIAL_KEY_MARKERS = ("AWS_", "GS_", "AZURE_", "OSS_", "SWIFT_", "GDAL_HTTP_BEARER")
