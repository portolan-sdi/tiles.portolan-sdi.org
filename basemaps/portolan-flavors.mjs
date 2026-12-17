// Hand-authored colour flavors for the Protomaps/OpenStreetMap basemap,
// served as `/basemaps/styles/portolan-{positron,light,hybrid,bright,dark}.json`.
//
// These are plain `Flavor` token objects in the shape `@protomaps/basemaps`
// defines (see its `Flavor` interface). They are fed to the same
// `layers("protomaps", flavor, { lang })` generator that produces the five
// upstream flavors, so the layer list, filters and zoom ramps stay identical
// to `protomaps-*` and only the colours differ. That means a protomaps
// release that adds or re-tunes a layer carries these two along with it,
// instead of leaving a hand-copied layer list to rot.
//
// Font note: the service serves exactly three glyph families (Noto Sans
// Regular/Medium/Italic) and `edge/viewer-request.js`'s `fontFace()` aliases
// every requested stack onto one of them, so these flavors deliberately do
// not set `regular`/`bold`/`italic` -- a different typeface is an edge-code
// and glyph-asset change, not a style change.

// `portolan-positron`: a close port of the CARTO/Stamen "Positron" basemap
// (2014) onto the Protomaps schema. Positron's signatures, which the
// upstream `protomaps-light` flavor does not reproduce, are a warm off-white
// land (#fafaf8, not a mid grey), desaturated blue-grey water, white roads
// with pale grey casings, dusty-rose administrative boundaries, and
// blue-grey labels with a white halo. Hex values are taken from CARTO's
// published positron-gl-style.
export const PORTOLAN_POSITRON = {
  background: "#fafaf8",
  earth: "#fafaf8",

  // Greens are barely-there tints rather than filled parkland.
  park_a: "#f1f4ef",
  park_b: "#e6eee2",
  wood_a: "#f0f3ee",
  wood_b: "#e4ece0",
  scrub_a: "#f1f3ed",
  scrub_b: "#e7ecdf",

  hospital: "#f5f0f0",
  industrial: "#f2f2f0",
  school: "#f4f2ee",
  pedestrian: "#f2f1ec",
  glacier: "#fcfcfc",
  sand: "#f6f3e9",
  beach: "#f6f2e4",
  aerodrome: "#f1f2f3",
  runway: "#ffffff",
  zoo: "#f0f3f0",
  military: "#f2f2f2",

  water: "#d4dadc",

  // Roads: white fill over a pale neutral casing, Positron's defining
  // road treatment.
  tunnel_other_casing: "#eeeeee",
  tunnel_minor_casing: "#eeeeee",
  tunnel_link_casing: "#eeeeee",
  tunnel_major_casing: "#e6e6e6",
  tunnel_highway_casing: "#e2e2e2",
  tunnel_other: "#f4f4f4",
  tunnel_minor: "#f4f4f4",
  tunnel_link: "#f4f4f4",
  tunnel_major: "#f1f1f1",
  tunnel_highway: "#f1f1f1",

  pier: "#f0efec",
  buildings: "#e9e9e6",

  minor_service_casing: "#ebebeb",
  minor_casing: "#e4e4e4",
  link_casing: "#dddddd",
  major_casing_late: "#dddddd",
  highway_casing_late: "#d6d6d6",
  other: "#f7f7f7",
  minor_service: "#fbfbfb",
  minor_a: "#fbfbfb",
  minor_b: "#ffffff",
  link: "#ffffff",
  major_casing_early: "#dddddd",
  major: "#ffffff",
  highway_casing_early: "#d6d6d6",
  highway: "#ffffff",
  railway: "#d2d6d7",

  // The dusty rose that distinguishes Positron from a purely grey canvas.
  boundaries: "#dcc3c5",

  bridges_other_casing: "#eeeeee",
  bridges_minor_casing: "#e4e4e4",
  bridges_link_casing: "#dddddd",
  bridges_major_casing: "#dddddd",
  bridges_highway_casing: "#d6d6d6",
  bridges_other: "#f7f7f7",
  bridges_minor: "#ffffff",
  bridges_link: "#ffffff",
  bridges_major: "#ffffff",
  bridges_highway: "#ffffff",

  // Labels: Positron's blue-grey (#697b89) with a white halo throughout.
  roads_label_minor: "#8c9aa5",
  roads_label_minor_halo: "#ffffff",
  roads_label_major: "#78889a",
  roads_label_major_halo: "#ffffff",
  ocean_label: "#8fa3b3",
  // Place labels run darkest at the top of the hierarchy and lighten
  // downwards: country, city, state, neighbourhood, address. Upstream had
  // country lighter than city, which reads as backwards once the labels
  // are no longer in all caps -- the caps were doing the ranking, and with
  // them gone the colour has to.
  subplace_label: "#8a97a3",
  subplace_label_halo: "#ffffff",
  city_label: "#5b6b78",
  city_label_halo: "#ffffff",
  state_label: "#7b8a96",
  state_label_halo: "#ffffff",
  country_label: "#3c4b5a",
  address_label: "#9aa5ae",
  address_label_halo: "#ffffff",

  pois: {
    blue: "#6b8ba3",
    green: "#6f9478",
    lapis: "#6a7fa8",
    pink: "#b08599",
    red: "#b08287",
    slategray: "#8a8794",
    tangerine: "#b4917a",
    turquoise: "#7aa3a8",
  },

  landcover: {
    grassland: "#f0f3ec",
    barren: "#f6f4ec",
    urban_area: "#f3f3f1",
    farmland: "#f1f3ec",
    glacier: "#fcfcfc",
    scrub: "#f1f2ea",
    forest: "#edf1e9",
  },
};

