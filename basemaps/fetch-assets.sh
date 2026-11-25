#!/usr/bin/env bash
# Fetches the Protomaps basemap glyph PBFs and v4 sprites (task 8) from a
# pinned commit of github.com/protomaps/basemaps-assets into the site tree,
# and writes a licence note alongside them. Never commits anything it writes
# (its output directory defaults to build/site/..., which is gitignored).
#
# Usage: basemaps/fetch-assets.sh [output-dir]
#   output-dir defaults to build/site/basemaps (relative to the repo root,
#   i.e. the directory this script lives in, one level up).
#
# Testing: setting FETCH_ASSETS_LOCAL_ARCHIVE to a local .tar.gz path makes
# the script use that archive instead of downloading -- but the checksum
# is still always verified, against FETCH_ASSETS_EXPECTED_SHA256 (required
# alongside the override, the expected hash of that local file, never of
# the real pinned archive). The override is refused outright when CI or
# GITHUB_ACTIONS is set. See sync/tests/test_fetch_assets_script.py.
#
# The publish step rejects any symlink inside the site tree, so this
# script's OUTPUT must contain regular files and directories only -- even
# though the real upstream fonts/ tree legitimately contains relative
# symlinks on input (it deduplicates glyph ranges shared across font
# variants, e.g. "Noto Sans Devanagari Regular v1/0-255.pbf" ->
# "../Noto Sans Regular/0-255.pbf"). Such an in-tree symlink is accepted on
# input and dereferenced into a real file on output; a symlink whose target
# would escape the extraction root is refused outright, before anything is
# copied to the destination.
set -euo pipefail

# Pinned commit of https://github.com/protomaps/basemaps-assets (2025-10-31).
# Fonts are SIL OFL (fonts/OFL.txt, bundled below); sprites are derived from
# MIT-licensed tangrams/icons (https://github.com/tangrams/icons), per that
# repository's own README "License" section.
readonly COMMIT_SHA="028c18f713baecad011301ff7a69acc39bcc2ae7"
readonly ARCHIVE_URL="https://codeload.github.com/protomaps/basemaps-assets/tar.gz/${COMMIT_SHA}"
readonly ARCHIVE_SHA256="57e40e8c512bd8042d0a3a251f19d0d1c8523ad963c666c3c6643bada4dc92d0"

# The style-build package's own pin/licence (basemaps/package.json), noted
# here too since it ends up in the same served site tree as these fonts
# and sprites (review finding: this licence was undocumented).
readonly PROTOMAPS_BASEMAPS_VERSION="5.7.2"
readonly PROTOMAPS_BASEMAPS_LICENSE="BSD-3-Clause"

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/.." && pwd)"
output_dir="${1:-${repo_root}/build/site/basemaps}"

mkdir -p "${output_dir}"
output_dir="$(cd "${output_dir}" && pwd)"

work_dir="$(mktemp -d)"
trap 'rm -rf "${work_dir}"' EXIT

archive_path="${work_dir}/basemaps-assets.tar.gz"
# The checksum is ALWAYS verified below, whichever path fills archive_path.
# A local override is for tests only, and is only ever as trustworthy as
# the hash it is checked against: it is accepted solely together with its
# own expected hash (FETCH_ASSETS_EXPECTED_SHA256, of that local file, not
# of the real pinned archive), and is refused outright in CI, where only
# the real, checksum-pinned download may ever run.
if [ -n "${FETCH_ASSETS_LOCAL_ARCHIVE:-}" ]; then
  # ${VAR+x} expands to "x" when VAR is set at all, including set-but-empty
  # (CI=""), unlike ${VAR:-}/-n which treats an empty value as unset.
  if [ -n "${CI+x}" ] || [ -n "${GITHUB_ACTIONS+x}" ]; then
    echo "fetch-assets: FETCH_ASSETS_LOCAL_ARCHIVE is refused when CI is set" >&2
    exit 1
  fi
  if [ -z "${FETCH_ASSETS_EXPECTED_SHA256:-}" ]; then
    echo "fetch-assets: FETCH_ASSETS_LOCAL_ARCHIVE requires FETCH_ASSETS_EXPECTED_SHA256" >&2
    exit 1
  fi
  echo "Using local archive override: ${FETCH_ASSETS_LOCAL_ARCHIVE}" >&2
  cp "${FETCH_ASSETS_LOCAL_ARCHIVE}" "${archive_path}"
  expected_sha256="${FETCH_ASSETS_EXPECTED_SHA256}"
else
  echo "Downloading ${ARCHIVE_URL}" >&2
  curl --fail --location --silent --show-error --output "${archive_path}" "${ARCHIVE_URL}"
  expected_sha256="${ARCHIVE_SHA256}"
