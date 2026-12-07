"""The security gate (task 6 brief, Review Focus 1): this app's OpenAPI
schema may never carry a dataset- or render-controlling parameter, and may
register no path beyond tile/tilejson/info."""

from __future__ import annotations

ALLOWED_PARAMETER_NAMES = {"z", "x", "y", "prefix", "preset", "ext"}

FORBIDDEN_PARAMETER_NAMES = {
    "url",
    "expression",
    "bidx",
    "rescale",
    "colormap",
    "colormap_name",
    "nodata",
    "resampling",
    "sel",
    "sel_method",
    "variable",
    "group",
    "decode_times",
    "buffer",
    "color_formula",
    "algorithm",
    "unscale",
    "dst_crs",
}

FORBIDDEN_PATH_SEGMENTS = (
    "statistics",
    "crop",
    "preview",
    "part",
    "point",
    "feature",
    "bbox",
    "map",
)


def test_the_openapi_schema_has_no_dataset_or_render_parameter(loaded_app):
    schema = loaded_app.openapi()
    seen = set()
    for _path, operations in schema["paths"].items():
        for _method, operation in operations.items():
            for param in operation.get("parameters", []):
                seen.add(param["name"])
    assert seen <= ALLOWED_PARAMETER_NAMES
    assert seen.isdisjoint(FORBIDDEN_PARAMETER_NAMES)


def test_only_tile_tilejson_and_info_paths_are_registered(loaded_app):
    schema = loaded_app.openapi()
    for path in schema["paths"]:
        assert path.startswith("/raster/"), path
        assert path.endswith((".{ext}", "tilejson.json", "/info")), path
        for forbidden in FORBIDDEN_PATH_SEGMENTS:
            assert f"/{forbidden}" not in path and not path.endswith(f"/{forbidden}"), path


def test_the_app_registers_no_map_viewer_and_no_docs_in_production(loaded_app):
    schema = loaded_app.openapi()
    for path in schema["paths"]:
        assert "map.html" not in path
        assert not path.endswith("/map")

    route_paths = {route.path for route in loaded_app.routes}
    assert "/docs" not in route_paths
    assert "/redoc" not in route_paths
    assert "/openapi.json" not in route_paths


def test_the_openapi_route_is_served_at_slash_api(loaded_app):
    assert loaded_app.openapi_url == "/api"
