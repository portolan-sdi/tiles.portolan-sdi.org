"""Per-style presentation metadata for the ``/basemaps/`` pages
(``docs/superpowers/specs/2026-12-17-basemaps-pages-design.md``): family,
display title, a one-line description and a standing (``recommended`` vs.
``experimental``) for each basemap style this service might publish.

This is the single place that copy about a style lives. ``pages.py`` builds
every basemaps page from this table *plus* whatever a given build actually
published (``full["basemaps"]``) -- never the other way around -- so a
style this table does not yet know about still gets a page instead of
being crashed on or silently dropped (the design doc's "Rules" section):
``describe_style`` always returns something, falling back to the bare style
name as its own title and a generic description, and the caller in
``pages.py`` records a build warning when that fallback is used. The
reverse also holds: a row in this table whose style the manifest never
published simply never appears on a page -- ``pages.py`` only ever walks
styles the manifest actually has (see its ``_basemap_style_sources``), so
a metadata row ahead of its style (``portolan-bright``/``portolan-dark``
below, as of 2026-12-17) can never produce a dead link or an empty card.

Descriptions are drawn from existing prose, not invented:

- The ``portolan-positron``/``portolan-light``/``portolan-hybrid`` lines
  are condensed from ``README.md``'s "TileJSON and basemap style URLs"
  section -- the only prose a human already wrote describing these three
  styles. ``portolan-hybrid``'s line also reflects
  ``basemaps/portolan-flavors.mjs``'s own comment on ``PORTOLAN_HYBRID``
  (ships no imagery, draws on top of whatever the client supplies).
- The ``protomaps-*`` lines describe the upstream Protomaps flavor each one
  is, the same plain terms ``basemaps/build-styles.mjs``'s own
  ``PROTOMAPS_FLAVORS`` list and comments use (light/dark/white/grayscale/
  black), not new marketing copy.
- ``portolan-bright``/``portolan-dark`` (coordinator note, 2026-12-17: a
  separate change ports the Overture Explorer "default"/"dark" palettes
  onto the Protomaps/OSM tiles, the same way ``portolan-positron``/
  ``portolan-light`` already port CARTO Positron and Portolan's own
  palette) are described only as generically as that one fact supports --
  their style JSON was not in this worktree at the time this table was
  written, so no specific colour is claimed here that cannot yet be
  checked against it.

The three ``overture-*`` styles that used to be described here (a
vendored copy of Overture Maps Explorer's own default/dark/positron
styles, served from this service's own CDN proxy of Overture's release
PMTiles) are gone from this table on purpose, not by oversight
(coordinator note, 2026-12-17): the operator found that basemap's Overture
tiles return HTTP 502 "tile exceeds the size limit" at zoom 4-7 against
this service's 4 MiB gateway limit -- the continent-to-region range any
basemap needs -- and decided they should not be presented as usable at
all. A separate change removes the ``overture-*`` style documents and the
``overture`` basemap set from the build entirely; this module must never
assume Overture is there, which is exactly why ``describe_style`` falls
back safely for ANY name it does not recognise rather than special-casing
Overture's removal. ``pages.py`` instead shows one short, factual sentence
near the end of ``/basemaps/`` that an Overture-sourced basemap is being
considered, linking to the tracking issue (``OVERTURE_TRACKING_ISSUE_URL``
below) -- no description of a style that is not there, no claim this repo
cannot currently back up.
"""

from __future__ import annotations

from dataclasses import dataclass

#: ``family`` values, and the order their sections appear in on
#: ``/basemaps/`` (design doc: "Portolan styles first... then Protomaps
#: styles"). ``"other"`` is not a real family any current style has -- it
#: exists only so a style absent from ``STYLE_META`` (the safe-fallback
#: case) still lands in a named, visible section instead of nowhere.
FAMILY_ORDER = ("portolan", "protomaps", "other")

FAMILY_TITLES: dict[str, str] = {
    "portolan": "Portolan styles",
    "protomaps": "Protomaps styles",
    "other": "Other styles",
}

#: The one sentence ``/basemaps/`` shows about Overture (coordinator note,
#: 2026-12-17; see the module docstring for why there is no Overture
#: section at all any more) -- a status note, not a description of a style
#: this table does not carry and a page must never claim is usable.
OVERTURE_TRACKING_ISSUE_URL = "https://github.com/portolan-sdi/tiles.portolan-sdi.org/issues/63"
OVERTURE_NOTE = "An Overture Maps-sourced basemap is in development."


