/* Search box, map preview, and pagination glue for tiles.portolan-sdi.org.
 *
 * No framework, no build step. Every page works without this file for
 * everything except the search box, the map preview, and (for a catalog
 * with more than 200 tilesets) the tilesets past the first 50: the markup
 * this file enhances is complete, readable HTML on its own.
 *
 * All data fetched here (via fetch()) comes from this same origin
 * (catalogs/{catalog}/index.json, tilejson.json, published style JSON) --
 * CSP's connect-src 'self' never needs to allow anything else.
 *
 * renderRemainingTilesets (used for the 51st tileset onward, review fix
 * round 1, item 4) builds the exact same facts the server template shows
 * for the first 50: title, status, zoom range, the full layer list, the
 * XYZ tile URL, TileJSON, each published style, attribution, license, the
 * "Use in QGIS"/"Use in MapLibre" snippets, and the publisher's source --
 * from the same catalog-index entry shape documents.py builds, via
 * createElement/textContent only (never innerHTML), with a link only ever
 * placed after an "https:" scheme check.
 */
(function () {
  "use strict";

  // The exact label text each tileset fact is shown under -- kept as one
  // list so the server template (catalog_detail.html's <dt> elements) and
  // this script are provably showing the same set of facts.
  // Review fix round 2, item 1: a page lists at most this many layer ids
  // per tileset (with a "+N more" count), mirroring pages.py's
  // MAX_LAYERS_SHOWN_ON_PAGE -- the fetched catalog index document itself
  // carries at most 100 ids (documents.MAX_LAYERS_IN_INDEX_ENTRY) plus a
  // layer_count integer with the true total, so this script caps display
  // and counts the remainder the same way the server-rendered sections do.
  var MAX_LAYERS_SHOWN_ON_PAGE = 100;

  // Review fix round 3, item 1d: a publisher URL shown as its own link
  // text (mirrors sanitize.display_text / pages.py's
  // MAX_URL_DISPLAY_LENGTH) is truncated to this length; the href itself
  // always keeps the full URL.
  var MAX_URL_DISPLAY_LENGTH = 200;
  var CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/g;
  var BIDI_CONTROL_RE = /[‪-‮⁦-⁩]/g;

  function displayText(text, limit) {
    if (typeof text !== "string") {
      return "";
    }
    var cleaned = text.replace(CONTROL_CHAR_RE, "").replace(BIDI_CONTROL_RE, "");
    if (cleaned.length <= limit) {
      return cleaned;
    }
    return cleaned.slice(0, limit) + "…";
  }

  var FIELD_LABELS = {
    ZOOM: "Zoom range",
    LAYERS: "Layers",
    TILE_URL: "Tile URL",
    TILEJSON: "TileJSON",
    RENDERED_URL: "Rendered tile URL",
    STYLES: "Styles",
    ATTRIBUTION: "Attribution",
    LICENSE: "License",
    SOURCE: "Publisher source (original archive)",
    QGIS: "Use in QGIS",
    MAPLIBRE: "Use in MapLibre",
    OPENLAYERS: "Use in OpenLayers",
  };

  // --- a parsed https-URL check, equivalent to pages.py's is_https_url
  // (review fix round 2, item 4: the previous /^https:/i prefix test was
  // too naive -- it would accept "https:alert(1)" or "https:\\evil.com"
  // as if they had a real hostname, and would not reject an embedded
  // username/password). Anything that fails this renders as plain text
  // via appendSourceLink, never as a link. -----------------------------

  function isHttpsUrl(value) {
    if (!value) {
      return false;
    }
    var url;
    try {
      url = new URL(value);
    } catch (e) {
      return false;
    }
    if (url.protocol !== "https:" || !url.hostname) {
      return false;
    }
    return !url.username && !url.password;
  }

  function initSearch(inputId, containerId, itemSelector) {
    var input = document.getElementById(inputId);
    var container = document.getElementById(containerId);
    if (!input || !container) {
      return;
    }
    input.addEventListener("input", function () {
      var query = input.value.trim().toLowerCase();
      var items = container.querySelectorAll(itemSelector);
      for (var i = 0; i < items.length; i++) {
        var item = items[i];
        var text = (item.textContent || "").toLowerCase();
        item.hidden = query.length > 0 && text.indexOf(query) === -1;
      }
    });
  }

  // --- outline preview style (mirrors pages.py's _maplibre_source, but for
  // a generated outline rather than a published style) --------------------

  function buildOutlineStyle(tileset) {
    // kind "raster" is both a raster PMTiles tileset and -- since the
    // raster-preview brief -- one of the catalog's own raster records
    // (contracts.md §18), whose picker option carries a TileJSON URL with
    // a concrete preset already substituted: either way the whole overlay
    // is one MapLibre raster source built from that one URL, which is why
    // a raster option needs no layer ids and no published style.
    if (tileset.kind === "raster") {
      return {
        version: 8,
        sources: { preview: { type: "raster", url: tileset.tilejsonUrl, tileSize: 256 } },
        layers: [{ id: "preview-raster", type: "raster", source: "preview" }],
      };
    }
    // review fix round 1, item 2: one fill/line/circle group per known
    // layer id, from the FULL layer list (not just the default-shown
    // subset) -- and never a layer with no "source-layer" at all, which
    // MapLibre rejects at style validation. No known layers -> no style
    // to build; the caller shows "no preview available" instead.
    if (!tileset.layers.length) {
      return null;
    }
    var layers = [];
    tileset.layers.forEach(function (name, i) {
      var base = { source: "preview", "source-layer": name };
      layers.push(
        Object.assign({ id: "preview-fill-" + i, type: "fill" }, base, {
          paint: { "fill-color": "#1d5fae", "fill-opacity": 0.25 },
        })
      );
      layers.push(
        Object.assign({ id: "preview-line-" + i, type: "line" }, base, {
          paint: { "line-color": "#1d5fae", "line-width": 1 },
        })
      );
      layers.push(
        Object.assign({ id: "preview-circle-" + i, type: "circle" }, base, {
          paint: { "circle-color": "#1d5fae", "circle-radius": 3 },
        })
      );
    });
    return {
      version: 8,
      sources: { preview: { type: "vector", url: tileset.tilejsonUrl } },
      layers: layers,
    };
  }

  // --- combining the preview's basemap with the tileset's own overlay
  // style (preview-map brief part 1) ---------------------------------------

  // A copy of every key of ``obj`` (a style's "sources" or "layers" id
  // space) renamed under ``prefix``, so merging two independently-built
  // styles can never collide one's source/layer ids with the other's
  // (e.g. a basemap's own "background" layer against a published style's
  // layer of the same name).
  function namespacedSources(sources, prefix) {
    var result = {};
    Object.keys(sources || {}).forEach(function (key) {
      result[prefix + key] = sources[key];
    });
    return result;
  }

  function namespacedLayers(layers, prefix) {
    return (layers || []).map(function (layer) {
      var copy = Object.assign({}, layer, { id: prefix + layer.id });
      if (layer.source) {
        copy.source = prefix + layer.source;
      }
      return copy;
    });
  }

  // The basemap's layers underneath, the overlay's (the tileset's own
  // generated outline or published style) on top -- preview-map brief
  // part 1: "the tileset's layers go on top of the basemap's". Returns
  // ``overlayStyle`` unchanged when there is no basemap (fetch failed, no
  // basemap built, or the page carries no ``data-basemap-url`` at all):
  // the basemap is an enhancement, never a dependency. ``glyphs`` is
  // taken from the basemap when there is one -- contracts.md §8 fixes
  // every rebuilt style's glyphs at the same
  // ``{PUBLIC_BASE}/basemaps/fonts/{fontstack}/{range}.pbf`` template, so
  // either style's value would resolve identically; the basemap's is
  // simply always present when this merge runs at all.
  //
  // Fix round 1, F5: ``sprite`` is taken from the basemap the same way.
  // Without it, MapLibre logs "Image ... could not be loaded" for every
  // basemap icon layer and draws no icons at all -- there was no
  // ``sprite`` anywhere in the combined style. A mirrored collection
  // style never carries its own ``sprite`` (contracts.md §8: dropped
  // when a published style is rebuilt), so there is no real conflict in
  // phase 1; if an overlay ever did carry one, the basemap's still wins
  // here and the overlay's is dropped. With no basemap, ``overlayStyle``
  // is returned unchanged above, so this can never add a ``sprite`` key
  // that was not already there.
  function buildCombinedStyle(basemapStyle, overlayStyle) {
    if (!overlayStyle) {
      return null;
    }
    if (!basemapStyle) {
      return overlayStyle;
    }
    var combined = {
      version: 8,
      sources: Object.assign(
        {},
        namespacedSources(basemapStyle.sources, "basemap-"),
        namespacedSources(overlayStyle.sources, "overlay-")
      ),
      layers: namespacedLayers(basemapStyle.layers, "basemap-").concat(
        namespacedLayers(overlayStyle.layers, "overlay-")
      ),
      glyphs: basemapStyle.glyphs,
    };
    if (basemapStyle.sprite) {
      combined.sprite = basemapStyle.sprite;
    }
    return combined;
  }

  //: Fix round 1, F1 ruling: one named constant -- no single style/
  //: basemap fetch may stay pending longer than this; an abort/timeout
  //: resolves ``null`` exactly like a 404 or a network error, so a hung
  //: request can never block the preview for ever.
  var STYLE_FETCH_TIMEOUT_MS = 8000;

  // A style document fetched from this same origin (CSP's connect-src
  // 'self'), or ``null`` on any failure (network error, non-2xx status,
  // invalid JSON, or the ``STYLE_FETCH_TIMEOUT_MS`` abort) -- never
  // thrown, so a missing/broken/hanging basemap or mirrored style
  // degrades to "no preview" / "basemap-less preview" rather than
  // breaking or blocking the page.
  //
  // ``deps`` is test-only (fix round 1, F1): production code (below)
  // never passes it, so ``fetch``/``setTimeout``/``clearTimeout`` are
  // always the real globals there; a test injects a ``fetchFn`` that
  // never resolves plus a fake ``setTimeoutFn`` so the abort path is
  // exercised without ever sleeping for real.
  function fetchStyleJson(url, deps) {
    var fetchFn = (deps && deps.fetchFn) || fetch;
    var setTimeoutFn = (deps && deps.setTimeoutFn) || setTimeout;
    var clearTimeoutFn = (deps && deps.clearTimeoutFn) || clearTimeout;
    var controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    var timeoutId = setTimeoutFn(function () {
      if (controller) {
        controller.abort();
      }
    }, STYLE_FETCH_TIMEOUT_MS);
    return fetchFn(url, controller ? { signal: controller.signal } : undefined)
      .then(function (response) {
        if (!response.ok) {
          throw new Error("style fetch failed: " + response.status);
        }
        return response.json();
      })
      .catch(function () {
        return null;
      })
      .then(function (result) {
        clearTimeoutFn(timeoutId);
        return result;
      });
  }

  // --- sequencing the basemap against the overlay for one load() call
  // (fix round 1, F1 + F2) --------------------------------------------------

  //: Fix round 1, F1 ruling: one named constant -- the first render waits
  //: for the basemap at most this long; past it, the overlay is shown on
  //: its own (exactly as before the basemap existed), and the basemap --
  //: if and when it still resolves, non-null -- upgrades the preview
  //: exactly once. A basemap that resolves ``null`` instead is never
  //: retried.
  var BASEMAP_GRACE_PERIOD_MS = 1500;

  //: Distinguishes "the grace period elapsed before the basemap
  //: settled" from an ordinary ``null`` result (a 404, a parse failure,
  //: a timeout): only the latter is a real basemap answer that must
  //: never be retried; the former is merely still pending and gets
  //: exactly one later chance to upgrade the preview.
  var BASEMAP_PENDING = { basemapPending: true };

  // ``promise``'s own value if it settles within ``ms``, else
  // ``timeoutValue`` -- without cancelling ``promise`` itself, which
  // keeps running in the background for a caller that still wants its
  // eventual result (the F1 late upgrade).
  function raceWithTimeout(promise, ms, timeoutValue, setTimeoutFn) {
    return new Promise(function (resolve) {
      var settled = false;
      setTimeoutFn(function () {
        if (!settled) {
          settled = true;
          resolve(timeoutValue);
        }
      }, ms);
      promise.then(function (value) {
        if (!settled) {
          settled = true;
          resolve(value);
        }
      });
    });
  }

  // The pure, DOM-free sequencing for one load() call -- extracted so the
  // fix round 1 F1/F2 scenarios are unit-testable without a real MapLibre
  // map, real timers or a real network:
  //
  // - the overlay is never delayed by the basemap: ``onRender`` fires as
  //   soon as the overlay resolves AND either the basemap has already
  //   settled or ``graceMs`` has elapsed, whichever is first (F1).
  // - a basemap still pending at that point gets exactly one later
  //   chance: if/when ``basemapPromise`` itself resolves to a non-null
  //   style, ``onUpgrade`` fires once with the combined style; a
  //   ``null`` result is never retried (F1).
  // - ``isCurrent`` (F2's staleness guard) is re-checked before every one
  //   of those callbacks, so a load() superseded by a later selection
  //   never renders or upgrades anything.
  function runPreviewLoad(deps) {
    var basemapPromise = deps.basemapPromise;
    var overlayPromise = deps.overlayPromise;
    var graceMs = deps.graceMs;
    var setTimeoutFn = deps.setTimeoutFn;
    var isCurrent = deps.isCurrent;
    var onRender = deps.onRender;
    var onUpgrade = deps.onUpgrade;

    var racedBasemap = raceWithTimeout(basemapPromise, graceMs, BASEMAP_PENDING, setTimeoutFn);

    overlayPromise.then(function (overlayStyle) {
      if (!isCurrent()) {
        return;
      }
      racedBasemap.then(function (racedBasemapStyle) {
        if (!isCurrent()) {
          return;
        }
        var pending = racedBasemapStyle === BASEMAP_PENDING;
        var basemapStyle = pending ? null : racedBasemapStyle;
        onRender(buildCombinedStyle(basemapStyle, overlayStyle));

        if (pending) {
          basemapPromise.then(function (lateBasemapStyle) {
            if (!isCurrent() || lateBasemapStyle === null) {
              return;
            }
            var combined = buildCombinedStyle(lateBasemapStyle, overlayStyle);
            if (combined !== null) {
              onUpgrade(combined);
            }
          });
        }
      });
    });
  }

  function parseLayersAttribute(value) {
    // review fix round 2, item 4: data-layers is JSON-encoded (never
    // comma-joined, which would split a layer id containing a comma into
    // bogus source-layer values). A malformed attribute -- there should
    // never be one, since the template builds it with |tojson -- yields
    // no known layers rather than throwing.
    if (!value) {
      return [];
    }
    try {
      var parsed = JSON.parse(value);
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function parseBounds(value) {
    if (!value) {
      return null;
    }
    var parts = value.split(",").map(Number);
    if (parts.length !== 4 || parts.some(function (n) { return !isFinite(n); })) {
      return null;
    }
    return [[parts[0], parts[1]], [parts[2], parts[3]]];
  }

  function initMapPreview() {
    var mapEl = document.getElementById("preview-map");
    var picker = document.getElementById("tileset-picker");
    var message = document.getElementById("preview-message");
    if (!mapEl || !picker || typeof maplibregl === "undefined") {
      return;
    }

    var map = new maplibregl.Map({
      container: "preview-map",
      style: { version: 8, sources: {}, layers: [] },
      center: [0, 0],
      zoom: 1,
    });
    map.addControl(new maplibregl.NavigationControl());

    // preview-map brief part 1: fetched once, up front; a missing
    // attribute, a 404, a network failure, or the STYLE_FETCH_TIMEOUT_MS
    // abort (fix round 1, F1) all resolve to null (never reject), in
    // which case runPreviewLoad() below falls back to exactly the
    // overlay-only behaviour this preview had before the basemap existed.
    var basemapUrl = mapEl.getAttribute("data-basemap-url");
    var basemapStylePromise = basemapUrl ? fetchStyleJson(basemapUrl) : Promise.resolve(null);

    // Fix round 1, F2: a monotonically increasing token captured at each
    // load() call. An async continuation from an older call becomes a
    // no-op once a newer one has started -- select A (a slow fetch),
    // then B (a fast one): A's late answer must never overwrite B's.
    var loadGeneration = 0;

    function selectedOption() {
      return picker.options[picker.selectedIndex] || null;
    }

    function showMap() {
      mapEl.hidden = false;
      if (message) {
        message.hidden = true;
      }
    }

    function showNoPreview() {
      mapEl.hidden = true;
      if (message) {
        message.hidden = false;
        message.textContent = "No preview available for this tileset.";
      }
    }

    // The overlay style for one <option>: the tileset's own mirrored
    // style (fetched, same as MapLibre would have fetched it from
    // map.setStyle(url) before this feature) when it has one, else the
    // generated outline style built synchronously -- never delayed by a
    // fetch of any kind (fix round 1, F1), wrapped in a resolved promise
    // so both branches join runPreviewLoad() the same way.
    function overlayStyleForOption(option) {
      var styleUrl = option.getAttribute("data-style-url");
      if (styleUrl) {
        return fetchStyleJson(styleUrl);
      }
      return Promise.resolve(
        buildOutlineStyle({
          kind: option.getAttribute("data-kind"),
          tilejsonUrl: option.getAttribute("data-tilejson-url"),
          layers: parseLayersAttribute(option.getAttribute("data-layers")),
        })
      );
    }

    function applyStyle(combined, option) {
      if (combined === null) {
        showNoPreview();
        return;
      }
      showMap();
      map.setStyle(combined);
      var bounds = parseBounds(option.getAttribute("data-bounds"));
      if (bounds) {
        map.fitBounds(bounds, { padding: 20, animate: false });
      }
    }

    function load() {
      var option = selectedOption();
      if (!option) {
        return;
      }
      var token = ++loadGeneration;
      runPreviewLoad({
        basemapPromise: basemapStylePromise,
        overlayPromise: overlayStyleForOption(option),
        graceMs: BASEMAP_GRACE_PERIOD_MS,
        setTimeoutFn: setTimeout,
        isCurrent: function () {
          return token === loadGeneration;
        },
        onRender: function (combined) {
          applyStyle(combined, option);
        },
        // The late upgrade (F1) only ever replaces a style this preview
        // is already showing -- the first render's applyStyle() already
        // fit the bounds, so the upgrade only needs setStyle.
        onUpgrade: function (combined) {
          map.setStyle(combined);
        },
      });
    }

    picker.addEventListener("change", load);
    map.on("load", load);
  }

  function addPickerOption(tileset) {
    var picker = document.getElementById("tileset-picker");
    if (!picker) {
      return;
    }
    var option = document.createElement("option");
    option.value = tileset.id;
    option.textContent = tileset.title || tileset.id;
    option.setAttribute("data-kind", tileset.kind || "vector");
    option.setAttribute("data-tilejson-url", tileset.tilejson_url || "");
    option.setAttribute("data-layers", JSON.stringify(tileset._layersShown || []));
    option.setAttribute("data-bounds", (tileset.bounds || []).join(","));
    if (tileset._styleLinks && tileset._styleLinks.length) {
      option.setAttribute("data-style-url", tileset._styleLinks[0].url);
    }
    // raster-preview brief: when the catalog also publishes raster records
    // (contracts.md §18), the picker's tileset options live in a
    // "Tilesets" <optgroup> with this id and the raster ones in a
    // "Rasters" group after it, so a tileset fetched from the catalog
    // index belongs in that first group -- appending it to the <select>
    // itself would list it after every raster. With no raster records
    // there is no group at all and this is the plain append it always was.
    var group = document.getElementById("tileset-options");
    (group || picker).appendChild(option);
  }

  // --- the same two ready-to-paste snippets pages.py builds server-side --

  function qgisTilesUrl(tileset) {
    // review fix round 1, item 1: QGIS's Vector Tiles connection wants the
    // real MVT extension, .pbf, even though tiles_url (and TileJSON) keep
    // the generic .mvt. A raster tileset keeps its real image extension.
    if (tileset.kind !== "vector") {
      return tileset.tiles_url;
    }
    var dot = tileset.tiles_url.lastIndexOf(".");
    return tileset.tiles_url.slice(0, dot) + ".pbf";
  }

  function buildQgisSnippet(tileset, styleLinks) {
    var lines = [
      tileset.kind === "vector" ? "Layer type: Vector Tiles" : "Layer type: Raster",
      "URL: " + qgisTilesUrl(tileset),
      "Min. Zoom Level: " + tileset.minzoom,
      "Max. Zoom Level: " + tileset.maxzoom,
    ];
    if (styleLinks.length) {
      lines.push(
        "Style(s): " +
          styleLinks
            .map(function (link) {
              return link.url;
            })
            .join(", ")
      );
    }
    return lines.join("\n");
  }

  function buildMaplibreSnippet(tileset) {
    var sourceId = tileset.id.replace(/\//g, "-");
    var source =
      tileset.kind === "raster"
        ? { type: "raster", url: tileset.tilejson_url, tileSize: 256 }
        : { type: "vector", url: tileset.tilejson_url };
    var sources = {};
    sources[sourceId] = source;
    return JSON.stringify({ sources: sources }, null, 2);
  }

  // The "Use in OpenLayers" snippet, mirroring pages.py's
  // _openlayers_snippet exactly (pages-brief part 4): same import paths
  // (ol/layer/VectorTile.js + ol/source/VectorTile.js + ol/format/MVT.js
  // for vector, ol/layer/Tile.js + ol/source/XYZ.js for raster, checked
  // against the OpenLayers docs), same property order, same JSON-encoded
  // string/number literals. JSON.stringify never backslash-escapes a
  // non-ASCII character or U+2028/U+2029 either -- only '"', '\\' and the
  // C0 control characters are -- which is exactly why pages.py's
  // json.dumps(..., ensure_ascii=False) was required for byte parity.
  function buildOpenLayersSnippet(tileset, styleLinks) {
    var attribution = decodeAttributionEntities(tileset.attribution || "");
    var lines;
    if (tileset.kind === "raster") {
      lines = [
        "import TileLayer from 'ol/layer/Tile.js';",
        "import XYZ from 'ol/source/XYZ.js';",
        "",
        "const layer = new TileLayer({",
        "  source: new XYZ({",
      ];
    } else {
      lines = [
        "import VectorTileLayer from 'ol/layer/VectorTile.js';",
        "import VectorTileSource from 'ol/source/VectorTile.js';",
        "import MVT from 'ol/format/MVT.js';",
        "",
        "const layer = new VectorTileLayer({",
        "  source: new VectorTileSource({",
        "    format: new MVT(),",
      ];
    }
    lines.push("    url: " + JSON.stringify(tileset.tiles_url) + ",");
    lines.push("    minZoom: " + tileset.minzoom + ",");
    lines.push("    maxZoom: " + tileset.maxzoom + ",");
    if (attribution) {
      lines.push("    attributions: " + JSON.stringify(attribution) + ",");
    }
    lines.push("  }),");
    lines.push("});");
    if (styleLinks.length) {
      lines.push(
        "// A published style is available; apply it with ol-mapbox-style: " +
          styleLinks[0].url
      );
    }
    return lines.join("\n");
  }

  // The exact four entities sanitize.plain_attribution introduces, and
  // nothing else (review fix round 3, item 2 -- mirrors sanitize.py's
  // decode_plain_attribution_entities). A single regex alternation with
  // a replacement-function callback decodes each entity exactly once, in
  // its original position, in one left-to-right pass over the original
  // string -- never re-scanning text a replacement just produced, unlike
  // four chained .replace() calls (correct only as long as "&amp;" is
  // replaced dead last, an easy-to-break invariant this avoids needing
  // at all).
  var ATTRIBUTION_ENTITY_RE = /&amp;|&lt;|&gt;|&quot;/g;
  var ATTRIBUTION_ENTITY_MAP = { "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"' };

  function decodeAttributionEntities(text) {
    return text.replace(ATTRIBUTION_ENTITY_RE, function (match) {
      return ATTRIBUTION_ENTITY_MAP[match];
    });
  }

  // --- rendering one tileset section, structurally identical to the
  // server-rendered <section data-tileset-section> markup ------------------

  // The true number of layers a tileset has (review fix round 4, item
  // 1c), mirroring pages.py: the catalog index entry's layer_count when
  // it is a whole number at least as large as the id list it came with,
  // else the length of that list.
  function layerCount(tileset) {
    var layers = tileset.layers || [];
    var count = tileset.layer_count;
    if (typeof count !== "number" || !isFinite(count) || Math.floor(count) !== count) {
      return layers.length;
    }
    return count < layers.length ? layers.length : count;
  }

  // The same rule pages.py's _tileset_section applies (task-13 brief C2):
  // the catalog index entry carries at most 50 style keys plus the true
  // total as style_count, so "and N more" comes from that total.
  function styleCount(tileset, shown) {
    var count = tileset.style_count;
    if (typeof count !== "number" || !isFinite(count) || Math.floor(count) !== count) {
      return shown;
    }
    return count < shown ? shown : count;
  }

  function appendRow(dl, label, buildValue) {
    var dt = document.createElement("dt");
    dt.textContent = label;
    var dd = document.createElement("dd");
    buildValue(dd);
    dl.appendChild(dt);
    dl.appendChild(dd);
  }

  function appendSourceLink(parent, url) {
    if (isHttpsUrl(url)) {
      var link = document.createElement("a");
      link.href = url;
      link.rel = "noopener noreferrer nofollow";
      link.textContent = displayText(url, MAX_URL_DISPLAY_LENGTH);
      parent.appendChild(link);
    } else {
      var code = document.createElement("code");
      code.textContent = displayText(url, MAX_URL_DISPLAY_LENGTH);
      parent.appendChild(code);
    }
  }

  function appendDetails(section, summaryText, snippetText) {
    var details = document.createElement("details");
    var summary = document.createElement("summary");
    summary.textContent = summaryText;
    var pre = document.createElement("pre");
    pre.textContent = snippetText;
    details.appendChild(summary);
    details.appendChild(pre);
    section.appendChild(details);
  }

  function renderOneTileset(tileset, stylesByKey) {
    // review fix round 2, item 3: tileset.styles is the full style-key
    // list (catalog/collection-path/style-id), looked up here the same
    // way -- never by a bare style id, which two collections in the same
    // catalog commonly share (most publish a style called "default").
    var styleLinks = (tileset.styles || [])
      .map(function (key) {
        return stylesByKey[key];
      })
      .filter(function (style) {
        return style && style.url;
      });
    tileset._styleLinks = styleLinks;

    var layers = tileset.layers || [];
    var layersShown = layers.slice(0, MAX_LAYERS_SHOWN_ON_PAGE);
    // review fix round 4, item 1c: the index entry's layer_count is the
    // true total; the (capped) list's own length would always say "+0".
    var layersRemaining = layerCount(tileset) - layersShown.length;
    tileset._layersShown = layersShown;

    var section = document.createElement("section");
    section.className = "tileset";
    section.setAttribute("data-tileset-section", "");

    var heading = document.createElement("h3");
    heading.textContent = (tileset.title || tileset.id) + " ";
    var status = document.createElement("span");
    status.className = "status status-" + tileset.status;
    status.textContent = tileset.status;
    heading.appendChild(status);
    section.appendChild(heading);

    if (tileset.description) {
      var desc = document.createElement("p");
      desc.textContent = tileset.description;
      section.appendChild(desc);
    }

    var dl = document.createElement("dl");

    appendRow(dl, FIELD_LABELS.ZOOM, function (dd) {
      dd.textContent = tileset.minzoom + "–" + tileset.maxzoom;
    });
    appendRow(dl, FIELD_LABELS.LAYERS, function (dd) {
      if (!layersShown.length) {
        dd.textContent = "—";
        return;
      }
      var text = layersShown.join(", ");
      if (layersRemaining) {
        text +=
          " (+" +
          layersRemaining +
          " more; see the catalog's index.json for the full list)";
      }
      dd.textContent = text;
    });
    appendRow(dl, FIELD_LABELS.TILE_URL, function (dd) {
      var code = document.createElement("code");
      code.textContent = tileset.tiles_url;
      dd.appendChild(code);
    });
    appendRow(dl, FIELD_LABELS.TILEJSON, function (dd) {
      var link = document.createElement("a");
      link.href = tileset.tilejson_url;
      link.textContent = tileset.tilejson_url;
      dd.appendChild(link);
    });
    // task-15 brief: one example rendered-tile URL, straight from the
    // fetched catalog-index entry's own (already bounded) rendered_urls
    // dict -- never rebuilt here, mirroring pages.py's _tileset_section.
    var renderedUrls = tileset.rendered_urls || {};
    var renderedUrlKeys = Object.keys(renderedUrls);
    if (renderedUrlKeys.length) {
      appendRow(dl, FIELD_LABELS.RENDERED_URL, function (dd) {
        var code = document.createElement("code");
        code.textContent = renderedUrls[renderedUrlKeys[0]];
        dd.appendChild(code);
      });
    }
    if (styleLinks.length) {
      appendRow(dl, FIELD_LABELS.STYLES, function (dd) {
        var ul = document.createElement("ul");
        ul.className = "tileset-styles";
        styleLinks.forEach(function (style) {
          var li = document.createElement("li");
          var link = document.createElement("a");
          link.href = style.url;
          link.textContent = style.id;
          li.appendChild(link);
          if (style.notes && style.notes.length) {
            var notesUl = document.createElement("ul");
            notesUl.className = "notes";
            style.notes.forEach(function (note) {
              var noteLi = document.createElement("li");
              noteLi.textContent = note;
              notesUl.appendChild(noteLi);
            });
            li.appendChild(notesUl);
          }
          ul.appendChild(li);
        });
        dd.appendChild(ul);
        var remaining = styleCount(tileset, styleLinks.length) - styleLinks.length;
        if (remaining > 0) {
          var note = document.createElement("p");
          note.textContent =
            "…and " +
            remaining +
            " more; see the catalog's index.json for the full list.";
          dd.appendChild(note);
        }
      });
    }
    if (tileset.attribution) {
      appendRow(dl, FIELD_LABELS.ATTRIBUTION, function (dd) {
        // tileset.attribution is already HTML-entity-escaped plain text
        // (sanitize.plain_attribution, contracts.md §8); decode the four
        // entities it introduces before setting textContent so the two
        // renderers display identical characters (never innerHTML).
        dd.textContent = decodeAttributionEntities(tileset.attribution);
      });
    }
    if (tileset.license) {
      appendRow(dl, FIELD_LABELS.LICENSE, function (dd) {
        dd.textContent = tileset.license;
      });
    }
    appendRow(dl, FIELD_LABELS.SOURCE, function (dd) {
      appendSourceLink(dd, tileset.source_url);
      dd.appendChild(document.createTextNode(" — ours: "));
      var ours = document.createElement("a");
      ours.href = tileset.tilejson_url;
      ours.textContent = tileset.tilejson_url;
      dd.appendChild(ours);
      // pages-brief part 2: the field is only ever read here, never built
      // -- documents.py's browser_url already gated it to a safe https
      // href, so a present value is rendered exactly like any other link
      // (property assignment, never innerHTML/string concatenation).
      if (tileset.browser_url) {
        dd.appendChild(document.createTextNode(" — "));
        var browserLink = document.createElement("a");
        browserLink.href = tileset.browser_url;
        browserLink.rel = "noopener noreferrer nofollow";
        browserLink.textContent = "Open in Portolan Browser";
        dd.appendChild(browserLink);
      }
    });

    section.appendChild(dl);
    appendDetails(section, FIELD_LABELS.QGIS, buildQgisSnippet(tileset, styleLinks));
    appendDetails(section, FIELD_LABELS.MAPLIBRE, buildMaplibreSnippet(tileset));
    appendDetails(section, FIELD_LABELS.OPENLAYERS, buildOpenLayersSnippet(tileset, styleLinks));

    return section;
  }

  // The same sentence pages.py's truncation_notice builds, from the same
  // document (review fix round 5, ruling 5): when the catalog index itself
  // had to be truncated, neither the server-rendered page nor this script
  // may imply the listing is complete.
  function truncationNotice(index) {
    if (!index || !index.truncated) {
      return "";
    }
    var shown = (index.tilesets || []).length;
    return (
      "This catalog has " +
      index.tileset_count +
      " tilesets, more than this listing can hold: only the first " +
      shown +
      " appear here and in index.json."
    );
  }

  // The same sentence pages.py's styles_notice builds, from the same
  // document (task-13 brief C3): the catalog-level styles list is capped at
  // 500 entries, and the count that matters is the document's own
  // style_count, never the length of the capped list.
  function stylesNotice(index) {
    if (!index) {
      return "";
    }
    var total = index.style_count;
    var shown = (index.styles || []).length;
    if (typeof total !== "number" || !isFinite(total) || total <= shown) {
      return "";
    }
    return (
      "This catalog has " +
      total +
      " styles, more than this listing can hold: only the first " +
      shown +
      " appear here and in index.json."
    );
  }

  function showStylesNotice(index) {
    var text = stylesNotice(index);
    if (!text) {
      return;
    }
    var existing = document.getElementById("styles-notice");
    if (existing) {
      existing.textContent = text;
      return;
    }
    var notice = document.createElement("p");
    notice.className = "notice";
    notice.id = "styles-notice";
    notice.textContent = text;
    var container = document.getElementById("tileset-sections");
    if (container && container.parentNode) {
      container.parentNode.insertBefore(notice, container);
    }
  }

  function showTruncationNotice(index) {
    var text = truncationNotice(index);
    if (!text) {
      return;
    }
    var existing = document.getElementById("truncated-notice");
    if (existing) {
      existing.textContent = text;
      return;
    }
    var notice = document.createElement("p");
    notice.className = "notice";
    notice.id = "truncated-notice";
    notice.textContent = text;
    var container = document.getElementById("tileset-sections");
    if (container && container.parentNode) {
      container.parentNode.insertBefore(notice, container);
    }
  }

  function renderRemainingTilesets(tilesets, styles) {
    var container = document.getElementById("tileset-sections");
    if (!container) {
      return;
    }
    var stylesByKey = {};
    (styles || []).forEach(function (style) {
      stylesByKey[style.key] = style;
    });
    tilesets.forEach(function (tileset) {
      container.appendChild(renderOneTileset(tileset, stylesByKey));
      addPickerOption(tileset);
    });
  }

  // --- /basemaps/ and /basemaps/{name}/ live maps (basemaps-pages design
  // doc, 2026-12-17 switcher override) -----------------------------------
  //
  // Unlike initMapPreview() above, neither of these two init functions
  // needs to combine a basemap with an overlay style, or race a basemap
  // fetch against one: every basemap style URL here is already a complete,
  // self-contained MapLibre style, so map.setStyle(url) (a string, which
  // MapLibre fetches itself) is the whole job. The one thing neither style
  // document can supply is imagery under portolan-hybrid (it is
  // overlayOnly by design -- see pages.py's EOX_IMAGERY comment) -- that is
  // added/removed here, directly, as one small raster source+layer, rather
  // than through buildCombinedStyle's style-merging machinery, which exists
  // to combine a vector basemap with a tileset's own vector overlay, not to
  // add one raster layer under an otherwise-complete style.

  //: The source AND layer id the EOX imagery raster is added/removed
  //: under, on every map that can show it. One fixed id (not derived from
  //: anything per-page) is what makes "is it already there" a single
  //: map.getSource() check.
  var EOX_LAYER_ID = "eox-imagery";

  // The EOX raster source config from a map element's data-eox-* attributes
  // (pages.py's EOX_IMAGERY, written once per page by _basemaps_index_context
  // / _basemap_detail_context), or null when the page carries none -- a
  // style page for a non-hybrid style never has these attributes at all,
  // and that absence is exactly what tells this code never to touch the
  // map's sources/layers for imagery.
  function eoxSourceFromElement(mapEl) {
    var tileUrl = mapEl.getAttribute("data-eox-tile-url");
    if (!tileUrl) {
      return null;
    }
    var tileSize = parseInt(mapEl.getAttribute("data-eox-tile-size"), 10);
    var maxZoom = parseInt(mapEl.getAttribute("data-eox-max-zoom"), 10);
    var source = {
      type: "raster",
      tiles: [tileUrl],
      tileSize: isFinite(tileSize) ? tileSize : 256,
      attribution: mapEl.getAttribute("data-eox-attribution") || "",
    };
    if (isFinite(maxZoom)) {
      source.maxzoom = maxZoom;
    }
    return source;
  }

  // Adds the EOX raster source+layer beneath every other layer of
  // whatever style is currently loaded, unless it is already there.
  // Must only be called once the style has actually finished loading
  // (map.isStyleLoaded()) -- addLayer()'s beforeId lookup needs the
  // current style's own layer list to exist.
  function ensureEoxImagery(map, eoxSource) {
    if (!eoxSource || map.getSource(EOX_LAYER_ID)) {
      return;
    }
    map.addSource(EOX_LAYER_ID, eoxSource);
    var layers = map.getStyle().layers || [];
    // portolan-hybrid is overlayOnly (no background, no fill): its first
    // layer is already the bottom of the stack, so inserting before it
    // puts the imagery underneath everything, exactly where it belongs.
    var beforeId = layers.length ? layers[0].id : undefined;
    map.addLayer({ id: EOX_LAYER_ID, type: "raster", source: EOX_LAYER_ID }, beforeId);
  }

  // Removes the EOX raster source+layer if present -- a defensive, always-
  // idempotent cleanup run every time the switcher's shared map finishes
  // loading a style that is NOT portolan-hybrid. setStyle()'s own diffing
  // may already drop a source/layer absent from the target style on its
  // own; this makes that certain rather than assumed, at negligible cost
  // (two no-op checks) when it was not needed.
  function removeEoxImagery(map) {
    if (map.getLayer(EOX_LAYER_ID)) {
      map.removeLayer(EOX_LAYER_ID);
    }
    if (map.getSource(EOX_LAYER_ID)) {
      map.removeSource(EOX_LAYER_ID);
    }
  }

  // Whether a click on a basemap-switch link should be hijacked to switch
  // the shared map in place, instead of navigating. A plain left click
  // (no modifier) is the only case this code ever intercepts: a
  // middle-click, a ctrl/cmd/shift/alt-click, or any button but the
  // primary one are every browser's own "open in a new tab/window" or
  // "open in background" gestures, and the anchor's href -- a real link
  // to /basemaps/{name}/ in every case, switcher or not -- must keep
  // working for them exactly as if this script did not exist.
  function shouldInterceptClick(event) {
    if (event.button !== 0) {
      return false;
    }
    return !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey);
  }

  function initBasemapSwitcher() {
    var mapEl = document.getElementById("basemap-switcher-map");
    if (!mapEl || typeof maplibregl === "undefined") {
      return;
    }
    var links = Array.prototype.slice.call(
      document.querySelectorAll("[data-basemap-switch]")
    );
    if (!links.length) {
      return;
    }

    var eoxSource = eoxSourceFromElement(mapEl);
    var defaultStyleUrl = mapEl.getAttribute("data-default-style-url");
    var currentStyleName = mapEl.getAttribute("data-default-style-name") || "";
    var statusEl = document.getElementById("basemap-switch-status");

    var map = new maplibregl.Map({
      container: "basemap-switcher-map",
      style: defaultStyleUrl || { version: 8, sources: {}, layers: [] },
      center: [0, 20],
      zoom: 1,
    });
    map.addControl(new maplibregl.NavigationControl());

    // Review fix round 6, item 7: a style.load event is not reliably
    // attributable to the LATEST setStyle() call by reading currentStyleName
    // live -- maplibre-gl's own Style.loadURL() (3.6.2 source) only guards
    // clearing _loadStyleRequest against a stale response, not the _load()
    // call that follows it and fires style.load, so a request superseded by
    // a later switch can still complete and fire late. A fast
    // light -> hybrid click could then have light's own late style.load see
    // currentStyleName already reassigned to "portolan-hybrid" and add the
    // EOX raster under the still-displayed light style for a frame. Each
    // switch (including the map's own construction above) queues the name
    // it expects in the order it was requested; the one persistent listener
    // below always consumes the oldest queued name, so it acts on the style
    // that actually just finished loading, not whatever name is live by the
    // time the event arrives. Still one listener, not a fresh one-shot per
    // switch (fix-round-1-F2's reasoning, noted here before this comment
    // was rewritten, still holds against THAT pattern).
    var pendingStyleNames = [currentStyleName];

    map.on("style.load", function () {
      var name = pendingStyleNames.length ? pendingStyleNames.shift() : currentStyleName;
      if (name === "portolan-hybrid") {
        ensureEoxImagery(map, eoxSource);
      } else {
        removeEoxImagery(map);
      }
    });

    function cardTitle(link) {
      var titleEl = link.querySelector(".basemap-card-title");
      return titleEl ? titleEl.textContent : link.getAttribute("data-style-name");
    }

    function announce(text) {
      // Review fix round 6, item 6: the only visible evidence a switch
      // happened is the map canvas repainting and the clicked card's own
      // look -- nothing tells a screen-reader user anything changed.
      // role="status"/aria-live="polite" (basemaps_index.html) means this
      // is read out without moving focus off the card just clicked.
      if (statusEl) {
        statusEl.textContent = text;
      }
    }

    function setActiveLink(name) {
      links.forEach(function (link) {
        var isActive = link.getAttribute("data-style-name") === name;
        link.classList.toggle("is-active", isActive);
        if (isActive) {
          link.setAttribute("aria-current", "true");
        } else {
          link.removeAttribute("aria-current");
        }
      });
    }

    links.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (!shouldInterceptClick(event)) {
          return;
        }
        var name = link.getAttribute("data-style-name");
        var url = link.getAttribute("data-style-url");
        // Nothing to switch to, or it is already showing: let the click
        // navigate. Every card is a real link to that style's own page,
        // and says so ("See this style's own page"), so swallowing the
        // click here would make the selected card -- which is one of them
        // from first paint -- a dead link, keyboard included.
        if (!url || name === currentStyleName) {
          return;
        }
        event.preventDefault();
        var previous = currentStyleName;
        currentStyleName = name;
        setActiveLink(name);
        pendingStyleNames.push(name);
        announce("Now showing " + cardTitle(link) + ".");
        // A style URL that fails to load leaves the map showing the old
        // style; without this the card would keep claiming the new one.
        map.once("error", function () {
          // This request never reaches Style._load() (loadURL's own catch
          // swallows the failure first), so it will never shift off the
          // queue above on its own -- drop it here, or every later switch's
          // style.load would be matched against this dead entry instead.
          var idx = pendingStyleNames.indexOf(name);
          if (idx !== -1) {
            pendingStyleNames.splice(idx, 1);
          }
          if (currentStyleName !== name) return;
          currentStyleName = previous;
          setActiveLink(previous);
          announce("Could not load " + cardTitle(link) + "; still showing the previous style.");
        });
        // Diffed setStyle (MapLibre's default) never moves the camera --
        // style.ts's diff skips every setCenter/setZoom/setBearing/
        // setPitch command -- so the centre/zoom every card is compared
        // at is preserved for free; no manual jumpTo needed.
        map.setStyle(url);
      });
    });
  }

  function initBasemapDetailMap() {
    var mapEl = document.getElementById("basemap-detail-map");
    if (!mapEl || typeof maplibregl === "undefined") {
      return;
    }
    var styleUrl = mapEl.getAttribute("data-style-url");
    if (!styleUrl) {
      return;
    }
    var eoxSource = eoxSourceFromElement(mapEl);

    var map = new maplibregl.Map({
      container: "basemap-detail-map",
      style: styleUrl,
      center: [0, 20],
      zoom: 1,
    });
    map.addControl(new maplibregl.NavigationControl());
    map.on("style.load", function () {
      ensureEoxImagery(map, eoxSource);
    });
  }

  function initPagination() {
    var button = document.getElementById("load-more-tilesets");
    if (!button) {
      return;
    }
    var catalogId = button.getAttribute("data-catalog");
    var shown = parseInt(button.getAttribute("data-shown"), 10) || 0;
    button.addEventListener("click", function () {
      button.disabled = true;
      button.textContent = "Loading…";
      fetch("/catalogs/" + encodeURIComponent(catalogId) + "/index.json")
        .then(function (response) {
          if (!response.ok) {
            throw new Error("request failed: " + response.status);
          }
          return response.json();
        })
        .then(function (doc) {
          var rest = (doc.tilesets || []).slice(shown);
          renderRemainingTilesets(rest, doc.styles);
          // The index may itself be truncated (documents.py's per-document
          // limit): say so, rather than let the page look complete once
          // the button is gone.
          showTruncationNotice(doc);
          showStylesNotice(doc);
          var note = document.getElementById("pagination-note");
          if (note) {
            note.remove();
          }
        })
        .catch(function () {
          button.disabled = false;
          button.textContent = "Could not load the rest; try again";
        });
    });
  }

  // Guarded so this file can also be require()'d under Node (no `document`
  // global there) purely to unit-test its pure functions -- see the
  // CommonJS export guard just below, and tests/test_site_js.py's
  // Node-level tests (review fix round 3, item 3: this comment used to
  // name the wrong test file).
  if (typeof document !== "undefined") {
    document.addEventListener("DOMContentLoaded", function () {
      initSearch("catalog-search", "catalog-table-body", "tr");
      initSearch("tileset-search", "tileset-sections", "[data-tileset-section]");
      initMapPreview();
      initPagination();
      initBasemapSwitcher();
      initBasemapDetailMap();
    });
  }

  // CommonJS export guard: `typeof module` is "undefined" in every
  // browser, so this is a no-op there; it exists only so Node can
  // `require()` this file directly in tests, instead of duplicating this
  // script's logic in Python to test it.
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isHttpsUrl: isHttpsUrl,
      buildOutlineStyle: buildOutlineStyle,
      buildCombinedStyle: buildCombinedStyle,
      fetchStyleJson: fetchStyleJson,
      runPreviewLoad: runPreviewLoad,
      BASEMAP_GRACE_PERIOD_MS: BASEMAP_GRACE_PERIOD_MS,
      STYLE_FETCH_TIMEOUT_MS: STYLE_FETCH_TIMEOUT_MS,
      parseLayersAttribute: parseLayersAttribute,
      qgisTilesUrl: qgisTilesUrl,
      buildQgisSnippet: buildQgisSnippet,
      buildMaplibreSnippet: buildMaplibreSnippet,
      buildOpenLayersSnippet: buildOpenLayersSnippet,
      decodeAttributionEntities: decodeAttributionEntities,
      displayText: displayText,
      layerCount: layerCount,
      truncationNotice: truncationNotice,
      stylesNotice: stylesNotice,
      styleCount: styleCount,
      shouldInterceptClick: shouldInterceptClick,
      eoxSourceFromElement: eoxSourceFromElement,
      EOX_LAYER_ID: EOX_LAYER_ID,
    };
  }
})();
