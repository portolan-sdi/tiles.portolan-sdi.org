#!/usr/bin/env bash
#
# Task 5 demo: the first point Phase 2 is visible -- a real tile of a real
# published style, rendered on this machine, no AWS and no Docker.
#
# With no arguments: starts chiitiler and the shim (src/bin/local.js),
# renders four tiles of real published styles against the LIVE
# tiles.portolan-sdi.org (read-only GETs; no credentials of any kind, AWS
# or otherwise), checks two requests that must 404 instead, then tears both
# servers down. Prints each image's size and a final "N expected 404s"
# line.
#
# With four arguments: scripts/local-render.sh <style-path> <z> <x> <y>
#   An ad hoc single render against a shim ALREADY running at $SHIM_BASE
#   (default http://127.0.0.1:8080) -- does not start or stop anything.
#   <style-path> is the /rendered/ path up to but not including
#   /{z}/{x}/{y}.{ext}, e.g. "basemaps/protomaps-light" or
#   "gaul-geoparquet/l1/style". Writes a .png into a temp directory and
#   prints its size.
#
# Substitution note (controller correction): the brief's example style
# paths were re-verified against the live service before writing this
# script (curl -sI https://tiles.portolan-sdi.org/styles/...). All four
# "must render" paths below exist as given in the brief -- no substitution
# was needed for those. The second "must fail" case, though, reuses the
# brief's literal gaul-geoparquet/l1/style path with a
# ?url=http://169.254.169.254/ query string appended; since that style DOES
# exist and the shim always ignores the query string when building the
# chiitiler request (styleurl.js/server.js build the style URL from the
# parsed PATH only -- Review Focus 1), requesting that exact path would
# actually succeed (200), not 404, which would make this demo assert
# something false. So this script instead targets a deliberately
# nonexistent style under the same catalog/collection
# ("gaul-geoparquet/l1/nonexistent-style"), with the same SSRF query string
# still attached: this demonstrates both that the shim 404s on an unknown
# style AND that the attacker's url= is never used (chiitiler logs no
# render attempt either way).
#
# Requires: node, curl, python3 (Pillow -- `python3 -I -c 'import PIL'` must
# succeed). bash 3.2 compatible; shellcheck clean.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RASTERIZER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

SHIM_HOST="${SHIM_HOST:-127.0.0.1}"
SHIM_PORT="${SHIM_PORT:-8080}"
SHIM_BASE="http://$SHIM_HOST:$SHIM_PORT"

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

usage() {
	cat <<'EOF'
Usage:
  scripts/local-render.sh
      Runs the full demo (starts/stops chiitiler and the shim itself).

  scripts/local-render.sh <style-path> <z> <x> <y>
      Ad hoc single render against a shim already running at $SHIM_BASE
      (default http://127.0.0.1:8080).
EOF
}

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

for tool in node curl python3; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		log "$tool is required but not installed"
		exit 2
	fi
done
if ! python3 -I -c 'import PIL' >/dev/null 2>&1; then
	log "python3's Pillow (PIL) is required but not importable"
	exit 2
fi

# --- image checks (size, magic bytes via PIL, not a single uniform pixel) --

# Prints "OK format=.. size=.." and exits 0, or prints "FAIL ..." and exits
# 1. $1 path, $2 one of png|webp|jpg.
check_image() {
	python3 -I - "$1" "$2" <<'PY'
import sys
from PIL import Image

path, ext = sys.argv[1], sys.argv[2]
expected = {"png": "PNG", "webp": "WEBP", "jpg": "JPEG"}[ext]

image = Image.open(path)
image.load()
if image.format != expected:
    print(f"FAIL: magic bytes say {image.format}, expected {expected}")
    sys.exit(1)

colors = image.convert("RGBA").getcolors(maxcolors=2)
if colors is not None and len(colors) <= 1:
    print("FAIL: image is a single uniform pixel value")
    sys.exit(1)

print(f"OK format={image.format} size={image.size[0]}x{image.size[1]}")
PY
}

# $1 path to render into, $2 url to GET, $3 expected ext (png|webp|jpg).
# Asserts 200, >1000 bytes, and check_image above. Prints one summary line.
render_and_check() {
	path="$1"
	url="$2"
	ext="$3"
	code="$(curl -s -o "$path" -w '%{http_code}' "$url")"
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
		log "    -> $path ($size bytes, $image_result)"
		;;
	*)
		fail "$url: $image_result"
		;;
	esac
}

