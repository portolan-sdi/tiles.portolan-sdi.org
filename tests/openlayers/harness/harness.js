// The whole of the harness page's script: load one MapLibre style document
// through ol-mapbox-style's apply(), move the view to a city at the zoom the
// runner asked for, and report back through window.__harness.
//
// Kept as its own file (not inline) so the harness page can be served with a
// CSP as strict as the real pages if that ever becomes useful, and so the
// runner can be sure the page errors it sees come from the libraries rather
// than from its own glue.
(function () {
  var params = new URLSearchParams(window.location.search);
  var styleUrl = params.get("style");
  var lon = parseFloat(params.get("lon"));
  var lat = parseFloat(params.get("lat"));
  var zoom = parseFloat(params.get("zoom"));

  // The one object run.mjs polls. ``state`` goes loading -> rendered, or
  // loading -> error; ``renders`` counts rendercomplete events after the
  // view was moved, so the runner can tell "the map drew something at the
  // requested view" from "the map drew the world at zoom 0".
  window.__harness = {
    state: "loading",
    message: "",
    renders: 0,
    olVersion: null,
    layerCount: null,
  };

  function fail(error) {
    window.__harness.state = "error";
    window.__harness.message = (error && error.stack) || String(error);
  }

  if (typeof window.ol === "undefined") {
    fail("the ol browser build did not define a global `ol`");
    return;
  }
  if (typeof window.olms === "undefined") {
    fail("the ol-mapbox-style browser build did not define a global `olms`");
    return;
  }
  if (!styleUrl) {
    fail("no ?style= in the harness URL");
    return;
  }

  try {
    window.olms
      .apply("map", styleUrl)
      .then(function (map) {
        window.__olMap = map;
        window.__harness.layerCount = map.getLayers().getLength();
        // apply() sets the view from the style/TileJSON (centre 0,0, zoom 0).
        // Line-placement labels -- the layers that used to crash OpenLayers
        // (roads_labels_major/minor, water_waterway_label) -- only exist from
        // about zoom 11, so the whole point of this check is the view below.
        var view = map.getView();
        view.setCenter(window.ol.proj.fromLonLat([lon, lat]));
        view.setZoom(zoom);
        map.on("rendercomplete", function () {
          window.__harness.renders += 1;
          window.__harness.state = "rendered";
        });
      })
      .catch(fail);
  } catch (error) {
    fail(error);
  }
})();
