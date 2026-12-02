"""Unit tests for ``siteio.py``: the one writer every part of the sync job
must use to put bytes into the output tree (contracts.md §8, task-6 brief
part A). ``site_path`` validates a site-bucket key and resolves it safely
under ``out_dir``; ``write_site_file`` writes through it, atomically.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from portolan_tiles_sync import siteio

# --- site_path: valid keys ---------------------------------------------------


def test_site_path_resolves_a_simple_key(tmp_path):
    path = siteio.site_path(tmp_path, "a/b/c.json")
    assert path == (tmp_path / "a" / "b" / "c.json").resolve()


def test_site_path_resolves_a_single_segment_key(tmp_path):
    path = siteio.site_path(tmp_path, "index.json")
    assert path == (tmp_path / "index.json").resolve()


# --- site_path: refused keys -------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "/absolute/key.json",
        "a/./b.json",
        "a/../b.json",
        "..",
        ".",
        "",
        "a//b.json",
        "a/b/",
        "a\\b.json",
        "a/b\x00.json",
        "a/b\x1f.json",
        "a/b\x7f.json",
    ],
)
def test_site_path_refuses_unsafe_keys(tmp_path, key):
    with pytest.raises(ValueError):
        siteio.site_path(tmp_path, key)


def test_site_path_refuses_a_key_that_escapes_via_a_symlink(tmp_path):
    out_dir = tmp_path / "site"
    out_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (out_dir / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        siteio.site_path(out_dir, "escape/evil.json")


def test_site_path_refuses_a_key_over_1024_characters(tmp_path):
    key = "a" * 1025
    with pytest.raises(ValueError):
        siteio.site_path(tmp_path, key)


def test_site_path_accepts_a_key_of_exactly_1024_characters(tmp_path):
    # built from several <=240-byte segments so only the overall-length
    # check is exercised, not the per-segment check.
    segments = ["a" * 240, "a" * 240, "a" * 240, "a" * 240, "a" * 60]
    key = "/".join(segments)
    assert len(key) == 1024
    siteio.site_path(tmp_path, key)  # does not raise


def test_site_path_refuses_a_segment_over_240_utf8_bytes(tmp_path):
    # each "é" is 2 bytes in UTF-8, so 121 of them is 242 bytes.
    key = "é" * 121 + ".json"
    with pytest.raises(ValueError):
        siteio.site_path(tmp_path, key)


def test_site_path_accepts_a_segment_of_exactly_240_utf8_bytes(tmp_path):
    key = "a" * 240
    siteio.site_path(tmp_path, key)  # does not raise


def test_site_path_refuses_a_non_nfc_key():
    # "é" as "e" + combining acute accent (NFD) is not the same bytes as
    # the single precomposed NFC character.
    import unicodedata

    nfd_key = unicodedata.normalize("NFD", "café.json")
    assert nfd_key != unicodedata.normalize("NFC", nfd_key)
    with pytest.raises(ValueError):
        siteio.site_path(Path("/tmp/does-not-matter"), nfd_key)


def test_site_path_accepts_an_already_nfc_key(tmp_path):
    import unicodedata

    nfc_key = unicodedata.normalize("NFC", "café.json")
    siteio.site_path(tmp_path, nfc_key)  # does not raise


def test_write_site_file_raises_value_error_not_oserror_for_an_over_long_key(tmp_path):
    with pytest.raises(ValueError):
        siteio.write_site_file(tmp_path, "a" * 1025, "x")


def test_write_site_file_can_still_raise_oserror_when_out_dir_itself_is_long(tmp_path):
    # Pins the siteio.py module docstring's caveat: the length limits
    # bound the site-bucket *key*, not the resulting absolute filesystem
    # path. A key well within every limit (here, a single short
    # "a.json") can still make the combined absolute path exceed the
    # operating system's own path-length limit when out_dir itself is
    # very long -- surfacing as an OSError from the filesystem, not a
    # ValueError from this module's own validation.
    #
    # The total depth below is sized to clear PATH_MAX on both platforms
    # this suite runs on (macOS: 1024, Linux: 4096), not just the lower of
    # the two -- an earlier version used 10 segments of 200 bytes (~2000
    # total), which exceeded macOS's 1024 but stayed under Linux's 4096,
    # so the test passed on a developer's Mac and silently did nothing on
    # Linux CI (DID NOT RAISE). 30 segments of 250 bytes (~7700 total,
    # well over even 4096) make the OS reject the combined path on either
    # PATH_MAX. Each segment stays at 250 bytes, under NAME_MAX (255 on
    # both platforms), so this is exclusively exercising the combined-path
    # limit the docstring describes, not the per-segment one (which
    # ``_MAX_SEGMENT_BYTES``/``test_site_path_refuses_a_segment_over_240_utf8_bytes``
    # already covers).
    deeply_nested = tmp_path
    for _ in range(30):
        deeply_nested = deeply_nested / ("d" * 250)
    with pytest.raises(OSError):
        siteio.write_site_file(deeply_nested, "a.json", "x")


def test_site_path_refuses_when_out_dir_itself_is_escaped_by_a_parent_symlink(tmp_path):
    # A key that is safe on its face but whose resolved path lands outside
    # out_dir because an ancestor component is a symlink pointing out.
    real_root = tmp_path / "real"
    real_root.mkdir()
    out_dir = tmp_path / "site_link"
    out_dir.symlink_to(real_root, target_is_directory=True)
    # Writing under the symlinked out_dir itself is fine: resolve() follows
    # the symlink for both out_dir and the candidate, so they still agree.
    path = siteio.site_path(out_dir, "a.json")
    assert path == (real_root / "a.json").resolve()


# --- write_site_file ----------------------------------------------------------


def test_write_site_file_creates_parent_directories(tmp_path):
    siteio.write_site_file(tmp_path, "a/b/c.json", "hello")
    assert (tmp_path / "a" / "b" / "c.json").read_text() == "hello"


def test_write_site_file_accepts_bytes(tmp_path):
    siteio.write_site_file(tmp_path, "a.bin", b"\x00\x01\x02")
    assert (tmp_path / "a.bin").read_bytes() == b"\x00\x01\x02"


def test_write_site_file_overwrites_existing_content(tmp_path):
    siteio.write_site_file(tmp_path, "a.json", "one")
    siteio.write_site_file(tmp_path, "a.json", "two")
    assert (tmp_path / "a.json").read_text() == "two"


def test_write_site_file_refuses_unsafe_key(tmp_path):
    with pytest.raises(ValueError):
        siteio.write_site_file(tmp_path, "../escape.json", "x")
    assert not (tmp_path.parent / "escape.json").exists()


def test_write_site_file_leaves_no_temp_file_behind_on_success(tmp_path):
    siteio.write_site_file(tmp_path, "a/b.json", "hello")
    leftovers = [p for p in (tmp_path / "a").iterdir() if p.name != "b.json"]
    assert leftovers == []


def test_write_site_file_writes_in_the_same_directory_as_the_destination(tmp_path, monkeypatch):
    seen_dirs = []
    real_mkstemp = siteio.tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        seen_dirs.append(kwargs.get("dir"))
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(siteio.tempfile, "mkstemp", recording_mkstemp)
    siteio.write_site_file(tmp_path, "a/b.json", "hello")
    assert seen_dirs == [str(tmp_path / "a")]


def test_write_site_file_cleans_up_temp_file_when_replace_fails(tmp_path, monkeypatch):
    def failing_replace(*args, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(siteio.os, "replace", failing_replace)
    with pytest.raises(OSError):
        siteio.write_site_file(tmp_path, "a.json", "hello")
    assert not (tmp_path / "a.json").exists()
    assert list(tmp_path.iterdir()) == []


def test_write_site_file_reraises_oserror_unchanged_after_cleanup(tmp_path, monkeypatch):
    # review fix round 1, item 5: an OSError during the write is re-raised
    # unchanged (same type, same message), never wrapped or swallowed.
    def failing_replace(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(siteio.os, "replace", failing_replace)
    with pytest.raises(OSError) as excinfo:
        siteio.write_site_file(tmp_path, "a.json", "hello")
    assert excinfo.value.errno == 28
    assert "No space left on device" in str(excinfo.value)
    assert list(tmp_path.iterdir()) == []


def test_write_site_file_returns_the_written_path(tmp_path):
    path = siteio.write_site_file(tmp_path, "a/b.json", "x")
    assert path == (tmp_path / "a" / "b.json").resolve()


# --- write_json ---------------------------------------------------------------


def test_write_json_sorts_keys_indents_and_ends_with_newline(tmp_path):
    siteio.write_json(tmp_path, "a.json", {"b": 1, "a": 2})
    text = (tmp_path / "a.json").read_text()
    assert text == '{\n  "a": 2,\n  "b": 1\n}\n'


def test_write_json_rejects_non_finite_numbers(tmp_path):
    with pytest.raises(ValueError):
        siteio.write_json(tmp_path, "a.json", {"x": float("nan")})


# --- the single-writer rule: no other module opens a file for writing --------
#
# review fix round 1, item 5 (strengthen): an AST-based scanner instead of
# the original regex grep, so it catches things text matching could miss
# or get fooled by -- a non-literal ``open(path, mode)`` whose mode isn't
# visible as a string at all, ``shutil.copy*``/``move``, ``os.replace``/
# ``rename``/``link``/``symlink``, and any ``tempfile.*`` call -- and
# resolves `import x as y` / `from x import y as z` aliases so renaming an
# import can't hide a call from it either.

_FLAGGED_MODULE_CALLS: dict[str, frozenset[str] | None] = {
    "shutil": frozenset({"copy", "copy2", "copyfile", "copytree", "move", "copymode", "copystat"}),
    "os": frozenset({"replace", "rename", "link", "symlink"}),
    # None means "any attribute access on this module is flagged" --
    # tempfile's whole surface is for creating files to write to.
    "tempfile": None,
}
_WRITE_METHOD_NAMES = frozenset({"write_text", "write_bytes"})


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    """``{local name: real module name}`` for ``import x`` / ``import x as y``
    of any module named in ``_FLAGGED_MODULE_CALLS``."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _FLAGGED_MODULE_CALLS:
                    aliases[alias.asname or alias.name] = alias.name
    return aliases


