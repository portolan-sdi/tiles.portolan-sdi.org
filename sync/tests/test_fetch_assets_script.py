"""Exercises ``basemaps/fetch-assets.sh``'s extraction/validation/copy logic
against a small local fixture tarball (task 8 pre-review correction, plus
review round 1 finding 5): the publish step rejects any symlink inside the
site tree, so the script's *output* must contain regular files and
directories only, even though the real upstream ``fonts/`` tree legitimately
contains relative symlinks on input (deduplicated glyph ranges across font
variants).

No real network access: ``FETCH_ASSETS_LOCAL_ARCHIVE`` makes the script use
a local tarball instead of downloading from codeload.github.com. The
checksum is still always verified -- the override only replaces which hash
is expected (``FETCH_ASSETS_EXPECTED_SHA256``, required alongside it), and
is refused outright in CI (review finding: the override must never let a
tampered or merely-wrong local archive through unverified, and must never
be reachable from a CI run).
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from portolan_tiles_sync import publish

SCRIPT = Path(__file__).parent.parent.parent / "basemaps" / "fetch-assets.sh"
FIXTURE_PREFIX = "basemaps-assets-testfixture0000000000000000000000000"

GOOD_TARGET_CONTENT = b"glyph-bytes-for-noto-sans-regular"


def _add_file(tar: tarfile.TarFile, arcname: str, content: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(content)
    tar.addfile(info, io.BytesIO(content))


def _add_symlink(tar: tarfile.TarFile, arcname: str, target: str) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    tar.addfile(info)


def _add_dir(tar: tarfile.TarFile, arcname: str) -> None:
    info = tarfile.TarInfo(name=arcname.rstrip("/") + "/")
    info.type = tarfile.DIRTYPE
    tar.addfile(info)


def build_fixture_archive(
    path: Path, *, include_escaping_symlink: bool, padding_entries: int = 0
) -> None:
    """A tiny archive shaped like the real one: a regular font file, an
    in-tree relative symlink to it (legitimate, like the real
    ``basemaps-assets`` repo's cross-variant glyph dedup), and -- when
    ``include_escaping_symlink`` -- a symlink whose target climbs outside
    the archive's own tree (what the path-escape check must refuse).

    ``padding_entries``: adds that many zero-byte filler members with long
    names, under a directory the site-member pattern never matches, so
    ``tar -tzf``'s *listing* (not the archive's own bytes, which stay tiny)
    can be pushed well past a pipe's buffer size -- see
    ``test_member_listing_larger_than_a_pipe_buffer_does_not_break_the_script``.
    """
    with tarfile.open(path, "w:gz") as tar:
        # Real codeload tarballs list the top-level directory as their very
        # first entry; fetch-assets.sh derives archive_prefix from it, so
        # the fixture must include one too.
        _add_dir(tar, f"{FIXTURE_PREFIX}/")
        _add_file(tar, f"{FIXTURE_PREFIX}/fonts/OFL.txt", b"OFL license text\n")
        _add_file(
            tar, f"{FIXTURE_PREFIX}/fonts/Noto Sans Regular/0-255.pbf", GOOD_TARGET_CONTENT
        )
        _add_symlink(
            tar,
            f"{FIXTURE_PREFIX}/fonts/Noto Sans Devanagari Regular v1/0-255.pbf",
            "../Noto Sans Regular/0-255.pbf",
        )
        if include_escaping_symlink:
            # Must still match the narrowed site-member pattern (review
            # I3's {range}.pbf shape) so this test keeps exercising the
            # escape check rather than being excluded by the narrowing.
            _add_symlink(
                tar,
                f"{FIXTURE_PREFIX}/fonts/evil/0-255.pbf",
                "../../../../../../../../../../etc/passwd",
            )
        _add_file(tar, f"{FIXTURE_PREFIX}/sprites/v4/light.json", b"{}")
        _add_file(tar, f"{FIXTURE_PREFIX}/sprites/v4/light.png", b"\x89PNG-fake-bytes")
        # review I3: a file upstream could add under fonts/ or sprites/v4/
        # with a suffix publish.headers_for_key does not know -- must be
        # silently excluded by the narrowed member selection, not break
        # the script (and, independently, never fail a publish).
        _add_file(tar, f"{FIXTURE_PREFIX}/fonts/Noto Sans Regular/README.md", b"not a glyph")
        for i in range(padding_entries):
            # A long name under a directory the site-member pattern never
            # matches ("padding", not "fonts" or "sprites"), so these never
            # change what the script selects or copies -- only how large
            # `tar -tzf`'s member *listing* is.
            name = (
                f"{FIXTURE_PREFIX}/padding/"
                f"filler-entry-{i:05d}-" + "x" * 100 + ".bin"
            )
            _add_file(tar, name, b"")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_fetch_assets(
    archive_path: Path,
    dest: Path,
    *,
    licenses_dest: Path | None = None,
    expected_sha256: str | None = "__use_actual__",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Run the script against ``archive_path`` via ``FETCH_ASSETS_LOCAL_ARCHIVE``.

    ``expected_sha256``: the default computes and passes the archive's own
    real hash (the normal, succeeding case); pass ``None`` to omit
    ``FETCH_ASSETS_EXPECTED_SHA256`` entirely, or any other string to pass a
    deliberately wrong one. ``licenses_dest`` (review I3) defaults to a
    sibling of ``dest`` rather than the script's own real-repo default, so
    a test never writes outside its own tmp_path.
    """
    if licenses_dest is None:
        licenses_dest = dest.parent / "basemaps-licenses"
    env = {**os.environ, "FETCH_ASSETS_LOCAL_ARCHIVE": str(archive_path)}
    env.pop("CI", None)
    env.pop("GITHUB_ACTIONS", None)
    if expected_sha256 == "__use_actual__":
        env["FETCH_ASSETS_EXPECTED_SHA256"] = _sha256(archive_path)
    elif expected_sha256 is not None:
        env["FETCH_ASSETS_EXPECTED_SHA256"] = expected_sha256
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), str(dest), str(licenses_dest)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_in_tree_symlink_is_dereferenced_into_a_regular_file(tmp_path):
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"
    licenses_dest = tmp_path / "licenses"

    result = run_fetch_assets(archive_path, dest, licenses_dest=licenses_dest)

    assert result.returncode == 0, result.stderr
    deduped = dest / "fonts" / "Noto Sans Devanagari Regular v1" / "0-255.pbf"
    assert deduped.is_file()
    assert not deduped.is_symlink()
    assert deduped.read_bytes() == GOOD_TARGET_CONTENT

    # The publish step rejects any symlink in the site tree: nothing under
    # the destination may be a symlink, device, or other non-regular,
    # non-directory entry.
    non_regular = [
        p for p in dest.rglob("*") if not p.is_file() and not p.is_dir() and not p.is_symlink()
    ]
    symlinks = [p for p in dest.rglob("*") if p.is_symlink()]
    assert symlinks == []
    assert non_regular == []

    # review I3: licence text is OUTSIDE the site tree entirely -- neither
    # LICENSES.txt nor OFL.txt is reachable by any route, so neither
    # belongs where publish would upload it.
    assert not (dest / "LICENSES.txt").exists()
    assert not (dest / "fonts" / "OFL.txt").exists()
    assert not (dest / "fonts" / "Noto Sans Regular" / "README.md").exists()
    licenses_text = (licenses_dest / "LICENSES.txt").read_text()
    assert "SIL Open Font License" in licenses_text
    assert "tangrams/icons" in licenses_text
    # Review finding 6: the npm style-build package's own licence belongs
    # here too, not just in basemaps/README.md.
    assert "@protomaps/basemaps" in licenses_text
    assert "BSD-3-Clause" in licenses_text
    assert (licenses_dest / "OFL.txt").read_text() == "OFL license text\n"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_every_fetched_site_key_is_a_suffix_headers_for_key_recognizes(tmp_path):
    # Review I3: the script's output shape and publish.headers_for_key's
    # recognized suffixes must not disagree -- every key the script
    # actually writes into the site tree must be one headers_for_key
    # accepts (it is narrowed to exactly the shapes the routes serve), so
    # this can never again be the thing that blocks a publish.
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"
    licenses_dest = tmp_path / "licenses"

    result = run_fetch_assets(archive_path, dest, licenses_dest=licenses_dest)

    assert result.returncode == 0, result.stderr
    site_keys = [str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()]
    assert site_keys, "the fixture archive produced no site files to check"
    for key in site_keys:
        publish.headers_for_key(f"basemaps/{key}")  # must not raise


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_member_listing_larger_than_a_pipe_buffer_does_not_break_the_script(tmp_path):
    """Regression test for the Linux-only Sync workflow failure:

        Downloading https://codeload.github.com/.../basemaps-assets.tar.gz
        tar: stdout: write error
        ##[error]Process completed with exit code 2.

    The script derived ``archive_prefix`` with
    ``tar -tzf "$archive" | head -n 1``. Under ``set -o pipefail``, `head`
    exits (closing the pipe) as soon as it has its one line; with the real
    archive the listing is far bigger than a pipe buffer (64 KiB on Linux),
    so GNU tar's next write() gets SIGPIPE/EPIPE, prints
    "tar: stdout: write error", and exits 2 -- which `pipefail` then fails
    the whole script on. bsdtar (macOS) and the small fixtures used
    elsewhere in this file never pushed the listing past that size, so
    they never exercised it.

    This fixture's archive stays tiny in bytes (padding members are
    zero-length) but its ``tar -tzf`` *listing* is pushed well past 64 KiB
    by thousands of long, otherwise-irrelevant member names.
    """
    archive_path = tmp_path / "fixture-large-listing.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False, padding_entries=4000)
    dest = tmp_path / "dest"
    licenses_dest = tmp_path / "licenses"

    listing_size = len(
        subprocess.run(
            ["tar", "-tzf", str(archive_path)],
            capture_output=True,
            check=True,
        ).stdout
    )
    assert listing_size > 64 * 1024, (
        f"fixture's tar listing is only {listing_size} bytes; "
        "it must exceed a pipe buffer to exercise the regression"
    )

    result = run_fetch_assets(archive_path, dest, licenses_dest=licenses_dest)

    assert result.returncode == 0, result.stderr
    deduped = dest / "fonts" / "Noto Sans Devanagari Regular v1" / "0-255.pbf"
    assert deduped.is_file()
    assert deduped.read_bytes() == GOOD_TARGET_CONTENT
    assert (dest / "sprites" / "v4" / "light.json").is_file()


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_escaping_symlink_fails_the_script_and_leaves_nothing_in_the_destination(tmp_path):
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=True)
    dest = tmp_path / "dest"
    licenses_dest = tmp_path / "licenses"

    result = run_fetch_assets(archive_path, dest, licenses_dest=licenses_dest)

    assert result.returncode != 0
    assert "escape" in result.stderr.lower() or "escapes" in result.stderr.lower()
    assert not (dest / "fonts").exists()
    assert not (dest / "sprites").exists()
    assert not (dest / "LICENSES.txt").exists()
    assert not (licenses_dest / "LICENSES.txt").exists()
    assert not (licenses_dest / "OFL.txt").exists()


