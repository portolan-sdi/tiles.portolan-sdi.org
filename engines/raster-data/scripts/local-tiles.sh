#!/usr/bin/env bash
#
# Task 7 demo: the first point Phase 3's raster side is visible -- a real
# tile of a real published COG, rendered on this machine, no AWS and no
# Docker.
#
# With no arguments: starts bin/local.py against scripts/demo-manifest.json
# (a hand-built manifest/raster.json-shaped document -- see that file's own
# "_note" and bin/local.py's module docstring for exactly how and why),
# renders four tiles of real published COGs against the LIVE registry/data
# (read-only GETs; no credentials of any kind, AWS or otherwise), checks
# three requests that must 404 and one that must come back byte-identical
# to its clean twin, then tears the server down. Prints each image's size
# and distinct-colour count, and a final "3 expected 404s, 1
# identical-bytes check" line.
#
# With one argument: scripts/local-tiles.sh <manifest>
#   Starts bin/local.py against <manifest> (a path or an https:// URL)
#   instead of the bundled demo manifest, then runs the same checks.
#
# Substitution note (controller correction, recorded again in
# demo-manifest.json's own "_note"): task-7-brief.md's literal first path,
# /raster/epoch-jrc-global-forest-cover-2020/v3/classes/4/8/5.png, was
# checked against the live registry (registry.portolan-sdi.org's
# collections.parquet) on 2026-12-07 and does not exist as written --
# that catalog's only two live collections are "forest-cover-2020-v3" and
# "forest-cover-2020-v4" (never bare "v3"), and that collection's only STAC
# `renders` preset is "forest-cover" (never "classes"). This script uses
# the real id and the real preset below rather than fake either one. The
# other three demo paths and all four "must fail" paths matched the brief
# exactly, with no substitution needed.
#
# Requires: curl, python3 (Pillow -- `python3 -I -c 'import PIL'` must
# succeed), and this package's own `uv` environment (run from
# engines/raster-data, or with PYTHON set to a venv's interpreter that
# already has portolan-raster-data installed). bash 3.2 compatible and
# clean under shellcheck.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DEFAULT_MANIFEST="$SCRIPT_DIR/demo-manifest.json"

LOCAL_HOST="${LOCAL_HOST:-127.0.0.1}"
LOCAL_PORT="${LOCAL_PORT:-8080}"
LOCAL_BASE="http://$LOCAL_HOST:$LOCAL_PORT"
PYTHON="${PYTHON:-}"

LOCAL_PID=""
WORK_DIR=""
FAILURES=0
CHECKS=0

log() { printf '%s\n' "$*"; }
fail() {
	printf 'FAIL: %s\n' "$*" >&2
	FAILURES=$((FAILURES + 1))
}
pass() { CHECKS=$((CHECKS + 1)); }

cleanup() {
	if [ -n "$LOCAL_PID" ]; then
		kill "$LOCAL_PID" 2>/dev/null || true
		wait "$LOCAL_PID" 2>/dev/null || true
	fi
	if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
		rm -rf "$WORK_DIR"
	fi
}
trap cleanup EXIT INT TERM

if [ "$#" -gt 1 ]; then
	printf '%s\n' "usage: scripts/local-tiles.sh [manifest]" >&2
	exit 2
fi
MANIFEST="${1:-$DEFAULT_MANIFEST}"

for tool in curl python3; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		log "$tool is required but not installed"
		exit 2
	fi
done
if ! python3 -I -c 'import PIL' >/dev/null 2>&1; then
	log "python3's Pillow (PIL) is required but not importable"
	exit 2
fi

if [ -z "$PYTHON" ]; then
	if ! PYTHON="$(cd "$ENGINE_DIR" && command -v uv 2>/dev/null)"; then
		log "uv is required (or set PYTHON to an interpreter with portolan-raster-data installed)"
		exit 2
	fi
	RUN_LOCAL=("$PYTHON" run --project "$ENGINE_DIR" python -m portolan_raster_data.bin.local)
else
	RUN_LOCAL=("$PYTHON" -m portolan_raster_data.bin.local)
fi

# --- image checks (size, magic bytes via PIL, more than one distinct pixel
#     value -- Review Focus 4 in the brief) -----------------------------------

# Prints "OK format=.. size=.. colors=.." and exits 0, or prints "FAIL ..."
# and exits 1. $1 path, $2 one of png|webp.
check_image() {
	python3 -I - "$1" "$2" <<'PY'
import sys
from PIL import Image

path, ext = sys.argv[1], sys.argv[2]
expected = {"png": "PNG", "webp": "WEBP"}[ext]

image = Image.open(path)
image.load()
if image.format != expected:
    print(f"FAIL: magic bytes say {image.format}, expected {expected}")
    sys.exit(1)

colors = image.convert("RGBA").getcolors(maxcolors=256 * 256)
n_colors = len(colors) if colors is not None else "many"
if colors is not None and len(colors) <= 1:
    print("FAIL: image is a single uniform pixel value")
    sys.exit(1)

print(f"OK format={image.format} size={image.size[0]}x{image.size[1]} colors={n_colors}")
PY
}