# $1 url that must 404. Asserts the status and that chiitiler logged no
# render attempt (its JSON logs carry "severity":"ERROR" only on a render
# failure -- see src/bin/local.js's comment on why there's nothing to log
# on a render it never attempted).
expect_404() {
	url="$1"
	code="$(curl -s -o /dev/null -w '%{http_code}' "$url")"
	if [ "$code" != "404" ]; then
		fail "$url: status $code, expected 404"
		return
	fi
	if grep -q '"severity":"ERROR"' "$LOG_FILE" 2>/dev/null; then
		fail "$url: 404 as expected, but chiitiler logged a render attempt -- see $LOG_FILE"
		return
	fi
	pass
	log "  404 as expected (no chiitiler invocation logged): $url"
}

# --- ad hoc single-render mode ----------------------------------------------

if [ "$#" -gt 0 ]; then
	if [ "$#" -ne 4 ]; then
		usage >&2
		exit 2
	fi
	STYLE_PATH="$1"
	Z="$2"
	X="$3"
	Y="$4"
	WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/portolan-rasterizer-render.XXXXXX")"
	OUT="$WORK_DIR/tile.png"
	render_and_check "$OUT" "$SHIM_BASE/rendered/$STYLE_PATH/$Z/$X/$Y.png" png
	if [ "$FAILURES" -ne 0 ]; then
		exit 1
	fi
	exit 0
fi

# --- full demo: start chiitiler + the shim ----------------------------------

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/portolan-rasterizer-demo.XXXXXX")"
LOG_FILE="$WORK_DIR/local.log"

log "==> starting chiitiler + the shim (SHIM_PORT=$SHIM_PORT)"
(cd "$RASTERIZER_DIR" && SHIM_HOST="$SHIM_HOST" SHIM_PORT="$SHIM_PORT" \
	exec node src/bin/local.js) >"$LOG_FILE" 2>&1 &
LOCAL_PID=$!

ready=0
i=0
while [ "$i" -lt 300 ]; do
	if ! kill -0 "$LOCAL_PID" 2>/dev/null; then
		break
	fi
	code="$(curl -s -o /dev/null -w '%{http_code}' -X OPTIONS \
		"$SHIM_BASE/rendered/_/_/_/0/0/0.png" || true)"
	if [ "$code" = "204" ]; then
		ready=1
		break
	fi
	i=$((i + 1))
	sleep 0.1
done
if [ "$ready" -ne 1 ]; then
	log "the shim never came up; $LOG_FILE follows"
	cat "$LOG_FILE"
	exit 1
fi
log "    shim is up at $SHIM_BASE"

# --- four tiles that must render --------------------------------------------

log ""
log "==> rendering four tiles of real published styles"
render_and_check "$WORK_DIR/basemap.png" \
	"$SHIM_BASE/rendered/basemaps/protomaps-light/5/16/10.png" png
render_and_check "$WORK_DIR/basemap-2x.png" \
	"$SHIM_BASE/rendered/basemaps/protomaps-light/5/16/10@2x.png" png
render_and_check "$WORK_DIR/gaul.png" \
	"$SHIM_BASE/rendered/gaul-geoparquet/l1/style/4/8/5.png" png
render_and_check "$WORK_DIR/fieldmaps.webp" \
	"$SHIM_BASE/rendered/fieldmaps-international/cc0/humanitarian/adm0-polygons/default/4/8/5.webp" \
	webp

# --- two requests that must fail --------------------------------------------

log ""
log "==> two requests that must 404"
# Bad extension: route.js's RENDER_EXTENSIONS is png/webp/jpg, not jpeg --
# rejected at path-parse time, before a style URL is even built.
expect_404 "$SHIM_BASE/rendered/gaul-geoparquet/l1/style/4/8/5.jpeg"
# SSRF attempt via query string, against a style that does not exist (see
# the substitution note at the top of this file for why the style name
# differs from the brief's literal example).
expect_404 "$SHIM_BASE/rendered/gaul-geoparquet/l1/nonexistent-style/4/8/5.png?url=http://169.254.169.254/"

# --- summary -----------------------------------------------------------------

log ""
log "checks:  $CHECKS passed"
log "failures: $FAILURES"
log "2 expected 404s checked above"

if [ "$FAILURES" -ne 0 ]; then
	log ""
	log "$LOG_FILE (chiitiler + shim output):"
	sed 's/^/  /' "$LOG_FILE"
	exit 1
fi
log "OK"
