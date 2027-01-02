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

  // --- a temporal raster's time axis (contracts.md §17/§18) ---------------

  //: A step label as a URL path segment: contracts.md §1's segment grammar,
  //: and never a dot run, which the edge rejects outright (issue #94). The
  //: labels this picker offers come from the service's own TileJSON, so
  //: they are already well-formed -- this is checked anyway, because a
  //: value that reaches a URL path on the strength of "the caller checked"
  //: is how a path segment gets smuggled in.
  //:
  //: The two lookaheads are what make the "never a dot run" claim true
  //: rather than merely intended (review of PR #121): a dot is legal
  //: INSIDE a label (every quarter is "2025.Q4"), so the charset has to
  //: admit it, and a charset that admits a dot admits a label that is
  //: nothing but dots. `(?!\.{1,2}$)` refuses exactly "." and "..", the
  //: two that are path segments in their own right; `(?!.*\.\.)` refuses
  //: any adjacent pair anywhere, which is the run the edge collapses.
  var STEP_LABEL_RE = /^(?!\.{1,2}$)(?!.*\.\.)[A-Za-z0-9._~:-]{1,200}$/;

  // The step choices to offer for a record, read from its per-preset
  // TileJSON (§8's "steps"/"default_step", the one exhaustive list of a
  // record's labels -- deliberately NOT copied into the catalog index or
  // baked into the page). Null for a document with no axis, which is every
  // non-temporal preset's TileJSON: the picker then stays hidden.
  function stepChoicesFromTileJson(doc) {
    var steps = doc && doc.steps;
    if (!Array.isArray(steps) || !steps.length) {
      return null;
    }
    var labels = steps.filter(function (step) {
      return typeof step === "string" && STEP_LABEL_RE.test(step);
    });
    if (!labels.length) {
      return null;
    }
    // "steps" is oldest-first and "default_step" is its newest member
    // (documents.py). A document that declares no default, or one whose
    // default is not among the steps it also declares, still gets a usable
    // picker rather than one with nothing selected.
    var declared = doc.default_step;
    var fallback = labels[labels.length - 1];
    return {
      steps: labels,
      defaultStep: labels.indexOf(declared) !== -1 ? declared : fallback,
    };
  }

  // One step's concrete tile URL, from the option's own
  // data-step-tiles-url pattern (pages.py's _step_tiles_url_template: a
  // "{step}" in the one position §17 accepts one). Null whenever either
  // side is missing or the label is not a plain segment, so a bad value
  // shows no tiles rather than requesting a reshaped path.
  function stepTilesUrl(template, step) {
    if (typeof template !== "string" || !template) {
      return null;
    }
    if (typeof step !== "string" || !STEP_LABEL_RE.test(step)) {
      return null;
    }
    return template.replace("{step}", step);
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
      // A chosen time step (contracts.md §17) has no TileJSON of its own --
      // §8 publishes one document per preset, not one per step -- so it is
      // added as a "tiles" array. In that form MapLibre has no document to
      // read the zoom range from, so the range the record's own TileJSON
      // declared is restated here; without it the preview would request
      // zooms the record does not serve. The default step needs none of
      // this: it is the step-less URL's own tiles (R10(a)), so it stays on
      // the "url" branch this function has always used.
      var source = { type: "raster", url: tileset.tilejsonUrl, tileSize: 256 };
      if (tileset.stepTiles) {
        source = { type: "raster", tiles: [tileset.stepTiles], tileSize: 256 };
        var zoom = tileset.stepZoom;
        if (zoom && typeof zoom.minzoom === "number") {
          source.minzoom = zoom.minzoom;
        }
        if (zoom && typeof zoom.maxzoom === "number") {
          source.maxzoom = zoom.maxzoom;
        }
      }
      return {
        version: 8,
        sources: { preview: source },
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

  function parseStylesAttribute(value) {
    // data-styles is the tileset's published styles, JSON-encoded by
    // |tojson exactly as data-layers is. Entries without a usable url are
    // dropped rather than becoming blank options, and a malformed
    // attribute yields no styles rather than throwing, so the preview
    // falls back to data-style-url -- what shipped before the picker.
    if (!value) {
      return [];
    }
    try {
      var parsed = JSON.parse(value);
      if (!Array.isArray(parsed)) {
        return [];
      }
      return parsed.filter(function (style) {
        return style && typeof style.url === "string" && style.url;
      });
    } catch (e) {
      return [];
    }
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

    //: Set for the duration of one load() whose cause was a step change
    //: rather than a change of record, so applyStyle leaves the view
    //: where the reader put it.
    var keepView = false;

    //: The selected record's time axis, as its own per-preset TileJSON
    //: declared it (contracts.md §8), plus the zoom range from that same
    //: document: a chosen step is added as a "tiles" array rather than a
    //: TileJSON "url", and in that form MapLibre has no document to read
    //: minzoom/maxzoom out of -- left unset it would request zooms the
    //: record does not serve. Null for every record with no axis, and
    //: until the document is in hand.
    var stepAxis = null;

    //: The step the reader picked, or null for the record's default --
    //: null, not the default's own label, because a default step and a
    //: step-less URL are the same tiles by contract (§17 R10(a)), so the
    //: default needs no step segment and gets the plain TileJSON path the
    //: preview already used.
    var currentStep = null;

    //: Fix round 1, F2's token, for the step-axis fetch: a late TileJSON
    //: for a record the reader has already navigated away from must not
    //: repopulate the picker.
    var stepFetchGeneration = 0;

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
      // The style picker wins when it holds a choice for THIS tileset;
      // syncStylePicker repopulates it before every load, so a stale URL
      // from the previously selected tileset can never be read here.
      var stylePicker = document.getElementById("style-picker");
      var styleUrl =
        (stylePicker && !stylePicker.disabled && stylePicker.value) ||
        option.getAttribute("data-style-url");
      if (styleUrl) {
        return fetchStyleJson(styleUrl);
      }
      return Promise.resolve(
        buildOutlineStyle({
          kind: option.getAttribute("data-kind"),
          tilejsonUrl: option.getAttribute("data-tilejson-url"),
          layers: parseLayersAttribute(option.getAttribute("data-layers")),
          // Null for the default step, which is the step-less URL's own
          // tiles (§17 R10(a)) -- so the common case still goes through
          // the TileJSON "url" branch, exactly as before this picker
          // existed.
          stepTiles: stepTilesUrl(
            option.getAttribute("data-step-tiles-url"),
            currentStep
          ),
          stepZoom: stepAxis,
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
      // Stepping through time must NOT move the map: the whole point of
      // the step picker is watching one place across steps, and a refit
      // on every change would throw the reader back out to the record's
      // world bounds. Only a change of record reframes.
      if (keepView) {
        return;
      }
      var bounds = parseBounds(option.getAttribute("data-bounds"));
      if (bounds) {
        map.fitBounds(bounds, { padding: 20, animate: false });
      }
    }

    function load(options) {
      var option = selectedOption();
      if (!option) {
        return;
      }
      keepView = !!(options && options.keepView);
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

    // Refill the style picker for the selected tileset, and report whether
    // it ended up with anything worth showing.
    //
    // Kept deliberately dumb: it rebuilds the options every time rather
    // than diffing, so there is no path where the picker's value belongs
    // to a tileset other than the one selected. Option 0 is the
    // collection's declared default (contracts.md orders styles "the
    // default style first"), so reopening on it is the documented
    // behaviour, not a guess.
    function syncStylePicker() {
      var row = document.getElementById("style-picker-row");
      var stylePicker = document.getElementById("style-picker");
      if (!row || !stylePicker) {
        return;
      }
      var option = selectedOption();
      var styles = option
        ? parseStylesAttribute(option.getAttribute("data-styles"))
        : [];
      stylePicker.innerHTML = "";
      styles.forEach(function (style) {
        var styleOption = document.createElement("option");
        styleOption.value = style.url;
        styleOption.textContent = style.title || style.url;
        stylePicker.appendChild(styleOption);
      });
      // One style is not a choice, so the row stays hidden and the picker
      // is disabled -- disabled, so overlayStyleForOption ignores its
      // value rather than racing the data-style-url it duplicates.
      var offerChoice = styles.length > 1;
      row.hidden = !offerChoice;
      stylePicker.disabled = !offerChoice;
      if (offerChoice) {
        stylePicker.selectedIndex = 0;
      }
    }

    // Refill the time-step picker for the selected record, and show the
    // pattern a reader would paste into their own client.
    //
    // Unlike syncStylePicker this cannot finish synchronously: the step
    // labels live in the record's own per-preset TileJSON (contracts.md
    // §8's steps/default_step, their one exhaustive list), which is
    // deliberately not copied into the catalog index or baked into the
    // page. So the row is hidden FIRST and revealed only once that
    // document is in hand -- the preview map itself is never made to wait
    // on this fetch (fix round 1, F1: a preview is never delayed by a
    // fetch of any kind), because the default step it already shows is
    // correct with or without a picker.
    function syncStepPicker() {
      var row = document.getElementById("step-picker-row");
      var stepPicker = document.getElementById("step-picker");
      var help = document.getElementById("step-help");
      if (!row || !stepPicker) {
        return;
      }
      var token = ++stepFetchGeneration;
      stepAxis = null;
      currentStep = null;
      row.hidden = true;
      stepPicker.innerHTML = "";
      if (help) {
        help.hidden = true;
      }
      var option = selectedOption();
      var pattern = option && option.getAttribute("data-step-tiles-url");
      if (!option || !option.getAttribute("data-temporal") || !pattern) {
        return;
      }
      var tilejsonUrl = option.getAttribute("data-tilejson-url");
      if (!tilejsonUrl) {
        return;
      }
      fetchStyleJson(tilejsonUrl).then(function (doc) {
        // F2's rule, for this fetch: the reader may have picked another
        // record while the document was in flight.
        if (token !== stepFetchGeneration) {
          return;
        }
        var choices = stepChoicesFromTileJson(doc);
        if (!choices) {
          return;
        }
        stepAxis = {
          minzoom: typeof doc.minzoom === "number" ? doc.minzoom : null,
          maxzoom: typeof doc.maxzoom === "number" ? doc.maxzoom : null,
        };
        choices.steps.forEach(function (step) {
          var stepOption = document.createElement("option");
          stepOption.value = step;
          stepOption.textContent = step;
          stepPicker.appendChild(stepOption);
        });
        // Opens on the default step -- the one the map is already showing,
        // so revealing the picker never changes what the reader sees.
        stepPicker.value = choices.defaultStep;
        stepPicker.setAttribute("data-default-step", choices.defaultStep);
        row.hidden = false;
        if (help) {
          var patternEl = document.getElementById("step-pattern");
          if (patternEl) {
            patternEl.textContent = pattern;
          }
          var note = document.getElementById("step-default-note");
          if (note) {
            note.textContent =
              "This record serves " +
              choices.steps.length +
              " steps, from " +
              choices.steps[0] +
              " to " +
              choices.steps[choices.steps.length - 1] +
              ". Its default step is " +
              choices.defaultStep +
              ".";
          }
          help.hidden = false;
        }
      });
    }

    picker.addEventListener("change", function () {
      syncStylePicker();
      syncStepPicker();
      load();
    });
    var stylePickerEl = document.getElementById("style-picker");
    if (stylePickerEl) {
      stylePickerEl.addEventListener("change", load);
    }
    var stepPickerEl = document.getElementById("step-picker");
    if (stepPickerEl) {
      stepPickerEl.addEventListener("change", function () {
        // The default step is carried as null, not as its own label, so
        // the common case keeps using the record's TileJSON rather than a
        // step URL that resolves to the same tiles (§17 R10(a)).
        var chosen = stepPickerEl.value;
        currentStep =
          chosen && chosen !== stepPickerEl.getAttribute("data-default-step")
            ? chosen
            : null;
        load({ keepView: true });
      });
    }
    map.on("load", function () {
      syncStylePicker();
      syncStepPicker();
      load();
    });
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
      // Same shape and the same guard the server applies in
      // _tileset_option.html, so a tileset fetched from the catalog index
      // gets the style picker too rather than silently offering only its
      // first style. Order is the index's, which documents.py puts
      // default-first.
      if (tileset._styleLinks.length > 1) {
        option.setAttribute(
          "data-styles",
          JSON.stringify(
            tileset._styleLinks.map(function (link) {
              return { url: link.url, title: link.title || link.id || link.url };
            })
          )
        );
      }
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
  // document can supply is imagery under an overlay style (each is
  // overlayOnly by design -- see pages.py's HYBRID_IMAGERY comment) -- that is
  // added/removed here, directly, as one small raster source+layer, rather
  // than through buildCombinedStyle's style-merging machinery, which exists
  // to combine a vector basemap with a tileset's own vector overlay, not to
  // add one raster layer under an otherwise-complete style.

  //: The source AND layer id the hybrid imagery raster is added/removed
  //: under, on every map that can show it. One fixed id (not derived from
  //: anything per-page) is what makes "is it already there" a single
  //: map.getSource() check.
  var IMAGERY_LAYER_ID = "hybrid-imagery";

  // The hybrid imagery raster source config from a map element's data-imagery-* attributes
  // (pages.py's HYBRID_IMAGERY, written once per page by _basemaps_index_context
  // / _basemap_detail_context), or null when the page carries none -- a
  // style page for a ground style never has these attributes at all,
  // and that absence is exactly what tells this code never to touch the
  // map's sources/layers for imagery.
  // The overlay style names a page offers, from data-overlay-styles
  // (pages.py's _overlay_style_names, written alongside the data-imagery-*
  // block). Returns a membership test rather than a list, because that is
  // the only question any caller has.
  //
  // 2026-12-24: this replaces `name === "portolan-hybrid"` at the two call
  // sites below. That literal was written when portolan-hybrid was the only
  // overlay; portolan-paper-hybrid made it wrong, and wrong in the silent
  // direction -- removeHybridImagery() ran instead, so the style drew lines and
  // labels over an empty canvas while the page still carried the
  // imagery attribution. The server already knew the answer (basemapmeta
  // .OVERLAY_STYLE_IDS); it just was not telling the client.
  function overlayStyleTest(mapEl) {
    var raw = mapEl.getAttribute("data-overlay-styles") || "";
    var names = raw.split(/\s+/).filter(Boolean);
    return function (name) {
      return names.indexOf(name) !== -1;
    };
  }

  function imagerySourceFromElement(mapEl) {
    var tileUrl = mapEl.getAttribute("data-imagery-tile-url");
    if (!tileUrl) {
      return null;
    }
    var tileSize = parseInt(mapEl.getAttribute("data-imagery-tile-size"), 10);
    var maxZoom = parseInt(mapEl.getAttribute("data-imagery-max-zoom"), 10);
    var source = {
      type: "raster",
      tiles: [tileUrl],
      tileSize: isFinite(tileSize) ? tileSize : 256,
      attribution: mapEl.getAttribute("data-imagery-attribution") || "",
    };
    if (isFinite(maxZoom)) {
      source.maxzoom = maxZoom;
    }
    return source;
  }

  // Adds the imagery raster source+layer beneath every other layer of
  // whatever style is currently loaded, unless it is already there.
  // Must only be called once the style has actually finished loading
  // (map.isStyleLoaded()) -- addLayer()'s beforeId lookup needs the
  // current style's own layer list to exist.
  function ensureHybridImagery(map, imagerySource) {
    if (!imagerySource || map.getSource(IMAGERY_LAYER_ID)) {
      return;
    }
    map.addSource(IMAGERY_LAYER_ID, imagerySource);
    var layers = map.getStyle().layers || [];
    // An overlay style is overlayOnly (no background, no fill): its first
    // layer is already the bottom of the stack, so inserting before it
    // puts the imagery underneath everything, exactly where it belongs.
    var beforeId = layers.length ? layers[0].id : undefined;
    map.addLayer({ id: IMAGERY_LAYER_ID, type: "raster", source: IMAGERY_LAYER_ID }, beforeId);
  }

  // Removes the imagery raster source+layer if present -- a defensive, always-
  // idempotent cleanup run every time the switcher's shared map finishes
  // loading a style that is NOT an overlay. setStyle()'s own diffing
  // may already drop a source/layer absent from the target style on its
  // own; this makes that certain rather than assumed, at negligible cost
  // (two no-op checks) when it was not needed.
  function removeHybridImagery(map) {
    if (map.getLayer(IMAGERY_LAYER_ID)) {
      map.removeLayer(IMAGERY_LAYER_ID);
    }
    if (map.getSource(IMAGERY_LAYER_ID)) {
      map.removeSource(IMAGERY_LAYER_ID);
    }
  }

  // Whether a click on a basemap-switch link should be hijacked to switch
  // its map in place, instead of navigating. A plain left click (no
  // modifier) is the only case this code ever intercepts: a middle-click,
  // a ctrl/cmd/shift/alt-click, or any button but the primary one are
  // every browser's own "open in a new tab/window" or "open in background"
  // gestures, and the anchor's href -- a real link to /basemaps/{name}/ in
  // every case, switcher or not -- must keep working for them exactly as
  // if this script did not exist.
  function shouldInterceptClick(event) {
    if (event.button !== 0) {
      return false;
    }
    return !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey);
  }

  // --- compare-mode brief (2026-12-18): Single/Swipe/Side-by-side ---------
  //
  // One controller object per map (left always exists; right is created
  // only on entering Swipe/Side-by-side and torn down -- map.remove() --
  // on returning to Single, per the brief's resource-cost note: two WebGL
  // contexts are never held open on Single, which is the common case).
  //
  // Each controller owns exactly the per-map state the old single-map
  // initBasemapSwitcher used to keep in closure variables (currentStyleName
  // and friends), so the same correctness property now holds independently
  // on both sides.

  // What the swipe divider and the right pane's clip should be for a
  // given mode. Pure, and exported, so the "every mode but swipe clears
  // them" rule is testable without a DOM. That rule is the one that was
  // wrong: an inline clip left over from swipe survived into
  // side-by-side and clipped away half of the right pane, which already
  // only has half the stage -- content jammed against the right edge
  // with white where the clip ate it. An inline CSSOM property beats the
  // stylesheet's per-mode rules, so only an explicit clear undoes it.
  function swipeStylesFor(mode, pct) {
    if (mode !== "swipe") {
      return { left: "", clipPath: "", valueNow: null };
    }
    var clamped = Number(pct);
    if (!isFinite(clamped)) {
      clamped = 50;
    }
    clamped = Math.max(0, Math.min(100, clamped));
    return {
      left: clamped + "%",
      clipPath: "inset(0 0 0 " + clamped + "%)",
      valueNow: String(Math.round(clamped)),
    };
  }

  // `initial` ({name, url}) overrides the element's data-default-style-*.
  // The right map is destroyed on returning to Single and rebuilt on
  // re-entering a compare mode, so without this it reopened on the
  // element's fixed default while the right picker still showed, and
  // still linked to, whatever the reader had chosen. Opening on the
  // remembered style keeps the two in step, and doing it here rather
  // than with a setStyle after construction avoids painting the default
  // style first. controller.name is set from the same value below, so
  // the styledata handler's hybrid check is right from the first event.
  function createMapController(mapEl, containerId, initial) {
    var imagerySource = imagerySourceFromElement(mapEl);
    var defaultStyleUrl =
      (initial && initial.url) || mapEl.getAttribute("data-default-style-url");
    var name =
      (initial && initial.name) ||
      mapEl.getAttribute("data-default-style-name") ||
      "";

    var map = new maplibregl.Map({
      container: containerId,
      style: defaultStyleUrl || { version: 8, sources: {}, layers: [] },
      center: [0, 20],
      zoom: 1,
    });
    map.addControl(new maplibregl.NavigationControl());

    var controller = {
      map: map,
      name: name,
      imagerySource: imagerySource,
      isOverlayStyle: overlayStyleTest(mapEl),
    };

    // 2026-12-18 finding (verified against maplibre-gl 3.6.2 source via
    // Context7, not assumed -- this is the bug behind the original user
    // report that selecting portolan-hybrid on /basemaps/ showed no
    // imagery): Map#setStyle() diffs against the current style whenever
    // one is already loaded and options.diff !== false (ui/map.ts,
    // setStyle() -- true for EVERY switch here, since diff is never
    // turned off and a style is always already loaded after the first
    // one). The diff path calls Style#setState() directly and NEVER
    // calls Style#_load() again -- and 'style.load' is fired ONLY from
    // _load(), once, the very first time a style is ever loaded onto a
    // map. The single-map switcher this replaced listened for
    // 'style.load' on every switch (with an elaborate queue to attribute
    // a late event to the right name) -- but that event was firing
    // exactly ONCE per map's lifetime regardless, so the imagery add/remove
    // below it silently never ran again after the first style. It never
    // showed up as a bug before because removeHybridImagery() on every
    // ground style is a harmless no-op either way; an overlay style is
    // where the missing call is visible at all.
    //
    // The fix is 'styledata', not 'style.load': Style#update() (reached
    // from both _load() and the diff path's setState()) fires a style
    // 'data' event once its queued mutations are applied, which the map
    // re-fires as 'styledata' -- on the FIRST load and on every later
    // diffed switch alike, always after sources/layers already reflect
    // the new style (confirmed: ensureHybridImagery's map.getStyle().layers
    // read never saw an empty/stale list in testing). ensureHybridImagery
    // and removeHybridImagery are both already idempotent (each starts with
    // a map.getSource()/getLayer() presence check), which is what makes
    // listening to an event that can fire more than once per switch safe
    // with no "is this the switch I asked for" bookkeeping at all -- no
    // queue needed, unlike the 'style.load' approach this replaces.
    //
    // This keeps diffed setStyle (never turning it off): the alternative
    // the brief raised, { diff: false } plus a manual camera restore,
    // would make 'style.load' fire reliably again, but at the cost of a
    // full Style teardown/rebuild -- a fresh ImageManager, and sprite/
    // glyph sources refetched -- on every switch, for a problem that was
    // really just this code listening for the wrong event.
    map.on("styledata", function () {
      if (controller.isOverlayStyle(controller.name)) {
        // Item 3 of the brief ("if hybrid is selected in a compare mode,
        // the imagery must sit under the hybrid side only"): ensure/remove
        // is called on THIS controller's own map only, with THIS
        // controller's own imagerySource, so the left and right maps never
        // affect each other's imagery.
        ensureHybridImagery(map, imagerySource);
      } else {
        removeHybridImagery(map);
      }
    });
    return controller;
  }

  function chipTitle(link) {
    return link.textContent || link.getAttribute("data-style-name");
  }

  function announceCompare(statusEl, text) {
    // Review fix round 6, item 6 (preserved): the only visible evidence a
    // switch happened is the map canvas repainting and the clicked chip's
    // own look -- nothing tells a screen-reader user anything changed.
    // role="status"/aria-live="polite" (basemaps_index.html) means this is
    // read out without moving focus off the chip just clicked.
    if (statusEl) {
      statusEl.textContent = text;
    }
  }

  // Updates the one fixed description/"own page" line for this side so it
  // never reflows the page as the selection changes (item 1 of the brief).
  function updateDescription(side, link) {
    var textEl = document.querySelector('[data-basemap-description-text="' + side + '"]');
    var linkEl = document.querySelector('[data-basemap-description-link="' + side + '"]');
    if (textEl) {
      textEl.textContent = link.getAttribute("data-description") || "";
    }
    if (linkEl) {
      linkEl.setAttribute("href", link.getAttribute("href"));
    }
  }

  // Sets which chip (on this side only -- left and right are independent)
  // carries .is-active/aria-current, across every family's row, not just
  // the currently visible one.
  function setActiveChip(side, name) {
    var links = document.querySelectorAll('[data-basemap-switch="' + side + '"]');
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

  // Wires one side's chips to switch getController()'s live map -- a
  // function, not a captured controller, because the right controller is
  // destroyed and recreated as a reader enters/leaves Swipe/Side-by-side
  // (brief: "only create the second map when a compare mode is entered,
  // and tear it down... when returning to Single"); wiring the chip click
  // listeners once, here, and always reading the CURRENT controller through
  // this function, is what keeps a mode toggle from accumulating a fresh
  // set of listeners on the same anchors every time the right map comes
  // back.
  function wireChipPicker(pickerEl, getController, side, statusEl, onChoose) {
    var links = Array.prototype.slice.call(
      pickerEl.querySelectorAll('[data-basemap-switch="' + side + '"]')
    );
    links.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (!shouldInterceptClick(event)) {
          return;
        }
        var controller = getController();
        // No live map for this side (Single mode, or maplibre never
        // loaded): nothing to switch in place, so let the click navigate
        // to the style's own page -- exactly the no-JS behaviour.
        if (!controller) {
          return;
        }
        var name = link.getAttribute("data-style-name");
        var url = link.getAttribute("data-style-url");
        // Nothing to switch to, or it is already showing: let the click
        // navigate. Every chip is a real link to that style's own page, so
        // swallowing the click here would make the selected chip -- which
        // is one of them from first paint -- a dead link, keyboard
        // included (the bug this must never reintroduce).
        if (!url || name === controller.name) {
          return;
        }
        event.preventDefault();
        var previous = controller.name;
        controller.name = name;
        if (onChoose) {
          onChoose(name, url);
        }
        var rememberedRight = function (revertName) {
          if (!onChoose) return;
          var prevLink = pickerEl.querySelector(
            '[data-style-name="' + revertName + '"]'
          );
          onChoose(revertName, prevLink && prevLink.getAttribute("data-style-url"));
        };
        setActiveChip(side, name);
        announceCompare(statusEl, (side === "right" ? "Right: now showing " : "Now showing ") + chipTitle(link) + ".");
        updateDescription(side, link);
        // A style URL that fails to load leaves the map showing the old
        // style; without this the chip would keep claiming the new one.
        //
        // The handler is removed as soon as the switch succeeds, because
        // MapLibre fires map-level 'error' for ordinary runtime failures
        // too -- a tile or a glyph range that 404s, long after the style
        // itself loaded fine. A surviving once() handler would take the
        // next such error as proof this switch had failed and revert the
        // chip and the announcement to the previous style while the map
        // went on showing the new one correctly.
        var onSwitchError = function () {
          if (controller.name !== name) return;
          controller.name = previous;
          setActiveChip(side, previous);
          if (side === "right") {
            rememberedRight(previous);
          }
          announceCompare(
            statusEl,
            (side === "right" ? "Right: could not load " : "Could not load ") +
              chipTitle(link) +
              "; still showing the previous style."
          );
        };
        controller.map.once("error", onSwitchError);
        controller.map.once("idle", function () {
          controller.map.off("error", onSwitchError);
        });
        // Diffed setStyle (MapLibre's default) never moves the camera --
        // style.ts's diff skips every setCenter/setZoom/setBearing/
        // setPitch command -- so the centre/zoom every chip is compared at
        // is preserved for free; no manual jumpTo needed.
        //
        // 2026-12-18 investigation (verified, not assumed): a suspicion
        // that diffed setStyle leaves stale paint properties behind after
        // a switch (raised against portolan-positron -> protomaps-light,
        // "grey labels rendering pink") was checked directly against a
        // live map -- map.getPaintProperty('places_country', 'text-color')
        // read back immediately after a real chip-driven switch to
        // protomaps-dark returned "#5c5c5c" (background-color
        // "#34373d"), byte-identical to both protomaps-dark.json's own
        // raw paint value AND a second, independently-constructed
        // maplibregl.Map loading that same style fresh (no diff at all).
        // Diffed setStyle is clean: nothing here was changed as a result.
        controller.map.setStyle(url);
      });
    });
  }

  // Wires one side's family-switch buttons: clicking one shows that
  // family's chip row and hides the others, on this side only. Pure DOM,
  // independent of maplibre, so it works even if the MapLibre script
  // itself failed to load (SRI mismatch, CDN down) -- only the chip click
  // handling above actually needs a map.
  function wireFamilySwitch(pickerEl, side) {
    var switchEl = pickerEl.querySelector('[data-basemap-family-switch="' + side + '"]');
    var rows = Array.prototype.slice.call(pickerEl.querySelectorAll(".basemap-chip-row"));
    if (!switchEl || !rows.length) {
      return;
    }
    var buttons = Array.prototype.slice.call(
      switchEl.querySelectorAll("[data-basemap-family]")
    );

    function showFamily(familyId) {
      rows.forEach(function (row) {
        row.hidden = row.getAttribute("data-family") !== familyId;
      });
      buttons.forEach(function (button) {
        var isActive = button.getAttribute("data-basemap-family") === familyId;
        button.classList.toggle("is-active", isActive);
        button.setAttribute("aria-pressed", isActive ? "true" : "false");
      });
    }

    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        showFamily(button.getAttribute("data-basemap-family"));
      });
    });

    // Server-rendered state shows every family's row (so every chip stays
    // a reachable link with JS disabled -- see basemaps_index.html's own
    // comment on this macro); once JS is running, collapse down to
    // whichever family the template already marked .is-active -- the one
    // this side's default style actually belongs to.
    var initiallyActive = switchEl.querySelector(".basemap-family-button.is-active");
    if (initiallyActive) {
      showFamily(initiallyActive.getAttribute("data-basemap-family"));
    }
  }

  // Binds two maps' cameras together: panning/zooming either one moves
  // both (needed in both Swipe and Side-by-side -- the brief's "both
  // swipe and side by side view" compare the same place, not just the
  // same style pair). The naive version of this -- both maps' "move"
  // handlers calling the other's jumpTo() -- echoes forever, since
  // jumpTo() fires "move" synchronously; the guard here (verified against
  // @mapbox/mapbox-gl-sync-move's own technique, which maplibre-gl-compare
  // itself relies on for exactly this) is to turn the OTHER map's listener
  // off before copying into it, and back on immediately after, rather than
  // a boolean flag -- the off() happens before the synchronous jumpTo()
  // re-enters that same listener, so the re-entrant call is a no-op by
  // construction, not by a flag it has to remember to check.
  function syncMaps(mapA, mapB) {
    function copyCamera(from, to) {
      to.jumpTo({
        center: from.getCenter(),
        zoom: from.getZoom(),
        bearing: from.getBearing(),
        pitch: from.getPitch(),
      });
    }
    function onAMove() {
      mapB.off("move", onBMove);
      copyCamera(mapA, mapB);
      mapB.on("move", onBMove);
    }
    function onBMove() {
      mapA.off("move", onAMove);
      copyCamera(mapB, mapA);
      mapA.on("move", onAMove);
    }
    // Align B to A's current view the moment they are bound, so Swipe/
    // Side-by-side never opens on two different places.
    copyCamera(mapA, mapB);
    mapA.on("move", onAMove);
    mapB.on("move", onBMove);
    return function unsync() {
      mapA.off("move", onAMove);
      mapB.off("move", onBMove);
    };
  }

  function initBasemapCompare() {
    var stageEl = document.querySelector("[data-basemap-stage]");
    var leftMapEl = document.getElementById("basemap-switcher-map");
    if (!stageEl || !leftMapEl) {
      return;
    }
    var statusEl = document.getElementById("basemap-switch-status");
    var leftPickerEl = document.querySelector('[data-basemap-picker="left"]');
    var rightPickerEl = document.querySelector('[data-basemap-picker="right"]');

    // The family switch is pure DOM and works with no map at all -- wire
    // it unconditionally, left and right, before any maplibre check.
    if (leftPickerEl) wireFamilySwitch(leftPickerEl, "left");
    if (rightPickerEl) wireFamilySwitch(rightPickerEl, "right");

    if (typeof maplibregl === "undefined") {
      // No live map: every chip and the mode buttons simply do nothing
      // beyond what the family switch above already does, and every chip
      // is still a real link to its own page.
      return;
    }

    var rightMapEl = document.getElementById("basemap-switcher-map-right");
    var dividerEl = document.querySelector("[data-basemap-swipe-divider]");
    var modeSwitchEl = document.querySelector("[data-basemap-mode-switch]");

    var leftController = createMapController(leftMapEl, "basemap-switcher-map");
    var rightController = null;
    // The right side's last chosen style, so a Single round trip does not
    // silently reset the right map to its default while the right picker
    // still shows the old choice. Seeded null: until the reader picks
    // something, the element's own default is correct.
    var rightChoice = null;
    var unsync = null;

    function getLeftController() {
      return leftController;
    }
    function getRightController() {
      return rightController;
    }

    if (leftPickerEl) wireChipPicker(leftPickerEl, getLeftController, "left", statusEl);
    if (rightPickerEl)
      wireChipPicker(rightPickerEl, getRightController, "right", statusEl, function (
        name,
        url
      ) {
        rightChoice = { name: name, url: url };
      });

    function resizeMaps() {
      // The stage's CSS layout (width/clip-path) only settles after the
      // data-mode attribute change is painted; resize() on the next frame
      // is what keeps MapLibre's own canvas size in step with it (MapLibre
      // only auto-resizes on a window "resize" event, never on a plain CSS
      // layout change with no such event).
      requestAnimationFrame(function () {
        leftController.map.resize();
        if (rightController) {
          rightController.map.resize();
        }
      });
    }

    var swipePct = 50;

    function setSwipePosition(pct) {
      // CSSOM property writes (el.style.foo = ...), not a style=""
      // attribute -- CSP's style-src governs the latter only, so this
      // needs no 'unsafe-inline' and no CSP change (verified against the
      // CSP3 spec and maplibre-gl-compare's own equivalent code, which
      // uses the same technique for its divider).
      swipePct = Math.max(0, Math.min(100, pct));
      applySwipeStyles("swipe", swipePct);
    }

    function teardownRight() {
      if (unsync) {
        unsync();
        unsync = null;
      }
      if (rightController) {
        rightController.map.remove();
        rightController = null;
      }
    }

    function ensureRight() {
      if (rightController) {
        return;
      }
      rightController = createMapController(
        rightMapEl,
        "basemap-switcher-map-right",
        rightChoice
      );
      unsync = syncMaps(leftController.map, rightController.map);
    }

    // Apply what swipeStylesFor decides for this mode. Only swipe gets a
    // divider offset and a clip; every other mode clears them, and
    // clearing has to be explicit because these are CSSOM property
    // writes and an inline property beats the per-mode rules in the
    // stylesheet. Leaving them set was a real bug: side-by-side gives
    // the right pane its own half of the stage, and a surviving
    // inset(0 0 0 50%) then clips away half of that half -- the pane's
    // content jammed against the right edge, white where the clip ate
    // it.
    function applySwipeStyles(mode, pct) {
      var want = swipeStylesFor(mode, pct);
      if (dividerEl) {
        dividerEl.style.left = want.left;
        if (want.valueNow === null) {
          dividerEl.removeAttribute("aria-valuenow");
        } else {
          dividerEl.setAttribute("aria-valuenow", want.valueNow);
        }
      }
      if (rightMapEl) {
        rightMapEl.style.clipPath = want.clipPath;
      }
    }

    function setMode(mode) {
      stageEl.setAttribute("data-mode", mode);
      if (mode === "single") {
        teardownRight();
        applySwipeStyles(mode, swipePct);
      } else {
        ensureRight();
        applySwipeStyles(mode, swipePct);
      }
      if (rightPickerEl) {
        rightPickerEl.hidden = mode === "single";
      }
      resizeMaps();
    }

    if (modeSwitchEl) {
      var modeButtons = Array.prototype.slice.call(
        modeSwitchEl.querySelectorAll("[data-basemap-mode]")
      );
      modeButtons.forEach(function (button) {
        button.addEventListener("click", function () {
          var mode = button.getAttribute("data-basemap-mode");
          modeButtons.forEach(function (b) {
            var isActive = b === button;
            b.classList.toggle("is-active", isActive);
            b.setAttribute("aria-pressed", isActive ? "true" : "false");
          });
          setMode(mode);
        });
      });
    }

    if (dividerEl) {
      var dragging = false;

      function pctFromClientX(clientX) {
        var rect = stageEl.getBoundingClientRect();
        if (!rect.width) return 50;
        return ((clientX - rect.left) / rect.width) * 100;
      }

      dividerEl.addEventListener("pointerdown", function (event) {
        dragging = true;
        dividerEl.setPointerCapture(event.pointerId);
        setSwipePosition(pctFromClientX(event.clientX));
      });
      dividerEl.addEventListener("pointermove", function (event) {
        if (!dragging) return;
        setSwipePosition(pctFromClientX(event.clientX));
      });
      ["pointerup", "pointercancel"].forEach(function (type) {
        dividerEl.addEventListener(type, function () {
          dragging = false;
        });
      });
      dividerEl.addEventListener("keydown", function (event) {
        var current = parseFloat(dividerEl.getAttribute("aria-valuenow")) || 50;
        if (event.key === "ArrowLeft") {
          setSwipePosition(current - 2);
        } else if (event.key === "ArrowRight") {
          setSwipePosition(current + 2);
        } else if (event.key === "Home") {
          setSwipePosition(0);
        } else if (event.key === "End") {
          setSwipePosition(100);
        } else {
          return;
        }
        event.preventDefault();
      });
    }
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
    var imagerySource = imagerySourceFromElement(mapEl);

    var map = new maplibregl.Map({
      container: "basemap-detail-map",
      style: styleUrl,
      center: [0, 20],
      zoom: 1,
    });
    map.addControl(new maplibregl.NavigationControl());
    map.on("style.load", function () {
      ensureHybridImagery(map, imagerySource);
    });
  }

  // --- /basemaps/openlayers/: the same styles, rendered by OpenLayers ----
  //
  // ol-mapbox-style's apply() takes a style URL and a target, so this is a
  // short function; the three things worth knowing are:
  //
  // 1. The ol Map and its View are built HERE, not by apply(). apply() only
  //    sets a view when the Map it is given has none (its processStyle()
  //    guards on view.isDef()), so handing it a Map that already has the
  //    city view this page opens at is what stops the map flashing the whole
  //    world at zoom 0 on every switch -- and what keeps the view pinned
  //    across switches, which is the whole point of a comparison page.
  // 2. apply() ADDS the style's layers; it never removes what is already
  //    there. So each style gets its own ol.layer.Group, and a switch drops
  //    the old group rather than clearing the map. That is not tidiness:
  //    apply() populates its target part-way through, after the style
  //    document has been fetched, so a style still in flight when the
  //    reader clicks another one would otherwise add its layers on top of
  //    the style now showing. A superseded group is off the map by then, so
  //    its late arrival changes nothing. The background layer is an
  //    ordinary ol layer too (apply() builds one from the style's
  //    `background` paint) and goes in the group with the rest, so dropping
  //    the group leaves the element's own CSS background showing -- which
  //    is exactly what portolan-hybrid wants and nothing else does.
  // 3. The browser builds are classic scripts: `ol` and `olms` are globals,
  //    and this file is loaded on every page, so both are guarded for.

  function initOpenLayersSwitcher() {
    var mapEl = document.getElementById("basemaps-openlayers-map");
    if (!mapEl || typeof ol === "undefined" || typeof olms === "undefined") {
      return;
    }
    var links = Array.prototype.slice.call(document.querySelectorAll("[data-ol-switch]"));
    var defaultStyleUrl = mapEl.getAttribute("data-default-style-url");
    if (!links.length || !defaultStyleUrl) {
      return;
    }

    var lon = parseFloat(mapEl.getAttribute("data-view-lon"));
    var lat = parseFloat(mapEl.getAttribute("data-view-lat"));
    var zoom = parseFloat(mapEl.getAttribute("data-view-zoom"));
    var currentStyleName = mapEl.getAttribute("data-default-style-name") || "";
    var statusEl = document.getElementById("ol-switch-status");

    var map = new ol.Map({
      target: mapEl,
      view: new ol.View({
        center: ol.proj.fromLonLat([isFinite(lon) ? lon : 0, isFinite(lat) ? lat : 0]),
        zoom: isFinite(zoom) ? zoom : 2,
      }),
    });

    function announce(text) {
      if (statusEl) {
        statusEl.textContent = text;
      }
    }

    function linkTitle(link) {
      var titleEl = link.querySelector(".basemap-card-title");
      return titleEl ? titleEl.textContent : link.getAttribute("data-style-name");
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

    // The group currently on the map (see note 2 above). Also what tells a
    // rejected apply() whether it is still the one the reader is waiting on
    // -- a superseded style's failure is not worth announcing.
    var currentGroup = null;

    function show(url, overlayOnly) {
      if (currentGroup) {
        map.removeLayer(currentGroup);
      }
      var group = new ol.layer.Group();
      currentGroup = group;
      map.addLayer(group);
      mapEl.classList.toggle("is-overlay-only", !!overlayOnly);
      olms.apply(group, url).catch(function (error) {
        if (currentGroup !== group) {
          return;
        }
        announce("Could not load this style in OpenLayers.");
        if (typeof console !== "undefined" && console.error) {
          console.error("ol-mapbox-style could not apply " + url, error);
        }
      });
    }

    var defaultLink = links.filter(function (link) {
      return link.getAttribute("data-style-name") === currentStyleName;
    })[0];
    show(defaultStyleUrl, defaultLink ? defaultLink.hasAttribute("data-overlay-only") : false);

    links.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (!shouldInterceptClick(event)) {
          return;
        }
        var name = link.getAttribute("data-style-name");
        var url = link.getAttribute("data-style-url");
        // Same rule as the MapLibre switcher: every card is a real link to
        // that style's own page, so a click on the card already showing is
        // left alone rather than swallowed.
        if (!url || name === currentStyleName) {
          return;
        }
        event.preventDefault();
        currentStyleName = name;
        setActiveLink(name);
        announce("Now showing " + linkTitle(link) + " in OpenLayers.");
        show(url, link.hasAttribute("data-overlay-only"));
      });
    });
  }

  // --- /basemaps/customize/: guided recolouring and font swapping ---------
  //
  // The page fetches two documents from this same origin: the committed
  // style (/basemaps/styles/{name}.json) and its colour token map
  // (/assets/tokenmap-{name}.json, written by cli.py's
  // _copy_basemap_tokenmaps). The token map says, for each of ~80 named
  // colour tokens, its value in that style and EVERY path in the style
  // document where that value landed -- a fill-color here, a stop inside an
  // interpolate expression there, a text-halo-color somewhere else.
  //
  // What makes this a "guided" editor rather than a swatch grid: a reader
  // moves one colour per GROUP, and every other token in that group moves
  // with it by the same OKLCH transform. That preserves each group's
  // internal ladder -- a road casing's fixed offset from its fill, a park's
  // whisper tint against the land, a halo that is the land colour -- which
  // is exactly what a naive "replace #aabbcc with #ddeeff" recolouring
  // destroys, and why those editors leave a map looking broken after two
  // changes.

  //: sRGB <-> OKLab, CSS Color 4's matrices, dependency-free. Written out
  //: rather than pulled from a library because this file is the whole
  //: client-side payload of a static site and ships on every page.
  function srgbToLinear(c) {
    return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  }

  function linearToSrgb(c) {
    return c <= 0.0031308 ? c * 12.92 : 1.055 * Math.pow(c, 1 / 2.4) - 0.055;
  }

  function clamp01(value) {
    return value < 0 ? 0 : value > 1 ? 1 : value;
  }

  // {r, g, b} in 0..1 sRGB -> {L, C, H} with L in 0..1, C in 0..~0.4,
  // H in degrees.
  function rgbToOklch(rgb) {
    var r = srgbToLinear(rgb.r);
    var g = srgbToLinear(rgb.g);
    var b = srgbToLinear(rgb.b);
    var l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
    var m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
    var s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
    var okL = 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s;
    var okA = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s;
    var okB = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s;
    var hue = (Math.atan2(okB, okA) * 180) / Math.PI;
    return {
      L: okL,
      C: Math.sqrt(okA * okA + okB * okB),
      H: hue < 0 ? hue + 360 : hue,
    };
  }

  // The inverse, with gamut handling by plain per-channel clipping: a style
  // colour that lands outside sRGB after a big hue rotation is clipped to
  // the cube rather than chroma-reduced. Clipping can shift a hue slightly
  // at the extremes; it never produces an invalid colour, and every output
  // here goes straight into a style document that must be renderable.
  function oklchToRgb(lch) {
    var hRad = (lch.H * Math.PI) / 180;
    var okA = Math.cos(hRad) * lch.C;
    var okB = Math.sin(hRad) * lch.C;
    var l = Math.pow(lch.L + 0.3963377774 * okA + 0.2158037573 * okB, 3);
    var m = Math.pow(lch.L - 0.1055613458 * okA - 0.0638541728 * okB, 3);
    var s = Math.pow(lch.L - 0.0894841775 * okA - 1.291485548 * okB, 3);
    return {
      r: clamp01(linearToSrgb(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s)),
      g: clamp01(linearToSrgb(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s)),
      b: clamp01(linearToSrgb(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s)),
    };
  }

  // Every colour form the generated styles actually use: #rgb, #rrggbb,
  // #rrggbbaa, rgb(...) and rgba(...) (portolan-hybrid's tokens are rgba,
  // since an overlay style leans on transparency). Returns null for
  // anything else -- a named colour, an hsl(), a MapLibre expression that
  // somehow reached here -- and every caller treats null as "leave this
  // token exactly as it is" rather than guessing.
  function parseCssColor(value) {
    if (typeof value !== "string") {
      return null;
    }
    var text = value.trim();
    var hex = /^#([0-9a-fA-F]{3,8})$/.exec(text);
    if (hex) {
      var digits = hex[1];
      if (digits.length === 3 || digits.length === 4) {
        digits = digits
          .split("")
          .map(function (d) {
            return d + d;
          })
          .join("");
      }
      if (digits.length !== 6 && digits.length !== 8) {
        return null;
      }
      return {
        r: parseInt(digits.slice(0, 2), 16) / 255,
        g: parseInt(digits.slice(2, 4), 16) / 255,
        b: parseInt(digits.slice(4, 6), 16) / 255,
        a: digits.length === 8 ? parseInt(digits.slice(6, 8), 16) / 255 : 1,
      };
    }
    var fn = /^rgba?\(([^)]+)\)$/.exec(text);
    if (!fn) {
      return null;
    }
    var parts = fn[1].split(/[,/]/).map(function (part) {
      return part.trim();
    });
    if (parts.length < 3 || parts.length > 4) {
      return null;
    }
    var channel = function (part) {
      if (part.slice(-1) === "%") {
        return clamp01(parseFloat(part) / 100);
      }
      return clamp01(parseFloat(part) / 255);
    };
    var rgb = { r: channel(parts[0]), g: channel(parts[1]), b: channel(parts[2]), a: 1 };
    if (parts.length === 4) {
      rgb.a = parts[3].slice(-1) === "%" ? clamp01(parseFloat(parts[3]) / 100) : clamp01(parseFloat(parts[3]));
    }
    if (isNaN(rgb.r) || isNaN(rgb.g) || isNaN(rgb.b) || isNaN(rgb.a)) {
      return null;
    }
    return rgb;
  }

  function hexByte(value) {
    var byte = Math.round(clamp01(value) * 255).toString(16);
    return byte.length === 1 ? "0" + byte : byte;
  }

  // Opaque colours come back as #rrggbb (what a style document and a
  // <input type="color"> both speak); a colour that carried alpha comes
  // back as rgba(), because dropping a hybrid style's transparency would
  // turn its overlay into a solid slab.
  function formatCssColor(rgb) {
    if (rgb.a === undefined || rgb.a >= 0.999) {
      return "#" + hexByte(rgb.r) + hexByte(rgb.g) + hexByte(rgb.b);
    }
    return (
      "rgba(" +
      Math.round(clamp01(rgb.r) * 255) +
      ", " +
      Math.round(clamp01(rgb.g) * 255) +
      ", " +
      Math.round(clamp01(rgb.b) * 255) +
      ", " +
      Math.round(rgb.a * 1000) / 1000 +
      ")"
    );
  }

  //: Chroma is clamped here after scaling. 0.4 is past the chroma of any
  //: colour sRGB can hold at most lightnesses, so this bounds the ratio
  //: term without ever clipping a reachable colour.
  var MAX_OKLCH_CHROMA = 0.4;

  //: Below this OKLCH chroma a colour reads as neutral and its hue carries
  //: no design intent -- it is whatever rounding the generator's own
  //: arithmetic left behind (portolan-dark's land is #1c1c1e, C = 0.0038;
  //: positron's is #fafaf8, C = 0.002). Two consequences, both deliberate:
  //:
  //: - A near-neutral TOKEN takes the picked colour's hue outright instead
  //:   of rotating its own by the group's delta, which would be rotating
  //:   noise and would fan one family of greys out into several hues. The
  //:   price is that a sub-perceptual warm offset (portolan-dark's beach is
  //:   C = 0.0066 against its land's 0.0038) is unified onto the picked hue
  //:   rather than preserved; at that chroma the difference is below what
  //:   an eye resolves, and a coherent family is worth more than it.
  //: - A near-neutral ANCHOR makes the chroma RATIO meaningless (dividing a
  //:   token's chroma by 0.003 multiplies it by hundreds), so chroma shifts
  //:   additively for that group instead. The ratio is kept for anchors that
  //:   really are coloured -- a bright style's water, say -- which is where
  //:   preserving relative saturation across a group actually matters.
  //:
  //: 0.02 is the usual "this is grey, not a colour" line in OKLCH; every
  //: land and road anchor in these five styles sits well under it, and every
  //: genuinely coloured anchor (water, parks, POIs in the light styles)
  //: sits well over it.
  var NEUTRAL_CHROMA = 0.02;

  // The whole guided transform, for ONE token. ``oldAnchor`` is the colour
  // the group's anchor token had in the committed style, ``newAnchor`` is
  // what the reader picked, ``value`` is this token's own committed colour.
  //
  // Lightness moves by the anchor's delta (so a ladder's rungs keep their
  // spacing), chroma scales by the anchor's ratio (so a whisper tint stays
  // a whisper when the anchor is desaturated, and saturates with it when it
  // is not), and hue rotates by the anchor's delta. Alpha is this token's
  // own, untouched: the picker cannot express alpha, and a hybrid style's
  // transparency is load-bearing.
  function transformTokenColor(value, oldAnchor, newAnchor) {
    var token = parseCssColor(value);
    var from = parseCssColor(oldAnchor);
    var to = parseCssColor(newAnchor);
    if (!token || !from || !to) {
      return null;
    }
    var tokenLch = rgbToOklch(token);
    var fromLch = rgbToOklch(from);
    var toLch = rgbToOklch(to);
    // See NEUTRAL_CHROMA: ratio for a genuinely coloured anchor, additive
    // for a near-neutral one.
    var chroma =
      fromLch.C < NEUTRAL_CHROMA
        ? tokenLch.C + (toLch.C - fromLch.C)
        : tokenLch.C * (toLch.C / fromLch.C);
    if (chroma < 0) {
      chroma = 0;
    } else if (chroma > MAX_OKLCH_CHROMA) {
      chroma = MAX_OKLCH_CHROMA;
    }
    var hue;
    if (tokenLch.C < NEUTRAL_CHROMA) {
      hue = toLch.H;
    } else {
      hue = (tokenLch.H + (toLch.H - fromLch.H)) % 360;
      if (hue < 0) {
        hue += 360;
      }
    }
    var out = oklchToRgb({
      L: clamp01(tokenLch.L + (toLch.L - fromLch.L)),
      C: chroma,
      H: hue,
    });
    out.a = token.a;
    return formatCssColor(out);
  }

  //: Which tokens each group on /basemaps/customize/ covers. The group ids,
  //: labels, anchors and blurbs are server-rendered from
  //: pages.CUSTOMIZE_COLOR_GROUPS; this is the other half -- the membership
  //: rules -- and the two are joined by the id alone.
  //:
  //: ORDER MATTERS: a token joins the FIRST group that claims it. Land comes
  //: first because it claims every halo (a halo is the land colour by design
  //: in these styles, so halos follow Land and are not a group of their own);
  //: Water comes before Labels so ocean_label is water, not label text.
  var CUSTOMIZE_LAND_TOKENS = [
    "earth",
    "hospital",
    "industrial",
    "school",
    "pedestrian",
    "glacier",
    "sand",
    "beach",
    "aerodrome",
    "military",
    "landcover.barren",
    "landcover.glacier",
    "landcover.urban_area",
  ];

  var CUSTOMIZE_GREEN_TOKENS = [
    "park_a",
    "park_b",
    "wood_a",
    "wood_b",
    "scrub_a",
    "scrub_b",
    "zoo",
    "landcover.grassland",
    "landcover.scrub",
    "landcover.forest",
    "landcover.farmland",
  ];

  function isHaloToken(token) {
    return /_halo$/.test(token) || token === "waterLabelHaloColor";
  }

  var COLOR_GROUPS = [
    {
      id: "land",
      anchor: "earth",
      claims: function (token) {
        return CUSTOMIZE_LAND_TOKENS.indexOf(token) !== -1 || isHaloToken(token);
      },
    },
    {
      id: "greens",
      anchor: "park_b",
      claims: function (token) {
        return CUSTOMIZE_GREEN_TOKENS.indexOf(token) !== -1;
      },
    },
    {
      id: "water",
      anchor: "water",
      claims: function (token) {
        return token === "water" || token === "ocean_label";
      },
    },
    {
      id: "roads",
      anchor: "highway",
      claims: function (token) {
        return (
          /^(other$|minor|major|link|highway|tunnel_|bridges_|railway$|runway$)/.test(token) ||
          token === "shieldTextColor"
        );
      },
    },
    {
      id: "buildings",
      anchor: "buildings",
      claims: function (token) {
        return token === "buildings" || token === "pier";
      },
    },
    {
      id: "boundaries",
      anchor: "boundaries",
      claims: function (token) {
        return token === "boundaries";
      },
    },
    {
      id: "labels",
      anchor: "city_label",
      claims: function (token) {
        return /_label/.test(token) && !isHaloToken(token) && token !== "ocean_label";
      },
    },
    {
      id: "pois",
      anchor: "pois.blue",
      claims: function (token) {
        return token.indexOf("pois.") === 0;
      },
    },
  ];

  // The groups for ONE style's token map: id, anchor token, anchor colour
  // and the tokens that move with it, dropping any group whose anchor this
  // style does not have (portolan-hybrid has no background, no park_b and
  // no buildings at all, so three of the eight simply do not apply to it).
  //
  // ``background`` is placed by VALUE, not by name: portolan-dark couples
  // the page background to water (both #262c35), while every light style
  // couples it to the land. Reading the committed values is the only way to
  // get that right for a style this code has never seen, and getting it
  // wrong is loud -- a dark style's backdrop would stay blue while its
  // water moved, or vice versa.
  function buildCustomizeGroups(tokenMap) {
    var tokens = (tokenMap && tokenMap.tokens) || {};
    // Colour tokens only: the same map also carries the style's font tokens
    // (FONT_TOKENS), which the typeface picker owns, and a token map may
    // gain other non-colour entries later. Filtering by "does this value
    // parse as a colour" rather than by an exclusion list means a new kind
    // of token can never be swept into a colour group by accident.
    var names = Object.keys(tokens).filter(function (name) {
      return parseCssColor(tokens[name] && tokens[name].value) !== null;
    });
    var valueOf = function (name) {
      return tokens[name] ? tokens[name].value : undefined;
    };
    var backgroundGroupId = null;
    if (tokens.background) {
      backgroundGroupId =
        tokens.water && valueOf("background") === valueOf("water") ? "water" : "land";
    }
    var claimed = {};
    var groups = [];
    COLOR_GROUPS.forEach(function (group) {
      if (!tokens[group.anchor]) {
        return;
      }
      var members = names.filter(function (name) {
        if (claimed[name] || name === "background") {
          return false;
        }
        return group.claims(name);
      });
      members.forEach(function (name) {
        claimed[name] = true;
      });
      if (backgroundGroupId === group.id) {
        members.push("background");
        claimed.background = true;
      }
      if (!members.length) {
        return;
      }
      groups.push({
        id: group.id,
        anchor: group.anchor,
        anchorValue: valueOf(group.anchor),
        members: members.sort(),
      });
    });
    return groups;
  }

  // Writes ``value`` at one token-map path (an array of object keys and
  // array indexes) inside ``root``. A path that does not resolve is
  // skipped silently rather than throwing: the token map is generated from
  // the same style document this is applied to, so a miss means the two are
  // out of step, and a half-recoloured map is a far better outcome than a
  // page that stops working.
  function setAtPath(root, path, value) {
    if (!Array.isArray(path) || !path.length) {
      return false;
    }
    var node = root;
    for (var i = 0; i < path.length - 1; i += 1) {
      if (node === null || typeof node !== "object") {
        return false;
      }
      node = node[path[i]];
    }
    if (node === null || typeof node !== "object") {
      return false;
    }
    node[path[path.length - 1]] = value;
    return true;
  }

  //: The token-map entries that hold a text-font name rather than a colour
  //: (pages.CUSTOMIZE_FONT_TOKENS). Their values are spelled
  //: "<Family> <Cut>" -- note `bold` resolves to the Medium cut in these
  //: flavors, which is why the cut is read off the value rather than
  //: inferred from the token's name.
  var FONT_TOKENS = ["regular", "bold", "italic"];

  // The family a style is published in: the one word before the cut in its
  // first font token. Returns null when the style's token map carries no
  // font token at all, which is the honest answer for a token map generated
  // before font tokens existed.
  function publishedFontFamily(tokenMap) {
    var tokens = (tokenMap && tokenMap.tokens) || {};
    for (var i = 0; i < FONT_TOKENS.length; i += 1) {
      var entry = tokens[FONT_TOKENS[i]];
      if (entry && typeof entry.value === "string") {
        var cut = entry.value.lastIndexOf(" ");
        if (cut > 0) {
          return entry.value.slice(0, cut);
        }
      }
    }
    return null;
  }

  // Rewrites the style's default font stack to ``family``, through the token
  // map's font tokens -- the same mechanism, and the same paths-based
  // precision, as a colour change.
  //
  // Going through the token map rather than replacing strings across the
  // document is what protects the per-script arms. A generated style spells
  // its default stack "<Family> Regular"/"Medium"/"Italic" AND carries arms
  // like "Noto Sans Devanagari Regular v1"; only the former are font tokens,
  // so only the former are touched. Those Noto script faces are the only
  // faces that can draw those scripts, and no hosted family covers them.
  //
  // The cut is taken from each token's own current value ("Nunito Medium" ->
  // "Medium"), not from the token's name: `bold` resolves to the Medium cut
  // in these flavors, since Medium is the heaviest cut this service serves.
  function applyFontFamily(style, tokenMap, family) {
    if (!family) {
      return style;
    }
    var tokens = (tokenMap && tokenMap.tokens) || {};
    FONT_TOKENS.forEach(function (name) {
      var entry = tokens[name];
      if (!entry || typeof entry.value !== "string") {
        return;
      }
      var split = entry.value.lastIndexOf(" ");
      if (split <= 0) {
        return;
      }
      var next = family + entry.value.slice(split);
      (entry.paths || []).forEach(function (path) {
        setAtPath(style, path, next);
      });
    });
    return style;
  }

  // One patched style document: a deep copy of the committed style with
  // every overridden group's transform written at every path its token map
  // records, and the font family swapped. Pure -- ``style`` is never
  // mutated -- so the committed document stays the baseline every later
  // change is computed from, rather than drifting as changes accumulate.
  function patchCustomizedStyle(style, tokenMap, groups, overrides, family) {
    var patched = JSON.parse(JSON.stringify(style));
    var tokens = (tokenMap && tokenMap.tokens) || {};
    groups.forEach(function (group) {
      var picked = overrides[group.id];
      if (!picked || picked === group.anchorValue) {
        return;
      }
      group.members.forEach(function (name) {
        var entry = tokens[name];
        if (!entry) {
          return;
        }
        var next = transformTokenColor(entry.value, group.anchorValue, picked);
        if (next === null) {
          return;
        }
        (entry.paths || []).forEach(function (path) {
          setAtPath(patched, path, next);
        });
      });
    });
    return applyFontFamily(patched, tokenMap, family);
  }

  //: A colour input fires on every pointer move while a picker is open.
  //: Rebuilding ~80 tokens over hundreds of paths and calling setStyle on
  //: each of those would make the map useless to drag the picker against;
  //: a sixth of a second is short enough to feel live and long enough to
  //: coalesce a drag.
  var CUSTOMIZE_DEBOUNCE_MS = 150;

  function initBasemapCustomizer() {
    var root = document.querySelector("[data-customizer]");
    var mapEl = document.getElementById("basemap-customize-map");
    if (!root || !mapEl || typeof maplibregl === "undefined") {
      return;
    }

    var statusEl = document.getElementById("customize-status");
    var promptEl = root.ownerDocument.querySelector("[data-agent-prompt]");
    var promptTemplate = promptEl ? promptEl.value : "";
    var exportNoteEl = root.ownerDocument.querySelector("[data-export-note]");
    var switches = Array.prototype.slice.call(
      root.querySelectorAll("[data-customize-switch]")
    );
    var fontSelect = root.querySelector("[data-font-select]");
    var groupRows = Array.prototype.slice.call(root.querySelectorAll("[data-group]"));

    var lon = parseFloat(root.getAttribute("data-view-lon"));
    var lat = parseFloat(root.getAttribute("data-view-lat"));
    var zoom = parseFloat(root.getAttribute("data-view-zoom"));

    // Everything about the style currently being edited. ``baseStyle`` and
    // ``tokenMap`` are the committed documents, fetched once per style and
    // never mutated; ``overrides`` is the reader's edits, cleared on every
    // style switch (a colour picked against the dark style's ladders means
    // nothing against the bright style's).
    var state = {
      name: root.getAttribute("data-default-style-name") || "",
      styleUrl: root.getAttribute("data-default-style-url") || "",
      tokenmapUrl: root.getAttribute("data-default-tokenmap-url") || "",
      baseStyle: null,
      tokenMap: null,
      groups: [],
      overrides: {},
      // Set from the loaded style's own font token, not from a constant:
      // the picker must open on the family the style is really published in.
      family: "",
      loadToken: 0,
    };

    var map = new maplibregl.Map({
      container: "basemap-customize-map",
      style: { version: 8, sources: {}, layers: [] },
      center: [isFinite(lon) ? lon : 0, isFinite(lat) ? lat : 20],
      zoom: isFinite(zoom) ? zoom : 2,
    });
    map.addControl(new maplibregl.NavigationControl());

    // An overlay style gets the same imagery underneath here as on
    // /basemaps/ and its own detail page (data-imagery-* and
    // data-overlay-styles on the map element; both absent when no overlay
    // style is offered). NOT the switcher's
    // pendingStyleNames queue: that pairs each style.load with the
    // setStyle(url) that caused it, but this map's setStyle(doc) usually
    // takes MapLibre's diff path, which fires no style.load at all -- and
    // the diff also strips the runtime-added imagery layer (absent from
    // every patched doc). So instead one persistent styledata listener
    // re-asserts the invariant after every style mutation, full load or
    // diff: an overlay on screen means imagery underneath, anything else
    // means none. ensureHybridImagery/removeHybridImagery are both idempotent no-ops
    // when the map is already right, so firing often is free, and a
    // styledata that lands between a switch's state change and its doc
    // applying is corrected by the next one a frame later.
    var imagerySource = imagerySourceFromElement(mapEl);
    var isOverlayStyle = overlayStyleTest(mapEl);
    map.on("styledata", function () {
      if (isOverlayStyle(state.name)) {
        ensureHybridImagery(map, imagerySource);
      } else {
        removeHybridImagery(map);
      }
    });

    function announce(text) {
      if (statusEl) {
        statusEl.textContent = text;
      }
    }

    function note(text) {
      if (exportNoteEl) {
        exportNoteEl.textContent = text;
      }
    }

    function updatePrompt() {
      if (!promptEl || !promptTemplate) {
        return;
      }
      promptEl.value = promptTemplate
        .split("{STYLE_NAME}")
        .join(state.name)
        .split("{STYLE_URL}")
        .join(new URL(state.styleUrl, window.location.href).href)
        .split("{TOKENMAP_URL}")
        .join(new URL(state.tokenmapUrl, window.location.href).href);
    }

    // Shows each group row the current style actually has, with the picker
    // sitting on that style's own anchor colour. A group whose anchor this
    // style does not carry is hidden rather than left showing a control
    // that would do nothing.
    function syncControls() {
      var byId = {};
      state.groups.forEach(function (group) {
        byId[group.id] = group;
      });
      groupRows.forEach(function (row) {
        var id = row.getAttribute("data-group");
        var group = byId[id];
        var input = row.querySelector("[data-group-input]");
        var countEl = row.querySelector("[data-group-count]");
        if (!group) {
          row.hidden = true;
          return;
        }
        row.hidden = false;
        if (input) {
          var shown = state.overrides[id] || group.anchorValue;
          var parsed = parseCssColor(shown);
          // <input type="color"> speaks #rrggbb only; a token that carries
          // alpha (every portolan-hybrid token does) is shown opaque here
          // while its own alpha is preserved through the transform.
          input.value = parsed
            ? "#" + hexByte(parsed.r) + hexByte(parsed.g) + hexByte(parsed.b)
            : "#000000";
          input.disabled = false;
        }
        if (countEl) {
          countEl.textContent =
            "Moves " + group.members.length + (group.members.length === 1 ? " colour." : " colours.");
        }
      });
    }

    function currentStyleDocument() {
      if (!state.baseStyle) {
        return null;
      }
      return patchCustomizedStyle(
        state.baseStyle,
        state.tokenMap,
        state.groups,
        state.overrides,
        state.family
      );
    }

    function render() {
      var doc = currentStyleDocument();
      if (!doc) {
        return;
      }
      // Diffed setStyle (MapLibre's default) skips every camera command, so
      // the reader's pan and zoom survive each change -- which matters more
      // here than on the switcher pages, since a reader is changing colours
      // against one particular view on purpose.
      map.setStyle(doc);
    }

    var renderTimer = null;
    function renderSoon() {
      if (renderTimer !== null) {
        clearTimeout(renderTimer);
      }
      renderTimer = setTimeout(function () {
        renderTimer = null;
        render();
      }, CUSTOMIZE_DEBOUNCE_MS);
    }

    function loadStyle(name, styleUrl, tokenmapUrl, title) {
      state.loadToken += 1;
      var ticket = state.loadToken;
      state.name = name;
      state.styleUrl = styleUrl;
      state.tokenmapUrl = tokenmapUrl;
      state.overrides = {};
      updatePrompt();
      note("");
      Promise.all([fetchStyleJson(styleUrl), fetchStyleJson(tokenmapUrl)]).then(function (results) {
        // A switch made while these were in flight wins: a late arrival
        // must never overwrite the style the reader is now editing.
        if (ticket !== state.loadToken) {
          return;
        }
        var style = results[0];
        var tokenMap = results[1];
        if (!style) {
          announce("Could not load " + title + ".");
          note("That style document could not be loaded, so nothing is being shown.");
          return;
        }
        state.baseStyle = style;
        state.tokenMap = tokenMap;
        state.groups = tokenMap ? buildCustomizeGroups(tokenMap) : [];
        // The picker opens on the family this style is really published in,
        // read off its own font token -- so switching styles never silently
        // restyles one in another's typeface.
        state.family = publishedFontFamily(tokenMap) || "";
        if (fontSelect && state.family) {
          fontSelect.value = state.family;
        }
        syncControls();
        render();
        if (!tokenMap) {
          // Without a token map nothing can be patched at all -- neither
          // colours nor fonts, since both are written through its paths --
          // so the page says so rather than showing controls that do
          // nothing. The style itself still renders.
          announce("Now editing " + title + "; its colour map could not be loaded.");
          note(
            "This style's colour map could not be loaded, so it can be previewed " +
              "and downloaded but not changed here."
          );
        } else {
          announce("Now editing " + title + ".");
        }
      });
    }

    function setActiveSwitch(name) {
      switches.forEach(function (link) {
        var isActive = link.getAttribute("data-style-name") === name;
        link.classList.toggle("is-active", isActive);
        if (isActive) {
          link.setAttribute("aria-current", "true");
        } else {
          link.removeAttribute("aria-current");
        }
      });
    }

    switches.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (!shouldInterceptClick(event)) {
          return;
        }
        var name = link.getAttribute("data-style-name");
        var styleUrl = link.getAttribute("data-style-url");
        var tokenmapUrl = link.getAttribute("data-tokenmap-url");
        // Every entry is a real link to that style's own page, so a click
        // on the one already loaded is left to navigate rather than
        // swallowed -- the same rule the two switcher pages follow.
        if (!styleUrl || name === state.name) {
          return;
        }
        event.preventDefault();
        setActiveSwitch(name);
        loadStyle(name, styleUrl, tokenmapUrl, link.textContent);
      });
    });

    if (fontSelect) {
      fontSelect.addEventListener("change", function () {
        state.family = fontSelect.value;
        render();
        announce("Labels now set in " + state.family + ".");
      });
    }

    groupRows.forEach(function (row) {
      var id = row.getAttribute("data-group");
      var input = row.querySelector("[data-group-input]");
      var reset = row.querySelector("[data-group-reset]");
      if (input) {
        input.addEventListener("input", function () {
          state.overrides[id] = input.value;
          renderSoon();
        });
      }
      if (reset) {
        reset.addEventListener("click", function () {
          delete state.overrides[id];
          syncControls();
          render();
        });
      }
    });

    var resetAll = root.querySelector("[data-reset-all]");
    if (resetAll) {
      resetAll.addEventListener("click", function () {
        state.overrides = {};
        if (fontSelect) {
          state.family = publishedFontFamily(state.tokenMap) || fontSelect.value;
          fontSelect.value = state.family;
        }
        syncControls();
        render();
        announce("Back to " + state.name + " as published.");
      });
    }

    function exportFileName() {
      return state.name ? state.name + "-custom.json" : "style.json";
    }

    var download = root.querySelector("[data-download-style]");
    if (download) {
      download.addEventListener("click", function () {
        var doc = currentStyleDocument();
        if (!doc) {
          note("Nothing to download yet.");
          return;
        }
        var blob = new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" });
        var url = URL.createObjectURL(blob);
        var link = document.createElement("a");
        link.href = url;
        link.download = exportFileName();
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        // Revoked on the next turn of the event loop, not immediately:
        // Safari has historically cancelled the download if the object URL
        // is revoked in the same task as the click.
        setTimeout(function () {
          URL.revokeObjectURL(url);
        }, 0);
        note("Saved as " + exportFileName() + ". It still points at this service's tiles, glyphs and sprites.");
      });
    }

    function copyText(text, okMessage) {
      if (!navigator.clipboard || !navigator.clipboard.writeText) {
        note("This browser will not let a page write to the clipboard; select the text and copy it.");
        return;
      }
      navigator.clipboard.writeText(text).then(
        function () {
          note(okMessage);
        },
        function () {
          note("Could not copy; select the text and copy it instead.");
        }
      );
    }

    var copyStyle = root.querySelector("[data-copy-style]");
    if (copyStyle) {
      copyStyle.addEventListener("click", function () {
        var doc = currentStyleDocument();
        if (!doc) {
          note("Nothing to copy yet.");
          return;
        }
        copyText(JSON.stringify(doc, null, 2), "Style JSON copied.");
      });
    }

    var copyPrompt = root.ownerDocument.querySelector("[data-copy-prompt]");
    if (copyPrompt && promptEl) {
      copyPrompt.addEventListener("click", function () {
        copyText(promptEl.value, "Prompt copied.");
      });
    }

    setActiveSwitch(state.name);
    updatePrompt();
    loadStyle(state.name, state.styleUrl, state.tokenmapUrl, state.name);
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
      initBasemapCompare();
      initBasemapDetailMap();
      initOpenLayersSwitcher();
      initBasemapCustomizer();
    });
  }

  // CommonJS export guard: `typeof module` is "undefined" in every
  // browser, so this is a no-op there; it exists only so Node can
  // `require()` this file directly in tests, instead of duplicating this
  // script's logic in Python to test it.
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isHttpsUrl: isHttpsUrl,
      overlayStyleTest: overlayStyleTest,
      buildOutlineStyle: buildOutlineStyle,
      buildCombinedStyle: buildCombinedStyle,
      fetchStyleJson: fetchStyleJson,
      runPreviewLoad: runPreviewLoad,
      BASEMAP_GRACE_PERIOD_MS: BASEMAP_GRACE_PERIOD_MS,
      STYLE_FETCH_TIMEOUT_MS: STYLE_FETCH_TIMEOUT_MS,
      parseLayersAttribute: parseLayersAttribute,
      parseStylesAttribute: parseStylesAttribute,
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
      stepChoicesFromTileJson: stepChoicesFromTileJson,
      stepTilesUrl: stepTilesUrl,
      imagerySourceFromElement: imagerySourceFromElement,
      swipeStylesFor: swipeStylesFor,
      IMAGERY_LAYER_ID: IMAGERY_LAYER_ID,
      parseCssColor: parseCssColor,
      formatCssColor: formatCssColor,
      rgbToOklch: rgbToOklch,
      oklchToRgb: oklchToRgb,
      transformTokenColor: transformTokenColor,
      buildCustomizeGroups: buildCustomizeGroups,
      patchCustomizedStyle: patchCustomizedStyle,
      applyFontFamily: applyFontFamily,
      publishedFontFamily: publishedFontFamily,
      setAtPath: setAtPath,
      COLOR_GROUPS: COLOR_GROUPS,
      FONT_TOKENS: FONT_TOKENS,
      CUSTOMIZE_DEBOUNCE_MS: CUSTOMIZE_DEBOUNCE_MS,
    };
  }
})();
