// Two hand-authored colour flavors for the Protomaps/OpenStreetMap basemap,
// served as `/basemaps/styles/portolan-{positron,light}.json`.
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
  subplace_label: "#8a97a3",
  subplace_label_halo: "#ffffff",
  city_label: "#5b6b78",
  city_label_halo: "#ffffff",
  state_label: "#9aa7b2",
  state_label_halo: "#ffffff",
  country_label: "#697b89",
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
  subplace_label: "#8d8678",
  subplace_label_halo: "#fbfaf6",
  city_label: "#4f4a40",
  city_label_halo: "#fbfaf6",
  state_label: "#9a9183",
  state_label_halo: "#fbfaf6",
  country_label: "#6e6659",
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

export const PORTOLAN_FLAVORS = [
  { id: "portolan-positron", name: "Portolan Positron", flavor: PORTOLAN_POSITRON },
  { id: "portolan-light", name: "Portolan Light", flavor: PORTOLAN_LIGHT },
];