@dataclass(frozen=True, slots=True)
class StyleMeta:
    family: str
    title: str
    description: str
    standing: str  # "recommended" | "experimental"


#: Canonical display order within a family -- curated, not alphabetical.
#: The Portolan order (coordinator note, 2026-12-17: "positron, light,
#: bright, dark, hybrid reads best -- pale to dark, overlay last") is a
#: deliberate choice, not README's own listing order (which predates
#: portolan-bright/portolan-dark): backdrops first, palest to darkest, then
#: the overlays, which are not backdrops at all. ``portolan-paper``
#: (2026-12-25) sits second by that same rule -- its paper ground is barely
#: darker than positron's -- and its overlay joins the others at the end
#: rather than travelling with it. A style not listed here sorts after
#: every listed one, alphabetically, by ``style_order_key``.
STYLE_ORDER: tuple[str, ...] = (
    "portolan-positron",
    "portolan-paper",
    "portolan-light",
    "portolan-bright",
    "portolan-dark",
    "portolan-hybrid",
    "portolan-paper-hybrid",
    "protomaps-light",
    "protomaps-dark",
    "protomaps-white",
    "protomaps-grayscale",
    "protomaps-black",
)


#: The overlay-only styles. An overlay carries lines and symbols over
#: transparency, so a client has to draw its own imagery underneath. Each id
#: here has ``overlayOnly: true`` in basemaps/portolan-flavors.mjs.
#:
#: This is the one canonical home for that fact. The pages, the snippets,
#: the CSP and the client script all read it from here, so a new overlay
#: flavor cannot ship with its own pages silently treating it as a backdrop.
#: ``sync/tests/test_basemaps_styles.py`` pins this set against the built
#: style documents, so it cannot drift from what ``overlayOnly`` produced.
OVERLAY_STYLE_IDS: frozenset[str] = frozenset(
    {"portolan-hybrid", "portolan-paper-hybrid"}
)


def is_overlay_style(style_name: str) -> bool:
    """Report whether the style draws over a client's own imagery."""
    return style_name in OVERLAY_STYLE_IDS


def family_style_count(family: str) -> int:
    """How many styles this service defines in ``family``.

    ``/basemaps/`` tells a reader how many flavors
    ``basemaps/portolan-flavors.mjs`` defines, which is a fact about the
    source repository rather than about what one build published, so the
    page cannot count its own cards for it. Counting ``STYLE_META`` here
    instead means adding a flavor updates the prose, which is how the page
    came to say "five" on the day a seventh shipped.
    """
    return sum(1 for meta in STYLE_META.values() if meta.family == family)

