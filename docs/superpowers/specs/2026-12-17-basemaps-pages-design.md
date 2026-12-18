# Basemaps: a landing page and a page per style

## Intent and why

The service publishes eleven basemap styles. Today the only way to find
them is a bare list of nineteen `set — style` links at the bottom of the
root page, which gives a reader the names and nothing else: not what a
style looks like, not which to pick, not how to use it. Catalogs already
solve this -- a single explanatory paragraph on the root, then a list
page, then a page per catalog -- and the basemaps should work the same
way.

Two readers hit this, and they want the same thing: someone landing cold
who does not know a basemap is on offer, and someone who found the style
URLs and cannot tell which of eleven to use. Both are answered by showing
what each style looks like and what to paste.

## Goals

- One paragraph on the root page, then a link out. The nineteen-link dump
  goes away.
- `/basemaps/` becomes a real page: what these are, then a preview of each
  main option, Portolan styles first.
- A page per style: a live map of that style alone, its URLs, and
  ready-to-paste snippets for MapLibre, QGIS and OpenLayers.
- Overture is labelled an experiment and explicitly not recommended yet.

## Non-goals

- No change to how styles are generated (`basemaps/build-styles.mjs`) or
  to the styles themselves.
- No new tile, style or TileJSON routes. Only HTML pages are added.
- No imagery hosted or proxied by this service.

## Anti-goals

- A page that is slow or heavy enough that a reader gives up before a
  preview draws.
- Any claim about Overture that the repo cannot back up.

## Constraints

- `pages.py` renders every page with Jinja2, `autoescape=True`, and every
  page carries a strict CSP meta tag (`CSP_CONTENT`): `default-src 'none'`,
  script/style from `'self'` and one pinned CDN (`unpkg.com`, MapLibre
  3.6.2 with SRI), `img-src 'self' data: blob:`, `connect-src 'self'`.
  No inline script anywhere; page data travels as `data-*` attributes.
- `test_every_page_has_strict_csp_meta_tag`, `test_every_page_is_tag_
  balanced_and_has_no_unsafe_constructs` and `test_only_known_hosts_appear_
  in_src_or_href` sweep every generated page. New pages must satisfy them.
- `portolan-hybrid` is `overlayOnly`: line and symbol layers only, no
  background, no fill. It is meaningless without imagery under it, and
  this service serves no global imagery (verified: the Sentinel-2
  quarterly mosaics publish no raster record at all, and nothing else
  served is global RGB).

## Approaches considered

1. **Static rendered tiles as previews.** `/rendered/basemaps/{name}/{z}/{x}/{y}.png`
   already works live for every style; previews would be plain `<img>`,
   no JS, no CSP change, trivially fast. Rejected by the user: a reader
   cannot pan or zoom, which is most of what "what does this style look
   like" means.
2. **A grid of live maps, one per style.** Every style visible and
   pannable at once, which makes comparison immediate. Rejected by the
   user: eight MapLibre instances on one page, and the lazy
   initialisation and shared-view plumbing needed to make that bearable,
   is a lot of machinery and runtime cost for a landing page.
3. **One live map with a style switcher** (chosen). A single map, a
   control naming each style, and the centre and zoom preserved across a
   switch so a reader compares the same place style by style. One
   MapLibre instance, far less JavaScript, and the comparison is
   sequential rather than side by side.

## The design

**Root page.** The `{% if basemaps %}` list section is replaced by one
paragraph in the same voice as the catalogs paragraph, ending in a link
to `/basemaps/`. The `convenience layer` wording and the `/catalogs/`
link stay (a test pins both).

**`/basemaps/` (new).** Intro paragraph, then one live map with a
switcher over the styles -- Portolan first (the three `portolan-*`),
then Protomaps (the five `protomaps-*`) -- each named, with a one-line
description and a link to its own page. Switching preserves centre and
zoom so the same place can be read style by style. Then an
"Experimental" section for the three `overture-*` styles, carrying a
plain statement that they are not recommended: this service reads
Overture's own release PMTiles through a CDN, and those are a
data-distribution export, not a basemap pyramid built for cartography.

**`/basemaps/{name}/` (new, one per style).** A full-width live map of
that style, its style URL, the set it draws on, attribution, licence,
zoom range, and `<details>` snippets for MapLibre, QGIS and OpenLayers,
matching `_tileset_section.html`'s existing pattern.

**The hybrid style** additionally loads EOX's EOxCloudless Sentinel-2
tiles beneath the overlay, since the style is meaningless without
imagery and this service has none to offer. This is a stopgap: the
imagery source is defined in one place so it can be swapped for the
Source Cooperative Sentinel-2 quarterly mosaics once those are served as
raster tiles. The pages that embed it get a widened
CSP allowing `https://tiles.maps.eox.at` in `connect-src` only -- MapLibre
3.6.2 fetches a raster tile through `makeRequest` and `createImageBitmap`,
never `new Image()`, so `img-src 'self' data: blob:` already covers the
decoded bitmap and widening it too would buy nothing. Every other page
keeps the existing strict policy. EOxCloudless is
CC BY-NC-SA 4.0 -- non-commercial only, binding on direct endpoint use --
so the page carries EOX's exact attribution string and says plainly that
a reader's own use needs their own imagery and their own terms.

## Left to the builder

- The switcher's form (buttons, radios or a select) and how it shows
  which style is current.
- Whether the Overture styles appear as switcher options or only as
  links.
- The exact one-line description per style, drawn from `README.md`'s
  existing prose and `basemaps/portolan-flavors.mjs`.