# --- review finding 5: the checksum is always verified -----------------------


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_local_override_without_expected_sha256_fails(tmp_path):
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"

    result = run_fetch_assets(archive_path, dest, expected_sha256=None)

    assert result.returncode != 0
    assert "FETCH_ASSETS_EXPECTED_SHA256" in result.stderr
    assert not dest.exists() or not any(dest.iterdir())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_local_override_with_wrong_sha256_fails(tmp_path):
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"

    result = run_fetch_assets(
        archive_path, dest, expected_sha256="0" * 64
    )

    assert result.returncode != 0
    assert not dest.exists() or not any(dest.iterdir())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_local_override_refused_under_ci(tmp_path):
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"

    result = run_fetch_assets(archive_path, dest, extra_env={"CI": "true"})

    assert result.returncode != 0
    assert "CI" in result.stderr
    assert not dest.exists() or not any(dest.iterdir())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_local_override_refused_under_ci_even_when_ci_is_set_but_empty(tmp_path):
    # Review finding (round 2, minor): CI="" (set but empty) must be
    # treated the same as CI=true -- `[ -n "${CI:-}" ]` misses this case
    # since an empty value is still "set".
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"

    result = run_fetch_assets(archive_path, dest, extra_env={"CI": ""})

    assert result.returncode != 0
    assert "CI" in result.stderr
    assert not dest.exists() or not any(dest.iterdir())


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_local_override_with_correct_hash_still_succeeds(tmp_path):
    # The normal, succeeding path still works once a correct hash is given
    # (regression check alongside the three failure modes above).
    archive_path = tmp_path / "fixture.tar.gz"
    build_fixture_archive(archive_path, include_escaping_symlink=False)
    dest = tmp_path / "dest"

    licenses_dest = tmp_path / "licenses"
    result = run_fetch_assets(archive_path, dest, licenses_dest=licenses_dest)

    assert result.returncode == 0, result.stderr
    assert not (dest / "fonts" / "OFL.txt").exists()
    assert (licenses_dest / "OFL.txt").is_file()
