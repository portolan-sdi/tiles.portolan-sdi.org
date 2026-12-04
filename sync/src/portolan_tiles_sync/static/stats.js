// Client-side glue for /stats/ (usage-stats dashboard). Fetches the four
// published stats/*.json documents (same-origin; CSP connect-src 'self')
// and renders them: a glowing MapLibre heat layer over a dark basemap,
// edge-location bubbles, four totals tiles floating on the map, a daily
// column chart, a ranked datasets table and a ranked edge list.
//
// Encoding rules (see the palette comment in site.css): request cells use
// one blue sequential ramp whose lightness rises with the log of the
// count, edge locations are a second, categorical hue (orange) with a
// legend entry and a list of their own, and every chart has a text/table
// equivalent on the page. No inline styles are written as HTML attributes
// (CSP style-src 'self'); widths are set through the CSSOM instead.
(function () {
  "use strict";

  var MAP_BG = "#0b0e14";
  var RAMP = ["#12325e", "#1f5bb5", "#338ced", "#7cc4ff", "#e8f4ff"];
  var EDGE_COLOR = "#e76624";
  var MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December"
  ];

  // Shown instead of raw error text when a stats/*.json document 404s --
  // the feature is merged but not enabled yet, or the first nightly
  // aggregation simply hasn't run yet. A genuine failure (any other
  // status, or a network error) keeps its own specific message below.
  var EMPTY_STATE_TEXT = "Usage statistics will appear after the first nightly aggregation.";

  function fetchJson(url) {
    return fetch(url, { credentials: "omit" }).then(function (response) {
      if (!response.ok) {
        var err = new Error("request failed: " + response.status);
        err.status = response.status;
        throw err;
      }
      return response.json();
    });
  }

  function isNotFound(err) {
    return !!err && err.status === 404;
  }

  // The friendly empty state on a 404, the caller's own "something is
  // actually wrong" message otherwise.
  function friendlyMessage(err, genericMessage) {
    return isNotFound(err) ? EMPTY_STATE_TEXT : genericMessage;
  }

  // Wraps a render function that may throw (on a malformed/unexpected
  // document) so the throw renders the same fallback a fetch failure
  // would, rather than escaping as an unhandled promise rejection out of
  // a bare `.then(fn)` with no further `.catch`.
  function withErrorFallback(renderFn, onError) {
    return function (value) {
      try {
        renderFn(value);
      } catch (err) {
        onError(err);
      }
    };
  }

  function formatNumber(n) {
    return typeof n === "number" ? n.toLocaleString() : String(n);
  }

  // Bytes in decimal units, the way a CDN bill counts them.
  function formatBytes(bytes) {
    var units = ["B", "kB", "MB", "GB", "TB", "PB"];
    var value = typeof bytes === "number" && bytes > 0 ? bytes : 0;
    var unit = 0;
    while (value >= 1000 && unit < units.length - 1) {
      value = value / 1000;
      unit += 1;
    }
    var digits = value >= 100 || unit === 0 ? 0 : 1;
    return { value: value.toFixed(digits), unit: units[unit] };
  }

  function formatPercent(fraction) {
    var pct = (typeof fraction === "number" ? fraction : 0) * 100;
    return { value: (pct >= 10 ? Math.round(pct) : Math.round(pct * 10) / 10) + "%", unit: "" };
  }

  // "2026-12-04T12:36:53Z" -> "4 December 2026, 12:36 UTC". Written out
  // rather than toLocaleString so the page reads the same everywhere.
  function formatGenerated(iso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String(iso || ""));
    if (!m) return "";
    return (
      Number(m[3]) + " " + MONTHS[Number(m[2]) - 1] + " " + m[1] +
      ", " + m[4] + ":" + m[5] + " UTC"
    );
  }

  // "2026-12-04" -> "4 Dec"
  function formatDay(date) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(date || ""));
    if (!m) return String(date || "");
    return Number(m[3]) + " " + MONTHS[Number(m[2]) - 1].slice(0, 3);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function maxOf(list, read) {
    var max = 0;
    list.forEach(function (item) {
      var value = read(item);
      if (typeof value === "number" && value > max) max = value;
    });
    return max;
  }

  // --- totals tiles -----------------------------------------------------

  function renderTotals(summary, datasets) {
    var node = document.getElementById("stats-totals");
    if (!node) return;
    var totals = (summary && summary.totals) || {};
    var w30 = (summary && summary.windows && summary.windows["30d"]) || {};
    var tilesets = (datasets && datasets.tilesets) || [];
    var served = 0;
    tilesets.forEach(function (entry) {
      if ((entry.requests_30d || 0) > 0) served += 1;
    });
    // datasets.json keeps the top 200 tilesets; at that length the real
    // number is "at least this", and the tile says so rather than
    // quietly reporting the cap as a total.
    var servedLabel = formatNumber(served) + (tilesets.length >= 200 ? "+" : "");

    var tiles = [
      { label: "Requests (30d)", value: formatNumber(w30.requests || 0), unit: "" },
      { label: "Tilesets served", value: servedLabel, unit: "" },
      { label: "Cache hits", value: formatPercent(w30.cache_hit_rate).value, unit: "" },
      {
        label: "Data served (90d)",
        value: formatBytes(totals.bytes).value,
        unit: formatBytes(totals.bytes).unit
      }
    ];

    node.innerHTML = "";
    tiles.forEach(function (tile) {
      var wrap = el("div", "stats-tile");
      var value = el("div", "stats-tile-value", tile.value);
      if (tile.unit) value.appendChild(el("span", "stats-tile-unit", tile.unit));
      wrap.appendChild(value);
      wrap.appendChild(el("div", "stats-tile-label", tile.label));
      node.appendChild(wrap);
    });
  }

  function renderUpdated(summary) {
    var node = document.getElementById("stats-updated");
    if (!node) return;
    var days = ((summary && summary.daily) || []).length;
    var when = formatGenerated(summary && summary.generated);
    var parts = [];
    if (days) parts.push(days + (days === 1 ? " day" : " days") + " of logs");
    if (when) parts.push("updated " + when);
    if (parts.length) node.textContent = parts.join(" · ");
  }

  // --- daily column chart ------------------------------------------------

  function renderDaily(summary) {
    var node = document.getElementById("stats-sparkline");
    var axis = document.getElementById("stats-daily-axis");
    if (!node) return;
    var daily = (summary && summary.daily) || [];
    if (daily.length === 0) {
      node.textContent = "No data yet.";
      return;
    }
    var max = Math.max(1, maxOf(daily, function (d) { return d.requests; }));
    var peak = daily[0];
    daily.forEach(function (d) {
      if ((d.requests || 0) > (peak.requests || 0)) peak = d;
    });

    // A fixed 100-unit tall viewBox scaled to the card's width: the bar
    // slot is 10 units wide with a 2-unit gap, so 8 days and 90 days both
    // read as columns rather than hairlines or slabs.
    var svgNs = "http://www.w3.org/2000/svg";
    var slot = 10;
    var gap = Math.min(3, Math.max(1, 24 / daily.length));
    var height = 100;
    var width = daily.length * slot;
    var svg = document.createElementNS(svgNs, "svg");
    svg.setAttribute("viewBox", "0 0 " + width + " " + (height + 1));
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("focusable", "false");

    daily.forEach(function (d, i) {
      var value = d.requests || 0;
      var barHeight = Math.max(value > 0 ? 1.2 : 0, (value / max) * height);
      var rect = document.createElementNS(svgNs, "rect");
      rect.setAttribute("x", (i * slot + gap / 2).toFixed(2));
      rect.setAttribute("y", (height - barHeight).toFixed(2));
      rect.setAttribute("width", (slot - gap).toFixed(2));
      rect.setAttribute("height", barHeight.toFixed(2));
      rect.setAttribute("class", "stats-sparkline-bar");
      var title = document.createElementNS(svgNs, "title");
      title.textContent = formatDay(d.date) + ": " + formatNumber(value) + " requests";
      rect.appendChild(title);
      svg.appendChild(rect);
    });

    // A dashed rule at the peak, so the tall column has a reference and
    // the short days are visibly short rather than just small.
    var peakRule = document.createElementNS(svgNs, "line");
    peakRule.setAttribute("x1", "0");
    peakRule.setAttribute("x2", String(width));
    peakRule.setAttribute("y1", "0.5");
    peakRule.setAttribute("y2", "0.5");
    peakRule.setAttribute("class", "stats-sparkline-peakrule");
    peakRule.setAttribute("vector-effect", "non-scaling-stroke");
    svg.insertBefore(peakRule, svg.firstChild);

    var baseline = document.createElementNS(svgNs, "line");
    baseline.setAttribute("x1", "0");
    baseline.setAttribute("x2", String(width));
    baseline.setAttribute("y1", String(height + 0.5));
    baseline.setAttribute("y2", String(height + 0.5));
    baseline.setAttribute("class", "stats-sparkline-baseline");
    baseline.setAttribute("vector-effect", "non-scaling-stroke");
    svg.appendChild(baseline);

    node.innerHTML = "";
    node.appendChild(svg);
    node.setAttribute(
      "aria-label",
      "Requests per day, " + formatDay(daily[0].date) + " to " +
      formatDay(daily[daily.length - 1].date) + ". Peak " +
      formatNumber(peak.requests || 0) + " on " + formatDay(peak.date) + "."
    );

    if (axis) {
      axis.innerHTML = "";
      axis.appendChild(el("span", null, formatDay(daily[0].date)));
      axis.appendChild(
        el("span", null, "peak " + formatNumber(peak.requests || 0) + " · " + formatDay(peak.date))
      );
      axis.appendChild(el("span", null, formatDay(daily[daily.length - 1].date)));
    }
  }

  // --- top-datasets table ------------------------------------------------

  var VISIBLE_DATASET_ROWS = 12;

  function renderDatasetsTable(datasets) {
    var body = document.getElementById("stats-datasets-body");
    var more = document.getElementById("stats-datasets-more");
    if (!body) return;
    var tilesets = (datasets && datasets.tilesets) || [];
    if (tilesets.length === 0) {
      body.innerHTML = "";
      var empty = el("tr");
      var cell = el("td", null, "No tile requests recorded yet.");
      cell.setAttribute("colspan", "5");
      empty.appendChild(cell);
      body.appendChild(empty);
      return;
    }
    var max = Math.max(1, maxOf(tilesets, function (t) { return t.requests_30d; }));

    body.innerHTML = "";
    tilesets.forEach(function (entry, index) {
      var row = el("tr", index >= VISIBLE_DATASET_ROWS ? "stats-row-extra" : null);
      if (index >= VISIBLE_DATASET_ROWS) row.hidden = true;

      row.appendChild(el("td", "stats-col-rank", String(index + 1)));

      var nameCell = el("td", "stats-dataset-cell");
      var bar = el("span", "stats-dataset-bar");
      var share = Math.max(2, ((entry.requests_30d || 0) / max) * 100);
      bar.style.width = share.toFixed(1) + "%";
      nameCell.appendChild(bar);
      var id = el("span", "stats-dataset-id", entry.id);
      id.title = entry.id;
      nameCell.appendChild(id);
      row.appendChild(nameCell);

      row.appendChild(el("td", "stats-col-num", formatNumber(entry.requests_30d || 0)));
      row.appendChild(
        el("td", "stats-col-num stats-col-alltime", formatNumber(entry.requests || 0))
      );
      row.appendChild(el("td", "stats-col-num", formatNumber(entry.days_seen || 0)));
      body.appendChild(row);
    });

    if (more) {
      var hidden = tilesets.length - VISIBLE_DATASET_ROWS;
      if (hidden <= 0) {
        more.hidden = true;
        return;
      }
      more.hidden = false;
      more.textContent = "Show all " + tilesets.length;
      more.setAttribute("aria-expanded", "false");
      more.addEventListener("click", function () {
        var expanded = more.getAttribute("aria-expanded") === "true";
        var rows = body.querySelectorAll(".stats-row-extra");
        for (var i = 0; i < rows.length; i += 1) rows[i].hidden = expanded;
        more.setAttribute("aria-expanded", expanded ? "false" : "true");
        more.textContent = expanded ? "Show all " + tilesets.length : "Show top " + VISIBLE_DATASET_ROWS;
      });
    }
  }

  // --- edge list ---------------------------------------------------------

  function edgeEntries(doc) {
    var edges = (doc && doc.edges) || {};
    var list = [];
    // The document's ``edges`` is a code -> record mapping; a JSON reader
    // that handed us pair arrays instead is accepted too.
    if (Object.prototype.toString.call(edges) === "[object Array]") {
      edges.forEach(function (pair) {
        if (pair && pair.length === 2) list.push({ code: pair[0], edge: pair[1] });
      });
    } else {
      Object.keys(edges).forEach(function (code) {
        list.push({ code: code, edge: edges[code] });
      });
    }
    list.sort(function (a, b) {
      return (b.edge.requests || 0) - (a.edge.requests || 0);
    });
    return list;
  }

  function renderEdgesList(entries) {
    var list = document.getElementById("stats-edges-list");
    if (!list) return;
    list.innerHTML = "";
    if (entries.length === 0) {
      list.appendChild(el("li", "stats-edges-empty", "No edge locations recorded yet."));
      return;
    }
    var max = Math.max(1, maxOf(entries, function (e) { return e.edge.requests; }));
    entries.slice(0, 8).forEach(function (entry) {
      var item = el("li", "stats-edge");
      var city = el("span", "stats-edge-city", entry.edge.city || entry.code);
      city.appendChild(document.createTextNode(" "));
      city.appendChild(el("span", "stats-edge-code", entry.code));
      item.appendChild(city);
      item.appendChild(el("span", "stats-edge-count", formatNumber(entry.edge.requests || 0)));
      var track = el("span", "stats-edge-track");
      var fill = el("span", "stats-edge-fill");
      fill.style.width = Math.max(2, ((entry.edge.requests || 0) / max) * 100).toFixed(1) + "%";
      track.appendChild(fill);
      item.appendChild(track);
      list.appendChild(item);
    });
  }

  // --- map ---------------------------------------------------------------

  function graticule() {
    var features = [];
    var lon;
    var lat;
    for (lon = -180; lon <= 180; lon += 30) {
      features.push({
        type: "Feature",
        properties: {},
        geometry: { type: "LineString", coordinates: [[lon, -80], [lon, 80]] }
      });
    }
    for (lat = -60; lat <= 60; lat += 30) {
      var line = [];
      for (lon = -180; lon <= 180; lon += 10) line.push([lon, lat]);
      features.push({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: line } });
    }
    return { type: "FeatureCollection", features: features };
  }

  function blankStyle() {
    return {
      version: 8,
      sources: {},
      layers: [{ id: "bg", type: "background", paint: { "background-color": MAP_BG } }]
    };
  }

  function showMapMessage(text) {
    var node = document.getElementById("stats-map-message");
    if (!node) return;
    node.textContent = text;
    node.hidden = false;
  }

  function cellPopupContent(props) {
    var wrap = el("div");
    wrap.appendChild(
      el("div", "stats-popup-title", formatNumber(props.count || 0) + " requests")
    );
    wrap.appendChild(
      el("div", "stats-popup-sub", props.kind === "basemap" ? "basemap tiles" : "dataset tiles")
    );
    var names = props.tilesets;
    if (typeof names === "string") {
      try {
        names = JSON.parse(names);
      } catch (err) {
        names = null;
      }
    }
    if (names && names.length) {
      var list = el("ul", "stats-popup-list");
      names.slice(0, 3).forEach(function (name) {
        list.appendChild(el("li", null, name));
      });
      wrap.appendChild(list);
    }
    return wrap;
  }

  function edgePopupContent(props) {
    var wrap = el("div");
    wrap.appendChild(el("div", "stats-popup-title", props.city || props.code));
    wrap.appendChild(
      el("div", "stats-popup-sub", formatNumber(props.requests || 0) + " requests · " + props.code)
    );
    return wrap;
  }

  function initMap(mapEl) {
    var basemapUrl = mapEl.getAttribute("data-basemap-url");
    var started = basemapUrl
      ? fetchJson(basemapUrl).then(
          function (style) { return style; },
          function () { return null; }
        )
      : Promise.resolve(null);

    return started.then(function (basemap) {
      var narrow = mapEl.clientWidth < 720;
      // One world, exactly as wide as the canvas: a tile dashboard that
      // showed the Atlantic twice would read as a bug.
      function worldZoom() {
        var width = mapEl.clientWidth || 1024;
        // +0.03 so the single world overfills the canvas by a hair instead
        // of leaving a seam of page background down one edge.
        return Math.max(-1, Math.min(2.2, Math.log(width / 512) / Math.LN2 + 0.03));
      }
      var map = new maplibregl.Map({
        container: mapEl,
        style: basemap || blankStyle(),
        // Longitude 0: with renderWorldCopies off, any other centre leaves a
        // band of empty canvas at one edge of the single world.
        center: [0, narrow ? 24 : 30],
        zoom: worldZoom(),
        minZoom: -1,
        maxZoom: 9,
        renderWorldCopies: false,
        dragRotate: false,
        attributionControl: { compact: true }
      });
      map.touchZoomRotate.disableRotation();
      map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");

      var popup = new maplibregl.Popup({
        closeButton: false,
        closeOnClick: false,
        offset: 10,
        maxWidth: "260px"
      });

      function hoverable(layerId, build) {
        map.on("mousemove", layerId, function (event) {
          var feature = event.features && event.features[0];
          if (!feature) return;
          map.getCanvas().style.cursor = "pointer";
          var content = build(feature.properties || {});
          popup.setLngLat(event.lngLat).setDOMContent(content).addTo(map);
        });
        map.on("mouseleave", layerId, function () {
          map.getCanvas().style.cursor = "";
          popup.remove();
        });
      }

      // A translucent scrim between the basemap and the data: the
      // published basemap styles are built for reading places, not for
      // carrying a heat layer, and dimming them here (rather than
      // recolouring 70 layers) keeps their land, water and labels as
      // orientation without letting them compete with the data above.
      function addScrim() {
        if (!basemap || map.getLayer("stats-scrim")) return;
        map.addLayer({
          id: "stats-scrim",
          type: "background",
          paint: { "background-color": "rgba(6, 10, 18, 0.45)" }
        });
      }

      function addGraticule() {
        if (basemap || map.getSource("stats-graticule")) return;
        map.addSource("stats-graticule", { type: "geojson", data: graticule() });
        map.addLayer({
          id: "stats-graticule-layer",
          type: "line",
          source: "stats-graticule",
          paint: { "line-color": "#6f8bb3", "line-opacity": 0.14, "line-width": 0.6 }
        });
      }

      function addCells() {
        return fetchJson("/stats/map.json").then(function (geojson) {
          var features = geojson.features || [];
          var max = Math.max(1, maxOf(features, function (f) {
            return f.properties && f.properties.count;
          }));
          var logMax = Math.log(1 + max) || 1;
          // Weight and colour both run on ln(1 + count) / ln(1 + max), so
          // one 2,000-request cell cannot wash out a world of small ones.
          var t = ["/", ["ln", ["+", 1, ["get", "count"]]], logMax];

          map.addSource("stats-cells", { type: "geojson", data: geojson });
          map.addLayer({
            id: "stats-cells-heat",
            type: "heatmap",
            source: "stats-cells",
            maxzoom: 6,
            paint: {
              "heatmap-weight": t,
              "heatmap-intensity": ["interpolate", ["linear"], ["zoom"], 0, 1.15, 3, 1.45, 6, 1.9],
              "heatmap-radius": ["interpolate", ["linear"], ["zoom"], 0, 15, 3, 30, 6, 58],
              "heatmap-opacity": ["interpolate", ["linear"], ["zoom"], 0, 1, 4, 0.75, 6, 0],
              "heatmap-color": [
                "interpolate", ["linear"], ["heatmap-density"],
                0, "rgba(10, 20, 40, 0)",
                0.2, "rgba(18, 50, 94, 0.5)",
                0.45, RAMP[1],
                0.68, RAMP[2],
                0.88, RAMP[3],
                1, RAMP[4]
              ]
            }
          });
          map.addLayer({
            id: "stats-cells-layer",
            type: "circle",
            source: "stats-cells",
            paint: {
              "circle-radius": [
                "interpolate", ["linear"], ["zoom"],
                0, ["+", 1.6, ["*", 4.5, t]],
                4, ["+", 3, ["*", 11, t]],
                9, ["+", 6, ["*", 26, t]]
              ],
              "circle-color": [
                "interpolate", ["linear"], t,
                0, RAMP[0], 0.45, RAMP[2], 0.75, RAMP[3], 1, RAMP[4]
              ],
              // At the world view the glow carries the story and the
              // cells stay a faint texture under it; they take over as
              // the glow fades out on the way in.
              "circle-opacity": ["interpolate", ["linear"], ["zoom"], 1, 0.08, 3, 0.45, 5, 0.85],
              "circle-stroke-width": 0.6,
              "circle-stroke-color": "rgba(232, 244, 255, 0.35)",
              "circle-stroke-opacity": ["interpolate", ["linear"], ["zoom"], 1, 0.05, 3, 0.3, 5, 0.6]
            }
          });
          hoverable("stats-cells-layer", cellPopupContent);

          var legendMax = document.getElementById("stats-legend-max");
          if (legendMax) legendMax.textContent = formatNumber(max);
          return features.length;
        });
      }

      function addEdges(entries) {
        var features = [];
        entries.forEach(function (entry) {
          var e = entry.edge;
          if (!e || typeof e.lat !== "number" || typeof e.lon !== "number") return;
          features.push({
            type: "Feature",
            geometry: { type: "Point", coordinates: [e.lon, e.lat] },
            properties: { code: entry.code, requests: e.requests, city: e.city }
          });
        });
        var max = Math.max(1, maxOf(features, function (f) { return f.properties.requests; }));
        var logMax = Math.log(1 + max) || 1;
        var t = ["/", ["ln", ["+", 1, ["get", "requests"]]], logMax];

        map.addSource("stats-edges", {
          type: "geojson",
          data: { type: "FeatureCollection", features: features }
        });
        map.addLayer({
          id: "stats-edges-halo",
          type: "circle",
          source: "stats-edges",
          paint: {
            "circle-radius": ["+", 6, ["*", 12, t]],
            "circle-color": EDGE_COLOR,
            "circle-opacity": 0.12,
            "circle-blur": 0.4
          }
        });
        map.addLayer({
          id: "stats-edges-layer",
          type: "circle",
          source: "stats-edges",
          paint: {
            "circle-radius": ["+", 2.5, ["*", 3.5, t]],
            "circle-color": EDGE_COLOR,
            "circle-stroke-width": 1.2,
            "circle-stroke-color": "rgba(11, 14, 20, 0.85)"
          }
        });
        hoverable("stats-edges-layer", edgePopupContent);

        var toggle = document.getElementById("stats-edges-toggle");
        if (!toggle) return;
        function applyToggle() {
          ["stats-edges-halo", "stats-edges-layer"].forEach(function (id) {
            if (map.getLayer(id)) {
              map.setLayoutProperty(id, "visibility", toggle.checked ? "visible" : "none");
            }
          });
        }
        toggle.addEventListener("change", applyToggle);
        applyToggle();
      }

      return new Promise(function (resolve) {
        map.on("load", function () {
          // Re-frame once the container has its final size (the map can
          // be built before layout settles).
          map.jumpTo({ center: [0, narrow ? 24 : 30], zoom: worldZoom() });
          addScrim();
          addGraticule();
          resolve(map);
        });
      }).then(function () {
        return { map: map, addCells: addCells, addEdges: addEdges };
      });
    });
  }

  // --- wiring -------------------------------------------------------------

  function showSparklineError(err) {
    var node = document.getElementById("stats-sparkline");
    if (node) node.textContent = friendlyMessage(err, "Could not load stats/summary.json.");
  }

  function showDatasetsError(err) {
    var body = document.getElementById("stats-datasets-body");
    if (!body) return;
    body.innerHTML = "";
    var row = el("tr");
    var cell = el("td", null, friendlyMessage(err, "Could not load stats/datasets.json."));
    cell.setAttribute("colspan", "5");
    row.appendChild(cell);
    body.appendChild(row);
  }

  function showEdgesError(err) {
    var list = document.getElementById("stats-edges-list");
    if (!list) return;
    list.innerHTML = "";
    list.appendChild(
      el("li", "stats-edges-empty", friendlyMessage(err, "Could not load stats/edges.json."))
    );
  }

  function showTotalsError(summaryErr, datasetsErr) {
    var node = document.getElementById("stats-totals");
    if (!node) return;
    // The friendly empty state only when BOTH underlying fetches 404'd --
    // a real error on either side is still a real error worth saying so
    // about, not something to paper over as "no data yet".
    node.textContent =
      isNotFound(summaryErr) && isNotFound(datasetsErr)
        ? EMPTY_STATE_TEXT
        : "Could not load stats/summary.json.";
  }

  document.addEventListener("DOMContentLoaded", function () {
    var summaryPromise = fetchJson("/stats/summary.json");
    var datasetsPromise = fetchJson("/stats/datasets.json");
    var edgesDocPromise = fetchJson("/stats/edges.json");
    // Lenient variant for the map's optional edge-bubble overlay: any
    // failure there just means no bubbles, not a page-level error.
    var edgesPromise = edgesDocPromise.then(edgeEntries, function () {
      return [];
    });

    summaryPromise.then(withErrorFallback(renderUpdated, function () {}), function () {});
    summaryPromise.then(withErrorFallback(renderDaily, showSparklineError), showSparklineError);
    datasetsPromise.then(
      withErrorFallback(renderDatasetsTable, showDatasetsError),
      showDatasetsError
    );
    edgesDocPromise.then(
      withErrorFallback(
        function (doc) {
          renderEdgesList(edgeEntries(doc));
        },
        showEdgesError
      ),
      showEdgesError
    );

    Promise.all([
      summaryPromise.then(
        function (doc) {
          return { ok: true, value: doc };
        },
        function (err) {
          return { ok: false, err: err };
        }
      ),
      datasetsPromise.then(
        function (doc) {
          return { ok: true, value: doc };
        },
        function (err) {
          return { ok: false, err: err };
        }
      )
    ]).then(function (results) {
      var summaryResult = results[0];
      var datasetsResult = results[1];
      if (!summaryResult.ok && !datasetsResult.ok) {
        showTotalsError(summaryResult.err, datasetsResult.err);
        return;
      }
      try {
        renderTotals(
          summaryResult.ok ? summaryResult.value : null,
          datasetsResult.ok ? datasetsResult.value : null
        );
      } catch (err) {
        showTotalsError(err, err);
      }
    });

    var mapEl = document.getElementById("stats-map");
    if (!mapEl) return;
    if (typeof maplibregl === "undefined") {
      // Finding 6(a): the MapLibre CDN <script> failed to load -- say so
      // instead of leaving the map area blank with no explanation.
      showMapMessage("Could not load the map library; the usage map is unavailable.");
      return;
    }
    initMap(mapEl)
      .then(function (ready) {
        return ready.addCells().then(function () {
          return edgesPromise.then(ready.addEdges);
        });
      })
      .catch(function (err) {
        showMapMessage(friendlyMessage(err, "Could not load the usage map (stats/map.json)."));
      });
  });
})();