// `portolan-light`: Portolan's own light flavor. Still a backdrop -- land
// stays near-white and roads stay pale -- but it carries more colour than
// Positron, on a warm paper base rather than a neutral one, with land cover
// differentiated enough to read as landscape: sage woodland, a warmer
// farmland tint, and muted teal water. Intended for data catalogs whose
// overlays are themselves colourful, so every hue here is held well below
// the saturation an overlay would use.
export const PORTOLAN_LIGHT = {
  background: "#f7f5f0",
  earth: "#f8f6f1",

  // Landscape greens: visible as landscape, not as a filled choropleth.
  park_a: "#e6eedd",
  park_b: "#cfe0bf",
  wood_a: "#e2ecd9",
  wood_b: "#c7dbb6",
  scrub_a: "#e9ecdb",
  scrub_b: "#d6e0ba",

  hospital: "#f2e9e7",
  industrial: "#eeedea",
  school: "#f0ece2",
  pedestrian: "#eeebe2",
  glacier: "#f4f7f8",
  sand: "#f3eddc",
  beach: "#f4ecd6",
  aerodrome: "#eceef0",
  runway: "#fbfaf7",
  zoo: "#e8eee4",
  military: "#eeece6",

  // Muted teal, warmer and less saturated than protomaps-light's cyan.
  water: "#bcd5dc",

  tunnel_other_casing: "#eae6dd",
  tunnel_minor_casing: "#eae6dd",
  tunnel_link_casing: "#e6e1d6",
  tunnel_major_casing: "#e2dccf",
  tunnel_highway_casing: "#ded6c6",
  tunnel_other: "#f3f0e9",
  tunnel_minor: "#f3f0e9",
  tunnel_link: "#f3f0e9",
  tunnel_major: "#f1ede4",
  tunnel_highway: "#f1ede4",

  pier: "#eeebe3",
  buildings: "#e6e1d6",

  // Warm tan casings instead of neutral grey: the main thing that keeps
  // this from reading as another grey canvas at city zooms.
  minor_service_casing: "#eae5db",
  minor_casing: "#e4ded1",
  link_casing: "#ddd5c4",
  major_casing_late: "#ddd5c4",
  highway_casing_late: "#d3c8b2",
  other: "#f4f1ea",
  minor_service: "#fdfcf9",
  minor_a: "#fdfcf9",
  minor_b: "#ffffff",
  link: "#ffffff",
  major_casing_early: "#ddd5c4",
  major: "#ffffff",
  highway_casing_early: "#d3c8b2",
  highway: "#fffdf7",
  railway: "#bfbdb2",

  boundaries: "#b9ae97",

  bridges_other_casing: "#eae5db",
  bridges_minor_casing: "#e4ded1",
  bridges_link_casing: "#ddd5c4",
  bridges_major_casing: "#ddd5c4",
  bridges_highway_casing: "#d3c8b2",
  bridges_other: "#f4f1ea",
  bridges_minor: "#ffffff",
  bridges_link: "#ffffff",
  bridges_major: "#ffffff",
  bridges_highway: "#fffdf7",

  // Labels: a warm slate that sits with the paper base rather than on it.
  roads_label_minor: "#938c7e",
  roads_label_minor_halo: "#fbfaf6",
  roads_label_major: "#7d776a",
  roads_label_major_halo: "#fbfaf6",
  ocean_label: "#7f9aa3",
  // Same ranking as Portolan Positron, in this flavor's warm family:
  // country darkest, then city, state, neighbourhood, address.
  subplace_label: "#8d8678",
  subplace_label_halo: "#fbfaf6",
  city_label: "#4f4a40",
  city_label_halo: "#fbfaf6",
  state_label: "#857c6e",
  state_label_halo: "#fbfaf6",
  country_label: "#3f3a30",
  address_label: "#9d9688",
  address_label_halo: "#fbfaf6",

  pois: {
    blue: "#3f7f9c",
    green: "#4f8a5c",
    lapis: "#52679e",
    pink: "#a85f84",
    red: "#a85f66",
    slategray: "#746f81",
    tangerine: "#a87242",
    turquoise: "#4f949b",
  },

  landcover: {
    grassland: "#e8efdd",
    barren: "#f3eedf",
    urban_area: "#eeece7",
    farmland: "#eaefd9",
    glacier: "#f6f9fa",
    scrub: "#ebeed8",
    forest: "#dfe9d4",
  },
};

