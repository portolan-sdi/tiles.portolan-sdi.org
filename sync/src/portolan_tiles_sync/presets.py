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

Review round 1 (2026-12-07) found and fixed four defects, all live-
verified against the real registry: ``cube:dimensions``/``cube:variables``
are read from the record's own asset object first, the collection top
level second (``_datacube_block``, C1 -- the real Italy store nests them
under ``assets.data``); a Zarr preset never carries ``bidx`` (C2 --
titiler.xarray measured a real 422 on one); ``classification:classes``/
``classes_sidecar``'s ``nodata`` is a scalar only when exactly one class
is transparent, an ``alpha: 0`` colormap entry per value otherwise (C3 --
titiler's ``nodata`` is never a list); and every id-grammar check uses
``.fullmatch()`` (C4 -- contracts.md §1: "a trailing newline never
passes"). The ``sel``-pinning threshold (``_dims_requiring_sel``) is the
ledger ruling of 2026-12-07 (sel threshold), not the brief's own
(incomplete) sentence.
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

#: task-4 controller ruling (review round 1, minor 8, ruled): a preset id
#: that collides with a reserved ``/raster/...`` route segment
#: (``.../{preset}/tilejson.json`` is caught by the ``*.json`` cache
#: behaviour, and ``.../info`` is the suffixless dataset-level route,
#: contracts.md §2) would make the preset unreachable or ambiguous; all
#: three are dropped with a warning rather than served. ``default`` is
#: here per contracts.md §1's reservation, NARROWED by the final review's
#: I5 ruling: the reservation blocks any rung/override from *inventing*
#: the id "default" out of nothing, never a *publisher's own* STAC
#: ``renders`` key that happens to be spelled "default" -- that is real
#: render-extension data, not a fabricated id, so rung "renders" is
#: exempted in ``_accept_preset_id`` below (every other rung, "override"
#: included, still rejects it). This exemption is independent of rung
#: 6's own hardcoded ``{"default": Preset(...)}`` output
#: (``from_statistics`` constructs that id directly, bypassing
#: ``_accept_preset_id`` entirely) -- so §18 point 6 and this reservation
#: still do not conflict.
RESERVED_PRESET_IDS = frozenset({"tilejson", "info", "default"})

#: task-4 brief / contracts.md §6's per-record budget shape, applied to
#: presets: a cap on count, truncated deterministically rather than left
#: to whatever order a dict iterates in.
MAX_PRESETS_PER_RASTER = 24

#: An explicit discrete colormap bigger than this is a sign the raster is
#: continuous-valued, not classified (first live sync, 2026-12-08: 504
#: habitat-suitability COGs each produced a ~17,000-entry sidecar colormap,
#: ~700 KB per manifest record, pushing manifest/raster.json to ~35x the
#: 8 MiB per-document limit so it was never written at all). A classes
#: rung that would exceed this declines -- returns no preset -- so the
#: ladder falls through to the statistics rung, whose rescale + named
#: colormap is the right rendering for continuous data anyway. 256 is
#: rio-tiler's own natural discrete-colormap scale (byte-valued classes).
MAX_COLORMAP_ENTRIES = 256

#: contracts.md §18, "The preset ladder, in order", as amended by the
#: classes-sidecar rung (fix round 1, M2): six rungs, ``classes_sidecar``
#: running fourth, immediately after ``classes``.
LADDER = ("override", "renders", "classes", "classes_sidecar", "rgb", "statistics")

#: Render-extension fields a preset carries through unchanged (task-4
#: brief). ``sel`` is not in this list: it is a Zarr-only concept the STAC
#: render extension itself does not define, so it is only ever set by
#: ``from_override`` for a Zarr preset (``zarr_presets_for``).
#: ``color_formula`` (task-10 brief) is the one field here that is also
#: VALIDATED at parse time (``_valid_color_formula``) -- every other field
#: here is passed through unchecked, left for the engine's own render-time
#: error handling to catch.
_PASSTHROUGH_FIELDS = (
    "bidx",
    "rescale",
    "colormap",
    "colormap_name",
    "nodata",
    "resampling",
    "color_formula",
)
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


def _valid_color_formula(value: object) -> bool:
    """Whether a preset's ``color_formula`` (task-10 brief) is fit to
    carry through: a non-empty string, nothing more. rio-tiler
    (``ImageData.apply_color_formula``) owns the formula's own grammar --
    this never re-parses it, and a formula it rejects at render time is
    the engine's own 502, not this module's job to pre-empt."""
    return isinstance(value, str) and len(value) > 0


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
    #: rio-tiler's render-time colour stretch (task-10 brief), e.g.
    #: ``"gamma rgb 0.55"``; applied by the engine AFTER ``rescale``.
    color_formula: str | None = None
    title: str | None = None


def _accept_preset_id(preset_id: object, *, rung: str) -> bool:
    """Whether ``preset_id`` may be used, logging why not when it can't be
    (contracts.md §1's grammar, and the task-4 reserved-id ruling).

    ``.fullmatch()``, not ``.match()`` (review round 1, C4): contracts.md
    §1 is explicit -- "Every pattern in this section is matched against
    the whole string (a trailing newline never passes)" -- and Python's
    ``$`` matches just before a trailing ``\\n`` regardless of anchoring,
    independent of ``.match()`` vs ``.fullmatch()``; only ``.fullmatch()``
    actually enforces "the whole string"."""
    if not isinstance(preset_id, str) or not PRESET_ID_RE.fullmatch(preset_id):
        logger.warning(
            "%s: preset id %r is outside the preset-id grammar; dropped", rung, preset_id
        )
        return False
    if preset_id in RESERVED_PRESET_IDS:
        # final review, I5: "default" is reserved against being INVENTED
        # by a rung/override -- never against a publisher's own
        # ``renders`` key that happens to be named "default", which is
        # real STAC render-extension data reaching this exact call with
        # rung="renders". Every other rung (including "override") still
        # rejects it, and "tilejson"/"info" are rejected regardless of
        # rung, same as always.
        if preset_id == "default" and rung == "renders":
            return True
        logger.warning("%s: preset id %r is reserved; dropped", rung, preset_id)
        return False
    return True


def _first_asset_key(asset_key: str | Sequence[str] | None) -> str | None:
    """Task-7 review fix (CRITICAL): a band-group record's ``asset_key``
    is an ORDERED ``list[str]`` (``rasters.mosaic_record``), not a single
    hashable key -- ``dict.get(asset_key)`` on that list raises
    ``TypeError: unhashable type: 'list'``, which ``guard.item_guard``
    swallowed into a warning, silently emptying the record's
    ``presets`` and dropping it from every downstream document.

    Controller ruling: for PRESET INFERENCE and override-preset
    VALIDATION, a band group is treated as its FIRST key's asset entry --
    the bands of a group share one grid/resolution by design (Task 2
    validates every key against the collection's own ``item_assets``
    before a group is ever built), and a band group earns a preset only
    through ``overrides.yaml``, so this first-key entry only ever feeds
    validation metadata -- never per-band preset logic, which is Task 10's
    territory, not this fix's.

    That last clause used to cite ``no_rung_can_match`` as the thing
    enforcing it. It was not: that function gates on ``has_override``, and
    never on whether the key it was handed is a group at all, so every
    metadata-shaped rung really could mint a colormap preset out of this
    one band and have it applied to the whole stacked image (review of
    #111). ``presets_for`` and ``no_rung_can_match`` now each carry an
    explicit band-group gate, so the invariant this docstring describes is
    one the code actually holds."""
    if asset_key is None or isinstance(asset_key, str):
        return asset_key
    return next(iter(asset_key), None)


def _asset_entry(
    original: Mapping[str, Any], asset_key: str | Sequence[str] | None
) -> Mapping[str, Any] | None:
    """``original["assets"][asset_key]``, or the collection's sole asset
    when ``asset_key`` is omitted and there is exactly one (crawl.py reads
    a raster record's assets from this same top-level ``assets`` mapping).

    Falls back to ``original["item_assets"][asset_key]`` (the STAC item-
    assets extension) when the collection carries no such top-level
    asset -- task-17 brief: a mosaicked collection's real per-item assets
    (``glc-fcs30d``/``gwl-fcs30d``'s own ``data`` asset, measured live)
    are described there, never in the collection's own top-level
    ``assets`` mapping, which has no entry for them at all (there is no
    SINGLE collection-level COG for a mosaicked asset key to begin with).
    Never consulted when ``asset_key`` is omitted -- ``item_assets`` has
    no "sole asset" concept, unlike ``assets``.

    ``asset_key`` may be a band group's ordered ``list[str]`` (task-7
    review fix) -- resolved to its first key via ``_first_asset_key``
    before any lookup, so a band group's entry is never looked up with
    an unhashable key."""
    asset_key = _first_asset_key(asset_key)
    assets = original.get("assets")
    if isinstance(assets, Mapping):
        if asset_key is not None:
            entry = assets.get(asset_key)
            if isinstance(entry, Mapping):
                return entry
        elif len(assets) == 1:
            (entry,) = assets.values()
            return entry if isinstance(entry, Mapping) else None
    if asset_key is not None:
        item_assets = original.get("item_assets")
        if isinstance(item_assets, Mapping):
            entry = item_assets.get(asset_key)
            if isinstance(entry, Mapping):
                return entry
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
    """review round 1, minor 7: ``.fullmatch()``, for the same reason as
    ``_accept_preset_id`` -- harmless here in practice (the 6 hex digits
    are read by fixed slice, so a trailing ``\\n`` would just be ignored
    rather than corrupting the colour), but kept consistent regardless."""
    if not isinstance(hint, str) or not _COLOR_HINT_RE.fullmatch(hint):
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
        if "color_formula" in spec and not _valid_color_formula(spec["color_formula"]):
            logger.warning(
                "override preset %r: color_formula must be a non-empty string; preset dropped",
                preset_id,
            )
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
    ``resampling``/``color_formula``, is dropped with a warning rather than
    guessed at. A ``color_formula`` present but not a non-empty string
    (task-10 brief) drops the WHOLE preset, not just that field -- see
    ``_valid_color_formula``."""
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
        if "color_formula" in render and not _valid_color_formula(render["color_formula"]):
            logger.warning(
                "renders[%r]: color_formula must be a non-empty string; preset dropped",
                preset_id,
            )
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
    (a half-coloured mask is worse than none).

    ``nodata`` (review round 1, C3, ruled): titiler's ``DatasetParams.
    nodata`` is a single scalar (``Optional[Union[str, int, float]]``,
    ``float()``-cast), never a list -- a real list there raises
    ``TypeError`` at render time. So a *single* transparent value is set
    as the scalar ``nodata``; whenever there is more than one (e.g. both
    an explicit "No Data" class and a separate "Background" class, or
    the band's own nodata differing from either), every transparent
    value instead becomes its own ``alpha: 0`` colormap entry (using its
    own ``color_hint`` when it has one, ``[0, 0, 0]`` otherwise) and
    ``nodata`` is left unset -- pixels outside the colormap already draw
    transparent under rio-tiler's discrete-colormap rendering, but an
    *explicit* alpha-0 entry is the only way to say "this specific class
    value is transparent" when the dataset-level ``nodata`` scalar is
    already spoken for, or isn't being set at all."""
    asset = _asset_entry(original, asset_key)
    classes = _classification_classes(asset)
    if not classes:
        return {}
    bands = _asset_bands(asset)
    band_nodata = bands[0].get("nodata") if bands and isinstance(bands[0], Mapping) else None
    opaque: dict[str, list[int]] = {}
    transparent: list[tuple[Any, list[int] | None]] = []
    for cls in classes:
        if not isinstance(cls, Mapping) or not isinstance(cls.get("value"), (int, float)):
            return {}
        value = cls["value"]
        hint_rgb = _hint_to_rgb(cls.get("color_hint"))
        if _is_transparent_class(cls, band_nodata):
            transparent.append((value, hint_rgb))
            continue
        if hint_rgb is None:
            return {}
        opaque[str(value)] = [*hint_rgb, 255]
    if band_nodata is not None and not any(value == band_nodata for value, _ in transparent):
        transparent.append((band_nodata, None))
    if not opaque and not transparent:
        return {}
    colormap = dict(opaque)
    nodata: Any = None
    if len(transparent) == 1:
        nodata = transparent[0][0]
    elif len(transparent) > 1:
        for value, rgb in transparent:
            colormap[str(value)] = [*(rgb or [0, 0, 0]), 0]
    if not colormap:
        return {}
    if len(colormap) > MAX_COLORMAP_ENTRIES:
        logger.warning(
            "classification:classes built a %d-entry colormap (cap %d); the data is "
            "likely continuous, not classified -- this rung declines, lower rungs "
            "may still apply",
            len(colormap),
            MAX_COLORMAP_ENTRIES,
        )
        return {}
    return {"classes": Preset(bidx=[1], colormap=colormap, nodata=nodata)}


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

    ``nodata`` (review round 1, C3, ruled -- same rule as
    ``from_classification``, see its docstring): a single transparent
    row becomes the scalar ``nodata``; more than one instead becomes an
    ``alpha: 0`` colormap entry per row, using that row's own
    ``red``/``green``/``blue`` (not ``[0, 0, 0]``: the sidecar always
    carries real colour columns, unlike a classification-extension class
    that may have no ``color_hint`` at all), with ``nodata`` left unset.
    """
    if not rows:
        return {}
    opaque: dict[str, list[int]] = {}
    transparent: list[tuple[Any, int, int, int]] = []
    for value, classname, red, green, blue in rows:
        if _normalize_name(classname) in _TRANSPARENT_CLASS_NAMES:
            transparent.append((value, int(red), int(green), int(blue)))
            continue
        opaque[str(value)] = [int(red), int(green), int(blue), 255]
    if not opaque and not transparent:
        return {}
    colormap = dict(opaque)
    nodata: Any = None
    if len(transparent) == 1:
        nodata = transparent[0][0]
    elif len(transparent) > 1:
        for value, red, green, blue in transparent:
            colormap[str(value)] = [red, green, blue, 0]
    if not colormap:
        return {}
    if len(colormap) > MAX_COLORMAP_ENTRIES:
        logger.warning(
            "classes sidecar built a %d-entry colormap (cap %d); the data is likely "
            "continuous, not classified -- this rung declines, lower rungs may "
            "still apply",
            len(colormap),
            MAX_COLORMAP_ENTRIES,
        )
        return {}
    return {"classes": Preset(bidx=[1], colormap=colormap, nodata=nodata)}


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


#: Declared band counts for which NO rung of the ladder can ever match,
#: whatever the pixels turn out to be: ``rgb`` takes 3 or 4 bands and
#: ``statistics`` takes exactly 1, so 2 -- and 5 or more -- is outside
#: every probe-shaped rung at any dtype. 1, 3 and 4 are deliberately NOT
#: here: for those the declared count agreeing with the real one still
#: leaves a rung that might match, so they are never pre-judged.
_UNSERVABLE_BAND_COUNTS = frozenset({2})


def no_rung_can_match(
    original: Mapping[str, Any],
    asset_key: str | Sequence[str] | None,
    *,
    has_override: bool = False,
    has_sidecar: bool = False,
) -> str | None:
    """A reason this asset can earn no preset from any rung, decided from
    METADATA ALONE -- or ``None`` when that cannot be proven without
    probing (#36 G2b follow-up).

    ``asset_key`` accepts a band group's ordered ``Sequence[str]`` as well
    as a bare ``str`` (carried from task-7's review): ``_asset_entry``
    resolves either shape to its first key via ``_first_asset_key``,
    exactly as ``presets_for`` already documents for its own identical
    parameter. This widens the annotation and this docstring only -- the
    one call site (``manifest.py``'s ``_attach_raster_mosaics``, through
    ``_MosaicTarget.asset_key``) passes a bare ``str`` today, and the
    body's behavior for that case is unchanged.

    Exists so an item-level mosaic nobody can serve is refused before its
    scan is paid for, rather than after. ``ftw-global-data-2e``'s nine year
    collections each declare a 2-band uint8 ``data`` asset (field-interior
    and field-boundary probability), carry no ``renders``, no
    ``classification:classes``, no classes sidecar and no per-band
    ``statistics`` -- so every rung was always going to miss, and each run
    scanned 14,593 item rows nine times to discover it.

    **Deliberately conservative.** Every rung this checks is one whose
    input is in ``original``; the two probe-shaped rungs are judged only by
    the DECLARED band count, and only for counts no dtype could rescue
    (``_UNSERVABLE_BAND_COUNTS``). A collection whose metadata declares 1,
    3 or 4 bands, or declares none at all, is never refused here -- it is
    built, and ``_attach_raster_presets``' own post-build warning reports
    it if it still earns nothing. Wrong metadata can therefore cost a
    build, never a servable mosaic.

    ``has_override`` must be a NON-EMPTY ``presets`` override and nothing
    else: ``mosaic: true`` opts an id into being built, which says nothing
    about how to render it, and an empty ``presets`` mapping earns nothing
    from ``from_override`` either (review of this PR, finding 3). Both used
    to suppress the refusal while supplying no preset at all, which is the
    silence this whole change exists to remove.
    """
    if has_override or has_sidecar:
        return None
    if not isinstance(asset_key, str) and asset_key is not None and len(asset_key) > 1:
        # Review of #111: with no override there is no rung left for a band
        # group at all (see `presets_for`'s own gate), so refusing it here
        # saves the whole scan rather than discovering it afterwards --
        # which is precisely what this function exists to do.
        return (
            f"declares a {len(asset_key)}-band group {list(asset_key)!r}, which earns a "
            "preset only from an overrides.yaml 'presets' block, and this id has none"
        )
    renders = original.get("renders")
    if isinstance(renders, Mapping) and renders:
        return None
    asset = _asset_entry(original, asset_key)
    if _classification_classes(asset):
        return None
    bands = _asset_bands(asset)
    if not bands:
        return None
    count = len(bands)
    if count not in _UNSERVABLE_BAND_COUNTS and count < 5:
        return None
    # Per-band ``statistics`` deliberately does NOT rescue an unservable
    # declared count (review of this PR, finding 2). ``from_statistics``
    # refuses anything but ``band_count == 1``, so ``statistics`` on a
    # 2-band (or 5+-band) asset cannot earn that rung however complete it
    # is -- and scientific metadata carries it routinely, so suppressing
    # the refusal on its presence made exactly those collections pay the
    # full scan this check exists to avoid. An earlier cut returned early
    # on it unconditionally, which was also redundant: for a count of 1
    # the check above has already declined to pre-judge, with or without
    # statistics, so that branch could only ever be wrong.
    return (
        f"declares {count} band(s), which no preset rung accepts "
        f"(the 'rgb' rung takes {' or '.join(str(n) for n in _RGB_BAND_COUNTS)} uint8 bands "
        "and the 'statistics' rung takes a single band with 'statistics'), and the "
        "collection carries no 'renders', no 'classification:classes' and no classes "
        "sidecar"
    )


def presets_for(
    original: Mapping[str, Any],
    probe: CogProbe | ZarrProbe,
    override: Mapping[str, Mapping[str, Any]] | None,
    *,
    asset_key: str | Sequence[str] | None = None,
    sidecar_rows: Sequence[SidecarRow] | None = None,
) -> tuple[dict[str, Preset], list[str]]:
    """The COG-shaped ladder (§18): the first rung below that yields at
    least one preset wins; nothing else is tried. ``asset_key`` and
    ``sidecar_rows`` are keyword-only because most of the ladder
    (``override``/``rgb``/``statistics``) does not need them, but a
    multi-asset collection's ``renders``/``classes`` rungs do, and
    ``classes_sidecar`` always does (see ``from_classes_sidecar`` for why
    it takes rows rather than the sidecar's raw bytes).

    ``asset_key`` accepts a band group's ordered ``list[str]`` (task-7
    review fix, CRITICAL): resolved to its first key, once, right here
    (``_first_asset_key``) -- every rung below reads a single ``str``,
    exactly as before band groups existed. See ``_first_asset_key``'s
    own docstring for why the first key is the right validation entry
    and why this is not (and must not become) per-band preset logic."""
    # Review of #111: a BAND GROUP earns a preset only from the override
    # rung. `_first_asset_key` below resolves the group to its first key so
    # the metadata-shaped rungs can read an asset entry at all, but that
    # entry describes ONE band -- and a preset minted from it is applied to
    # the N-band image the engine stacks, not to that band. The
    # `classes`/`classes_sidecar`/`statistics` rungs always carry a colormap,
    # and `rio_tiler.colormap.apply_cmap` raises `InvalidFormat` for any
    # `data.shape[0] > 1`, which `render_image` reaches OUTSIDE the mosaic
    # branch's `allowed_exceptions` -- so such a record would be advertised
    # with a `default` preset, a TileJSON, a WMTS layer and an OGC
    # collection, and then 502 on every single tile forever. Degrading to
    # the documented "no rung matched" outcome instead is 18's own safe
    # answer: no presets, no tiles, one warning naming the record.
    #
    # `_first_asset_key`'s docstring asserted this invariant already
    # ("a band group earns a preset only through overrides.yaml") but
    # nothing enforced it -- `no_rung_can_match` gates on `has_override`,
    # never on the group's width. This is that gate.
    is_band_group = not isinstance(asset_key, str) and asset_key is not None and len(asset_key) > 1
    asset_key = _first_asset_key(asset_key)
    if is_band_group:
        override_presets = from_override(override)
        if override_presets:
            return _finalize(override_presets, reasons=["override rung matched"])
        return {}, [
            "no rung matched: a band group earns a preset only from an "
            "overrides.yaml 'presets' block, because every other rung describes "
            "one band and would be applied to the whole stacked image"
        ]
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


def _datacube_block(
    original: Mapping[str, Any], asset_key: str | None, key: str
) -> Mapping[str, Any]:
    """review round 1, C1 (ruled, supersedes the module's prior
    collection-top-level-only reading): the record's own asset object is
    checked FIRST, then the collection's top level; first hit wins. The
    real Italy store (``agea-it-aerial-ortho/orthophoto-mosaic``) nests
    both ``cube:dimensions`` and ``cube:variables`` under ``assets.data``
    rather than the collection top level; ``global-data/predictions-zarr``
    and ``.../s2-planting-harvest-composites-zarr`` carry them at the top
    level instead -- both locations are real, so both are checked."""
    asset = _asset_entry(original, asset_key) if asset_key is not None else None
    if isinstance(asset, Mapping):
        asset_level = asset.get(key)
        if isinstance(asset_level, Mapping) and asset_level:
            return asset_level
    top_level = original.get(key)
    return top_level if isinstance(top_level, Mapping) else {}


def _cube_dimensions(
    original: Mapping[str, Any], asset_key: str | None = None
) -> Mapping[str, Any]:
    return _datacube_block(original, asset_key, "cube:dimensions")


def _cube_variables(
    original: Mapping[str, Any], asset_key: str | None = None
) -> Mapping[str, Any]:
    return _datacube_block(original, asset_key, "cube:variables")


def zarr_variable(
    original: Mapping[str, Any], *, asset_key: str | None = None, hint: str | None = None
) -> str | None:
    """The real Zarr data-variable name for one raster record (task 15c,
    Bug 1; contracts.md §18's compact ``"v"`` key): the STAC datacube
    extension's own ``cube:variables`` key (asset-level first, then the
    collection top level -- ``_datacube_block``, review round 1 C1).
    Live-verified against both known real shapes: FTW's top-level,
    single-key ``cube:variables`` (key ``"variables"``, which is also the
    store's real Zarr array name per ``xarray``'s own ``data_vars``) and
    Italy's asset-nested one (key ``"rgba"``). ``hint`` is tried first
    only when it is itself one of ``cube:variables``'s own keys;
    otherwise the first (and in every real registry collection today,
    only) key wins -- exactly the resolution ``zarr_presets_for`` already
    trusted internally to pick the right variable for its own ladder, now
    exposed so a record can carry the same name it renders with.

    ``None`` when the collection carries no STAC-visible
    ``cube:variables`` at all -- a real limitation, not a guess: a store
    whose band names live only in its own, non-STAC-visible coordinate
    (the real ``ftw features`` case) has no safe variable name to pick,
    so the record legitimately omits ``"v"``
    (``documents._compact_raster_record`` already treats an empty/falsy
    ``variable`` that way) and stays override-only, same as the preset
    ladder itself.
    """
    variables = _cube_variables(original, asset_key)
    return hint if hint in variables else next(iter(variables), None)


def _non_spatial_dims(
    original: Mapping[str, Any], asset_key: str | None, variable_dims: Sequence[str]
) -> list[str]:
    """The datacube extension's own dimension types are ``spatial``,
    ``temporal`` and ``bands``; everything but ``spatial`` is a dimension
    a preset may have to pin (``_dims_requiring_sel`` decides which ones
    actually do, by size)."""
    dims_meta = _cube_dimensions(original, asset_key)
    non_spatial = []
    for dim in variable_dims:
        meta = dims_meta.get(dim)
        dim_type = meta.get("type") if isinstance(meta, Mapping) else None
        if dim_type != "spatial":
            non_spatial.append(dim)
    return non_spatial


def _dims_requiring_sel(
    original: Mapping[str, Any], asset_key: str | None, non_spatial_dims: Sequence[str]
) -> list[str]:
    """Ledger ruling 2026-12-07 (sel threshold; review round 1, I5/I6,
    ruled -- supersedes this module's prior code, its own comment, and
    the task-4 brief's incomplete sentence, none of which agreed with
    each other): a renderable preset must pin, via ``sel``, every
    non-spatial dimension of size **greater than 1**; a singleton
    dimension (size exactly 1) auto-squeezes and needs no pin at all;
    zero such dimensions (every non-spatial dimension is a singleton, or
    there are none) means no preset on this variable needs ``sel`` at
    all. A dimension whose size this module cannot determine (no
    ``values`` list in its ``cube:dimensions`` entry) is treated as
    requiring a pin -- the safe default, since an unpinned dimension of
    unknown size might not be a singleton."""
    dims_meta = _cube_dimensions(original, asset_key)
    requiring: list[str] = []
    for dim in non_spatial_dims:
        meta = dims_meta.get(dim)
        values = meta.get("values") if isinstance(meta, Mapping) else None
        size = len(values) if isinstance(values, list) else None
        if size == 1:
            continue
        requiring.append(dim)
    return requiring


def _filter_requires_sel(
    presets: dict[str, Preset], dims_requiring_pin: Sequence[str], *, rung: str
) -> dict[str, Preset]:
    """Drop any preset (e.g. from an override) that does not pin every
    one of ``dims_requiring_pin``'s dimensions in its own ``sel`` -- a
    Zarr preset with an unpinned size->1 non-spatial dimension names no
    single slice for raster-data to open, so it can never render (ledger
    ruling 2026-12-07, sel threshold -- see ``_dims_requiring_sel``)."""
    if not dims_requiring_pin:
        return presets
    kept: dict[str, Preset] = {}
    for preset_id, preset in presets.items():
        sel = preset.sel or {}
        missing = [dim for dim in dims_requiring_pin if dim not in sel]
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
    asset_key: str | None = None,
) -> tuple[dict[str, Preset], list[str]]:
    """The Zarr-shaped ladder. ``cube:variables``/``cube:dimensions`` (the
    STAC datacube extension, read from the record's own asset object
    first and the collection top level second -- ``_datacube_block``, C1)
    say which dimensions a variable has and which of those are spatial;
    of the rest, a dimension whose size is exactly 1 auto-squeezes and
    never needs a ``sel`` pin (ledger ruling 2026-12-07, sel threshold,
    ``_dims_requiring_sel``). A variable with exactly one dimension still
    requiring a pin, a ``bands``-typed one of 3-4 values (an RGB/RGBA
    band axis), gets an automatic ``natural`` preset exactly as a COG's
    rgb rung does -- carrying no ``bidx`` (review round 1, C2, ruled:
    titiler.xarray renders the selected variable as-is; band indexing is
    a COG-only concept, and ``bidx=[1,2,3]`` measured a real 422 against
    the Italy store). A variable with two or more dimensions still
    requiring a pin (e.g. ``time`` and ``band`` both of size >1) has no
    sensible default slice, so only an override/renders/classes preset
    that pins ``sel`` for every one of them can produce a preset; a
    variable absent from ``cube:variables`` entirely (no STAC-visible
    dimension metadata at all -- band names living only inside the
    store's own coordinates, task-1 R6's `ftw features` case) gets no
    automatic preset from any rung.
    """
    variables = _cube_variables(original, asset_key)
    var_name = zarr_variable(original, asset_key=asset_key, hint=variable)
    var_meta = variables.get(var_name) if var_name is not None else None
    dims = var_meta.get("dimensions") if isinstance(var_meta, Mapping) else None
    non_spatial = _non_spatial_dims(original, asset_key, dims) if isinstance(dims, list) else []
    requiring_pin = _dims_requiring_sel(original, asset_key, non_spatial)

    #: C1: the STAC ``renders``/``classification:classes`` extensions key
    #: off the real STAC asset key, not the datacube variable's own name
    #: -- fall back to ``var_name`` only when no real asset key is given
    #: (an older/partial caller).
    lookup_key = asset_key if asset_key is not None else var_name

    rungs: list[tuple[str, dict[str, Preset]]] = [
        (
            "override",
            _filter_requires_sel(from_override(override), requiring_pin, rung="override"),
        ),
    ]
    if lookup_key is not None:
        rungs.append(
            (
                "renders",
                _filter_requires_sel(
                    from_renders(original, lookup_key), requiring_pin, rung="renders"
                ),
            )
        )
        rungs.append(
            (
                "classes",
                _filter_requires_sel(
                    from_classification(original, lookup_key), requiring_pin, rung="classes"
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
    if len(requiring_pin) >= 2:
        return {}, [
            "no rung matched: variable has "
            f"{len(requiring_pin)} non-spatial dimensions of size >1 "
            f"({', '.join(requiring_pin)}) and no override pins sel for all of them; "
            "override-only"
        ]
    if len(requiring_pin) == 1:
        dim_meta = _cube_dimensions(original, asset_key).get(requiring_pin[0])
        dim_type = dim_meta.get("type") if isinstance(dim_meta, Mapping) else None
        values = dim_meta.get("values") if isinstance(dim_meta, Mapping) else None
        if dim_type == "bands" and isinstance(values, list) and len(values) in _RGB_BAND_COUNTS:
            return _finalize({"natural": Preset()}, reasons=["rgb rung matched"])
        return {}, [
            "no rung matched: variable has one non-spatial dimension of size >1 "
            f"({requiring_pin[0]!r}) that is not a 3- or 4-band 'bands' axis, and no "
            "override pins sel for it; override-only"
        ]
    return {}, ["no rung matched: not a natural 3- or 4-band variable; override-only"]
