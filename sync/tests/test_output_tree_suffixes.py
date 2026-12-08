"""task-6 brief: "Output must be publishable: every file you emit has a
suffix publish.py knows... add a test that runs publish.py's suffix check
over the tree your code produces from the golden manifest."

Builds the full output tree (documents.py + pages.py) from the hand-built
fixture manifest and asserts ``publish.headers_for_key`` -- which raises
``ValueError`` for an unrecognized suffix -- accepts every file written.
"""

from __future__ import annotations

from _manifest_fixtures import build_full_and_gateway

from portolan_tiles_sync import documents, pages, publish


def test_every_file_documents_and_pages_emit_has_a_known_suffix(tmp_path):
    full, gateway = build_full_and_gateway()
    documents.write_documents(tmp_path, full, gateway)
    pages.write_pages(tmp_path, full)

    paths = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    assert paths, "no files were written"
    for path in paths:
        key = path.relative_to(tmp_path).as_posix()
        publish.headers_for_key(key)  # raises ValueError on an unknown suffix


def test_raster_files_documents_emits_also_have_a_known_suffix(tmp_path):
    # task-15 brief: manifest/raster.json and every per-preset raster
    # TileJSON must be recognized by publish.py too -- added here with a
    # local raster record rather than changing the shared fixture, which
    # other tests above also import unmodified.
    full, gateway = build_full_and_gateway()
    full["rasters"] = {
        "unosat/cog-asset": {
            "catalog": "unosat",
            "collection_id": "cog-asset",
            "kind": "cog",
            "asset_key": "data",
            "read_url": "https://unosat.example.org/data/cog.tif",
            "crs": "EPSG:3857",
            "bounds": [-180.0, -85.0, 180.0, 85.0],
            "minzoom": 0,
            "maxzoom": 10,
            "levels": None,
            "presets": {"natural": {"bidx": [1, 2, 3]}},
            "attribution": None,
            "title": "A COG Raster",
            "warnings": [],
        }
    }
    documents.write_documents(tmp_path, full, gateway)
    pages.write_pages(tmp_path, full)

    paths = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    raster_paths = [p for p in paths if "raster" in p.parts]
    assert raster_paths, "no raster files were written"
    for path in paths:
        key = path.relative_to(tmp_path).as_posix()
        publish.headers_for_key(key)  # raises ValueError on an unknown suffix