// `portolan-bright`: a port of the Overture Maps Explorer's "default" flavor
// onto the Protomaps schema -- the brighter, higher-contrast counterpart to
// `portolan-light`. Where Portolan Light holds every hue below what an
// overlay would use, Bright does the opposite: a saturated sky-blue sea,
// land cover that reads as land cover at continental zooms, and warm cream
// land with white roads. For a catalog preview whose overlay is a single
// outline or a sparse point layer, that reads better than a near-blank
// canvas.
//
// Hex values are converted from the HSL in `style.json` ("Default") of
// `github.com/cholmes/overture-pmtiles-styles`, commit
// `a512b6e249dc25de597350824643504a98764bb6` (2026-05-06). This repository
// vendored that file at `basemaps/vendor/overture/style.json` while it still
// published Overture-sourced styles; those were withdrawn (issue #63) and the
// vendored copy went with them, so the upstream commit is the citation.
//
// The two schemas do not line up one-to-one. Tokens with no Overture source
// are called out below; so are the three places where following Overture
// exactly would read badly here.
export const PORTOLAN_BRIGHT = {
  // Overture's `background` (the cream behind everything) and its
  // `base-land-fill` (a warm near-white) map straight onto Protomaps'
  // `background`/`earth` pair, which play the same two roles.
  background: "#f0eae0",
  earth: "#f8f4f1",

  // Overture stages green land use in two classes -- `park` (parks,
  // national parks, golf courses) and `recreation` (gardens, pitches,
  // playgrounds) -- which is exactly the `_b`/`_a` split the Protomaps
  // generator wants: `_b` is the headline park fill, `_a` the lighter
  // small-green one.
  park_a: "#e7f4e6",
  park_b: "#d6ecd5",
  // No Overture equivalent: Overture folds woodland into its `park` class.
  // A half-step deeper than park, so forest reads as denser than lawn.
  wood_a: "#e1f1e0",
  wood_b: "#cde8cb",
  // No Overture equivalent either; derived from the hue of Overture's
  // `shrub` land cover (78deg), desaturated to land-use weight.
  scrub_a: "#ecf2de",
  scrub_b: "#dde9c5",

  hospital: "#f7eded", // Overture `medical`
  // No Overture equivalent (Overture styles no industrial land use); a
  // neutral warm grey from the same family as its `military` fill.
  industrial: "#f1efeb",
  school: "#f5f2e6", // Overture `college-university`
  // No Overture equivalent; sits between `earth` and `pier`.
  pedestrian: "#f2ece4",
  glacier: "#f3f5f7", // Overture land cover `snow`
  // No Overture equivalent; taken from the hue of its `barren` land cover.
  sand: "#f3eed8",
  beach: "#f7f0dc",
  aerodrome: "#e2e8f3", // Overture `infrastructure-airport`
  runway: "#d4dced", // Overture `infrastructure-aerialway` line
  // No Overture equivalent; the green family, a touch cooler than park.
  zoo: "#e8f1e7",
  military: "#f7f7f8",
  // Overture's `cemetery` fill (#edf0e5) has nowhere to go: the Protomaps
  // generator folds cemeteries into the same `park_b` branch as parks.

  // Overture draws ocean (hsl(200, 88%, 72%)) distinctly darker than lakes
  // and rivers (hsl(200, 98%, 83%)); Protomaps spends one token on both,
  // plus on the river and stream *lines*. Between the two, leaning to the
  // ocean end -- the thing a world-zoom preview is mostly made of.
  water: "#86d2f4",

  // Tunnels: no Overture equivalent (Overture draws no tunnel class). The
  // surface treatment below, one step darker, which is what the other
  // Portolan flavors do.
  tunnel_other_casing: "#e4e8ec",
  tunnel_minor_casing: "#e4e8ec",
  tunnel_link_casing: "#e4e8ec",
  tunnel_major_casing: "#dde1e6",
  tunnel_highway_casing: "#cfc7ba",
  tunnel_other: "#f4f5f6",
  tunnel_minor: "#f4f5f6",
  tunnel_link: "#f4f5f6",
  tunnel_major: "#f1f2f3",
  tunnel_highway: "#e0dbd2",

  pier: "#f3ede7", // Overture `infrastructure-pier`
  // Overture's building fill (#f3ede7) is a hair off its land (#f8f4f1) and
  // all but disappears. On a flavor whose point is contrast, buildings are
  // worth seeing, so this is Overture's hue taken a few steps darker.
  buildings: "#eee6dc",

  // Roads: Overture paints every road class white over a cool blue-grey
  // casing and reserves a warm tan for motorways alone. That carries the
  // hierarchy by hue rather than by lightness and ports cleanly, since the
  // Protomaps generator splits the same way -- `highway` is the motorway,
  // `major` the trunk/primary pair.
  minor_service_casing: "#e4e8ec",
  minor_casing: "#e4e8ec",
  link_casing: "#e4e8ec",
  major_casing_late: "#e4e8ec",
  highway_casing_late: "#cfc7ba",
  other: "#ffffff",
  minor_service: "#ffffff",
  minor_a: "#ffffff",
  minor_b: "#ffffff",
  link: "#ffffff",
  major_casing_early: "#e4e8ec",
  major: "#ffffff",
  highway_casing_early: "#cfc7ba",
  highway: "#e0dbd2",
  // Overture draws rail at 70% opacity; the Protomaps generator applies its
  // own 50% to `roads_rail`, so this is the opaque hue and the fade is left
  // to the generator.
  railway: "#dfd1b9",

  // Overture draws boundaries as a mid grey (hsl(0, 0%, 46%)) at 35-55%
  // opacity. Protomaps draws them opaque, at 0.7px and dashed, so the
  // literal hue would be far heavier than Overture's and the literal
  // *blend* (~#bebbb5) far too faint on a line that thin. This is between
  // them.
  boundaries: "#a8a29a",

  bridges_other_casing: "#e4e8ec",
  bridges_minor_casing: "#e4e8ec",
  bridges_link_casing: "#e4e8ec",
  bridges_major_casing: "#e4e8ec",
  bridges_highway_casing: "#cfc7ba",
  bridges_other: "#ffffff",
  bridges_minor: "#ffffff",
  bridges_link: "#ffffff",
  bridges_major: "#ffffff",
  bridges_highway: "#e0dbd2",

  // Labels: Overture sets road labels in a warm brown with a white halo and
  // every division label in neutral grey.
  roads_label_minor: "#8e8268",
  roads_label_minor_halo: "#ffffff",
  roads_label_major: "#786b54",
  roads_label_major_halo: "#ffffff",
  ocean_label: "#0d7ea0", // Overture `base-water-lake-river-label`
  // Overture ramps every division label from hsl(0, 0%, 18%) at z11 to
  // hsl(0, 0%, 57%) at z14 regardless of class -- a zoom ramp, not a
  // hierarchy, because Overture carries rank with size and halo instead.
  // The Protomaps generator has a token per class and no such ramp, so the
  // two endpoints become the two ends of the same country-darkest ranking
  // the other Portolan flavors use.
  subplace_label: "#7d7d7d",
  subplace_label_halo: "#ffffff",
  city_label: "#2e2e2e",
  city_label_halo: "#ffffff",
  state_label: "#6b6b6b",
  state_label_halo: "#ffffff",
  country_label: "#262626",
  address_label: "#919191",
  address_label_halo: "#ffffff",

  // No Overture equivalent: the vendored styles carry no POI symbol layers.
  // Portolan Light's hues, pushed up in saturation to sit with the rest of
  // this flavor.
  pois: {
    blue: "#2f7fa6",
    green: "#3f8c52",
    lapis: "#4461a8",
    pink: "#b2538a",
    red: "#b2525a",
    slategray: "#6c6880",
    tangerine: "#b36a2c",
    turquoise: "#3f9aa3",
  },

  // Land cover is the one place the two schemas genuinely disagree about
  // staging. Overture holds land cover until z11 and fades it out by z13,
  // so it sits *under* city detail; the Protomaps generator fades it out
  // between z5 and z7, so these fills carry the continental view alone and
  // are gone two zooms later. At Overture's saturation that hand-off reads
  // as the map losing its colour. Overture's hues, lifted ~6% in lightness,
  // make it a step rather than a cliff.
  landcover: {
    grassland: "#d0eeb9", // Overture `grass`
    barren: "#f2ecd9",
    urban_area: "#ece6de", // no Overture equivalent; the building family
    farmland: "#eff0c4", // Overture `crop`
    glacier: "#f6f8f9", // Overture `snow`
    scrub: "#e0eec0", // Overture `shrub`
    forest: "#b4e7b5",
  },
};

