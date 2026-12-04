// Client-side glue for /stats/ (usage-stats dashboard). Fetches the four
// published stats/*.json documents (same-origin; CSP connect-src 'self')
// and renders them: a MapLibre heat layer + optional edge-city bubbles,
// a top-datasets table, a daily sparkline and a few total tiles.
//
// Structural/functional pass only -- a design pass follows (see the
// usage-stats spec, "Open for the implementer": exact page layout/visual
// design). Every id/class here is a stable hook for that pass.
(function () {
  "use strict";

  function fetchJson(url) {
    return fetch(url, { credentials: "omit" }).then(function (response) {
      if (!response.ok) throw new Error("request failed: " + response.status);
      return response.json();
    });
  }

  function formatNumber(n) {
    return typeof n === "number" ? n.toLocaleString() : String(n);
  }

  // --- totals tiles ----------------------------------------------------

  function renderTotals(summary) {
    var el = document.getElementById("stats-totals");
    if (!el) return;
    var totals = (summary && summary.totals) || {};
    var w30 = (summary && summary.windows && summary.windows["30d"]) || {};
    var tiles = [
      ["Requests (30d)", formatNumber(w30.requests || 0)],
      ["Tile requests (30d)", formatNumber(w30.tile_requests || 0)],
      ["Cache hit rate (30d)", Math.round((w30.cache_hit_rate || 0) * 100) + "%"],
      ["All-time requests", formatNumber(totals.requests || 0)]
    ];
    el.innerHTML = "";
    tiles.forEach(function (pair) {
      var tile = document.createElement("div");
      tile.className = "stats-tile";
      var value = document.createElement("div");
      value.className = "stats-tile-value";
      value.textContent = pair[1];
      var label = document.createElement("div");
      label.className = "stats-tile-label";
      label.textContent = pair[0];
      tile.appendChild(value);
      tile.appendChild(label);
      el.appendChild(tile);
    });
  }

  // --- daily sparkline ---------------------------------------------------

  function renderSparkline(summary) {
    var el = document.getElementById("stats-sparkline");
    if (!el) return;
    var daily = (summary && summary.daily) || [];
    if (daily.length === 0) {
      el.textContent = "No data yet.";
      return;
    }
    var max = 1;
    daily.forEach(function (d) {
      if (d.requests > max) max = d.requests;
    });
    var svgNs = "http://www.w3.org/2000/svg";
    var width = Math.max(daily.length * 6, 120);
    var height = 48;
    var svg = document.createElementNS(svgNs, "svg");
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);
    svg.setAttribute("width", "100%");
    svg.setAttribute("height", height);
    svg.setAttribute("preserveAspectRatio", "none");
    daily.forEach(function (d, i) {
      var barHeight = Math.max(1, Math.round((d.requests / max) * (height - 2)));
      var rect = document.createElementNS(svgNs, "rect");
      rect.setAttribute("x", i * 6);
      rect.setAttribute("y", height - barHeight);
      rect.setAttribute("width", 4);
      rect.setAttribute("height", barHeight);
      rect.setAttribute("class", "stats-sparkline-bar");
      var title = document.createElementNS(svgNs, "title");
      title.textContent = d.date + ": " + formatNumber(d.requests) + " requests";
      rect.appendChild(title);
      svg.appendChild(rect);
    });
    el.innerHTML = "";
    el.appendChild(svg);
  }

  // --- top-datasets table --------------------------------------------------

  function renderDatasetsTable(datasets) {
    var body = document.getElementById("stats-datasets-body");
    if (!body) return;
    var tilesets = (datasets && datasets.tilesets) || [];
    if (tilesets.length === 0) {
      body.innerHTML = "<tr><td colspan=\"4\">No tile requests recorded yet.</td></tr>";
      return;
    }
    body.innerHTML = "";
    tilesets.slice(0, 50).forEach(function (entry) {
      var row = document.createElement("tr");
      [
        entry.id,
        formatNumber(entry.requests_30d),
        formatNumber(entry.requests),
        formatNumber(entry.days_seen)
      ].forEach(function (value) {
        var cell = document.createElement("td");
        cell.textContent = value;
        row.appendChild(cell);
      });
      body.appendChild(row);
    });
  }

  // --- map: heat cells from stats/map.json + optional edge bubbles -------

  function cellRadius(count, maxCount) {
    // Weight by log(count) (spec note) so a handful of very busy cells
    // don't swamp everything else on the map.
    var logMax = Math.log(1 + maxCount);
    if (logMax <= 0) return 4;
    return 3 + 17 * (Math.log(1 + count) / logMax);
  }

  function initMap() {
    var mapEl = document.getElementById("stats-map");
    if (!mapEl || typeof maplibregl === "undefined") return;

    var basemapUrl = mapEl.getAttribute("data-basemap-url");
    var blankStyle = {
      version: 8,
      sources: {},
      layers: [{ id: "bg", type: "background", paint: { "background-color": "#0b0e14" } }]
    };

    var map = new maplibregl.Map({
      container: "stats-map",
      style: blankStyle,
      center: [0, 20],
      zoom: 1.2
    });
    map.addControl(new maplibregl.NavigationControl());

    function messageEl() {
      return document.getElementById("stats-map-message");
    }

    function showMessage(text) {
      var el = messageEl();
      if (!el) return;
      el.textContent = text;
      el.hidden = false;
    }

    function applyBasemap() {
      if (!basemapUrl) return;
      fetchJson(basemapUrl)
        .then(function (style) {
          // Layer this page's heat/edge data on top of the basemap by
          // re-applying it as the map's style, then re-adding our own
          // sources/layers afterward (style.load fires again).
          map.setStyle(style);
        })
        .catch(function () {
          // Missing/unfetchable basemap: leave the plain dark background,
          // exactly like the catalog preview does (never a hard failure).
        });
    }

    function addMapLayer() {
      fetchJson("/stats/map.json")
        .then(function (geojson) {
          var maxCount = 1;
          (geojson.features || []).forEach(function (f) {
            if (f.properties && f.properties.count > maxCount) maxCount = f.properties.count;
          });
          // MapLibre expression form of cellRadius above, so radius scales
          // client-side without per-feature precomputation.
          var radiusExpr = [
            "+",
            3,
            ["*", 17, ["/", ["ln", ["+", 1, ["get", "count"]]], Math.log(1 + maxCount) || 1]]
          ];
          if (!map.getSource("stats-cells")) {
            map.addSource("stats-cells", { type: "geojson", data: geojson });
          } else {
            map.getSource("stats-cells").setData(geojson);
          }
          if (!map.getLayer("stats-cells-layer")) {
            map.addLayer({
              id: "stats-cells-layer",
              type: "circle",
              source: "stats-cells",
              paint: {
                "circle-radius": radiusExpr,
                "circle-opacity": 0.55,
                "circle-color": [
                  "match",
                  ["get", "kind"],
                  "basemap",
                  "#5b8def",
                  /* vector (default) */ "#ff6a4d"
                ]
              }
            });
          }
        })
        .catch(function () {
          showMessage("Could not load stats/map.json.");
        });
    }

    var edgesSourceAdded = false;

    function addEdgesLayer() {
      fetchJson("/stats/edges.json")
        .then(function (doc) {
          var edges = (doc && doc.edges) || {};
          var features = [];
          Object.keys(edges).forEach(function (code) {
            var e = edges[code];
            if (typeof e.lat !== "number" || typeof e.lon !== "number") return;
            features.push({
              type: "Feature",
              geometry: { type: "Point", coordinates: [e.lon, e.lat] },
              properties: { code: code, requests: e.requests, city: e.city }
            });
          });
          var geojson = { type: "FeatureCollection", features: features };
          if (!map.getSource("stats-edges")) {
            map.addSource("stats-edges", { type: "geojson", data: geojson });
            edgesSourceAdded = true;
          } else {
            map.getSource("stats-edges").setData(geojson);
          }
          if (!map.getLayer("stats-edges-layer")) {
            map.addLayer({
              id: "stats-edges-layer",
              type: "circle",
              source: "stats-edges",
              paint: {
                "circle-radius": 5,
                "circle-color": "#f4d35e",
                "circle-stroke-width": 1,
                "circle-stroke-color": "#0b0e14"
              }
            });
          }
        })
        .catch(function () {
          // Edge bubbles are an optional overlay -- a failure here never
          // blocks the heat-cell layer above.
        });
    }

    map.on("load", function () {
      applyBasemap();
      addMapLayer();
      addEdgesLayer();
    });
    // setStyle() above replaces the whole style, including our own
    // sources/layers, so re-add them whenever the style finishes loading
    // again (basemap swap counts as a reload too).
    map.on("style.load", function () {
      addMapLayer();
      addEdgesLayer();
    });

    var toggle = document.getElementById("stats-edges-toggle");
    if (toggle) {
      toggle.addEventListener("change", function () {
        if (!map.getLayer("stats-edges-layer")) return;
        map.setLayoutProperty(
          "stats-edges-layer",
          "visibility",
          toggle.checked ? "visible" : "none"
        );
      });
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    initMap();
    fetchJson("/stats/summary.json")
      .then(function (summary) {
        renderTotals(summary);
        renderSparkline(summary);
      })
      .catch(function () {
        var el = document.getElementById("stats-totals");
        if (el) el.textContent = "Could not load stats/summary.json.";
      });
    fetchJson("/stats/datasets.json")
      .then(renderDatasetsTable)
      .catch(function () {
        var body = document.getElementById("stats-datasets-body");
        if (body) body.innerHTML = "<tr><td colspan=\"4\">Could not load stats/datasets.json.</td></tr>";
      });
  });
})();
