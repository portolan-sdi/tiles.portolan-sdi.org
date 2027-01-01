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
scene archive). Run against a whole collection whose partition key it
cannot see, the quarterly mosaics look like one plain spatial mosaic and
the quarters are never discovered; run against one that DOES carry the
key -- the hive glob, where DuckDB derives it -- ``classify`` groups by
it and asks the same per-partition question of each partition at once. A
key under any other ``partition:strategy`` is not a step axis at all
(``step_partition_keys``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import duckdb

from . import ids
from . import rasters as rasters_mod
from .mosaics import (
    TEMPORAL_COLUMNS,
    _connect,
    _named_steps,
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
    "step_url_overrides",
]


class Shape(StrEnum):
    """What a collection (or one partition of it) looks like in time.

    - ``PLAIN`` -- no time axis this service can serve. Today's
      behaviour: one first-wins spatial mosaic, or one collection-level
      raster.
    - ``SERIES`` -- one footprint, many timestamps: a time series of
      single rasters (``openlandmap``'s LST). One item per step, no
      quadkey index needed.
    - ``STEPPED`` -- many footprints at one timestamp PER PARTITION,
      under a partition key: each partition is a step, and the items
      within it are a spatial mosaic (the Sentinel-2 quarterly mosaics
      -- both axes). A whole-collection glob of such partitions is this
      shape too, however many timestamps the table holds in total.
    - ``SCENES`` -- many footprints AND many timestamps INSIDE ONE
      partition, under a partition key: a scene archive. Neither a
      mosaic nor a series; reported so the caller can decline it, which
      is the design's stated non-goal.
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


def _temporal_dimension(collection_original: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The first ``cube:dimensions`` entry of ``type: "temporal"``, or
    ``None``.

    One home for "which dimension is THE time axis", because two readers
    need the same answer about the same dimension: ``declared_shape``
    reads its presence, and ``step_url_overrides`` reads its ``values``.
    First-wins is the rule, and a collection declaring two temporal
    dimensions is not a shape this service can serve anyway.
    """
    dimensions = collection_original.get("cube:dimensions")
    if not isinstance(dimensions, Mapping):
        return None
    for dimension in dimensions.values():
        if isinstance(dimension, Mapping) and dimension.get("type") == "temporal":
            return dimension
    return None


def step_url_overrides(
    items_url: str, collection_original: Mapping[str, Any]
) -> tuple[dict[str, str] | None, list[str]]:
    """``({label: that step's own items URL}, warnings)`` for a catalog
    whose partitions are SEPARATE FILES, or ``(None, warnings)`` when
    that shape does not apply (ruling R9).

    **The case this exists for.** The headline Sentinel-2 quarterly
    catalog declares ONE partition's parquet as its mirror
    (``.../quarter=2025.Q4/items.parquet``) and the ``quarter`` column
    exists only as that hive directory NAME. ``mosaics.step_labels``
    therefore finds one label or none, every
    ``mosaic_for(step=..., step_column=...)`` has no column to filter on,
    and the record falls through -- safely but inertly -- to a plain
    single-quarter mosaic. Multiple quarters need per-step URLs, and
    nothing here can list a remote prefix.

    **The mechanism, in two halves.**

    1. The mirror URL's own ``<key>=<label>`` path segment names the step
       the mirror holds, where ``<key>`` is the step axis
       (``step_partition_keys``' first answer -- the same one home of "a
       temporal partition key, and only a temporal one" that the step
       BUILDER reads). Without a declaration that is the whole axis: one
       label, which the single-step rule keeps PLAIN, exactly as today.
    2. A ``cube:dimensions`` temporal dimension whose ``values``
       enumerate the partition's own labels EXTENDS the axis: each value's
       items URL is the mirror URL with that one path segment
       substituted. No globbing, no listing, no new dependency -- and no
       claim that any of those URLs exists, which is settled where each
       step is built (a value naming a quarter that does not exist yet
       404s and drops out of the axis there). Only the NEWEST
       ``rasters.MAX_STEPS_PER_RASTER`` declared values are considered at
       all, and the cap is applied before anything is validated or built:
       a collection document may be 64 MiB, and the rest of the
       declaration names steps nothing would serve.

    Order is the declaration's own, because nothing here can order labels
    by time without opening every partition -- and it is load-bearing,
    since the LAST label is ``default_step``. A declaration out of
    ascending order is WARNED about and kept as written, never reordered:
    ascending lexicographic order is chronological for every hive label
    scheme in play, so a mismatch is near-certainly a publisher error,
    but rewriting a publisher's own statement of their axis would be
    guessing. The mirror's own label, when the declaration omits it, is
    INSERTED at its sorted position among the declared labels rather than
    appended, with a warning of its own: it is the one step we know
    exists, and appending a label older than the declaration would make
    it ``default_step`` -- the step every request with no step segment
    serves.

    A mirror whose own ``<key>=`` segment is not a legal label -- the
    real GLOB shape, ``.../quarter=*/items.parquet`` -- answers ``None``
    SILENTLY. That mirror carries the partition key as a column for every
    partition at once, so ``mosaics.step_labels`` serves its steps; a
    warning here would announce a failure on a collection whose
    partitions are served perfectly.

    **Nothing derived here can leave the mirror's host.** A label is
    substituted into one PATH segment of ``urlsplit``'s own parse, and
    only after ``ids.is_valid_segment`` has passed it -- whose character
    class (``A-Za-z0-9._~:-``) holds no ``/``, no ``%``, no ``..`` and no
    ``@``. So a derived URL's scheme and authority are the mirror's,
    character for character, and ``denied_hosts``/``allowed_hosts`` reach
    the same verdict on it as on the mirror. A label that is not a legal
    segment is warned about and dropped -- it is published in a URL and a
    WMTS ``<Value>``, and renaming it would name a step the publisher's
    data does not have (``mosaics.step_labels`` refuses one for the same
    reason).
    """
    keys = step_partition_keys(collection_original)
    if not keys:
        return None, []
    key = keys[0]
    split = urlsplit(items_url)
    segments = split.path.split("/")
    prefix = f"{key}="
    at = [index for index, segment in enumerate(segments) if segment.startswith(prefix)]
    if not at:
        return None, []
    if len(at) > 1:
        return None, [
            f"steps for {items_url!r}: its path names the partition key {key!r} "
            f"{len(at)} times, so no one segment of it identifies the partition this "
            "mirror holds and no per-file step axis is derived from its path"
        ]
    index = at[0]
    own = segments[index][len(prefix) :]
    if not ids.is_valid_segment(own):
        # SILENTLY, and that silence is the point (review of R9, minor 1).
        # The real Sentinel-2 GLOB mirror is ``.../quarter=*/
        # items.parquet``: its own "partition value" is ``*``, which is no
        # label -- but that mirror carries the ``quarter`` column for
        # every partition at once, so the column path serves its steps:
        # ``classify`` reads that column to judge the table per partition
        # (and so answers STEPPED rather than SCENES), and
        # ``mosaics.step_labels`` takes the labels from it. Warning here
        # would print "its partitions are not served as steps" on every
        # run of a collection whose partitions ARE served as steps.
        # Falling through is designed behaviour, not a failure.
        return None, []

    def url_for(label: str) -> str:
        path = list(segments)
        path[index] = prefix + label
        return urlunsplit(split._replace(path="/".join(path)))

    warnings: list[str] = []
    declared = _temporal_dimension(collection_original) or {}
    values = declared.get("values")
    labels: list[str] = []
    # A set beside the list: membership in a list is a scan of everything
    # kept so far, which is quadratic in the length of a
    # publisher-supplied declaration.
    seen: set[str] = set()
    if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
        # Two reasons a declared value is dropped, reported separately
        # (review finding M6): a JSON number -- ``"values": [2020, 2021]``,
        # which a publisher writes naturally and which ``is_valid_segment``
        # refuses for being a non-string, not for its characters -- is a
        # different mistake from a string with an illegal character in it,
        # and one warning for both read as though ``2020`` were an illegal
        # URL segment. Both are still DROPPED: a step label is matched
        # against the partition's own label strings, and coercing ``2020``
        # to ``"2020"`` would be guessing at how the publisher spelled it
        # (``2020`` vs ``2020.0`` vs ``year=2020``).
        # Capped BEFORE anything is validated or built. A collection
        # document may be 64 MiB (``textio.MAX_TEXT_BYTES``), so
        # ``values`` is as long as the publisher made it, and every
        # entry past the cap is work spent on a step that
        # ``manifest._capped_steps`` would drop anyway: the axis serves
        # the NEWEST ``MAX_STEPS_PER_RASTER`` labels, which in the
        # declaration's own order is its tail. Read per run at this call
        # site, never bound at import (``manifest._capped_steps``' rule).
        cap = rasters_mod.MAX_STEPS_PER_RASTER
        declared_count = len(values)
        considered: Sequence[Any] = values
        if declared_count > cap:
            warnings.append(
                f"steps for {items_url!r}: {declared_count} declared step value(s) "
                f"exceeds MAX_STEPS_PER_RASTER ({cap}); the {cap} newest declared "
                f"value(s) are served and the {declared_count - cap} older one(s) are "
                "not"
            )
            considered = values[-cap:]
        non_strings: list[Any] = []
        dropped: list[str] = []
        for value in considered:
            if not isinstance(value, str):
                non_strings.append(value)
                continue
            if not ids.is_valid_segment(value):
                dropped.append(value)
                continue
            if value not in seen:
                seen.add(value)
                labels.append(value)
        if non_strings:
            warnings.append(
                f"steps for {items_url!r}: {len(non_strings)} declared step value(s) "
                f"({_named_steps(non_strings)}) are not strings (JSON "
                "numbers?) -- step labels must be the partition's own label strings, so "
                "these are not served as steps"
            )
        if dropped:
            warnings.append(
                f"steps for {items_url!r}: declared step label(s) "
                f"{_named_steps(dropped)} are not "
                "legal URL segments and are not served as steps"
            )
    if own not in seen:
        # IN SORTED POSITION, not appended. The last label is
        # ``default_step`` -- the step every request with no step segment
        # serves -- so appending the mirror's own label made a mirror
        # holding an OLDER quarter than the declaration the default for
        # the whole record, and ``manifest._capped_steps``, which keeps
        # the tail, would then protect the wrong end of the axis. Its
        # position among the declared labels is computable without
        # opening a partition for the same reason the order warning below
        # is worth printing: ascending lexicographic order IS
        # chronological for every hive label scheme in play. This inserts
        # the one label we KNOW exists; the declared labels themselves
        # are still never reordered.
        position = sum(1 for label in labels if label < own)
        if labels:
            warnings.append(
                f"steps for {items_url!r}: its own partition {own!r} is not among the "
                f"{len(labels)} declared step label(s), and is served as step "
                f"{position + 1} of {len(labels) + 1}"
            )
        labels.insert(position, own)
    # Warn, never reorder (ruling on review of R9, minor 2). Ascending
    # lexicographic order IS chronological for every hive label scheme in
    # play (``2025.Q4``, ``2025-10``, ``2025``), so a declaration out of
    # that order is near-certainly a publisher error -- and it decides
    # ``default_step``, the step every request with no step segment gets.
    # Reordering is still refused: the declaration is the publisher's own
    # statement of their axis, and a service that silently rewrote it
    # would be guessing at a chronology it cannot read without opening
    # every partition.
    if labels != sorted(labels):
        # Named by the collection's own declared id as well as its mirror:
        # this one is a flaw in the publisher's METADATA, which they fix
        # in the collection document, not in the table the URL points at.
        declared_id = collection_original.get("id")
        named = f" of collection {declared_id!r}" if isinstance(declared_id, str) else ""
        warnings.append(
            f"steps for {items_url!r}{named}: the declared step label(s) are not in ascending "
            f"order ({_named_steps(labels)}), so the newest step this service "
            f"serves by default is {labels[-1]!r} -- the declaration's own order is kept "
            "and nothing is reordered"
        )
    return {label: url_for(label) for label in labels}, warnings


def declared_shape(collection_original: Mapping[str, Any]) -> Shape | None:
    """The shape the collection DECLARES with ``cube:dimensions``, or
    ``None`` when it declares no temporal dimension.

    A declared temporal axis over a TEMPORALLY partitioned collection is
    ``STEPPED`` -- those partitions are its steps -- and otherwise is
    ``SERIES`` (see ``step_partition_keys`` for why a spatial partition
    key must not be read as a step axis). The subfields a good
    declaration also carries (``step``, ``count``, ``values``,
    ``sampling``) are read downstream where labels are derived
    (``step_url_overrides`` reads ``values``), not here: the presence of
    the dimension is what settles the shape.
    """
    if _temporal_dimension(collection_original) is None:
        return None
    return Shape.STEPPED if step_partition_keys(collection_original) else Shape.SERIES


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

    **Many timestamps is judged PER PARTITION whenever it can be.** The
    step axis is a column of the mirror exactly when the mirror is the
    whole-collection glob (``.../quarter=*/items.parquet``, where DuckDB
    derives the hive key), and then the same scan also counts the
    partitions and the distinct ``(partition, timestamp)`` pairs: equal
    counts mean every partition holds exactly one timestamp -- a step
    each -- and only a partition spanning MORE than one timestamp is a
    scene archive. Judged as a whole instead, a glob of quarterly
    mosaics reads as many footprints at many timestamps and is declined
    outright, which is worse than the plain mosaic the same collection
    got before steps existed. When the key is NOT a column of this table
    (one partition's own parquet, where the key is usually neither stored
    nor in the path), the whole table IS the one partition, so the
    whole-table counts answer the same question.

    The rules, in order:

    1. no temporal column present -> ``PLAIN``
    2. ``step_partition_keys`` and ``bbox > 1`` and the key is a column:
       some partition spans > 1 timestamp -> ``SCENES``, else ``STEPPED``
    3. ``step_partition_keys`` and ``bbox > 1`` and the key is not a
       column: ``time > 1`` -> ``SCENES``, else ``STEPPED``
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
    key = keys[0] if keys else None
    url_literal = _quoted_literal(items_url)
    try:
        connection = _connect(items_url)
        # One footer probe for both questions: which timestamp columns the
        # mirror has, and whether the step axis is a COLUMN of it (a
        # whole-collection glob, where DuckDB derives the hive key).
        wanted = TEMPORAL_COLUMNS
        if key is not None and key not in TEMPORAL_COLUMNS:
            wanted = (*TEMPORAL_COLUMNS, key)
        found = _present_columns(connection, url_literal, wanted)
        present = tuple(name for name in found if name in TEMPORAL_COLUMNS)
        step_column = key if key is not None and key in found else None
        selects = ["count(*)"]
        if present:
            coalesced = ", ".join(_quoted_ident(name) for name in present)
            when = f"coalesce({coalesced})"
            selects += [
                "count(DISTINCT (bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax))",
                f"count(DISTINCT CAST({when} AS VARCHAR))",
            ]
            if step_column is not None:
                # The per-partition pair of counts, in the SAME scan: how
                # many partitions the table holds, and how many distinct
                # (partition, timestamp) pairs. Equal means every
                # partition holds exactly one timestamp -- a step each.
                # Both are filtered on both columns being non-NULL so the
                # two counts partition the same rows: a row with no
                # partition value or no timestamp is in no step anyway,
                # and letting it into one count only would read as a
                # partition spanning two dates.
                partition = _quoted_ident(step_column)
                both = f"FILTER (WHERE {partition} IS NOT NULL AND {when} IS NOT NULL)"
                selects += [
                    f"count(DISTINCT CAST({partition} AS VARCHAR)) {both}",
                    f"count(DISTINCT (CAST({partition} AS VARCHAR), "
                    f"CAST({when} AS VARCHAR))) {both}",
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
    distinct_bbox, distinct_time = int(row[1]), int(row[2])
    if keys and distinct_bbox > 1:
        distinct_partitions = int(row[3]) if step_column is not None else 0
        # ``distinct_partitions == 0`` is a column that is PRESENT and
        # holds nothing usable -- every value NULL, or every row missing
        # a timestamp. There are no partitions to judge one at a time, so
        # the per-partition rule would be comparing 0 against 0 and
        # calling every such table a step; the whole-table rule below is
        # the honest answer for a table whose partition column tells us
        # nothing.
        if step_column is not None and distinct_partitions > 0:
            distinct_pairs = int(row[4])
            return (Shape.SCENES if distinct_pairs > distinct_partitions else Shape.STEPPED), []
        return (Shape.SCENES if distinct_time > 1 else Shape.STEPPED), []
    if distinct_time <= 1:
        return Shape.PLAIN, []
    if distinct_bbox == 1:
        return Shape.SERIES, []
    return Shape.PLAIN, []
