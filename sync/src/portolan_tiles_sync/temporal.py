"""What TIME SHAPE a raster collection has -- the single home of the
classification rules for temporal raster support
(``docs/superpowers/specs/2026-12-30-temporal-raster-support-design.md``).

Everything downstream (the stepped and series mosaics in ``mosaics``, the
record fields in ``manifest``, the TileJSON and WMTS dimensions) asks
``classify`` and branches on its ``Shape``; nothing else re-derives it.

**Two sources, declaration first.** A collection may DECLARE a time axis
with the STAC datacube extension's ``cube:dimensions`` (``type:
"temporal"``), and a declaration is authoritative: ``classify`` returns on
it and issues no SQL at all. Nothing in the registry declares one today,
which is why inference exists -- a publisher takes zero action to be
classified correctly, and the declaration is the override for when
inference is wrong.

**Per partition, not per collection.** ``items_url`` is ONE partition's
item table when the collection is partitioned. This is the distinction
the ``s2-stac-geoparquet`` case forced, and it is the whole reason
``partition:keys`` alone cannot decide anything: a quarterly-mosaic
partition and a scene-archive partition both declare
``partition:strategy: temporal``, and what separates them is what is
inside ONE partition -- 29,738 footprints at a single timestamp (a step)
versus a year of overlapping acquisitions at millions of timestamps (a
scene archive). Run against a whole collection instead, the quarterly
mosaics look like one plain spatial mosaic and the quarters are never
discovered. A key under any other ``partition:strategy`` is not a step
axis at all (``step_partition_keys``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any

import duckdb

from .mosaics import (
    TEMPORAL_COLUMNS,
    _connect,
    _present_columns,
    _quoted_ident,
    _quoted_literal,
)

logger = logging.getLogger(__name__)

#: Re-exported from ``mosaics``, which defines it beside the step-label
#: and series SQL that also reads it. This module owns the classification
#: RULES and imports ``mosaics``, so the column list cannot live here
#: without a cycle. ``temporal.TEMPORAL_COLUMNS`` stays the name every
#: reader already uses.
__all__ = [
    "TEMPORAL_COLUMNS",
    "Shape",
    "classify",
    "declared_shape",
    "partition_keys",
    "step_partition_keys",
]


class Shape(StrEnum):
    """What a collection (or one partition of it) looks like in time.

    - ``PLAIN`` -- no time axis this service can serve. Today's
      behaviour: one first-wins spatial mosaic, or one collection-level
      raster.
    - ``SERIES`` -- one footprint, many timestamps: a time series of
      single rasters (``openlandmap``'s LST). One item per step, no
      quadkey index needed.
    - ``STEPPED`` -- many footprints at one timestamp, under a partition
      key: each partition is a step, and the items within it are a
      spatial mosaic (the Sentinel-2 quarterly mosaics -- both axes).
    - ``SCENES`` -- many footprints AND many timestamps under a partition
      key: a scene archive. Neither a mosaic nor a series; reported so
      the caller can decline it, which is the design's stated non-goal.
    """

    PLAIN = "plain"
    SERIES = "series"
    STEPPED = "stepped"
    SCENES = "scenes"


def partition_keys(collection_original: Mapping[str, Any]) -> list[str]:
    """The ``partition:keys`` names the collection declares, ``[]`` when
    it declares none.

    Both spellings are accepted because both are in the wild: the
    reference catalogs write a list of objects (``[{"name":
    "quarter"}]``), and a bare list of strings is the obvious shorthand a
    publisher reaches for. An entry with no usable name is skipped rather
    than failing the collection -- publisher metadata, so malformed is a
    case, not an error.
    """
    declared = collection_original.get("partition:keys")
    if not isinstance(declared, Sequence) or isinstance(declared, (str, bytes)):
        return []
    names: list[str] = []
    for entry in declared:
        name = entry.get("name") if isinstance(entry, Mapping) else entry
        if isinstance(name, str) and name:
            names.append(name)
    return names


def step_partition_keys(collection_original: Mapping[str, Any]) -> list[str]:
    """The partition keys whose values can be STEPS -- the declared
    ``partition:keys``, but only when ``partition:strategy`` is
    ``"temporal"``.

    The strategy check is the whole of it, and it is load-bearing: both
    reference catalogs declare ``partition:strategy: "temporal"``, while
    a SPATIALLY partitioned plain collection (``partition:keys:
    [{"name": "zone"}]``, many footprints, one timestamp) is exactly the
    shape one STEPPED partition has. Without the check that collection's
    zones would be served as time steps -- a plain mosaic silently given
    a fabricated time axis, which is the failure class this design exists
    to remove. ``partition_keys`` itself stays honest and reports what
    the collection declares whatever the strategy; the gate lives here,
    where a shape is decided.

    PUBLIC because the rule has exactly one home and the step BUILDER
    needs it too (``manifest._build_mosaics``): the column
    ``mosaics.mosaic_for(step=..., step_column=...)`` filters on is this
    function's first answer, and a caller re-deriving "a temporal
    partition key, and only a temporal one" from ``partition_keys`` would
    be the second copy of the very check this docstring calls
    load-bearing.
    """
    if collection_original.get("partition:strategy") != "temporal":
        return []
    return partition_keys(collection_original)


def declared_shape(collection_original: Mapping[str, Any]) -> Shape | None:
    """The shape the collection DECLARES with ``cube:dimensions``, or
    ``None`` when it declares no temporal dimension.

    A declared temporal axis over a TEMPORALLY partitioned collection is
    ``STEPPED`` -- those partitions are its steps -- and otherwise is
    ``SERIES`` (see ``step_partition_keys`` for why a spatial partition
    key must not be read as a step axis). The subfields a good
    declaration also carries (``step``, ``count``, ``values``,
    ``sampling``) are read downstream where labels are derived, not here:
    the presence of the dimension is what settles the shape.
    """
    dimensions = collection_original.get("cube:dimensions")
    if not isinstance(dimensions, Mapping):
        return None
    for dimension in dimensions.values():
        if isinstance(dimension, Mapping) and dimension.get("type") == "temporal":
            return Shape.STEPPED if step_partition_keys(collection_original) else Shape.SERIES
    return None


def classify(items_url: str, collection_original: Mapping[str, Any]) -> tuple[Shape, list[str]]:
    """``(shape, warnings)`` for the item table at ``items_url`` -- one
    partition's table when the collection is partitioned.

    The declaration is consulted FIRST and short-circuits: when
    ``declared_shape`` answers, that answer is returned and no SQL is
    issued at all. Inference runs only when nothing is declared.

    Inference is ONE aggregate -- a column-presence probe (``LIMIT 0``,
    footer only) and then a single ``count``/``count(DISTINCT ...)`` row
    over the mirror. Timestamps are aggregated as ``CAST(... AS
    VARCHAR)``: DuckDB raises ``ModuleNotFoundError: pytz`` on a raw
    timestamp aggregate in this environment, and distinctness over the
    rendered string is the same partition of the rows.

    The rules, in order:

    1. no temporal column present -> ``PLAIN``
    2. ``step_partition_keys`` and ``bbox > 1`` and ``time > 1`` ->
       ``SCENES``
    3. ``step_partition_keys`` and ``bbox > 1`` -> ``STEPPED``
    4. ``time <= 1`` -> ``PLAIN``
    5. ``bbox == 1`` -> ``SERIES``
    6. otherwise -> ``PLAIN``

    Rules 2 and 3 are tried BEFORE the single-timestamp rule, and that
    order is the point: a single timestamp over many footprints is
    precisely what one STEPPED partition holds, so a collection with a
    temporal partition key reads it as a step while the same table
    without one reads as the plain mosaic it is today. (The plan's own
    table listed ``time <= 1 -> PLAIN`` first, which would have made
    ``STEPPED`` unreachable and contradicted the plan's own stepped
    test.) Both rules key off ``step_partition_keys``, not
    ``partition_keys``, so a SPATIAL partition key is never read as a
    step axis.

    A ``STEPPED`` verdict is reached on whatever table it was given;
    which partitions actually become steps is confirmed when the stepped
    mosaics are built.

    Failure is this function's own ``PLAIN`` plus a warning, never an
    exception, for the reason ``mosaics.count_items`` documents at
    length: this runs inside the mosaic scan pool with no guard around
    the worker, so a third-party mirror that cannot be read must cost its
    own collection its time axis and nothing more.
    """
    declared = declared_shape(collection_original)
    if declared is not None:
        return declared, []

    keys = step_partition_keys(collection_original)
    url_literal = _quoted_literal(items_url)
    try:
        connection = _connect(items_url)
        present = _present_columns(connection, url_literal, TEMPORAL_COLUMNS)
        selects = ["count(*)"]
        if present:
            coalesced = ", ".join(_quoted_ident(name) for name in present)
            selects += [
                "count(DISTINCT (bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax))",
                f"count(DISTINCT CAST(coalesce({coalesced}) AS VARCHAR))",
            ]
        row = connection.execute(
            f"SELECT {', '.join(selects)} FROM read_parquet({url_literal})"
        ).fetchone()
    except duckdb.Error as exc:
        return Shape.PLAIN, [f"temporal: could not classify {items_url!r}: {exc}"]
    except Exception as exc:  # noqa: BLE001 - see the docstring: no guard in the pool.
        logger.exception("unexpected error classifying %s", items_url)
        return Shape.PLAIN, [
            f"temporal: could not classify {items_url!r}: unexpected "
            f"{type(exc).__name__} while reading it"
        ]

    if not present:
        return Shape.PLAIN, []
    _, distinct_bbox, distinct_time = (int(value) for value in row)
    if keys and distinct_bbox > 1:
        return (Shape.SCENES if distinct_time > 1 else Shape.STEPPED), []
    if distinct_time <= 1:
        return Shape.PLAIN, []
    if distinct_bbox == 1:
        return Shape.SERIES, []
    return Shape.PLAIN, []