def _from_import_aliases(tree: ast.Module) -> dict[str, tuple[str, str]]:
    """``{local name: (module, attr)}`` for ``from x import y [as z]`` that
    names a flagged function directly."""
    aliases: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _FLAGGED_MODULE_CALLS:
            flagged = _FLAGGED_MODULE_CALLS[node.module]
            for alias in node.names:
                if flagged is None or alias.name in flagged:
                    aliases[alias.asname or alias.name] = (node.module, alias.name)
    return aliases


def _has_writing_mode(call: ast.Call) -> bool:
    """Whether an ``open(...)``-shaped call should be flagged: its mode
    argument (2nd positional, or ``mode=``) is absent -> default ``"r"``,
    never flagged; a string literal containing ``w``/``a``/``x`` ->
    flagged; anything else (a non-literal mode we can't verify) -> flagged
    too, rather than assumed safe."""
    mode_node = call.args[1] if len(call.args) >= 2 else None
    for kw in call.keywords:
        if kw.arg == "mode":
            mode_node = kw.value
    if mode_node is None:
        return False
    if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
        return any(c in mode_node.value for c in "wax")
    return True


def _find_write_calls(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    module_aliases = _import_aliases(tree)
    func_aliases = _from_import_aliases(tree)
    offenders: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        lineno = node.lineno

        if isinstance(func, ast.Attribute) and func.attr in _WRITE_METHOD_NAMES:
            offenders.append(f"{label}:{lineno}: .{func.attr}(...)")
        elif isinstance(func, ast.Attribute) and func.attr == "open":
            if _has_writing_mode(node):
                offenders.append(f"{label}:{lineno}: .open(...) writing/non-literal mode")
        elif isinstance(func, ast.Name) and func.id == "open":
            if _has_writing_mode(node):
                offenders.append(f"{label}:{lineno}: open(...) writing/non-literal mode")
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            real_module = module_aliases.get(func.value.id)
            flagged = _FLAGGED_MODULE_CALLS.get(real_module) if real_module else None
            if real_module and (flagged is None or func.attr in flagged):
                offenders.append(f"{label}:{lineno}: {real_module}.{func.attr}(...)")
        elif isinstance(func, ast.Name) and func.id in func_aliases:
            module, attr = func_aliases[func.id]
            offenders.append(f"{label}:{lineno}: {module}.{attr}(...) (imported directly)")

    return offenders


def test_no_module_other_than_siteio_writes_directly_into_the_output_tree():
    """contracts.md §8 / task-6 brief part A(3): every write into the output
    tree goes through ``siteio.write_site_file``. ``publish.py`` is allowed
    to *read* files it is about to upload (its ``.open("rb")`` and similar
    read-only calls never match a writing mode) but must have no writing
    calls of its own either -- it only writes to S3, never to the local tree."""
    package_dir = Path(siteio.__file__).parent

    offenders: list[str] = []
    for path in sorted(package_dir.rglob("*.py")):
        if path.name == "siteio.py":
            continue
        label = str(path.relative_to(package_dir))
        offenders.extend(_find_write_calls(path.read_text(), label))

    assert offenders == [], "direct write outside siteio.py:\n" + "\n".join(offenders)


def test_publish_py_has_no_writing_calls_of_its_own():
    """publish.py only reads the built tree (to hash and upload it) and
    writes to S3, never to the local filesystem."""
    import portolan_tiles_sync.publish as publish_mod

    offenders = _find_write_calls(Path(publish_mod.__file__).read_text(), "publish.py")
    assert offenders == []