// `portolan-dark`: a port of the Overture Maps Explorer's "Dark" flavor onto
// the Protomaps schema, converted from the HSL in `style-dark.json` of the
// same repository and commit cited on `PORTOLAN_BRIGHT` above.
//
// Worth having next to `protomaps-dark` because the two make opposite calls
// about water. Protomaps Dark puts water *lighter* than land (#31353f over
// #1f1f1f), so the sea is the bright part of the frame. Overture's dark
// flavor puts water darker than land and tints the whole thing blue, which
// makes coastline read as a hole rather than a highlight and leaves the
// land as the surface an overlay is drawn on. This keeps that direction.
export const PORTOLAN_DARK = {
  background: "#181d25",
  earth: "#23272f",

  // Same `park`/`recreation` to `_b`/`_a` mapping as Bright.
  park_a: "#27302a",
  park_b: "#27352c",
  // No Overture equivalent (folded into `park`); a half-step deeper.
  wood_a: "#26322a",
  wood_b: "#28382d",
  // No Overture equivalent; from the hue of its `shrub` land cover.
  scrub_a: "#272c24",
  scrub_b: "#2a3026",

  hospital: "#2a2d32", // Overture `medical`
  industrial: "#22252a", // no Overture equivalent; its `military` family
  school: "#282c33", // Overture `college-university`
  pedestrian: "#262a30", // no Overture equivalent
  glacier: "#292c32", // Overture land cover `snow`
  sand: "#272522", // no Overture equivalent; its `barren` hue
  beach: "#2b2822",
  aerodrome: "#292e38", // Overture `infrastructure-airport`
  // Overture's aerialway line (#2a2f38) is indistinguishable from the
  // airport fill it sits on. Runways are the one thing an airport polygon
  // is read for, so this is lifted until the line is actually a line.
  runway: "#333845",
  zoo: "#263029", // no Overture equivalent
  military: "#22252a",

  // Overture's ocean (hsl(220, 25%, 8%)) against its lakes and rivers
  // (hsl(210, 20%, 14%)); one token covers both here, plus the river and
  // stream lines, so this leans to the lake end far enough that a river is
  // still visible against `earth`.
  water: "#19202a",

  tunnel_other_casing: "#2c3038",
  tunnel_minor_casing: "#2c3038",
  tunnel_link_casing: "#2c3038",
  tunnel_major_casing: "#2f333b",
  tunnel_highway_casing: "#34373e",
  tunnel_other: "#383c45",
  tunnel_minor: "#383c45",
  tunnel_link: "#383c45",
  tunnel_major: "#3c414a",
  tunnel_highway: "#43474f",

  pier: "#282c33", // Overture `infrastructure-pier`
  buildings: "#2b2f36",

  // Roads: Overture's dark flavor drops the hue hierarchy Bright uses and
  // carries everything on lightness instead -- one road fill for every
  // class, one casing, and a slightly lighter pair for motorways.
  minor_service_casing: "#32363e",
  minor_casing: "#32363e",
  link_casing: "#32363e",
  major_casing_late: "#32363e",
  highway_casing_late: "#3b3e45",
  other: "#40454f",
  minor_service: "#40454f",
  minor_a: "#40454f",
  minor_b: "#40454f",
  link: "#40454f",
  major_casing_early: "#32363e",
  major: "#40454f",
  highway_casing_early: "#3b3e45",
  highway: "#4b4f58",
  // Overture draws rail at 50% opacity; the generator applies its own 50%
  // to `roads_rail`, so this is lifted to land near Overture's result
  // rather than at a quarter of it.
  railway: "#4a4f59",

  // Overture's boundary hue (hsl(220, 15%, 30%)) at its 28-44% opacity
  // blends to roughly #2e343e against this land -- invisible on the
  // generator's 0.7px dashed line. Brightened until the line reads, which
  // is the same correction Bright's boundaries needed in the other
  // direction.
  boundaries: "#4e576a",

  bridges_other_casing: "#32363e",
  bridges_minor_casing: "#32363e",
  bridges_link_casing: "#32363e",
  bridges_major_casing: "#32363e",
  bridges_highway_casing: "#3b3e45",
  bridges_other: "#40454f",
  bridges_minor: "#40454f",
  bridges_link: "#40454f",
  bridges_major: "#40454f",
  bridges_highway: "#4b4f58",

  // Labels: Overture sets road labels flat at hsl(0, 0%, 62%) and halos
  // everything with the background colour. Road labels get a two-step
  // split here, as the generator expects, around that value.
  roads_label_minor: "#8f8f8f",
  roads_label_minor_halo: "#181d25",
  roads_label_major: "#adadad",
  roads_label_major_halo: "#181d25",
  ocean_label: "#4d90b2", // Overture `base-water-lake-river-label`
  // Overture's division ramp runs hsl(0, 0%, 65%) to hsl(0, 0%, 55%) -- a
  // ten-point span, much tighter than the light flavor's. Spread wider
  // here, because the Protomaps generator has no size ramp to lean on and
  // the ranking has to come from colour, as in the other Portolan flavors.
  subplace_label: "#949494",
  subplace_label_halo: "#181d25",
  city_label: "#c4c4c4",
  city_label_halo: "#181d25",
  state_label: "#a0a0a0",
  state_label_halo: "#181d25",
  country_label: "#d0d0d0",
  address_label: "#828282",
  address_label_halo: "#181d25",

  // No Overture equivalent; bright enough to read against the land fill,
  // in the same hue order as the other flavors.
  pois: {
    blue: "#7cbede",
    green: "#8cc98f",
    lapis: "#8fa3d8",
    pink: "#d891b4",
    red: "#d8908f",
    slategray: "#a8a6b4",
    tangerine: "#d8a874",
    turquoise: "#7cc3c6",
  },

  // Overture's dark land cover sits within two or three points of its land
  // fill, i.e. deliberately suppressed. Kept suppressed, but nudged apart
  // enough that the continental view -- the only zooms where the Protomaps
  // generator draws land cover at all -- is not perfectly flat.
  landcover: {
    grassland: "#283026", // Overture `grass`
    barren: "#2a2724",
    urban_area: "#2b2f36", // no Overture equivalent; the building family
    farmland: "#2a2d24", // Overture `crop`
    glacier: "#2b2f35", // Overture `snow`
    scrub: "#282d25", // Overture `shrub`
    forest: "#27332a",
  },
};