fi
echo "${expected_sha256}  ${archive_path}" | shasum -a 256 -c -

# The archive's own top-level directory (codeload names it
# "<repo>-<commit>/"; derived rather than hardcoded so a local fixture
# archive used in tests does not need to mimic that exact name).
archive_prefix="$(tar -tzf "${archive_path}" | head -n 1)"
archive_prefix="${archive_prefix%/}"

extract_dir="${work_dir}/extracted"
mkdir -p "${extract_dir}"

# Only fonts/ and sprites/v4/ are wanted; refuse any member name containing
# ".." (path traversal via the name itself). Symlinks are checked separately
# below, after extraction, since a symlink's *target* -- not its name -- is
# what could escape the extraction directory.
tar -tzf "${archive_path}" \
  | grep -E "^${archive_prefix}/(fonts|sprites/v4)/" \
  > "${work_dir}/members.txt" || true

if [ ! -s "${work_dir}/members.txt" ]; then
  echo "fetch-assets: no fonts/ or sprites/v4/ members found in the archive" >&2
  exit 1
fi

while IFS= read -r member; do
  case "${member}" in
    *..*)
      echo "fetch-assets: refusing archive member with '..': ${member}" >&2
      exit 1
      ;;
  esac
done < "${work_dir}/members.txt"

tar -xzf "${archive_path}" -C "${extract_dir}" --files-from="${work_dir}/members.txt"

# A symlink is refused only if its target, resolved relative to its own
# location, would land outside extract_dir -- an absolute target, or a ".."
# chain that climbs past the extraction root (the actual path-traversal
# risk a hostile archive member could pose). A symlink that stays within
# the tree (the real, legitimate dedup case above) is left alone here; it
# is dereferenced into a regular file below, before anything reaches the
# destination.
while IFS= read -r -d '' link; do
  if ! python3 -I - "${link}" "${extract_dir}" <<'PY'
import os
import sys

link, root = sys.argv[1], sys.argv[2]
target = os.readlink(link)
if os.path.isabs(target):
    sys.exit(1)
resolved = os.path.normpath(os.path.join(os.path.dirname(link), target))
root = os.path.normpath(root)
sys.exit(0 if resolved == root or resolved.startswith(root + os.sep) else 1)
PY
  then
    echo "fetch-assets: refusing symlink that escapes the archive: ${link} -> $(readlink "${link}")" >&2
    exit 1
  fi
done < <(find "${extract_dir}" -type l -print0)

# Copy into the real output, dereferencing symlinks (-L): the destination
# must contain only regular files and directories, since the publish step
# refuses any symlink in the site tree. Every symlink remaining at this
# point already passed the escape check above, and its target exists
# within extract_dir (same archive, same extraction), so dereferencing here
# cannot fail by pointing outside the tree.
rm -rf "${output_dir}/fonts" "${output_dir}/sprites"
mkdir -p "${output_dir}"
if ! cp -RL "${extract_dir}/${archive_prefix}/fonts" "${output_dir}/fonts" \
  || ! cp -RL "${extract_dir}/${archive_prefix}/sprites" "${output_dir}/sprites"
then
  echo "fetch-assets: failed to copy fonts/sprites into ${output_dir}" >&2
  rm -rf "${output_dir}/fonts" "${output_dir}/sprites"
  exit 1
fi

# Final safety net: nothing but regular files and directories may remain
# under the output (a symlink, device, FIFO, socket, ... would all be
# refused by the publish step).
bad_entries="$(find "${output_dir}" \( ! -type f -a ! -type d \) -print)"
if [ -n "${bad_entries}" ]; then
  echo "fetch-assets: refusing to leave non-regular entries in the output:" >&2
  echo "${bad_entries}" >&2
  rm -rf "${output_dir}/fonts" "${output_dir}/sprites"
  exit 1
fi

cat > "${output_dir}/LICENSES.txt" <<EOF
Fonts and sprites under this directory come from
https://github.com/protomaps/basemaps-assets, commit ${COMMIT_SHA}.

fonts/: SIL Open Font License 1.1. Full text: fonts/OFL.txt (bundled above;
        Copyright 2022 The Noto Project Authors, https://github.com/notofonts).

sprites/v4/: derived from tangrams/icons (MIT License), see
        https://github.com/tangrams/icons/blob/master/LICENSE.md.

The style documents in basemaps/styles/*.json served alongside these fonts
and sprites were generated with the npm package @protomaps/basemaps
${PROTOMAPS_BASEMAPS_VERSION} (https://github.com/protomaps/basemaps),
licensed under ${PROTOMAPS_BASEMAPS_LICENSE}. See basemaps/README.md for
every ingredient's origin, pinned version/commit and licence.
EOF

echo "Wrote fonts/ and sprites/v4/ to ${output_dir}" >&2
