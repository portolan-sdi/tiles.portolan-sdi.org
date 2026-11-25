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