// `portolan-hybrid`: roads, boundaries and labels for drawing on top of
// satellite or aerial imagery -- the "hybrid" of a hybrid basemap, without
// the imagery.
//
// It ships no imagery source and no background, and `buildPortolanStyle()`
// drops every area fill (earth, land cover, land use, water, buildings) from
// the generated layer list, leaving lines and symbols over transparency. The
// client supplies the imagery underneath, as its own raster source beneath
// this style's layers.
//
// That is a deliberate split, not a shortcut. The Overture style this is
// modelled on embeds Esri World Imagery as a raster source; this service
// neither proxies nor re-hosts third-party imagery, and contracts.md §8's
// URL backstop would reject the style for naming a foreign host anyway.
// Shipping the overlay alone keeps the choice of imagery -- and its terms of
// use -- with whoever is actually displaying it.
//
// Everything is therefore tuned for legibility over a dark, noisy, arbitrary
// background: white or near-white marks, every label carrying a dark halo,
// and road fills slightly transparent so imagery reads through them rather
// than being blanked out.
const HALO = "rgba(0, 0, 0, 0.72)";

export const PORTOLAN_HYBRID = {
  // Transparent: the imagery below is the background. These fills are
  // filtered out of the generated layer list and are listed only because
  // the Flavor shape requires every key. Three tokens that look like they
  // belong in this group are not in it -- `earth`, `water` and `pier`
  // below -- because the generator spends them on marks that survive the
  // filter. Check before adding a key here.
  background: "rgba(0, 0, 0, 0)",
  park_a: "rgba(0, 0, 0, 0)",
  park_b: "rgba(0, 0, 0, 0)",
  hospital: "rgba(0, 0, 0, 0)",
  industrial: "rgba(0, 0, 0, 0)",
  school: "rgba(0, 0, 0, 0)",
  wood_a: "rgba(0, 0, 0, 0)",
  wood_b: "rgba(0, 0, 0, 0)",
  pedestrian: "rgba(0, 0, 0, 0)",
  scrub_a: "rgba(0, 0, 0, 0)",
  scrub_b: "rgba(0, 0, 0, 0)",
  glacier: "rgba(0, 0, 0, 0)",
  sand: "rgba(0, 0, 0, 0)",
  beach: "rgba(0, 0, 0, 0)",
  aerodrome: "rgba(0, 0, 0, 0)",
  zoo: "rgba(0, 0, 0, 0)",
  military: "rgba(0, 0, 0, 0)",
  buildings: "rgba(0, 0, 0, 0)",

  // The generator spends `earth` on the text-halo-color of `places_country`
  // and `pois`, not only on the dropped earth fill. Transparent here left
  // country names and every POI label as bare white text on arbitrary
  // imagery -- the two label classes most likely to land on bright ground,
  // and precisely what the halos exist to prevent.
  earth: HALO,

  // `pier` colours the `roads_pier` *line*, which survives the filter.
  // Transparent made it a dead layer; piers and jetties are visible
  // structures on imagery and worth drawing.
  pier: "rgba(255, 255, 255, 0.5)",

  // The water *fill* is filtered out while the river and stream *lines*
  // are kept, and both read this one token. A visible blue is what
  // separates a watercourse from a road here; left transparent, every
  // river disappeared.
  water: "rgba(146, 198, 224, 0.8)",

  // Runways read as lines over imagery, so these are kept.
  runway: "rgba(255, 255, 255, 0.55)",

  // Tunnels: visible but clearly subordinate, since the imagery shows no
  // tunnel at all.
  tunnel_other_casing: "rgba(0, 0, 0, 0.35)",
  tunnel_minor_casing: "rgba(0, 0, 0, 0.35)",
  tunnel_link_casing: "rgba(0, 0, 0, 0.35)",
  tunnel_major_casing: "rgba(0, 0, 0, 0.4)",
  tunnel_highway_casing: "rgba(0, 0, 0, 0.45)",
  tunnel_other: "rgba(255, 255, 255, 0.3)",
  tunnel_minor: "rgba(255, 255, 255, 0.3)",
  tunnel_link: "rgba(255, 255, 255, 0.35)",
  tunnel_major: "rgba(255, 255, 255, 0.4)",
  tunnel_highway: "rgba(255, 255, 255, 0.45)",

  // Roads: a dark casing gives the fill something to sit against on pale
  // imagery (desert, snow, cloud) as well as dark.
  //
  // The hierarchy is carried by warmth as well as brightness. All-white
  // roads at similar opacities turn a city into an undifferentiated white
  // web over imagery, so the residential end is held well back and only
  // motorways get the warm amber that every hybrid basemap uses to mark
  // them -- a muted khaki rather than a bright amber, the tone Google's
  // hybrid uses, which marks the road without glowing off the imagery.
  // Imagery reads through the lower classes rather than being painted out.
  minor_service_casing: "rgba(0, 0, 0, 0.34)",
  minor_casing: "rgba(0, 0, 0, 0.4)",
  link_casing: "rgba(0, 0, 0, 0.5)",
  major_casing_late: "rgba(0, 0, 0, 0.52)",
  highway_casing_late: "rgba(0, 0, 0, 0.6)",
  other: "rgba(255, 255, 255, 0.3)",
  minor_service: "rgba(255, 255, 255, 0.34)",
  minor_a: "rgba(255, 255, 255, 0.4)",
  minor_b: "rgba(255, 255, 255, 0.55)",
  link: "rgba(240, 230, 205, 0.8)",
  major_casing_early: "rgba(0, 0, 0, 0.52)",
  major: "rgba(246, 240, 225, 0.88)",
  highway_casing_early: "rgba(0, 0, 0, 0.6)",
  highway: "rgba(228, 209, 161, 0.95)",
  railway: "rgba(255, 255, 255, 0.42)",

  // Boundaries in the brand's yellow-green: the one hue here that no
  // satellite imagery produces naturally, so an administrative line is
  // never mistaken for something on the ground.
  boundaries: "rgba(192, 216, 91, 0.85)",

  bridges_other_casing: "rgba(0, 0, 0, 0.4)",
  bridges_minor_casing: "rgba(0, 0, 0, 0.45)",
  bridges_link_casing: "rgba(0, 0, 0, 0.5)",
  bridges_major_casing: "rgba(0, 0, 0, 0.5)",
  bridges_highway_casing: "rgba(0, 0, 0, 0.55)",
  bridges_other: "rgba(255, 255, 255, 0.34)",
  bridges_minor: "rgba(255, 255, 255, 0.55)",
  bridges_link: "rgba(240, 230, 205, 0.8)",
  bridges_major: "rgba(246, 240, 225, 0.88)",
  bridges_highway: "rgba(228, 209, 161, 0.95)",

  // Labels: white, stepped by opacity rather than by hue, every one of
  // them haloed.
  roads_label_minor: "rgba(255, 255, 255, 0.85)",
  roads_label_minor_halo: HALO,
  roads_label_major: "#ffffff",
  roads_label_major_halo: HALO,
  ocean_label: "rgba(225, 240, 245, 0.9)",
  subplace_label: "rgba(255, 255, 255, 0.85)",
  subplace_label_halo: HALO,
  city_label: "#ffffff",
  city_label_halo: HALO,
  state_label: "rgba(255, 255, 255, 0.8)",
  state_label_halo: HALO,
  country_label: "#ffffff",
  address_label: "rgba(255, 255, 255, 0.75)",
  address_label_halo: HALO,

  // Bright enough to hold up against imagery of any brightness; the
  // muted versions used by the light flavors disappear over dark ground.
  pois: {
    blue: "#a8dcf5",
    green: "#b6e8a2",
    lapis: "#b4c6f7",
    pink: "#f9bcde",
    red: "#ffb3a0",
    slategray: "#d6dbe6",
    tangerine: "#ffd194",
    turquoise: "#a5f0ec",
  },

  // Filtered out with the other fills; present because the shape needs it.
  landcover: {
    grassland: "rgba(0, 0, 0, 0)",
    barren: "rgba(0, 0, 0, 0)",
    urban_area: "rgba(0, 0, 0, 0)",
    farmland: "rgba(0, 0, 0, 0)",
    glacier: "rgba(0, 0, 0, 0)",
    scrub: "rgba(0, 0, 0, 0)",
    forest: "rgba(0, 0, 0, 0)",
  },
};

