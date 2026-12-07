"""The raster preset ladder (task-4 brief, ``docs/contracts.md`` §18).

Pure logic only, like ``ids.py`` and ``rasters.py``: no network I/O, and
(``tests/test_siteio.py``'s repo-wide architecture test) no local-
filesystem write either -- ``from_classes_sidecar`` takes already-read
rows rather than the sidecar's raw bytes for exactly that reason; see its
own docstring. Given
a raster record's inputs -- the STAC ``original`` document (the raw
``Mapping`` ``crawl.py`` keeps, not the parsed ``models.Collection``), a
``probe.CogProbe``/``probe.ZarrProbe`` result, and an admin override -- this
module derives the set of named render presets a raster record gets,
exactly as ``portolan-browser/src/utils/renders.js`` derives them for the
browser's own deck.gl rendering (ported here, comment-for-comment where the
logic matches, copied rather than imported so the two deployables never
share a runtime dependency).

The ladder, in order (§18): ``override`` (admin, wins over everything) ->
``renders`` (STAC ``renders`` extension) -> ``classes``
(``classification:classes`` on the asset's first band) -> ``classes_sidecar``
(a ``*.classes.parquet`` metadata asset) -> ``rgb`` (a 3- or 4-band 8-bit
asset) -> ``statistics`` (a single band with ``raster:bands``/``bands``
statistics). The first rung that yields at least one preset wins; nothing
below it is tried. ``presets_for`` is the COG-shaped entry point;
``zarr_presets_for`` is the Zarr-shaped one -- it additionally has to decide
whether a preset can pin enough of a variable's non-spatial dimensions
(``sel``, e.g. ``time``/``band``) to be renderable at all, since Zarr has no
``bidx`` to fall back on.

Every rung drops a preset id outside the ``PRESET_ID_RE`` grammar or inside
``RESERVED_PRESET_IDS`` with a logged warning rather than failing the whole
record (contracts.md §8's one-item-costs-only-itself rule, applied to
presets); ``presets_for``/``zarr_presets_for`` additionally truncate to
``MAX_PRESETS_PER_RASTER`` deterministically (sorted by preset id) when a
rung yields more than that.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .probe import CogProbe, ZarrProbe

logger = logging.getLogger(__name__)

#: contracts.md §1 "Preset and asset-key grammar (phase 3)": the same
#: character class the edge's ``SEG_RE`` allows, so a preset id is always
#: one legal path segment.
PRESET_ID_RE = re.compile(r"^[A-Za-z0-9._~:@-]{1,64}$")

#: task-4 controller ruling: a preset id that collides with a reserved
#: ``/raster/...`` route segment (``.../{preset}/tilejson.json`` is caught
#: by the ``*.json`` cache behaviour, and ``.../info`` is the suffixless
#: dataset-level route, contracts.md §2) would make the preset
#: unreachable or ambiguous; both are dropped with a warning rather than
#: served. Note this is narrower than contracts.md §1's "the reserved
#: preset id is ``default``" -- that sentence names ``default`` as the
#: *canonical* id the statistics rung uses (§18 point 6 literally produces
#: a preset named ``default``), not a forbidden one, so it is not in this
#: set.
RESERVED_PRESET_IDS = frozenset({"tilejson", "info"})

#: task-4 brief / contracts.md §6's per-record budget shape, applied to
#: presets: a cap on count, truncated deterministically rather than left
#: to whatever order a dict iterates in.
MAX_PRESETS_PER_RASTER = 24

#: contracts.md §18, "The preset ladder, in order", as amended by the
#: classes-sidecar rung (fix round 1, M2): six rungs, ``classes_sidecar``
#: running fourth, immediately after ``classes``.
LADDER = ("override", "renders", "classes", "classes_sidecar", "rgb", "statistics")

#: Render-extension fields a preset carries through unchanged (task-4
#: brief). ``sel`` is not in this list: it is a Zarr-only concept the STAC
#: render extension itself does not define, so it is only ever set by
#: ``from_override`` for a Zarr preset (``zarr_presets_for``).
_PASSTHROUGH_FIELDS = ("bidx", "rescale", "colormap", "colormap_name", "nodata", "resampling")
_OVERRIDE_FIELDS = (*_PASSTHROUGH_FIELDS, "sel")

#: portolan-browser's ``TRANSPARENT_CLASS_NAMES`` (renders.js), normalized
#: (spaces/dashes/underscores stripped) so ``"No Data"`` and ``"no-data"``
#: both match.
_TRANSPARENT_CLASS_NAMES = frozenset({"background", "nodata"})

#: The classification extension's ``color_hint``: 6 hex digits, RRGGBB, no
#: leading ``#`` (renders.js ``COLOR_HINT``).
_COLOR_HINT_RE = re.compile(r"^[0-9a-fA-F]{6}$")

#: contracts.md §18 rung 5/task-4 brief: a 3- or 4-band 8-bit dataset.
_RGB_DTYPE = "uint8"
_RGB_BAND_COUNTS = (3, 4)

#: contracts.md §18 rung 4: the sidecar's standardized column names
#: (``rasters.SIDECAR_COLUMNS``), reused here rather than duplicated.


def _normalize_name(name: object) -> str:
    return str(name or "").lower().replace(" ", "").replace("-", "").replace("_", "")


@dataclass(frozen=True, slots=True)
class Preset:
    """One render preset (contracts.md §18's compact-preset fields, pre-
    compaction). ``title`` is display-only (full.json/the catalog page) and
    does not survive into the compact ``manifest/raster.json`` form -- a
    later task's job, not this module's."""

    bidx: list[int] | None = None
    rescale: list[list[float]] | None = None
    colormap: Mapping[str, Any] | list[Any] | None = None
    colormap_name: str | None = None
    nodata: Any = None
    resampling: str | None = None
    #: The Zarr ``time``/``band`` pin dict (``None`` for a COG preset).
    sel: Mapping[str, Any] | None = None
    title: str | None = None


def _accept_preset_id(preset_id: object, *, rung: str) -> bool:
    """Whether ``preset_id`` may be used, logging why not when it can't be
    (contracts.md §1's grammar, and the task-4 reserved-id ruling)."""
    if not isinstance(preset_id, str) or not PRESET_ID_RE.match(preset_id):
        logger.warning(
            "%s: preset id %r is outside the preset-id grammar; dropped", rung, preset_id
        )
        return False
    if preset_id in RESERVED_PRESET_IDS:
        logger.warning("%s: preset id %r is reserved; dropped", rung, preset_id)
        return False
    return True


def _asset_entry(original: Mapping[str, Any], asset_key: str | None) -> Mapping[str, Any] | None:
    """``original["assets"][asset_key]``, or the collection's sole asset
    when ``asset_key`` is omitted and there is exactly one (crawl.py reads
    a raster record's assets from this same top-level ``assets`` mapping)."""
    assets = original.get("assets")
    if not isinstance(assets, Mapping):
        return None
    if asset_key is not None:
        entry = assets.get(asset_key)
        return entry if isinstance(entry, Mapping) else None
    if len(assets) == 1:
        (entry,) = assets.values()
        return entry if isinstance(entry, Mapping) else None
    return None


def _asset_bands(asset: Mapping[str, Any] | None) -> list[Any]:
    """An asset's band metadata: ``bands`` (STAC 1.1) if non-empty, else
    ``raster:bands`` (raster extension 1.x) -- renders.js ``assetBands``."""
    if not isinstance(asset, Mapping):
        return []
    bands = asset.get("bands")
    if isinstance(bands, list) and bands:
        return bands
    raster_bands = asset.get("raster:bands")
    return raster_bands if isinstance(raster_bands, list) else []


def _classification_classes(asset: Mapping[str, Any] | None) -> list[Any]:
    """``classification:classes`` on the asset's first band, or on the
    asset itself (renders.js ``classificationClasses``)."""
    bands = _asset_bands(asset)
    classes: Any = None
    if bands and isinstance(bands[0], Mapping):
        classes = bands[0].get("classification:classes")
    if not isinstance(classes, list) and isinstance(asset, Mapping):
        classes = asset.get("classification:classes")
    return classes if isinstance(classes, list) else []


def _hint_to_rgb(hint: object) -> list[int] | None:
    if not isinstance(hint, str) or not _COLOR_HINT_RE.match(hint):
        return None
    return [int(hint[0:2], 16), int(hint[2:4], 16), int(hint[4:6], 16)]


def _is_transparent_class(cls: Mapping[str, Any], band_nodata: object) -> bool:
    if cls.get("nodata") is True:
        return True
    if _normalize_name(cls.get("name")) in _TRANSPARENT_CLASS_NAMES:
        return True
    value = cls.get("value")
    return band_nodata is not None and value == band_nodata


# ---------------------------------------------------------------------------
# Rung 1: override (sources/overrides.yaml, admin, wins over everything)
# ---------------------------------------------------------------------------


def from_override(override: Mapping[str, Mapping[str, Any]] | None) -> dict[str, Preset]:
    """``override`` is already the raster record's own ``{preset id:
    preset fields}`` mapping (``sources.RasterOverrideEntry.presets``) --
    an admin entry, so every field is passed through unchanged except the
    grammar/reserved-id check every rung applies."""
    if not isinstance(override, Mapping):
        return {}
    out: dict[str, Preset] = {}
    for preset_id, spec in override.items():
        if not _accept_preset_id(preset_id, rung="override"):
            continue
        if not isinstance(spec, Mapping):
            continue
        fields = {name: spec[name] for name in _OVERRIDE_FIELDS if name in spec}
        title = spec.get("title") if isinstance(spec.get("title"), str) else None
        out[preset_id] = Preset(title=title, **fields)
    return out


# ---------------------------------------------------------------------------
# Rung 2: renders (STAC `renders` extension)
# ---------------------------------------------------------------------------


def from_renders(original: Mapping[str, Any], asset_key: str) -> dict[str, Preset]:
    """One preset per ``renders`` key whose ``assets`` includes
    ``asset_key`` (or which names no assets at all -- a render with no
    ``assets`` applies collection-wide, renders.js ``resolveRenders``'s own
    reading). The key becomes the preset id verbatim (§18 point 2); a key
    outside the grammar, or any render field outside
    ``bidx``/``rescale``/``colormap``/``colormap_name``/``nodata``/
    ``resampling``, is dropped with a warning rather than guessed at."""
    renders = original.get("renders")
    if not isinstance(renders, Mapping):
        return {}
    out: dict[str, Preset] = {}
    for preset_id, render in renders.items():
        if not isinstance(render, Mapping):
            continue
        assets = render.get("assets")
        if isinstance(assets, list) and assets and asset_key not in assets:
            continue
        if not _accept_preset_id(preset_id, rung="renders"):
            continue
        fields: dict[str, Any] = {}
        for name in _PASSTHROUGH_FIELDS:
            if name in render:
                fields[name] = render[name]
        for name in render:
            if name not in (*_PASSTHROUGH_FIELDS, "assets", "title"):
                logger.warning(
                    "renders[%r]: field %r is not in the preset grammar; dropped", preset_id, name
                )
        title = render.get("title") if isinstance(render.get("title"), str) else None
        out[preset_id] = Preset(title=title, **fields)
    return out


# ---------------------------------------------------------------------------
# Rung 3: classes (`classification:classes`)
# ---------------------------------------------------------------------------


def from_classification(original: Mapping[str, Any], asset_key: str) -> dict[str, Preset]:
    """One ``classes`` preset built from the asset's ``classification:
    classes`` colour hints (§18 point 3), ported from renders.js
    ``renderFromClassification``: a class flagged ``nodata: true``, a
    background/nodata-named class, and the band's own nodata value all
    draw transparent; every other class must resolve to a valid
    ``color_hint`` or the whole asset gets no preset from this rung
    (a half-coloured mask is worse than none)."""
    asset = _asset_entry(original, asset_key)
    classes = _classification_classes(asset)
    if not classes:
        return {}
    bands = _asset_bands(asset)
    band_nodata = bands[0].get("nodata") if bands and isinstance(bands[0], Mapping) else None
    colormap: dict[str, list[int]] = {}
    nodata_values: list[Any] = []
    for cls in classes:
        if not isinstance(cls, Mapping) or not isinstance(cls.get("value"), (int, float)):
            return {}
        value = cls["value"]
        if _is_transparent_class(cls, band_nodata):
            nodata_values.append(value)
            continue
        rgb = _hint_to_rgb(cls.get("color_hint"))
        if rgb is None:
            return {}
        colormap[str(value)] = [*rgb, 255]
    if not colormap:
        return {}
    if band_nodata is not None and band_nodata not in nodata_values:
        nodata_values.append(band_nodata)
    return {"classes": Preset(bidx=[1], colormap=colormap, nodata=nodata_values or None)}


# ---------------------------------------------------------------------------
# Rung 4: classes_sidecar (`*.classes.parquet`)
# ---------------------------------------------------------------------------


#: One row of the classes-sidecar query, in column order: value, class
#: name, red, green, blue.
SidecarRow = tuple[Any, Any, int, int, int]


def from_classes_sidecar(rows: Sequence[SidecarRow] | None) -> dict[str, Preset]:
    """One ``classes`` preset built from a ``*.classes.parquet`` sidecar's
    ``Value``/``CLASSNAME``/``Red``/``Green``/``Blue`` columns (§18 point
    4), already read and column-mapped by the caller into ``rows`` --
    ``(value, classname, red, green, blue)`` tuples, ordered by value, as
    Task 3's own sidecar test (``test_classes_sidecar_columns_are_read_
    with_duckdb``) already reads and orders them.

    Deliberately **not** a ``duckdb``/bytes-reading function itself, a
    narrower interface than the task-4 brief's "sidecar bytes arrive as an
    argument": ``duckdb.read_parquet`` cannot read a Parquet file from raw
    bytes or a file-like buffer without either a real file path or the
    optional ``fsspec`` package (neither available here), and
    ``tests/test_siteio.py``'s
    ``test_no_module_other_than_siteio_writes_directly_into_the_output_tree``
    is a repo-wide architecture test banning any local-filesystem write
    (including a scratch temp file) from every module but ``siteio.py`` --
    this one included. Turning the sidecar's bytes into rows therefore has
    to happen in the caller (mirroring ``rasters.sidecar_column_map``'s own
    existing split: that function is pure column-name matching, and only
    its *test* calls ``duckdb`` directly against a real file). Flagged as
    a concern in task-4-report.md rather than invented around.

    Returns ``{}`` (falls through to the next rung) when ``rows`` is empty
    or ``None`` -- "missing sidecar" and "empty/unreadable sidecar" are the
    same outcome from this rung's point of view.
    """
    if not rows:
        return {}
    colormap: dict[str, list[int]] = {}
    nodata_values: list[Any] = []
    for value, classname, red, green, blue in rows:
        if _normalize_name(classname) in _TRANSPARENT_CLASS_NAMES:
            nodata_values.append(value)
            continue
        colormap[str(value)] = [int(red), int(green), int(blue), 255]
    if not colormap:
        return {}
    return {"classes": Preset(bidx=[1], colormap=colormap, nodata=nodata_values or None)}


# ---------------------------------------------------------------------------
# Rung 5: rgb (a 3- or 4-band 8-bit dataset)
# ---------------------------------------------------------------------------


def from_rgb(probe: CogProbe | ZarrProbe) -> dict[str, Preset]:
    """One ``natural`` preset, ``bidx [1, 2, 3]``, for a 3- or 4-band
    8-bit COG (§18 point 5) -- the alpha band of a 4-band asset is never
    read as a fourth tile band, same as renders.js's own RGB inference."""
    if (
        isinstance(probe, CogProbe)
        and probe.dtype == _RGB_DTYPE
        and probe.band_count in _RGB_BAND_COUNTS
    ):
        return {"natural": Preset(bidx=[1, 2, 3])}
    return {}


# ---------------------------------------------------------------------------
# Rung 6: statistics (a single band with `statistics`)
# ---------------------------------------------------------------------------


def from_statistics(
    original: Mapping[str, Any], probe: CogProbe | ZarrProbe, asset_key: str | None = None
) -> dict[str, Preset]:
    """One ``default`` preset, ``colormap_name: viridis`` and ``rescale``
    from the asset's first band's ``statistics.minimum``/``maximum`` (§18
    point 6), for a single-band COG only."""
    if not isinstance(probe, CogProbe) or probe.band_count != 1:
        return {}
    asset = _asset_entry(original, asset_key)
    bands = _asset_bands(asset)
    if not bands or not isinstance(bands[0], Mapping):
        return {}
    stats = bands[0].get("statistics")
    if not isinstance(stats, Mapping):
        return {}
    minimum, maximum = stats.get("minimum"), stats.get("maximum")
    if not isinstance(minimum, (int, float)) or not isinstance(maximum, (int, float)):
        return {}
    if isinstance(minimum, bool) or isinstance(maximum, bool) or maximum <= minimum:
        return {}
    return {"default": Preset(colormap_name="viridis", rescale=[[minimum, maximum]])}


# ---------------------------------------------------------------------------
# Ladder assembly, truncation, and the COG entry point
# ---------------------------------------------------------------------------


def _finalize(
    presets: dict[str, Preset], *, reasons: list[str]
) -> tuple[dict[str, Preset], list[str]]:
    """Deterministic truncation to ``MAX_PRESETS_PER_RASTER`` (sorted by
    preset id, so the kept set never depends on dict/iteration order)."""
    if len(presets) > MAX_PRESETS_PER_RASTER:
        keep_ids = sorted(presets)[:MAX_PRESETS_PER_RASTER]
        dropped = sorted(set(presets) - set(keep_ids))
        reasons.append(
            f"truncated to {MAX_PRESETS_PER_RASTER} presets "
            f"(dropped {len(dropped)}: {', '.join(dropped)})"
        )
        presets = {preset_id: presets[preset_id] for preset_id in keep_ids}
    return presets, reasons


def _missing_field_reason(
    original: Mapping[str, Any], probe: CogProbe | ZarrProbe, asset_key: str | None
) -> str:
    """Names, for the catalog page (§18: "no rung matching means ... the
    catalog page says which field is missing"), every field whose absence
    kept each rung from matching."""
    parts: list[str] = []
    renders = original.get("renders")
    if not isinstance(renders, Mapping) or not renders:
        parts.append("no 'renders'")
    asset = _asset_entry(original, asset_key)
    if not _classification_classes(asset):
        parts.append("no 'classification:classes'")
    parts.append("no classes sidecar was read")
    if not (
        isinstance(probe, CogProbe)
        and probe.dtype == _RGB_DTYPE
        and probe.band_count in _RGB_BAND_COUNTS
    ):
        parts.append("not a 3- or 4-band uint8 asset")
    bands = _asset_bands(asset)
    stats = bands[0].get("statistics") if bands and isinstance(bands[0], Mapping) else None
    if not isinstance(stats, Mapping):
        parts.append("no single-band 'statistics'")
    return "; ".join(parts)


def presets_for(
    original: Mapping[str, Any],
    probe: CogProbe | ZarrProbe,
    override: Mapping[str, Mapping[str, Any]] | None,
    *,
    asset_key: str | None = None,
    sidecar_rows: Sequence[SidecarRow] | None = None,
) -> tuple[dict[str, Preset], list[str]]:
    """The COG-shaped ladder (§18): the first rung below that yields at
    least one preset wins; nothing else is tried. ``asset_key`` and
    ``sidecar_rows`` are keyword-only because most of the ladder
    (``override``/``rgb``/``statistics``) does not need them, but a
    multi-asset collection's ``renders``/``classes`` rungs do, and
    ``classes_sidecar`` always does (see ``from_classes_sidecar`` for why
    it takes rows rather than the sidecar's raw bytes)."""
    rungs: tuple[tuple[str, dict[str, Preset]], ...] = (
        ("override", from_override(override)),
        ("renders", from_renders(original, asset_key) if asset_key is not None else {}),
        ("classes", from_classification(original, asset_key) if asset_key is not None else {}),
        ("classes_sidecar", from_classes_sidecar(sidecar_rows)),
        ("rgb", from_rgb(probe)),
        ("statistics", from_statistics(original, probe, asset_key)),
    )
    for rung_name, presets in rungs:
        if presets:
            return _finalize(presets, reasons=[f"{rung_name} rung matched"])
    missing = _missing_field_reason(original, probe, asset_key)
    return {}, [f"no rung matched: {missing}"]


# ---------------------------------------------------------------------------
# The Zarr branch
# ---------------------------------------------------------------------------


def _cube_dimensions(original: Mapping[str, Any]) -> Mapping[str, Any]:
    dims = original.get("cube:dimensions")
    return dims if isinstance(dims, Mapping) else {}


def _cube_variables(original: Mapping[str, Any]) -> Mapping[str, Any]:
    variables = original.get("cube:variables")
    return variables if isinstance(variables, Mapping) else {}


def _non_spatial_dims(original: Mapping[str, Any], variable_dims: Sequence[str]) -> list[str]:
    """The datacube extension's own dimension types are ``spatial``,
    ``temporal`` and ``bands``; everything but ``spatial`` is a dimension
    a preset has to pin (or that an override's ``sel`` has to)."""
    dims_meta = _cube_dimensions(original)
    non_spatial = []
    for dim in variable_dims:
        meta = dims_meta.get(dim)
        dim_type = meta.get("type") if isinstance(meta, Mapping) else None
        if dim_type != "spatial":
            non_spatial.append(dim)
    return non_spatial


def _filter_requires_sel(
    presets: dict[str, Preset], non_spatial: Sequence[str], *, rung: str
) -> dict[str, Preset]:
    """Drop any preset (e.g. from an override) that does not pin every
    one of ``non_spatial``'s dimensions in its own ``sel`` -- a Zarr
    preset with an unpinned non-spatial dimension names no single slice
    for raster-data to open, so it can never render (task-4 controller
    ruling: "a preset ... must[,] when the variable has more than
    [one] non-spatial dimension[,]" pin ``sel`` for all of them)."""
    if not non_spatial:
        return presets
    kept: dict[str, Preset] = {}
    for preset_id, preset in presets.items():
        sel = preset.sel or {}
        missing = [dim for dim in non_spatial if dim not in sel]
        if missing:
            logger.warning(
                "%s: preset %r does not pin sel for %s; dropped",
                rung,
                preset_id,
                ", ".join(missing),
            )
            continue
        kept[preset_id] = preset
    return kept


def zarr_presets_for(
    original: Mapping[str, Any],
    probe: ZarrProbe,
    override: Mapping[str, Mapping[str, Any]] | None,
    *,
    variable: str | None = None,
) -> tuple[dict[str, Preset], list[str]]:
    """The Zarr-shaped ladder. ``cube:variables``/``cube:dimensions`` (the
    STAC datacube extension) say which dimensions a variable has and which
    of those are spatial; a variable with one non-spatial dimension of
    3-4 values (an RGB/RGBA band axis) gets an automatic ``natural``
    preset exactly as a COG's rgb rung does, with no ``sel`` pin needed
    (the whole band axis renders). A variable with two or more non-spatial
    dimensions (e.g. ``time`` and ``band`` both) has no sensible default
    slice, so only an override that pins ``sel`` for every one of them can
    produce a preset; a variable absent from ``cube:variables`` entirely
    (no STAC-visible dimension metadata at all -- band names living only
    inside the store's own coordinates, task-1 R6's `ftw features` case)
    gets no automatic preset from any rung.
    """
    variables = _cube_variables(original)
    var_name = variable if variable in variables else next(iter(variables), None)
    var_meta = variables.get(var_name) if var_name is not None else None
    dims = var_meta.get("dimensions") if isinstance(var_meta, Mapping) else None
    non_spatial = _non_spatial_dims(original, dims) if isinstance(dims, list) else []

    rungs: list[tuple[str, dict[str, Preset]]] = [
        ("override", _filter_requires_sel(from_override(override), non_spatial, rung="override")),
    ]
    if var_name is not None:
        rungs.append(
            (
                "renders",
                _filter_requires_sel(
                    from_renders(original, var_name), non_spatial, rung="renders"
                ),
            )
        )
        rungs.append(
            (
                "classes",
                _filter_requires_sel(
                    from_classification(original, var_name), non_spatial, rung="classes"
                ),
            )
        )
    for rung_name, presets in rungs:
        if presets:
            return _finalize(presets, reasons=[f"{rung_name} rung matched"])

    if not variables:
        return {}, ["no rung matched: no 'cube:variables' on this Zarr record; override-only"]
    if not isinstance(dims, list):
        return {}, [
            "no rung matched: 'cube:variables' entry has no 'dimensions'; override-only"
        ]
    if len(non_spatial) >= 2:
        return {}, [
            "no rung matched: variable has "
            f"{len(non_spatial)} non-spatial dimensions ({', '.join(non_spatial)}) "
            "and no override pins sel for all of them; override-only"
        ]
    if len(non_spatial) == 1:
        dim_meta = _cube_dimensions(original).get(non_spatial[0])
        values = dim_meta.get("values") if isinstance(dim_meta, Mapping) else None
        if isinstance(values, list) and len(values) in _RGB_BAND_COUNTS:
            return _finalize({"natural": Preset(bidx=[1, 2, 3])}, reasons=["rgb rung matched"])
    return {}, ["no rung matched: not a natural 3- or 4-band variable; override-only"]