# $1 path to write the tile to, $2 url to GET, $3 expected ext (png|webp).
# Asserts 200, >1000 bytes, and check_image above. Prints wall time.
render_and_check() {
	path="$1"
	url="$2"
	ext="$3"
	start_ns="$(python3 -I -c 'import time; print(time.time_ns())')"
	code="$(curl -s -o "$path" -w '%{http_code}' "$url")"
	end_ns="$(python3 -I -c 'import time; print(time.time_ns())')"
	elapsed_ms="$(((end_ns - start_ns) / 1000000))"
	if [ "$code" != "200" ]; then
		fail "$url: status $code, expected 200"
		return
	fi
	size="$(wc -c <"$path" | tr -d ' ')"
	if [ "$size" -le 1000 ]; then
		fail "$url: only $size bytes, expected > 1000"
		return
	fi
	image_result="$(check_image "$path" "$ext")"
	case "$image_result" in
	OK*)
		pass
		log "  rendered: $url"
		log "    -> $path ($size bytes, ${elapsed_ms}ms, $image_result)"
		;;
	*)
		fail "$url: $image_result"
		;;
	esac
}

# $1 url that must 404.
expect_404() {
	url="$1"
	code="$(curl -s -o /dev/null -w '%{http_code}' "$url")"
	if [ "$code" != "404" ]; then
		fail "$url: status $code, expected 404"
		return
	fi
	pass
	log "  404 as expected: $url"
}

# $1 clean url, $2 dirty url (same tile, attacker-controlled query string).
# Asserts both 200 and byte-identical bodies.
expect_identical_bytes() {
	clean_url="$1"
	dirty_url="$2"
	clean_body="$WORK_DIR/identical-clean.bin"
	dirty_body="$WORK_DIR/identical-dirty.bin"
	clean_code="$(curl -s -o "$clean_body" -w '%{http_code}' "$clean_url")"
	dirty_code="$(curl -s -o "$dirty_body" -w '%{http_code}' "$dirty_url")"
	if [ "$clean_code" != "200" ] || [ "$dirty_code" != "200" ]; then
		fail "$dirty_url: status clean=$clean_code dirty=$dirty_code, expected both 200"
		return
	fi
	if ! cmp -s "$clean_body" "$dirty_body"; then
		fail "$dirty_url: body differs from the clean fetch at $clean_url"
		return
	fi
	pass
	log "  identical bytes (query string ignored): $dirty_url"
}

# --- start bin/local.py ------------------------------------------------------

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/portolan-raster-data-demo.XXXXXX")"
LOG_FILE="$WORK_DIR/local.log"

log "==> starting bin/local.py (LOCAL_PORT=$LOCAL_PORT, manifest=$MANIFEST)"
(cd "$ENGINE_DIR" && exec "${RUN_LOCAL[@]}" --manifest "$MANIFEST" --port "$LOCAL_PORT") \
	>"$LOG_FILE" 2>&1 &
LOCAL_PID=$!

ready=0
i=0
while [ "$i" -lt 300 ]; do
	if ! kill -0 "$LOCAL_PID" 2>/dev/null; then
		break
	fi
	code="$(curl -s -o /dev/null -w '%{http_code}' -X OPTIONS \
		"$LOCAL_BASE/raster/_/_/_/0/0/0.png" || true)"
	if [ "$code" = "204" ]; then
		ready=1
		break
	fi
	i=$((i + 1))
	sleep 0.1
done
if [ "$ready" -ne 1 ]; then
	log "bin/local.py never came up; $LOG_FILE follows"
	cat "$LOG_FILE"
	exit 1
fi
log "    up at $LOCAL_BASE"

# --- four tiles that must render --------------------------------------------

log ""
log "==> rendering four tiles of real published COGs"
render_and_check "$WORK_DIR/jrc-forest-cover.png" \
	"$LOCAL_BASE/raster/epoch-jrc-global-forest-cover-2020/forest-cover-2020-v3/forest-cover/4/8/5.png" \
	png
render_and_check "$WORK_DIR/wb-fwi.png" \
	"$LOCAL_BASE/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png" \
	png
render_and_check "$WORK_DIR/copernicus-dem.png" \
	"$LOCAL_BASE/raster/copernicus-dem/glo-30-2024-1/overview/4/8/5.png" \
	png
render_and_check "$WORK_DIR/nyc-land-cover.webp" \
	"$LOCAL_BASE/raster/nyc-land-cover-2017/land-cover-2017/classes/12/1205/1540.webp" \
	webp

# --- three requests that must 404, one that must be byte-identical ----------

log ""
log "==> three requests that must 404, one that must be byte-identical"
# Bad extension: RASTER_EXTENSIONS (route.py) is png/webp, not jpg.
expect_404 "$LOCAL_BASE/raster/wb-fwi/fwi-rp10/fwi/4/8/5.jpg"
# z=23 > MAX_RASTER_ZOOM (22) -- rejected at path-parse time.
expect_404 "$LOCAL_BASE/raster/wb-fwi/fwi-rp10/fwi/23/8/5.png"
# Unknown raster ID -- never in the manifest.
expect_404 "$LOCAL_BASE/raster/does-not-exist/x/classes/4/8/5.png"
# SSRF/expression injection attempt via the query string: app.py never
# reads request.query_params at all, so this must render identically to
# the clean tile, not fail and not behave differently.
expect_identical_bytes \
	"$LOCAL_BASE/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png" \
	"$LOCAL_BASE/raster/wb-fwi/fwi-rp10/fwi/4/8/5.png?url=/etc/passwd&expression=b1*2"

# --- summary -----------------------------------------------------------------

log ""
log "checks:  $CHECKS passed"
log "failures: $FAILURES"
log "3 expected 404s, 1 identical-bytes check"

if [ "$FAILURES" -ne 0 ]; then
	log ""
	log "$LOG_FILE (bin/local.py output):"
	sed 's/^/  /' "$LOG_FILE"
	exit 1
fi
log "OK"