export const PORTOLAN_FLAVORS = [
  { id: "portolan-positron", name: "Portolan Positron", flavor: PORTOLAN_POSITRON },
  { id: "portolan-light", name: "Portolan Light", flavor: PORTOLAN_LIGHT },
  { id: "portolan-bright", name: "Portolan Bright", flavor: PORTOLAN_BRIGHT },
  {
    id: "portolan-dark",
    name: "Portolan Dark",
    flavor: PORTOLAN_DARK,
    // The only flavor here that does not take the upstream `light` sprite
    // sheet. Sprites are five prebuilt sheets with the ink baked in, and
    // `light`'s POI glyphs are dark marks -- invisible on this land fill.
    // `dark` is the sheet upstream's own `protomaps-dark` uses.
    sprite: "dark",
  },
  {
    id: "portolan-hybrid",
    name: "Portolan Hybrid",
    flavor: PORTOLAN_HYBRID,
    // Drop every area fill and the background, leaving lines and symbols
    // over transparency. See the comment on PORTOLAN_HYBRID above.
    overlayOnly: true,
    // The generator paints road shield text with `roads_label_major`, the
    // same token it uses for road name labels. Over imagery those labels
    // must be white, but a shield's white sprite pill then gets white text
    // on it and every shield reads blank. Shields are the one mark here
    // drawn on an opaque background of their own, so they get ink.
    shieldTextColor: "#1f2d36",
    // Water labels take their halo from `water`, which here must stay a
    // visible blue for the river lines. That left pale text on a pale blue
    // halo over imagery of unknown brightness, so they get the same dark
    // halo every other label has.
    waterLabelHaloColor: HALO,
  },
];