STYLE_META: dict[str, StyleMeta] = {
    "portolan-positron": StyleMeta(
        family="portolan",
        title="Portolan Positron",
        description=(
            "A port of the CARTO/Stamen Positron basemap. Land is warm "
            "off-white, water is blue-grey, roads are white, and "
            "boundaries are dusty rose. Use this style in place of CARTO "
            "Positron or Esri Light Gray Canvas."
        ),
        standing="recommended",
    ),
    "portolan-light": StyleMeta(
        family="portolan",
        title="Portolan Light",
        description=(
            "Portolan's own light flavor, on a warm paper base. It works "
            "as a backdrop, and it distinguishes land cover clearly "
            "enough to read as landscape: sage woodland, warmer farmland, "
            "and muted teal water."
        ),
        standing="recommended",
    ),
    "portolan-bright": StyleMeta(
        family="portolan",
        title="Portolan Bright",
        description=(
            "A brighter, higher-contrast Portolan flavor. Its colour "
            'palette is ported from the Overture Explorer "default" '
            "style onto the same Protomaps/OSM tiles that the other "
            "Portolan styles use."
        ),
        standing="recommended",
    ),
    "portolan-dark": StyleMeta(
        family="portolan",
        title="Portolan Dark",
        description=(
            "Portolan's dark flavor, a near-neutral charcoal backdrop "
            "built for data visualization. Water is desaturated steel, "
            "roads read as faint texture, and labels use a quiet grey "
            "ramp. Use this style in place of CARTO Dark Matter or Esri "
            "Dark Gray Canvas."
        ),
        standing="recommended",
    ),
    "portolan-hybrid": StyleMeta(
        family="portolan",
        title="Portolan Hybrid",
        description=(
            "Roads, boundaries, and labels over a transparent "
            "background, for drawing on top of satellite or aerial "
            "imagery. This style includes no imagery and no background "
            "of its own. Add a raster source beneath it."
        ),
        standing="recommended",
    ),
    "portolan-paper": StyleMeta(
        family="portolan",
        title="Portolan Paper",
        description=(
            "The cartography of the Portolan Browser interface. Every "
            "neutral is one ink blended over one warm paper. The flavor "
            "holds no accent blue, so a blue data overlay reads as data."
        ),
        standing="recommended",
    ),
    "portolan-paper-hybrid": StyleMeta(
        family="portolan",
        title="Portolan Paper Hybrid",
        description=(
            "The Portolan Paper cartography as an overlay. It carries roads, "
            "boundaries and labels over transparency. Draw it on your own "
            "imagery. The service hosts no imagery."
        ),
        standing="recommended",
    ),
    "protomaps-light": StyleMeta(
        family="protomaps",
        title="Protomaps Light",
        description="The upstream Protomaps basemap, unmodified, in its light-grey flavor.",
        standing="recommended",
    ),
    "protomaps-dark": StyleMeta(
        family="protomaps",
        title="Protomaps Dark",
        description="The upstream Protomaps basemap, unmodified, in its dark-grey flavor.",
        standing="recommended",
    ),
    "protomaps-white": StyleMeta(
        family="protomaps",
        title="Protomaps White",
        description="The upstream Protomaps basemap on a plain white background.",
        standing="recommended",
    ),
    "protomaps-grayscale": StyleMeta(
        family="protomaps",
        title="Protomaps Grayscale",
        description="The upstream Protomaps basemap with every colour desaturated to grey.",
        standing="recommended",
    ),
    "protomaps-black": StyleMeta(
        family="protomaps",
        title="Protomaps Black",
        description="The upstream Protomaps basemap on a near-black background.",
        standing="recommended",
    ),
}


def describe_style(name: str) -> StyleMeta:
    """``STYLE_META[name]``, or a safe fallback for a style this table does
    not describe yet: family ``"other"``, the bare name as its own title,
    and a generic description -- never a ``KeyError``, and never a style
    silently missing from a page just because nobody has written its copy
    (design doc "Rules": "never crash, never omit silently without a
    warning" -- the warning itself is the caller's job, in ``pages.py``,
    since only it knows how to add one to a build's warning list).

    This is also what keeps this module honest about Overture's removal
    (module docstring): an ``overture-*`` style that briefly still exists
    in a manifest mid-rollout gets this same generic fallback -- family
    ``"other"``, standing ``"experimental"`` -- rather than code here
    special-casing a name it is no longer this table's job to know about.

    Review fix round 6, item 5: ``standing`` used to be hard-coded
    ``"recommended"`` here, contradicting this very docstring's claim of
    making "no claim of being experimental or usable". ``standing`` has
    only two values (see ``StyleMeta``), and neither one is actually "no
    claim" -- but ``"recommended"`` is the stronger, affirmative claim
    ("use this"), where ``"experimental"`` is the cautious one ("this
    exists, treat it carefully"), so it is the fallback's only honest
    choice: this table knows nothing about a name it has never described,
    and has no basis to recommend it."""
    meta = STYLE_META.get(name)
    if meta is not None:
        return meta
    return StyleMeta(
        family="other",
        title=name,
        description="No description is on file yet for this style.",
        standing="experimental",
    )


def style_order_key(name: str) -> tuple[int, str]:
    """Sort key for a list of style names within one family: curated order
    first (``STYLE_ORDER``'s own position), then alphabetically for
    anything ``STYLE_ORDER`` does not mention."""
    try:
        return (STYLE_ORDER.index(name), name)
    except ValueError:
        return (len(STYLE_ORDER), name)


__all__ = [
    "FAMILY_ORDER",
    "FAMILY_TITLES",
    "OVERTURE_NOTE",
    "OVERTURE_TRACKING_ISSUE_URL",
    "STYLE_META",
    "STYLE_ORDER",
    "StyleMeta",
    "describe_style",
    "style_order_key",
]
